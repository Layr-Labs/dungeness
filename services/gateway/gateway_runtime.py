"""Run-scoped gateway implementation for model traffic."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import math
import json
from model_access import upstream_model, validate_upstream_settings, ACCESS_SELECTION, DEFAULT_MODEL_ACCESS
from access_selection import selection_evidence
import os
from pathlib import Path
import re
from secrets import compare_digest
import time
from typing import Any

import httpx
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from gateway_models import (
    CHATGPT_ROUTES,
    MODEL_PROVIDERS,
    capture_prompt,
    decode_response_documents,
    extract_reasoning_summaries,
    extract_visible_reasoning_events,
    prompt_profile,
    provider_auth_headers,
    usage_extractor,
    openrouter_cache_ttl,
    apply_cache_ttl,
)
from gateway_provider_cost import openrouter_charge
from gateway_stream import CompletionBarrier
from gateway_google import NativeGoogleResponse, parse_path as google_path, upstream_request as google_upstream_request
from gateway_reservations import prepare_generation, bounded_request
from gateway_errors import GatewayPolicyError, recovery
from gateway_evaluator import EvaluatorProxy, parse_evaluator_settings
from gateway_security import SecretFilter, ResponseLimitExceeded, MAX_RESPONSE_BYTES, safe_provider_error
import gateway_pricing
from gateway_pricing import (
    pricing_for_request,
    request_budget_tokens,
    request_pricing_rates,
    request_usd,
)
from gateway_request_policy import parse_model_request_json, validate_model_headers, validate_model_request, validate_model_transport
from gateway_usage import (
    METRICS,
    UsageLedger,
    BudgetExceeded,
    bounded_model_name,
    log_event,
    set_active_ledger,
)
BACKGROUND_TASKS: set[asyncio.Task[None]] = set()
UPSTREAM_CLOSE_SECONDS = 5
ACCOUNTING_CLEANUP_SECONDS = 20


class RequestDeadlineExceeded(httpx.TimeoutException):
    """Absolute inference deadline; no arbitrary provider text in diagnostics."""


@asynccontextmanager
async def request_deadline(deadline):
    timeout = asyncio.timeout_at(deadline)
    try:
        async with timeout:
            yield
    except TimeoutError:
        if not timeout.expired():
            raise
        raise RequestDeadlineExceeded("Model request exceeded its duration limit.") from None


async def close_upstream(upstream):
    # Cleanup has a small separate bound; a stuck close must not prevent accounting.
    try:
        async with asyncio.timeout(UPSTREAM_CLOSE_SECONDS):
            await upstream.aclose()
    except (TimeoutError, httpx.HTTPError):
        log_event("model_upstream_close_incomplete")


def _redact_json_value(value, secret_filter):
    if isinstance(value, str):
        return secret_filter.feed(value.encode(), final=True).decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {
            _redact_json_value(k, secret_filter): _redact_json_value(v, secret_filter)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_json_value(item, secret_filter) for item in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        raw = str(value).encode()
        if secret_filter.feed(raw, final=True) != raw:
            return "[REDACTED]"
    return value


def transport_failure_category(error: BaseException) -> str:
    """Fixed diagnostic labels only; exception messages can contain URLs or secrets."""
    for kind, label in (
        (asyncio.CancelledError, "gateway_cancelled"),
        (RequestDeadlineExceeded, "upstream_request_deadline_exceeded"),
        (ResponseLimitExceeded, "upstream_response_too_large"),
        (httpx.ReadTimeout, "upstream_read_timeout"),
        (httpx.ConnectTimeout, "upstream_connect_timeout"),
        (httpx.TimeoutException, "upstream_transport_timeout"),
        (httpx.RemoteProtocolError, "upstream_protocol_error"),
        (httpx.NetworkError, "upstream_connection_error"),
    ):
        if isinstance(error, kind):
            return label
    return "transport_failure_unknown"


def pre_generation_rejection(
    body: bytes, content_type: str, http_status: int | None, provider: str,
) -> str | None:
    """Recognize complete no-generation errors, not arbitrary missing receipts.

    The trusted route selects a validated error contract, independently of its
    name and success-usage parser. Unknown/ambiguous errors remain unaccounted;
    HTTP status alone never proves that generation or a charge did not occur.
    """
    mime = content_type.partition(";")[0].strip().lower()
    contract = MODEL_PROVIDERS.get(provider, {}).get("error_contract", "legacy")
    statuses = (429, 529) if contract == "typesafe" else (400, 429)
    if http_status not in statuses or mime != "application/json":
        return None
    try:
        document = json.loads(body)
    except (ValueError, UnicodeError):
        return None
    if contract == "typesafe":
        from gateway_typesafe import pre_generation_rejection as typesafe_rejection
        return typesafe_rejection(document, http_status)
    if not isinstance(document, dict) or not isinstance(document.get("error"), dict):
        return None
    error = document["error"]
    # Retain the existing explicit input-validation rejection contract.
    if http_status == 400 and set(document) == {"error"} and error.get("type") == "invalid_request_error":
        return "provider_invalid_request"
    if contract == "openai":
        if (set(document) != {"error"}
                or set(error) - {"type", "message", "param", "code"}
                or not isinstance(error.get("message"), str)
                or any(error.get(key) is not None and not isinstance(error[key], str)
                       for key in ("type", "param", "code"))):
            return None
        if http_status == 429:
            if error.get("code") == "insufficient_quota" and error.get("type") == "insufficient_quota":
                return "provider_usage_limit_reached"
            if ((error.get("type") == "rate_limit_error"
                 and error.get("code") in (None, "rate_limit_exceeded"))
                    or (error.get("type") in ("tokens", "requests")
                        and error.get("code") == "rate_limit_exceeded")):
                return "provider_rate_limited"
        return None
    if contract != "anthropic":
        return None
    if (set(document) - {"type", "error", "request_id"}
            or document.get("type", "error") != "error"
            or not isinstance(document.get("request_id", ""), str)
            or set(error) - {"type", "message", "details"}
            or not isinstance(error.get("message"), str)):
        return None
    details = error.get("details", {})
    if not isinstance(details, dict) or set(details) - {"error_code"}:
        return None
    if http_status == 400 and error.get("type") == "invalid_request_error" and not details:
        return "provider_invalid_request"
    if http_status == 429 and error.get("type") == "rate_limit_error":
        if not details:
            return "provider_rate_limited"
        if details == {"error_code": "enforced_spend_limit_reached"}:
            return "provider_usage_limit_reached"
    return None


def trusted_model_proxy():
    """Only the operator's explicit model proxy; ignore ambient HTTP_PROXY."""
    from urllib.parse import urlsplit
    value = os.environ.get("DUNGENESS_MODEL_HTTPS_PROXY")
    if not value:
        return None
    target = urlsplit(value)
    if (target.scheme != "http" or not target.hostname or target.port is None
            or target.username or target.password or target.path not in ("", "/")
            or target.query or target.fragment):
        raise ValueError("Invalid trusted model proxy")
    return value


class Gateway:
    """One trusted gateway instance and budget ledger for one benchmark run."""

    def __init__(self) -> None:
        validate_upstream_settings(os.environ)
        evaluator_settings = parse_evaluator_settings(os.environ)
        try:
            self.request_timeout_seconds = float(os.environ.get("DUNGENESS_MODEL_REQUEST_TIMEOUT_SECONDS", "3600"))
            if not math.isfinite(self.request_timeout_seconds) or self.request_timeout_seconds <= 0:
                raise ValueError
        except ValueError:
            raise ValueError("Model request duration limit must be finite and positive.") from None
        self.run_id = os.environ["TESTBED_RUN_ID"]
        self.ledger = UsageLedger(
            self.run_id,
            Path(os.environ.get("TESTBED_USAGE_DIR", "/var/lib/testbed/usage")),
            evaluation_submissions_limit=evaluator_settings["submissions_limit"],
        )
        self.evaluator = EvaluatorProxy(self, evaluator_settings)
        self.model_waiters = []
        self.model_queue_limit = 16
        self.model_queue_timeout_seconds = 30.0
        self.stopping = False
        set_active_ledger(self.ledger)
        allowed = os.environ.get("DUNGENESS_ALLOWED_MODELS")
        pairs = json.loads(allowed) if allowed else None
        if pairs is not None and (not isinstance(pairs, list) or not pairs or any(
                not isinstance(pair, list) or len(pair) != 2
                or not all(isinstance(item, str) and item for item in pair) for pair in pairs)):
            raise ValueError("Invalid model allowlist")
        if os.environ.get("DUNGENESS_REQUIRE_MODEL_ALLOWLIST") == "1" and not pairs:
            raise ValueError("Hosted command gateway requires an explicit model allowlist")
        self.allowed_models = {tuple(pair) for pair in pairs} if pairs else None
        self.local_openai_oauth = os.environ.get("DUNGENESS_LOCAL_OPENAI_OAUTH") == "1"
        self.openai_oauth_gateway_key = os.environ.get("DUNGENESS_OPENAI_OAUTH_GATEWAY_KEY", "")
        only_run_key_routes = bool(pairs) and all(MODEL_PROVIDERS.get(provider, {}).get("client_auth") == "run_key" for provider, _ in pairs)
        if self.local_openai_oauth or only_run_key_routes:
            self._validate_local_run_key_config(pairs)
        if ACCESS_SELECTION:
            if not pairs or set(ACCESS_SELECTION) - {provider for provider, _ in pairs}:
                raise ValueError("Selected model access requires a matching model allowlist.")
            log_event("model.access", **selection_evidence(DEFAULT_MODEL_ACCESS, ACCESS_SELECTION),
                      models=sorted(pairs))
        # OpenRouter can force account-default plugins even when a request
        # disables them. This assertion belongs to the trusted operator, never
        # a run spec or agent request. Leave the route closed until configured.
        self.openrouter_inference_only = os.environ.get("DUNGENESS_OPENROUTER_INFERENCE_ONLY") == "1"
        # Model reasoning can legitimately take longer than an ordinary web
        # request. The monotonic deadline bounds headers, body and detached
        # accounting drains, even without bytes or with endless heartbeats.
        # A shorter read timeout would abandon slow reasoning before that limit.
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(600.0, connect=30.0, read=None), trust_env=False, follow_redirects=False,
            proxy=trusted_model_proxy()
        )


    async def search(self, query, options=None, request_id="internal"):
        raise ValueError("External web search and fetch are disabled.")

    async def fetch(self, url, options=None, request_id="internal"):
        raise ValueError("External web search and fetch are disabled.")

    def _validate_local_run_key_config(self, pairs: list[list[str]] | None) -> None:
        pairs = pairs or []
        route = MODEL_PROVIDERS.get(pairs[0][0], {}) if len(pairs) == 1 else {}
        checks = (
            (self.local_openai_oauth, "DUNGENESS_LOCAL_OPENAI_OAUTH=1 is required"),
            (len(pairs) == 1 and route.get("client_auth") == "run_key", "allowlist must contain one run-key route"),
            (re.fullmatch(r"[A-Za-z0-9_-]{32,128}", self.openai_oauth_gateway_key) is not None,
             "missing or invalid run gateway key"),
            (self.ledger.limits["model_requests"] == route.get("max_requests", 1), "model request limit mismatch"),
            (self.ledger.max_parallel_requests == 1, "parallel requests must be 1"),
            (bool(os.environ.get("DUNGENESS_CREDENTIALS_FILE")), "credentials file is required"),
            (os.environ.get("DUNGENESS_BOUNDED_REQUESTS") != "1", "bounded requests must be disabled"),
            (not os.environ.get("DUNGENESS_MODEL_HTTPS_PROXY"), "model proxy is not allowed"),
        )
        for ok, reason in checks:
            if not ok:
                raise ValueError(f"Invalid local OpenAI OAuth gateway configuration: {reason}.")

    async def admit_model(self, provider: str, request: Request, operation: str, path_model: str | None = None) -> dict:
        request.state.upstream_request_sent = False
        config = MODEL_PROVIDERS[provider]
        if config.get("client_auth") == "run_key":
            if not self.local_openai_oauth:
                raise GatewayPolicyError("local_package_required",
                                         "OpenAI OAuth access requires the local package runner.")
            expected = b"Bearer " + self.openai_oauth_gateway_key.encode("ascii")
            supplied = request.headers.get("authorization", "").encode("latin-1")
            if not compare_digest(supplied, expected):
                raise GatewayPolicyError("gateway_authentication_required",
                                         "Use the local run's gateway key.")
        raw_body = await request.body()
        validate_model_transport(operation, request.method, list(request.query_params.multi_items()),
                                 raw_body)
        validate_model_headers(request.headers)
        try:
            payload = parse_model_request_json(raw_body)
        except (ValueError, UnicodeError, RecursionError) as error:
            raise ValueError("model request body must be valid JSON") from error
        # Access policy is independent of command/legacy harness identity,
        # pricing mode, web budgets, and whether a model allowlist was supplied.
        validate_model_request(provider, operation, payload)
        model = path_model if path_model is not None else payload["model"]
        request.state.model = model
        mapped_model = upstream_model(config, model)
        # All credential types are checked before admitting a model request.
        try:
            private_values = set()
            request.state.provider_headers = provider_auth_headers(provider, private_values=private_values)
            if config.get("client_auth") == "run_key":
                private_values.add(self.openai_oauth_gateway_key)
            request.state.provider_private_values = private_values
            if config.get("transport", "passthrough") != "passthrough":
                google_upstream_request(config, operation, mapped_model,
                                        request.state.provider_headers)
        except ValueError as error:
            raise GatewayPolicyError("provider_credentials_unavailable",
                "Provider authentication credentials are unavailable or expired; contact the run operator.") from error
        if provider == "openrouter" and not self.openrouter_inference_only:
            raise GatewayPolicyError("provider_configuration_invalid",
                "OpenRouter inference requires the operator to disable account-default "
                "server tools/plugins and set TESTBED_OPENROUTER_INFERENCE_ONLY=1"
            )
        if self.allowed_models is not None and (provider, model) not in self.allowed_models:
            raise ValueError("model is not authorized for this run")
        from gateway_models import validate_declared_request
        try:
            request_pricing = pricing_for_request(provider, model)
        except ValueError as error:
            raise GatewayPolicyError("provider_configuration_invalid" if self.allowed_models is not None
                                     else "model_pricing_unavailable",
                "Model is not present in the trusted pricing policy; use an allowed priced model or contact the operator.") from error
        validate_declared_request(payload, request_pricing)
        openrouter_cache_ttl(provider, operation, payload, request_pricing)
        # Preserve the existing opt-in output-limit policy. Neither this flag
        # nor REQUEST_RESERVATION_USD restores pessimistic cost reservations.
        tokens = 0
        if os.environ.get("DUNGENESS_BOUNDED_REQUESTS") == "1":
            payload = prepare_generation(payload, operation,
                maximum=int(os.environ.get("DUNGENESS_MAX_OUTPUT_TOKENS", "65536")))
            if self.ledger.limits["model_tokens"] is not None:
                # Only an explicitly configured token cap needs the legacy
                # token bound. Never use the dollar estimate for admission.
                _, tokens, _ = bounded_request(payload, operation, request_pricing,
                    maximum=int(os.environ.get("DUNGENESS_MAX_OUTPUT_TOKENS", "65536")))
        await self.wait_for_model_slot(request, tokens=tokens)
        log_event("model_request_admitted", request_id=request.state.request_id)
        return payload

    async def wait_for_model_slot(self, request, *, tokens=0):
        """Bounded FIFO waiting, shared by every agent and provider in this run."""
        self.ledger.check_model_budget()
        if len(self.model_waiters) >= self.model_queue_limit:
            raise BudgetExceeded("Model request queue is full; retry with backoff.",
                code="model_queue_full", retryable=True)
        ticket = object()
        self.model_waiters.append(ticket)
        deadline = asyncio.get_running_loop().time() + self.model_queue_timeout_seconds
        waited = False
        blocked = None
        try:
            while True:
                if self.stopping:
                    raise BudgetExceeded("Gateway is stopping; no new calls can start.", code="gateway_cancelled")
                disconnected = getattr(request.state, "gateway_disconnected", None)
                if ((disconnected is not None and disconnected.is_set()) or
                        (disconnected is None and waited and await request.is_disconnected())):
                    raise BudgetExceeded("Queued model request was cancelled before forwarding.",
                        code="model_request_cancelled", action="inspect_existing_request")
                self.ledger.check_model_budget()
                if self.model_waiters[0] is ticket:
                    try:
                        self.ledger.admit_model(request.state.request_id, tokens=tokens)
                        return
                    except BudgetExceeded as error:
                        if (error.code not in {"model_concurrency_limit", "model_token_reservation_rejected"}
                                or not error.details["retryable"]):
                            raise
                        blocked = error
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    if blocked is not None:
                        raise blocked
                    raise BudgetExceeded("Timed out waiting for a simultaneous model request slot; retry with backoff.",
                        code="model_concurrency_limit", retryable=True)
                # Poll the synchronous ledger so direct settlement and accounting
                # failures wake waiters too, without another lock/event protocol.
                waited = True
                await asyncio.sleep(min(0.1, remaining))
        finally:
            self.model_waiters.remove(ticket)

    async def proxy_model(
        self, provider: str, path: str, request: Request
    ) -> Response:
        normalized = path.strip("/")
        cfg = MODEL_PROVIDERS[provider]
        path_model = None
        native_google = cfg.get("transport") == "google-generate-content"
        if native_google and normalized != "models":
            try:
                path_model, normalized = google_path(normalized)
            except ValueError:
                return JSONResponse({"error": "Use the native Google API: models/{model}:generateContent or :streamGenerateContent."}, status_code=404)
        extract = usage_extractor(cfg, normalized)

        # Never concatenate an arbitrary agent-supplied path onto the provider
        # origin. Only the small API surface needed by installed agents passes.
        if normalized not in cfg["routes"]:
            return JSONResponse(
                {"error": "unsupported model operation"}, status_code=404
            )
        if normalized == "models":
            validate_model_transport(normalized, request.method, list(request.query_params.multi_items()),
                                     await request.body())
            validate_model_headers(request.headers)
            # Discovery is local. Do not expose arbitrary provider operations,
            # account state or unapproved model aliases through this GET route.
            names = sorted({name for entry in gateway_pricing.MODEL_PRICING if entry["provider"] == provider
                            for name in entry["request_models"]
                            if self.allowed_models is None or (provider, name) in self.allowed_models})
            if native_google:
                return JSONResponse({"models": [{"name": "models/" + name,
                    "supportedGenerationMethods": sorted(cfg["routes"] - {"models"})} for name in names]})
            return JSONResponse({"object": "list", "data": [
                {"id": name, "object": "model", "owned_by": provider} for name in names]})
        payload = await self.admit_model(provider, request, normalized, path_model)
        started = time.monotonic()
        deadline = asyncio.get_running_loop().time() + self.request_timeout_seconds
        status = "error"
        usage: dict[str, int] = {}
        model = "unknown"
        request_pricing: dict[str, Any] | None = None
        request_id = request.state.request_id
        finalized = False
        upstream_status = None
        upstream_generation_id = None
        failure_category = None
        failure_stage = None

        async def finalize(response_body: bytes, content_type: str) -> None:
            """Account for one model request exactly once, including streams."""

            nonlocal finalized, usage
            if finalized:
                return
            finalized = True
            # Classify complete rejections before looking for token receipts.
            # Interrupted streams/bodies cannot enter this branch.
            rejection_code = (pre_generation_rejection(
                response_body, content_type, upstream_status, provider)
                if status == "provider_error" else None)
            usage = extract(response_body, content_type)
            accounting_basis = "provider_usage" if usage else "unavailable"
            if usage and request_pricing is not None:
                ttl = openrouter_cache_ttl(provider, normalized, payload, request_pricing)
                resolved = apply_cache_ttl(usage, ttl)
                if resolved != usage:
                    accounting_basis = "provider_usage_request_cache_ttl"
                usage = resolved
            if usage and request_pricing is not None:
                try:
                    request_usd(usage, request_pricing)
                except ValueError:
                    usage = {}
                    accounting_basis = "invalid_or_missing_cache_duration"
            if not usage and getattr(request.state, "transport_not_sent", False):
                usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
                accounting_basis = "transport_not_sent"
            if not usage and rejection_code:
                # A rejected input did not generate tokens. Successful,
                # interrupted, and ambiguous error responses still fail closed.
                usage = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0,
                         "cache_write_input_tokens": 0, "total_tokens": 0}
                accounting_basis = ("input_rejected_before_generation"
                                    if rejection_code == "provider_invalid_request"
                                    else "provider_rejected_before_generation")
            # Charge the token budget using the active tier's relative cache
            # rates. USD accounting below remains the exact stopping criterion.
            billed_tokens = request_budget_tokens(usage, request_pricing)
            usd = round(
                request_usd(usage, request_pricing)
                if request_pricing is not None
                else 0,
                9 if cfg["usage_parser"] == "typesafe" else 6,
            )
            pricing_tier = (
                request_pricing_rates(usage, request_pricing)[1]
                if request_pricing is not None
                else "unavailable"
            )
            billed_usd = usd if cfg.get("billed", True) and not (request_pricing or {}).get("text_only") else None
            upstream_request_id, billing_source = None, 'reference_estimate'
            if provider == 'openrouter' and accounting_basis != 'transport_not_sent':
                try:
                    # This is accounting cleanup, never another inference call.
                    # Bound the complete lookup, not just each HTTP read.
                    async with asyncio.timeout(ACCOUNTING_CLEANUP_SECONDS):
                        upstream_request_id, billed_usd, billing_source = await openrouter_charge(
                            self.client, response_body, content_type, auth_headers, model,
                            generation_id=upstream_generation_id)
                except (TimeoutError, asyncio.CancelledError):
                    upstream_request_id, billed_usd, billing_source = upstream_generation_id, None, 'unavailable'
            if accounting_basis == "transport_not_sent":
                billed_usd, billing_source = 0.0, "transport_not_sent"
            budget_usd = billed_usd if provider == 'openrouter' else usd
            self.ledger.add_model_usage(
                billed_tokens=billed_tokens,
                normalized_usd=usd,
                billed_usd=billed_usd,
                budget_usd=budget_usd,
            )
            response_documents = decode_response_documents(
                response_body, content_type
            )
            reasoning_summaries = extract_reasoning_summaries(
                response_body, content_type
            )
            for index, summary in enumerate(reasoning_summaries):
                self.ledger.timeline(
                    {
                        "kind": "model.reasoning",
                        "request_id": request_id,
                        "provider": provider,
                        "model": model,
                        "source": "reasoning_summary",
                        "index": index,
                        "text": summary,
                    }
                )
            for index, reasoning in enumerate(
                extract_visible_reasoning_events(response_documents)
            ):
                self.ledger.timeline(
                    {
                        "kind": "model.reasoning",
                        "request_id": request_id,
                        "provider": provider,
                        "model": model,
                        "source": reasoning["source"],
                        "index": index,
                        "text": reasoning["text"],
                    }
                )
            self.ledger.timeline(
                {
                    "kind": "model.response",
                    "request_id": request_id,
                    "provider": provider,
                    "operation": normalized,
                    "model": model,
                    "status": status,
                    "content_type": content_type,
                    "response": response_documents,
                }
            )
            if usage:
                METRICS.increment(
                    "testbed_gateway_model_billed_tokens_total",
                    labels={"provider": provider},
                    value=billed_tokens,
                )
                METRICS.increment(
                    "testbed_gateway_model_usd_total",
                    labels={"provider": provider},
                    value=usd,
                )
            for token_type in (
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "cache_write_1h_input_tokens",
                "output_tokens",
                "reasoning_tokens",
                "total_tokens",
            ):
                if usage.get(token_type):
                    METRICS.increment(
                        "testbed_gateway_model_tokens_total",
                        labels={"provider": provider, "type": token_type},
                        value=usage[token_type],
                    )
            duration_ms = round((time.monotonic() - started) * 1000)
            self.ledger.record(
                "model",
                {
                    "request_id": request_id,
                    "provider": provider,
                    "model": model,
                    **usage,
                    "billed_tokens": billed_tokens,
                    # model_usd/usd remain the normalized budget values for
                    # compatibility with existing run summaries. billed_usd is
                    # null for subscription traffic with no per-request invoice.
                    "usd": usd,
                    "normalized_usd": usd,
                    "billed_usd": billed_usd,
                    "billing_source": billing_source,
                    "upstream_request_id": upstream_request_id,
                    "budget_usd": budget_usd,
                    "pricing_tier": pricing_tier,
                    "accounting_method": "gateway" if usage else "unavailable",
                    "accounting_basis": accounting_basis,
                    "http_status": upstream_status,
                    "duration_ms": duration_ms,
                    "status": status,
                    **({"failure_category": failure_category, "failure_stage": failure_stage}
                       if failure_category else {}),
                },
            )
            METRICS.increment(
                "testbed_gateway_provider_requests_total",
                labels={
                    "provider": provider,
                    "operation": normalized,
                    "status": status,
                },
            )
            METRICS.increment(
                "testbed_gateway_provider_duration_seconds_sum",
                labels={"provider": provider, "operation": normalized},
                value=duration_ms / 1000,
            )
            log_event(
                "model_request_completed",
                run_id=self.run_id,
                request_id=request_id,
                provider=provider,
                operation=normalized,
                model=model,
                duration_ms=duration_ms,
                status=status,
                usage=usage,
            )
            self.ledger.finish_model(request_id, accounted=bool(usage) and budget_usd is not None)
            if failure_category:
                log_event("model_recovery_required", request_id=request_id,
                    code=failure_category, stage=failure_stage,
                    upstream_request_sent=getattr(request.state, "upstream_request_sent", None),
                    accounting_complete=bool(usage) and budget_usd is not None,
                    **recovery("provider_accounting_incomplete" if not usage or budget_usd is None
                               else failure_category,
                               retryable=getattr(request.state, "transport_not_sent", False),
                               action=None if getattr(request.state, "transport_not_sent", False) else "inspect_partial_response"))

        # Reuse credentials checked before admission. Reading them a second
        # time could fail after admission and strand the pending request.
        auth_headers = request.state.provider_headers
        private_values = request.state.provider_private_values
        response_filter = SecretFilter(private_values)
        response_body = bytearray()
        received_bytes = 0

        def accept_chunk(chunk, *, final=False):
            nonlocal received_bytes
            received_bytes += len(chunk)
            if received_bytes > MAX_RESPONSE_BYTES:
                raise ResponseLimitExceeded()
            safe = response_filter.feed(chunk, final=final)
            if len(response_body) + len(safe) > MAX_RESPONSE_BYTES:
                raise ResponseLimitExceeded()
            response_body.extend(safe)
            return safe

        content_type = "application/json"
        try:
            model = bounded_model_name(request.state.model)
            request_pricing = pricing_for_request(provider, model)
            if normalized == "chat/completions" and payload.get("stream"):
                payload["stream_options"] = {**(payload.get("stream_options") or {}), "include_usage": True}
            # OpenRouter rejects even disabled plugin entries when workspace
            # server-tool policy blocks them. Admission already requires the
            # operator's disabled-defaults assertion and rejects harness plugins
            # and server tools, so send no plugin configuration upstream.
            body = json.dumps(payload, separators=(",", ":")).encode()
            # Record how this agent composed the prompt (profile always; full
            # body only under TESTBED_CAPTURE_PROMPTS) -- lets us measure
            # cross-agent presentation bias from what actually hit the model.
            safe_payload = _redact_json_value(payload, SecretFilter(private_values)) if private_values else payload
            safe_body = json.dumps(safe_payload, separators=(",", ":")).encode() if private_values else body
            capture_prompt(request_id, provider, normalized, model, safe_body, safe_payload)
            self.ledger.timeline(
                {
                    "kind": "model.request",
                    "request_id": request_id,
                    "provider": provider,
                    "operation": normalized,
                    "model": model,
                    "prompt_profile": prompt_profile(payload, body),
                    "request": safe_payload,
                }
            )
            upstream_base = cfg["upstream_default"].rstrip("/")
            profile_headers = {}
            if "models" in cfg and not native_google:
                routed_model = upstream_model(cfg, model)
                if cfg.get('model_header'):
                    profile_headers[cfg['model_header']] = routed_model
                body = json.dumps({**payload, 'model': routed_model}, separators=(',', ':')).encode()
            target_url, target_query = f"{upstream_base}/{normalized}", request.query_params
            if native_google:
                target_url, target_query = google_upstream_request(
                    cfg, normalized, upstream_model(cfg, model), auth_headers)
            upstream_request = self.client.build_request(
                request.method,
                target_url,
                headers={
                    **profile_headers,
                    "content-type": "application/json",
                    "accept": cfg.get("forced_accept") or request.headers.get("accept", "application/json"),
                    # Force uncompressed responses: we forward raw upstream bytes
                    # to the agent (only content-type, not content-encoding) and
                    # parse them for accounting, so a compressed body would be
                    # unreadable to BOTH the agent and the usage parser.
                    "accept-encoding": "identity",
                    "user-agent": "dungeness-gateway/1",
                    **{
                        name: request.headers[name]
                        for name in cfg["passthrough"]
                        if name in request.headers
                    },
                    # Trusted credentials win over any allowed client metadata.
                    **auth_headers,
                },
                params=target_query,
                content=body,
            )
            request.state.upstream_request_sent = True
            async with request_deadline(deadline):
                upstream = await self.client.send(upstream_request, stream=True)
            if native_google and upstream.is_success:
                upstream = NativeGoogleResponse(upstream)
            upstream_status = upstream.status_code
            if provider == "openrouter":
                upstream_generation_id = upstream.headers.get("x-generation-id")
            # Do not reflect arbitrary upstream headers, even Content-Type.
            raw_type = upstream.headers.get("content-type", "application/json").partition(";")[0].strip().lower()
            content_type = raw_type if raw_type in {"application/json", "text/event-stream"} else "text/plain"
            status = "success" if upstream.is_success else "provider_error"
            # ChatGPT's Codex backend currently returns Responses SSE framing
            # with application/json. The request's stream flag is the reliable
            # signal at this boundary; normalize the downstream header so both
            # Codex and the accounting parser treat it as a stream.
            if (
                provider == "openai-chatgpt"
                and normalized in CHATGPT_ROUTES
                and payload.get("stream") is True
            ):
                content_type = "text/event-stream"
            response_headers = {"content-type": content_type}

            if "text/event-stream" in content_type and upstream.is_success:
                # Bounded relay with backpressure. On disconnect, drain upstream
                # for accounting but discard client output rather than buffering it.
                relay: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=16)
                disconnected = asyncio.Event()
                completion = CompletionBarrier(normalized)

                async def relay_chunk(chunk):
                    if disconnected.is_set():
                        return
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        # Flush already-accounted completion without waiting for a
                        # consumer beyond the deadline. A full relay is abandoned.
                        try:
                            relay.put_nowait(chunk)
                        except asyncio.QueueFull:
                            disconnected.set()
                            while not relay.empty():
                                relay.get_nowait()
                            relay.put_nowait(None)
                        return
                    put = asyncio.create_task(relay.put(chunk))
                    gone = asyncio.create_task(disconnected.wait())
                    try:
                        done, _ = await asyncio.wait((put, gone), timeout=min(30, remaining),
                                                     return_when=asyncio.FIRST_COMPLETED)
                        if not done:
                            # A stalled consumer must not pin a provider pump.
                            # End its stream and continue draining for accounting.
                            disconnected.set()
                            while not relay.empty():
                                relay.get_nowait()
                            relay.put_nowait(None)
                    finally:
                        for pending in (put, gone):
                            if not pending.done(): pending.cancel()
                        await asyncio.gather(put, gone, return_exceptions=True)

                async def pump() -> None:
                    nonlocal status, failure_category, failure_stage
                    try:
                        async with request_deadline(deadline):
                            async for chunk in upstream.aiter_bytes():
                                # Bound individual queue entries as well as total
                                # retained response bytes.
                                for offset in range(0, len(chunk), 64 * 1024):
                                    safe = accept_chunk(chunk[offset:offset + 64 * 1024])
                                    if safe:
                                        output = completion.feed(safe)
                                        if output:
                                            await relay_chunk(output)
                            tail = accept_chunk(b"", final=True)
                            output = completion.feed(tail, final=True)
                            if output:
                                await relay_chunk(output)
                    except BaseException as error:
                        status = "stream_interrupted"
                        failure_category = transport_failure_category(error)
                        failure_stage = "upstream_stream"
                    finally:
                        # Preserve a complete final usage event even if the
                        # transport fails after delivering it. Never treat a
                        # missing event as zero usage.
                        try:
                            if failure_category != "upstream_response_too_large":
                                tail = accept_chunk(b"", final=True)
                                output = completion.feed(tail, final=True)
                                if output:
                                    await relay_chunk(output)
                        except ResponseLimitExceeded:
                            status = "stream_interrupted"
                            failure_category = "upstream_response_too_large"
                            failure_stage = "upstream_stream"
                        try:
                            await close_upstream(upstream)
                        finally:
                            try:
                                await finalize(bytes(response_body), content_type)
                                # SDKs may start another turn at response.completed,
                                # message_stop or finish_reason, before HTTP EOF.
                                # Settle and release the reservation first.
                                tail = completion.settled()
                                for offset in range(0, len(tail), 64 * 1024):
                                    await relay_chunk(tail[offset:offset + 64 * 1024])
                            finally:
                                await relay_chunk(None)

                pump_task = asyncio.ensure_future(pump())
                BACKGROUND_TASKS.add(pump_task)
                pump_task.add_done_callback(BACKGROUND_TASKS.discard)

                async def stream_chunks() -> AsyncIterator[bytes]:
                    try:
                        while True:
                            chunk = await relay.get()
                            if chunk is None:
                                break
                            yield chunk
                    finally:
                        disconnected.set()

                return StreamingResponse(stream_chunks(), status_code=upstream.status_code,
                                         headers=response_headers,
                                         background=BackgroundTask(disconnected.set))

            try:
                async with request_deadline(deadline):
                    async for chunk in upstream.aiter_bytes():
                        accept_chunk(chunk)
                    accept_chunk(b"", final=True)
            except BaseException as error:
                status = "stream_interrupted"
                failure_category = transport_failure_category(error)
                failure_stage = "upstream_response_body"
                raise
            finally:
                await close_upstream(upstream)
            await finalize(bytes(response_body), content_type)
            if not upstream.is_success:
                return safe_provider_error(
                    upstream.status_code, request_id,
                    accounting_complete=bool(usage) and not self.ledger.model_accounting_incomplete,
                    retry_after=upstream.headers.get("retry-after"),
                    usage_limit_reached=pre_generation_rejection(
                        bytes(response_body), content_type, upstream.status_code, provider)
                        == "provider_usage_limit_reached")
            return Response(bytes(response_body), status_code=upstream.status_code,
                            headers=response_headers)
        except BaseException as error:
            if upstream_status is None and isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)):
                request.state.upstream_request_sent = False
                request.state.transport_not_sent = True
            if isinstance(error, RequestDeadlineExceeded):
                request.state.transport_failure_category = "upstream_request_deadline_exceeded"
            if failure_category is None:
                failure_category = transport_failure_category(error)
                failure_stage = "upstream_request"
            await finalize(bytes(response_body), content_type)
            if isinstance(error, ResponseLimitExceeded):
                return JSONResponse({"error": {"code": "upstream_response_too_large",
                    "request_id": request_id, **recovery("provider_accounting_incomplete" if self.ledger.model_accounting_incomplete else "upstream_response_too_large", action="inspect_partial_response")}},
                    status_code=502, headers={"x-should-retry": "false"})
            raise

"""Canonical run events, budget accounting, and gateway metrics."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from gateway_errors import recovery
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import threading
from typing import Any
import uuid


_BILLED_AS_NORMALIZED = object()

REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
OPERATIONAL_LOG_LOCK = threading.Lock()
EVENT_SCHEMA_VERSION = 1
EVENT_TOKEN_FILENAME = ".event-token"
MAX_INTERNAL_EVENT_BYTES = 1024 * 1024
MAX_SUMMARY_BYTES = 1024 * 1024
# One event line can carry a whole 64 MiB provider response, JSON-escaped up to sixfold.
MAX_EVENT_LINE_BYTES = 512 * 1024 * 1024
# A lowered parallel limit must not strand the holds an earlier gateway saved.
MAX_SAVED_RESERVATIONS = 1024
INTERNAL_EVENT_KINDS = {
    "evaluator": {"evaluation.completed", "evaluation.delivery"},
}
_ACTIVE_LEDGER: Any = None


def set_active_ledger(ledger: Any | None) -> None:
    """Select the ledger that receives process-local operational events."""

    global _ACTIVE_LEDGER
    _ACTIVE_LEDGER = ledger


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def private_directory(path: Path) -> None:
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Usage directory must not be a symlink.")
    # A private bind mount may permit writes while its mapped owner prevents chmod.
    if stat.S_IMODE(path.stat().st_mode) != 0o700:
        path.chmod(0o700)


def private_file(path: Path, *, append=False):
    """Create privately and repair existing modes on the opened inode, without following links."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    flags |= os.O_APPEND if append else 0
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Usage output must be an ordinary, unlinked file.")
        os.fchmod(fd, 0o600)
        if not append:
            os.ftruncate(fd, 0)
        return os.fdopen(fd, "a" if append else "w", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise


def private_read(path: Path):
    """Open a saved file for reading without following links. None means it does not exist.

    A link, a pipe or a second hard link raises instead of reading as absent or blocking.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError(f"{path.name} must be an ordinary, unlinked file.")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def append_jsonl_locked(path: Path, record: dict[str, Any]) -> None:
    private_directory(path.parent)
    encoded = json.dumps(
        record,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    with private_file(path, append=True) as output:
        fcntl.flock(output.fileno(), fcntl.LOCK_EX)
        try:
            output.write(encoded + "\n")
            output.flush()
        finally:
            fcntl.flock(output.fileno(), fcntl.LOCK_UN)


def log_event(event: str, **fields: Any) -> None:
    """Write one redaction-safe operational event to stderr as JSON."""

    record = {
        "timestamp": utc_now(),
        "level": fields.pop("level", "info"),
        "event": event,
        **fields,
    }
    encoded = json.dumps(record, sort_keys=True, separators=(",", ":"))
    print(encoded, file=sys.stderr, flush=True)

    try:
        with OPERATIONAL_LOG_LOCK:
            usage_directory = Path(
                os.environ.get(
                    "TESTBED_USAGE_DIR",
                    "/var/lib/testbed/usage",
                )
            )
            if (
                _ACTIVE_LEDGER is not None
                and _ACTIVE_LEDGER.directory == usage_directory
            ):
                _ACTIVE_LEDGER.emit(
                    source="gateway",
                    kind=f"gateway.{event}",
                    observed_at=record["timestamp"],
                    request_id=record.get("request_id"),
                    data={
                        key: value
                        for key, value in record.items()
                        if key
                        not in {"timestamp", "event", "request_id", "run_id"}
                    },
                )
            else:
                append_jsonl_locked(
                    usage_directory / "events.jsonl",
                    {
                        "schema_version": EVENT_SCHEMA_VERSION,
                        "run_id": fields.get(
                            "run_id",
                            os.environ.get("TESTBED_RUN_ID", "unknown"),
                        ),
                        "sequence": None,
                        "source": "gateway",
                        "kind": f"gateway.{event}",
                        "observed_at": record["timestamp"],
                        "recorded_at": record["timestamp"],
                        "request_id": record.get("request_id"),
                        "data": {
                            key: value
                            for key, value in record.items()
                            if key
                            not in {
                                "timestamp",
                                "event",
                                "request_id",
                                "run_id",
                            }
                        },
                    },
                )
    except OSError as error:
        # Operational logging must not turn a successful provider call into a
        # failed request. stderr remains available as a fallback signal.
        print(
            json.dumps(
                {
                    "timestamp": utc_now(),
                    "level": "error",
                    "event": "instrumentation_write_failed",
                    "error_type": type(error).__name__,
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
            flush=True,
        )


def safe_request_id(value: str | None) -> str:
    """Accept a bounded caller ID or generate one without logging raw input."""

    if value and REQUEST_ID_RE.fullmatch(value):
        return value
    return uuid.uuid4().hex


def bounded_model_name(value: Any) -> str:
    """Keep an agent-controlled model field useful without allowing huge logs."""

    if not isinstance(value, str) or not value:
        return "unknown"
    return value[:256]


def metric_labels(labels: dict[str, str]) -> str:
    if not labels:
        return ""
    encoded = []
    for name, value in sorted(labels.items()):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        encoded.append(f'{name}="{escaped}"')
    return "{" + ",".join(encoded) + "}"


class Metrics:
    """Minimal in-process Prometheus counter and duration registry."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.values: dict[tuple[str, tuple[tuple[str, str], ...]], float] = defaultdict(float)

    def increment(
        self, name: str, *, labels: dict[str, str] | None = None, value: float = 1
    ) -> None:
        key = (name, tuple(sorted((labels or {}).items())))
        with self.lock:
            self.values[key] += value

    def observe_http(
        self, method: str, route: str, status: int, duration_seconds: float
    ) -> None:
        labels = {"method": method, "route": route, "status": str(status)}
        self.increment("testbed_gateway_http_requests_total", labels=labels)
        duration_labels = {"method": method, "route": route}
        self.increment(
            "testbed_gateway_http_request_duration_seconds_count",
            labels=duration_labels,
        )
        self.increment(
            "testbed_gateway_http_request_duration_seconds_sum",
            labels=duration_labels,
            value=duration_seconds,
        )

    def render(self, ledger: "UsageLedger") -> str:
        with self.lock:
            snapshot = list(self.values.items())
        lines = [
            "# Gateway process metrics. Queries, prompts, URLs, and secrets are never labels."
        ]
        for (name, label_items), value in sorted(snapshot):
            labels = metric_labels(dict(label_items))
            rendered = str(int(value)) if value.is_integer() else f"{value:.9f}"
            lines.append(f"{name}{labels} {rendered}")
        with ledger.lock:
            counts = dict(ledger.counts)
            limits = dict(ledger.limits)
        for name in sorted(counts):
            labels = metric_labels({"budget": name})
            lines.append(f"testbed_gateway_budget_used{labels} {counts[name]}")
            if limits[name] is not None:
                lines.append(f"testbed_gateway_budget_limit{labels} {limits[name]}")
        return "\n".join(lines) + "\n"


METRICS = Metrics()


def saved_object(text: str | bytes, label: str) -> dict[str, Any]:
    """Parse one saved JSON object. NaN and Infinity load as floats, for the caller to refuse."""
    try:
        document = json.loads(text, parse_constant=float)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{label} is not valid JSON.") from error
    if not isinstance(document, dict):
        raise ValueError(f"{label} is not a JSON object.")
    return document


def refuse_non_finite(document: Any, label: str) -> None:
    """Raise if a number anywhere in the parsed JSON is NaN or infinite."""
    pending = [document]
    while pending:  # A loop, so nesting that parsed cannot exhaust the stack here.
        value = pending.pop()
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{label} has a number that is not finite.")
        if isinstance(value, (dict, list)):
            pending.extend(value.values() if isinstance(value, dict) else value)


def finite_number(value: Any) -> float | None:
    """The value as a float, or None unless it is a finite JSON number."""
    try:
        number = float(value) if type(value) in (int, float) else math.nan
    except OverflowError:  # An integer beyond float range, such as 10**400.
        number = math.nan
    return number if math.isfinite(number) else None


def saved_count(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"Saved usage has an invalid {label}.")
    return value


def saved_usd(value: Any, label: str) -> float:
    amount = finite_number(value)
    if amount is None or amount < 0:
        raise ValueError(f"Saved usage has an invalid {label}.")
    return amount


class BudgetExceeded(RuntimeError):
    def __init__(self, message, *, code="model_budget_rejected", **details):
        super().__init__(message)
        self.code = code
        self.details = {**recovery(code, retryable=details.pop("retryable", False)), **details}


class UsageLedger:
    """Thread-safe budget counters that outlive a gateway restart.

    Spend, limits already used, active reservations and the incomplete-accounting
    latch are saved in summary.json and events.jsonl and reloaded on construction.
    The summary's usage fields are rounded for readers; exact_usd keeps the balance.
    """

    def __init__(
        self,
        run_id: str,
        directory: Path,
        *,
        evaluation_submissions_limit: int | None = None,
    ):
        self.run_id = run_id
        self.directory = directory
        private_directory(self.directory)
        self.lock = threading.RLock()
        self.limits = {
            "searches": int(os.environ["MAX_SEARCHES"]),
            "fetches": int(os.environ["MAX_FETCHES"]),
            "model_requests": int(os.environ["MAX_MODEL_REQUESTS"]),
            "model_tokens": (int(os.environ["MAX_MODEL_TOKENS"])
                             if os.environ.get("MAX_MODEL_TOKENS") else None),
        }
        self.counts = {name: 0 for name in self.limits}
        # Optional USD cap on model spend (the fair, provider-neutral stopping
        # criterion). Unset -> effectively no cap; USD is still recorded.
        self.usd_limit = float(os.environ.get("MAX_MODEL_USD") or "inf")
        self.usd_spent = 0.0
        self.budget_usd_spent = 0.0
        self.model_inflight: dict[str, float] = {}
        self.model_token_inflight: dict[str, int] = {}
        self.model_accounting_incomplete = False
        self.max_parallel_requests = int(os.environ.get("DUNGENESS_MAX_PARALLEL_REQUESTS", "4"))
        if not 1 <= self.max_parallel_requests <= 64:
            raise ValueError("Simultaneous model request limit must be 1..64.")
        self.billed_usd_spent = 0.0
        self.billed_usd_known = True
        self.event_sequence = 0
        if evaluation_submissions_limit is not None:
            if (
                type(evaluation_submissions_limit) is not int
                or evaluation_submissions_limit < 0
            ):
                raise ValueError("DUNGENESS_MAX_SUBMISSIONS must be non-negative.")
            submissions_limit: int | None = evaluation_submissions_limit
        else:
            configured_submissions = os.environ.get("DUNGENESS_MAX_SUBMISSIONS", "").strip()
            submissions_limit = None
            if configured_submissions:
                submissions_limit = int(configured_submissions)
                if submissions_limit < 0:
                    raise ValueError("DUNGENESS_MAX_SUBMISSIONS must be non-negative.")
        self.evaluation = {
            "submissions_used": 0,
            "submissions_limit": submissions_limit,
            "best_score": None,
        }
        self.evaluation_next_id = 0
        self.external_event_ids: set[tuple[str, str]] = set()
        self._reload()
        if submissions_limit is not None:
            self.evaluation["submissions_limit"] = submissions_limit
        self.evaluation_next_id = max(
            self.evaluation_next_id, int(self.evaluation["submissions_used"])
        )
        self.event_token = secrets.token_urlsafe(32)
        token_path = self.directory / EVENT_TOKEN_FILENAME
        with private_file(token_path) as output:
            output.write(self.event_token + "\n")
        self.flush_summary()

    def _reload(self) -> None:
        """Restore what an earlier gateway saved for this run, or refuse to start.

        Damaged or foreign records raise instead of resetting spend to zero.
        Recovered reservations stay held and stop admission: their old process can
        no longer settle them.
        """
        summary_saved = self._load_summary()
        summary_submissions = int(self.evaluation["submissions_used"])
        self.evaluation["submissions_used"] = 0
        journal = self._load_events()
        self.evaluation["submissions_used"] = max(
            summary_submissions, int(self.evaluation["submissions_used"])
        )
        # A ledger saves its summary before it emits any event, and saves each admission
        # and debit before that request's accounting event. A summary that is missing or
        # behind the journal was therefore lost or rolled back, and the holds and
        # unjournaled debits it carried are unknown: keep the larger totals, stop admission.
        # USD is compared as published, so a summary from before exact_usd is not behind.
        if (
            (self.event_sequence and not summary_saved)
            or journal["model_requests"] > self.counts["model_requests"]
            or journal["model_tokens"] > self.counts["model_tokens"]
            or round(journal["normalized_usd"], 6) > round(self.usd_spent, 6)
            or round(journal["budget_usd"], 9) > round(self.budget_usd_spent, 9)
        ):
            self.model_accounting_incomplete = True
        # A recovered hold is an upstream call cut before its usage receipt, or after its debit
        # but before its release, and the reload does not tell the two apart. A hold is an
        # admission allowance, not a billing cap, so that call's cost is treated as unknown.
        # The saved state already latched for these holds. This guard does not rely on it.
        if self.model_inflight:
            self.model_accounting_incomplete = True
        for name in ("model_requests", "model_tokens"):
            self.counts[name] = max(self.counts[name], journal[name])
        self.usd_spent = max(self.usd_spent, journal["normalized_usd"])
        self.budget_usd_spent = max(self.budget_usd_spent, journal["budget_usd"])
        self.billed_usd_spent = max(self.billed_usd_spent, journal["billed_usd"])

    def _load_summary(self) -> bool:
        """Restore counts, exact spend, holds and the latch from summary.json. False means none was saved."""
        saved = private_read(self.directory / "summary.json")
        if saved is None:
            return False
        with saved:
            raw = saved.read(MAX_SUMMARY_BYTES + 1)
        if len(raw) > MAX_SUMMARY_BYTES:
            raise ValueError(f"summary.json is larger than {MAX_SUMMARY_BYTES} bytes.")
        summary = saved_object(raw, "summary.json")
        usage, evaluation = summary.get("usage"), summary.get("evaluation")
        # Summaries from before this ledger reloaded have neither of these two.
        holds, exact = summary.get("reservations", {}), summary.get("exact_usd", {})
        if summary.get("run_id") != self.run_id or not all(
                isinstance(part, dict) for part in (usage, evaluation, holds, exact)):
            raise ValueError("summary.json is damaged or belongs to another run.")
        # A gateway from before this reload could save a best_score of NaN or Infinity beside
        # real spend. Only that field may hold one, and it reloads as no score.
        best_score = evaluation.pop("best_score", None)
        refuse_non_finite(summary, "summary.json")
        for name in self.counts:
            self.counts[name] = saved_count(usage.get(name), name)

        def exact_usd(name: str, places: int) -> float:
            shown = saved_usd(usage.get(name), name)
            amount = saved_usd(exact.get(name, shown), f"exact {name}")
            if round(amount, places) != shown:
                raise ValueError(f"summary.json exact {name} disagrees with its usage.")
            return amount

        self.usd_spent = exact_usd("normalized_usd", 6)
        self.budget_usd_spent = exact_usd("budget_usd", 9)
        self.billed_usd_known = usage.get("billed_usd") is not None
        self.billed_usd_spent = (exact_usd("billed_usd", 9) if self.billed_usd_known
                                 else saved_usd(exact.get("billed_usd", 0), "exact billed_usd"))
        self.evaluation["submissions_used"] = saved_count(
            evaluation.get("submissions_used"), "submissions_used")
        limit = evaluation.get("submissions_limit")
        if type(limit) not in (int, type(None)):
            raise ValueError("Saved usage has an invalid submissions_limit.")
        # A gateway from before this reload could save a negative limit beside real spend.
        # Ingestion now ignores one, so it reloads as no limit.
        if limit is not None and limit >= 0:
            self.evaluation["submissions_limit"] = limit
        if type(best_score) not in (int, float, type(None)):
            raise ValueError("Saved usage has an invalid best_score.")
        self.evaluation["best_score"] = finite_number(best_score)
        if len(holds) > max(self.max_parallel_requests, MAX_SAVED_RESERVATIONS):
            raise ValueError("Saved usage has too many reservations.")
        for request_id, hold in holds.items():
            if not REQUEST_ID_RE.fullmatch(request_id) or not isinstance(hold, dict):
                raise ValueError("Saved usage has an invalid reservation.")
            self.model_inflight[request_id] = saved_usd(hold.get("usd"), "reservation")
            self.model_token_inflight[request_id] = saved_count(hold.get("tokens"), "token reservation")
        saved_usd(sum(self.model_inflight.values()), "reservation total")
        state = usage.get("model_accounting_state")
        if state not in ("settled", "pending", "incomplete"):
            raise ValueError("Saved usage has an invalid model_accounting_state.")
        if state == "settled" and holds:
            raise ValueError("Saved usage is settled but still holds reservations.")
        # Pending means a call still held its reservation, which stops admission like incomplete: see _reload.
        self.model_accounting_incomplete = state != "settled"
        return True

    def _load_events(self) -> dict[str, int | float]:
        """Replay events.jsonl and return the model totals that its accounting events record."""
        journal = {"model_requests": 0, "model_tokens": 0,
                   "normalized_usd": 0.0, "budget_usd": 0.0, "billed_usd": 0.0}
        saved = private_read(self.directory / "events.jsonl")
        if saved is None:
            return journal
        with saved:
            # Exclusive until the file closes, so no append lands before the repair below.
            fcntl.flock(saved.fileno(), fcntl.LOCK_EX)
            lines = iter(lambda: saved.readline(MAX_EVENT_LINE_BYTES + 1), b"")
            line = b""
            for number, line in enumerate(lines, 1):
                label = f"events.jsonl line {number}"
                # The limit counts the record without its newline, so a repaired record still loads.
                if len(line) > MAX_EVENT_LINE_BYTES and not line.endswith(b"\n"):
                    raise ValueError(f"{label} is too long.")
                # A journaled request or score may carry NaN, so the line still loads
                # and every number restored from it is checked on its own.
                event = saved_object(line, label)
                source, kind, data = event.get("source"), event.get("kind"), event.get("data")
                if (event.get("run_id") != self.run_id or not isinstance(source, str)
                        or not isinstance(kind, str) or not isinstance(data, dict)):
                    raise ValueError(f"{label} is damaged or belongs to another run.")
                if event.get("sequence") is not None:
                    self.event_sequence = max(
                        self.event_sequence, saved_count(event["sequence"], f"sequence on {label}"))
                # ingest drops an event ID it has seen, so a copy that a sidecar appended itself
                # is not applied again: an older copy would put back an older best_score.
                event_id = event.get("event_id")
                if isinstance(event_id, str) and event_id.startswith("evaluation:"):
                    suffix = event_id.removeprefix("evaluation:")
                    if suffix.isdecimal():
                        self.evaluation_next_id = max(self.evaluation_next_id, int(suffix))
                seen = (source, str(event_id)) if event_id else None  # The key that ingest builds.
                if seen not in self.external_event_ids:
                    if seen:
                        self.external_event_ids.add(seen)
                    self._apply_event_state_locked(source, kind, data)
                if (source, kind) != ("gateway", "model.accounting"):
                    continue
                method = data.get("accounting_method")
                if method not in ("gateway", "unavailable"):
                    raise ValueError(f"Saved usage has an invalid accounting_method on {label}.")
                journal["model_requests"] += 1
                journal["model_tokens"] += saved_count(data.get("billed_tokens"), f"billed_tokens on {label}")
                journal["normalized_usd"] += saved_usd(data.get("normalized_usd"), f"normalized_usd on {label}")
                # The old process may have stopped before finish_model latched this.
                if data.get("budget_usd") is None or method == "unavailable":
                    self.model_accounting_incomplete = True
                if data.get("budget_usd") is not None:
                    journal["budget_usd"] += saved_usd(data["budget_usd"], f"budget_usd on {label}")
                if data.get("billed_usd") is None:
                    self.billed_usd_known = False
                else:
                    journal["billed_usd"] += saved_usd(data["billed_usd"], f"billed_usd on {label}")
            for name in ("normalized_usd", "budget_usd", "billed_usd"):
                saved_usd(journal[name], f"{name} total")  # Finite debits can still sum to infinity.
            if line and not line.endswith(b"\n"):
                # The last record lost its delimiter. Restore it under the lock held above,
                # or the next append joins two records on one line and the next reload fails.
                # This is the last step, so a log that is refused is left as it was.
                # Opened without O_CREAT and compared before the write, so a log removed or
                # replaced while it was read is not created again, chmodded or written.
                try:
                    fd = os.open(self.directory / "events.jsonl",
                                 os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_APPEND)
                except FileNotFoundError:
                    raise ValueError("events.jsonl was removed while it was read.") from None
                try:
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or not os.path.samestat(os.fstat(saved.fileno()), info)):
                        raise ValueError("events.jsonl was replaced while it was read.")
                    os.write(fd, b"\n")
                finally:
                    os.close(fd)
        return journal

    def _usage_snapshot_locked(self) -> dict[str, Any]:
        return {
            **self.counts,
            "model_usd": round(self.usd_spent, 6),
            "normalized_usd": round(self.usd_spent, 6),
            "budget_usd": round(self.budget_usd_spent, 9),
            "billed_usd": (
                None
                if not self.billed_usd_known
                else round(self.billed_usd_spent, 9)
            ),
            "accounting_method": "gateway",
            "model_accounting_state": ("incomplete" if self.model_accounting_incomplete
                                       else "pending" if self.model_inflight else "settled"),
        }

    def _write_summary_locked(self) -> None:
        # Replace the summary atomically so observers never see partial JSON.
        temporary = self.directory / ".summary.json.tmp"
        with private_file(temporary) as output:
            output.write(json.dumps(
                {
                    "run_id": self.run_id,
                    "usage": self._usage_snapshot_locked(),
                    "evaluation": dict(self.evaluation),
                    # Unrounded spend and exact holds, so a replacement gateway restores
                    # the balance without drift and keeps the holds reserved.
                    "exact_usd": {
                        "normalized_usd": self.usd_spent,
                        "budget_usd": self.budget_usd_spent,
                        "billed_usd": self.billed_usd_spent,
                    },
                    "reservations": {
                        request_id: {"usd": usd, "tokens": self.model_token_inflight[request_id]}
                        for request_id, usd in self.model_inflight.items()
                    },
                },
                indent=2,
                allow_nan=False,
            )
            + "\n")
        temporary.replace(self.directory / "summary.json")

    def flush_summary(self) -> None:
        with self.lock:
            self._write_summary_locked()

    def status(self) -> dict[str, Any]:
        """Return non-secret run usage, limits, and remaining budgets."""

        with self.lock:
            usd_limit = (
                None if self.usd_limit == float("inf") else round(self.usd_limit, 6)
            )
            usd_spent = round(self.usd_spent, 6)
            return {
                "run_id": self.run_id,
                "usage": {
                    **self.counts,
                    "normalized_usd": usd_spent,
                    "budget_usd": round(self.budget_usd_spent, 9),
                    "billed_usd": round(self.billed_usd_spent, 9) if self.billed_usd_known else None,
                },
                "limits": {
                    **self.limits,
                    "normalized_usd": usd_limit,
                    "budget_usd": usd_limit,
                },
                "remaining": {
                    **{
                        name: (None if self.limits[name] is None else max(0, self.limits[name] - self.counts[name]))
                        for name in self.limits
                    },
                    "budget_usd": (None if usd_limit is None else round(max(0.0, usd_limit - self.budget_usd_spent), 9)),
                    "normalized_usd": (
                        None
                        if usd_limit is None
                        else round(max(0.0, usd_limit - usd_spent), 6)
                    ),
                },
            }

    def _apply_event_state_locked(
        self,
        source: str,
        kind: str,
        data: dict[str, Any],
    ) -> bool:
        if source != "evaluator" or kind not in {"evaluation.completed", "evaluation.refunded"}:
            return False
        submissions_used = data.get("submissions_used")
        if kind == "evaluation.refunded":
            if type(submissions_used) is int and submissions_used >= 0:
                self.evaluation["submissions_used"] = submissions_used
            return True
        if isinstance(submissions_used, int) and not isinstance(
            submissions_used,
            bool,
        ):
            self.evaluation["submissions_used"] = max(
                int(self.evaluation["submissions_used"]),
                submissions_used,
            )
        submissions_limit = data.get("submissions_limit")
        if type(submissions_limit) is int and submissions_limit >= 0:
            self.evaluation["submissions_limit"] = submissions_limit
        # A score that is not a finite number is never saved: the summary could not be reloaded.
        best_score, score = finite_number(data.get("best_score")), finite_number(data.get("score"))
        if best_score is not None:
            self.evaluation["best_score"] = best_score
        elif (
            data.get("operation") == "score"
            and data.get("status") in {"ok", "valid"}
            and score is not None
            and self.evaluation["best_score"] is None
        ):
            self.evaluation["best_score"] = score
        return True

    def emit(
        self,
        *,
        source: str,
        kind: str,
        data: dict[str, Any] | None = None,
        observed_at: str | None = None,
        event_id: str | None = None,
        request_id: str | None = None,
        include_usage: bool = False,
    ) -> dict[str, Any]:
        """Append one canonical run event in strict gateway order."""

        payload = dict(data or {})
        with self.lock:
            self.event_sequence += 1
            recorded_at = utc_now()
            record: dict[str, Any] = {
                "schema_version": EVENT_SCHEMA_VERSION,
                "run_id": self.run_id,
                "sequence": self.event_sequence,
                "source": source,
                "kind": kind,
                "observed_at": observed_at or recorded_at,
                "recorded_at": recorded_at,
                "data": payload,
            }
            if event_id:
                record["event_id"] = event_id
            if request_id:
                record["request_id"] = request_id
            if include_usage:
                record["usage"] = self._usage_snapshot_locked()
            state_changed = self._apply_event_state_locked(
                source,
                kind,
                payload,
            )
            append_jsonl_locked(self.directory / "events.jsonl", record)
            if state_changed:
                self._write_summary_locked()
        return record

    def ingest(self, document: dict[str, Any]) -> dict[str, Any]:
        source = str(document["source"])
        kind = str(document["kind"])
        data = document.get("data")
        if not isinstance(data, dict):
            data = {}
        event_id = (
            str(document["event_id"])
            if document.get("event_id")
            else None
        )
        with self.lock:
            event_key = (source, event_id) if event_id else None
            if event_key and event_key in self.external_event_ids:
                return {
                    "accepted": False,
                    "duplicate": True,
                    "event_id": event_id,
                }
            record = self.emit(
                source=source,
                kind=kind,
                data=data,
                observed_at=(
                    str(document["observed_at"])
                    if document.get("observed_at")
                    else None
                ),
                event_id=event_id,
                request_id=(
                    str(document["request_id"])
                    if document.get("request_id")
                    else None
                ),
                include_usage=(
                    source == "evaluator"
                    and kind == "evaluation.completed"
                ),
            )
            if event_key:
                self.external_event_ids.add(event_key)
            return {"accepted": True, **record}

    def reserve(self, name: str, *, save: bool = True) -> None:
        # Count an attempt before forwarding it. Provider errors and timeouts still
        # consume a request/search budget and therefore cannot bypass hard limits.
        # admit_model passes save=False and saves the count with its hold in one write.
        with self.lock:
            if self.limits[name] is not None and self.counts[name] >= self.limits[name]:
                raise BudgetExceeded(f"budget exhausted for {name}", code="request_budget_exhausted")
            if name == "model_requests":
                if (self.limits["model_tokens"] is not None
                        and self.counts["model_tokens"] >= self.limits["model_tokens"]):
                    raise BudgetExceeded("model token budget is exhausted", code="model_token_budget_exhausted")
                if self.model_accounting_incomplete:
                    raise BudgetExceeded("model accounting is incomplete", code="model_accounting_incomplete", action="check_accounting")
                if max(self.usd_spent, self.budget_usd_spent) >= self.usd_limit:
                    raise BudgetExceeded("model USD budget is exhausted", code="model_budget_exhausted")
            self.counts[name] += 1
            try:
                if save:
                    self._write_summary_locked()
            except BaseException:
                self.counts[name] -= 1  # An attempt that was never saved is not counted.
                raise

    def available_model_usd(self):
        """Remaining accounted allowance; in-flight calls have unknown cost."""
        with self.lock:
            return self.usd_limit - max(self.usd_spent, self.budget_usd_spent)

    def check_model_budget(self):
        """Check accounted usage, including while a request waits for capacity."""
        with self.lock:
            if self.model_accounting_incomplete:
                raise BudgetExceeded("Model accounting is incomplete; no new calls can start.",
                    code="model_accounting_incomplete", action="check_accounting")
            if self.available_model_usd() <= 0:
                raise BudgetExceeded("Model spending reached the run budget; no new calls can start.",
                    code="model_budget_exhausted")
            if self.limits["model_tokens"] is not None and self.counts["model_tokens"] >= self.limits["model_tokens"]:
                raise BudgetExceeded("model token budget is exhausted", code="model_token_budget_exhausted")
            if self.limits["model_requests"] is not None and self.counts["model_requests"] >= self.limits["model_requests"]:
                limit = self.limits["model_requests"]
                message = ("This run has used its 1 allowed model request; no new calls can start."
                           if limit == 1 else f"Model request limit reached ({limit}); no new calls can start.")
                raise BudgetExceeded(message, code="request_budget_exhausted")

    def admit_model(self, request_id: str, *, tokens: int | None = 0) -> None:
        """Atomically admit against actual spend and simultaneous request slots.

        In-flight calls can overshoot the cap. Persist their IDs before sending:
        a restart must block on unknown usage, even without monetary holds.
        """
        if not REQUEST_ID_RE.fullmatch(request_id):
            raise ValueError("Invalid model request ID")
        if tokens is not None and (type(tokens) is not int or tokens < 0):
            raise ValueError("Invalid model token reservation")
        with self.lock:
            self.check_model_budget()
            if request_id in self.model_inflight:
                raise BudgetExceeded("duplicate active request", code="duplicate_active_request", action="inspect_existing_request")
            if len(self.model_inflight) >= self.max_parallel_requests:
                raise BudgetExceeded("Simultaneous model request limit reached; retry after active calls finish.",
                    code="model_concurrency_limit", retryable=True)
            token_limit = self.limits["model_tokens"]
            if token_limit is not None:
                remaining = token_limit - self.counts["model_tokens"]
                # Preserve explicit token-cap admission independently of dollars.
                # Opaque history cannot be estimated: it takes the token allowance
                # exclusively, as in the previous bounded runtime.
                if tokens is None and self.model_inflight:
                    raise BudgetExceeded("Wait for active calls before using opaque history with a token cap.",
                        code="model_token_reservation_rejected", retryable=True)
                tokens = remaining if tokens is None else tokens
                if tokens + sum(self.model_token_inflight.values()) > remaining:
                    raise BudgetExceeded("Request does not fit the remaining token allowance.",
                        code="model_token_reservation_rejected", retryable=tokens <= remaining)
            self.reserve("model_requests", save=False)
            self.model_inflight[request_id] = 0.0
            self.model_token_inflight[request_id] = tokens or 0
            try:
                # One write: a replacement never finds a counted call without its pending ID.
                self._write_summary_locked()
            except BaseException:
                # Nothing was saved, so nothing is admitted: a kept count or hold would never settle.
                self.counts["model_requests"] -= 1
                self.model_inflight.pop(request_id, None)
                self.model_token_inflight.pop(request_id, None)
                raise

    def finish_model(self, request_id: str, *, accounted: bool) -> None:
        with self.lock:
            self.model_inflight.pop(request_id, None)
            self.model_token_inflight.pop(request_id, None)
            if not accounted:
                self.model_accounting_incomplete = True
            self._write_summary_locked()

    def add_model_tokens(self, total: int) -> None:
        with self.lock:
            self.counts["model_tokens"] += max(0, total)
            self._write_summary_locked()

    def add_model_usd(
        self,
        normalized_usd: float,
        billed_usd: float | None | object = _BILLED_AS_NORMALIZED,
    ) -> None:
        with self.lock:
            normalized = max(0.0, normalized_usd)
            self.usd_spent += normalized
            self.budget_usd_spent += normalized
            if billed_usd is _BILLED_AS_NORMALIZED:
                billed_usd = normalized
            if billed_usd is None:
                self.billed_usd_known = False
            else:
                self.billed_usd_spent += max(0.0, float(billed_usd))
            self._write_summary_locked()

    def add_model_usage(
        self,
        *,
        billed_tokens: int,
        normalized_usd: float,
        billed_usd: float | None | object = _BILLED_AS_NORMALIZED,
        budget_usd: float | None | object = _BILLED_AS_NORMALIZED,
    ) -> None:
        """Persist one response's token and cost accounting atomically."""

        with self.lock:
            self.counts["model_tokens"] += max(0, billed_tokens)
            normalized = max(0.0, normalized_usd)
            self.usd_spent += normalized
            if budget_usd is _BILLED_AS_NORMALIZED:
                budget_usd = normalized
            if budget_usd is None:
                self.model_accounting_incomplete = True
            else:
                self.budget_usd_spent += max(0.0, float(budget_usd))
            if billed_usd is _BILLED_AS_NORMALIZED:
                billed_usd = normalized
            if billed_usd is None:
                self.billed_usd_known = False
            else:
                self.billed_usd_spent += max(0.0, float(billed_usd))
            self._write_summary_locked()

    def record(self, stream: str, event: dict[str, Any]) -> None:
        kinds = {
            "model": "model.accounting",
            "web": "web.accounting",
        }
        if stream not in kinds:
            raise ValueError(f"unsupported canonical accounting stream: {stream}")
        payload = dict(event)
        request_id = payload.pop("request_id", None)
        event_id = payload.pop("event_id", None)
        self.emit(
            source="gateway",
            kind=kinds[stream],
            data=payload,
            request_id=str(request_id) if request_id else None,
            event_id=str(event_id) if event_id else None,
        )

    def timeline(self, event: dict[str, Any]) -> None:
        """Append one content-bearing event to the canonical stream."""

        payload = dict(event)
        kind = str(payload.pop("kind"))
        request_id = payload.pop("request_id", None)
        event_id = payload.pop("event_id", None)
        self.emit(
            source="gateway",
            kind=kind,
            data=payload,
            request_id=str(request_id) if request_id else None,
            event_id=str(event_id) if event_id else None,
        )

    def evaluation_status(self) -> dict[str, Any]:
        with self.lock:
            used = int(self.evaluation["submissions_used"])
            limit = self.evaluation["submissions_limit"]
            remaining = None if limit is None else max(0, int(limit) - used)
            return {
                "submissions_used": used,
                "submissions_limit": limit,
                "submissions_remaining": remaining,
                "best_score": self.evaluation["best_score"],
            }

    def admit_evaluation(
        self,
        *,
        source_sha256: str,
        request_id: str | None = None,
        queue_wait_ms: int | None = None,
    ) -> str | None:
        """Atomically reserve one evaluation submission or record budget exhaustion."""
        import time

        with self.lock:
            used = int(self.evaluation["submissions_used"])
            limit = self.evaluation["submissions_limit"]
            if limit is not None and used >= int(limit):
                data: dict[str, Any] = {
                    "operation": "score",
                    "status": "budget_rejected",
                    "source_sha256": source_sha256,
                    "submissions_used": used,
                    "submissions_limit": limit,
                    "best_score": self.evaluation["best_score"],
                }
                if queue_wait_ms is not None:
                    data["queue_wait_ms"] = queue_wait_ms
                self.ingest(
                    {
                        "source": "evaluator",
                        "kind": "evaluation.completed",
                        "event_id": f"evaluation:budget:{time.time_ns()}",
                        "request_id": request_id,
                        "data": data,
                    }
                )
                return None
            self.evaluation["submissions_used"] = used + 1
            self.evaluation_next_id += 1
            event_id = f"evaluation:{self.evaluation_next_id}"
            try:
                self._write_summary_locked()
            except BaseException:
                self.evaluation["submissions_used"] = used
                self.evaluation_next_id -= 1
                raise
            return event_id

    def refund_evaluation(
        self, *, event_id: str | None = None, request_id: str | None = None
    ) -> None:
        """Refund a reserved submission when malformed input prevented grading."""
        import time

        with self.lock:
            used = max(0, int(self.evaluation["submissions_used"]) - 1)
            limit = self.evaluation["submissions_limit"]
            remaining = None if limit is None else max(0, int(limit) - used)
            refund_id = (
                f"{event_id}:refund"
                if event_id
                else f"evaluation:refund:{time.time_ns()}"
            )
            self.emit(
                source="evaluator",
                kind="evaluation.refunded",
                event_id=refund_id,
                request_id=request_id,
                data={
                    "operation": "score",
                    "submissions_used": used,
                    "submissions_limit": limit,
                    "submissions_remaining": remaining,
                },
            )

    def complete_evaluation(
        self,
        *,
        event_id: str,
        request_id: str | None,
        data: dict[str, Any],
        direction: str = "minimize",
    ) -> dict[str, Any]:
        """Update best_score and append an authoritative evaluation.completed event."""
        with self.lock:
            used = int(self.evaluation["submissions_used"])
            limit = self.evaluation["submissions_limit"]
            remaining = None if limit is None else max(0, int(limit) - used)
            best = self.evaluation["best_score"]
            score = finite_number(data.get("score"))
            if data.get("status") in {"ok", "valid"} and score is not None:
                if best is None or (
                    score > best if direction == "maximize" else score < best
                ):
                    best = data["score"]
            payload = {
                **data,
                "submissions_used": used,
                "submissions_limit": limit,
                "submissions_remaining": remaining,
                "best_score": best,
            }
            self.ingest(
                {
                    "source": "evaluator",
                    "kind": "evaluation.completed",
                    "event_id": event_id,
                    "request_id": request_id,
                    "data": payload,
                }
            )
            return {
                "submissions_used": used,
                "submissions_limit": limit,
                "submissions_remaining": remaining,
                "best_score": best,
            }

    def close(self) -> None:
        try:
            (self.directory / EVENT_TOKEN_FILENAME).unlink()
        except FileNotFoundError:
            pass

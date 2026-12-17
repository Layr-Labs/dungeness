"""Generation limits and legacy offline cost estimates.

Live admission uses accounted spending, never these byte-based estimates.
"""
import json
import math
from access_config import ACCESS_ROUTES

GENERATION = {'responses', 'chat/completions', 'completions', 'messages', 'generateContent', 'streamGenerateContent'}


class OutputLimitError(ValueError):
    def __init__(self, maximum):
        self.maximum = maximum
        super().__init__(f'Per-request output limit must be 1..{maximum} tokens')


def validate_generation(provider, operation, payload, pricing, *, maximum=65536, available_usd=None):
    """Offline public validator with legacy cost estimates.

    Does not check credentials, routing availability, or reserve live credits.
    """
    from gateway_request_policy import validate_model_request
    validate_model_request(provider, operation, payload)
    if ACCESS_ROUTES.get(provider, {}).get("allow_bounded_requests", True) is False:
        return dict(payload), None, None
    return bounded_request(payload, operation, pricing, maximum=maximum, available_usd=available_usd)


def prepare_generation(payload, operation, *, maximum=65536):
    """Validate generation limits without predicting cost or altering history."""
    if operation in {'systemone', 'embeddings', 'responses/compact'}:
        # These operations have no generation limit field. Preserve the protocol.
        return dict(payload)
    if operation not in GENERATION:
        raise ValueError('This operation has no bounded generation contract; use explicit text generation.')
    if type(maximum) is not int or not 1 <= maximum <= 1048576:
        raise ValueError('Invalid trusted per-request output limit')
    for key in ('n', 'best_of'):
        if payload.get(key, 1) != 1 or isinstance(payload.get(key), bool):
            raise ValueError('Budgeted inference permits only one generated completion per request')
    if payload.get('previous_response_id') or payload.get('conversation'):
        raise ValueError('Send explicit local history for bounded inference')
    google = operation in {'generateContent', 'streamGenerateContent'}
    generation_key = 'generation_config' if 'generation_config' in payload else 'generationConfig'
    settings = payload.get(generation_key, {}) if google else payload
    fields = [k for k in ('maxOutputTokens', 'max_output_tokens') if k in settings] if google else [k for k in ('max_output_tokens', 'max_completion_tokens', 'max_tokens') if k in payload]
    if len(fields) > 1:
        raise ValueError('Use a single output-token limit')
    allowed_fields = ({'maxOutputTokens', 'max_output_tokens'} if google else {'max_output_tokens'} if operation == 'responses'
                      else {'max_tokens', 'max_completion_tokens'} if operation == 'chat/completions'
                      else {'max_tokens'})
    if fields and fields[0] not in allowed_fields:
        raise ValueError('Output-token limit does not match this API operation')
    limit = settings[fields[0]] if fields else min(maximum, 16384)
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise OutputLimitError(maximum)
    result = dict(payload)
    key = (fields[0] if fields else 'maxOutputTokens' if google else 'max_output_tokens' if operation == 'responses'
           else 'max_completion_tokens' if operation == 'chat/completions' else 'max_tokens')
    output = {**settings, key: limit} if google else result
    if google: result[generation_key] = output
    else: output[key] = limit
    return result


def bounded_request(payload, operation, pricing, *, maximum=65536, available_usd=None):
    """Legacy offline estimate, retained for callers; never used for admission."""
    result = prepare_generation(payload, operation, maximum=maximum)
    if operation in {'systemone', 'embeddings', 'responses/compact'}:
        return result, None, None
    google = operation in {'generateContent', 'streamGenerateContent'}
    generation_key = 'generation_config' if 'generation_config' in payload else 'generationConfig'
    settings = payload.get(generation_key, {}) if google else payload
    fields = [k for k in ('maxOutputTokens', 'max_output_tokens') if k in settings] if google else [k for k in ('max_output_tokens', 'max_completion_tokens', 'max_tokens') if k in payload]
    key = (fields[0] if fields else 'maxOutputTokens' if google else 'max_output_tokens' if operation == 'responses'
           else 'max_completion_tokens' if operation == 'chat/completions' else 'max_tokens')
    output = result[generation_key] if google else result
    limit = output[key]
    def opaque(value):
        if isinstance(value, dict):
            if (value.get('encrypted_content') or value.get('thought_signature') or value.get('thoughtSignature')
                    or value.get('type') in ('redacted_thinking', 'reasoning.encrypted', 'compaction')):
                return True
            return any(opaque(item) for item in value.values())
        elif isinstance(value, list):
            return any(opaque(item) for item in value)
        return False
    if opaque(payload.get('input', [])) or opaque(payload.get('messages', [])) or opaque(payload.get('contents', [])):
        # Ciphertext is not a token count. Preserve supported protocol history,
        # so no byte-based cost estimate is returned for it.
        return result, None, None
    # Includes tools and message framing. No claim of exact model tokenization.
    inputs = len(json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode()) + 1024
    # A long-context surcharge is possible only when the input bound crosses
    # its threshold. Do not charge short requests as if they had long context.
    tiers = [pricing]
    long_context = pricing.get('long_context')
    if long_context and inputs > long_context['threshold_input_tokens']:
        tiers.append(long_context)
    input_rate = max(float(t.get(k, t['input_per_mtok'])) for t in tiers
                     for k in ('input_per_mtok', 'cached_read_per_mtok', 'cache_write_per_mtok', 'cache_write_1h_per_mtok'))
    output_rate = max(float(t['output_per_mtok']) for t in tiers)
    # The optional token ceiling counts weighted cache tokens, not only raw tokens.
    input_weight = max([1.0, *[float(t.get(k, t['input_per_mtok'])) / float(t['input_per_mtok'])
                             for t in tiers if t['input_per_mtok'] > 0
                             for k in ('cached_read_per_mtok', 'cache_write_per_mtok', 'cache_write_1h_per_mtok')]])
    # Only an omitted output limit is adjustable. Explicit harness limits are
    # honored or rejected. Keep the original input bound (including framing)
    # when reducing output, so this never under-reserves the serialized request.
    if available_usd is not None and not fields and output_rate > 0:
        if not math.isfinite(available_usd):
            raise ValueError('Invalid available model budget')
        affordable = math.floor((available_usd * 1e6 - inputs * input_rate) / output_rate)
        limit = max(1, min(limit, affordable))
        output[key] = limit
    tokens = math.ceil(inputs * input_weight) + limit
    usd = (inputs * input_rate + limit * output_rate) / 1e6
    if not math.isfinite(usd) or usd < 0:
        raise ValueError('Invalid request reservation pricing')
    return result, tokens, usd

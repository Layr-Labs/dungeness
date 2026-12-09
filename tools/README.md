# Operator tools

`validate-model-request.py` checks a model request against the route and
pricing policy offline. `export-access-policy.py` exports the derived
endpoint, method and model policy with registry and pricing digests. See the
[request policy](../docs/gateway-request-policy.md) and
[integration guide](../docs/integrating-model-access.md).

`transcripts/` inspects retained local usage and transcripts. It is not needed
to execute or verify a run and is excluded from default runtime bundles. See
[distribution](../docs/runtime-distribution.md).

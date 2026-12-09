# Dungeness documentation

Dungeness runs a supplied harness against a supplied problem. The harness owns
the agent loop; the runtime owns execution, model mediation and evidence.

## Start here

| Your task | Read |
| --- | --- |
| Build or adapt a solver harness | [Integration guide](integrating-model-access.md), then [harness contract](command-harness.md). |
| Run Dungeness directly | [Operator quickstart](quick-start.md) and [CLI reference](cli-reference.md). |
| Integrate a manager or hosted worker | [Architecture overview](architecture.md), [runtime contract](runtime-contract.md), [credential preparation](integrating-model-access.md#integrating-a-trusted-launcher), and [records and execution](../DESIGN.md). |
| Upgrade an existing installation | [Migration and compatibility](migration.md). |
| Contribute to the runtime | [Development and checks](development.md). |

## Reference

| Area | Documents |
| --- | --- |
| Model access | [Routes, terms and authentication](model-access.md), [local account access](model-access.md#account-and-subscription-access), [AWS Bedrock setup and availability](integrating-model-access.md#local-aws-bedrock-setup). |
| Requests and failures | [Request policy](gateway-request-policy.md), [harness recovery](command-harness.md#required-request-error-handling), [transport diagnostics](gateway-request-policy.md#transport-diagnostics-and-interrupted-streams). |
| Model selection | [Selecting models](integrating-model-access.md#selecting-models) and the [bundled reference schedule](../services/gateway/pricing.yaml). |
| Problems and evaluation | [Assigned resources](problem-service.md), [scaffolds](scaffolds.md), [evaluation events](evaluation-events.md). |
| Architecture | [Architecture overview](architecture.md), [records and execution](../DESIGN.md), [gateway](../services/DESIGN.md), [network isolation](network-isolation.md). |
| Distribution | [Source bundles and retained outputs](runtime-distribution.md). |

Executable interfaces and current behavior are documented here. Retired behavior
is summarized in the migration guide; earlier implementations remain in Git
history. Platform setup, submission rules, Mac attestation and release approval
are owned by the relevant OpenRSI application, not this runtime.

# Agent definitions and clients

`projects/dungeness/command/` is the maintained smoke harness. `common/` contains
the container-side `evaluate`, `run-status` and `candidate-state` helpers, and
the `web` compatibility client. External web is disabled, so `web search` and
`web fetch` receive HTTP 410. None of these helpers is a research strategy.

Submitted harnesses own their tools and reasoning. See
[the harness contract](../docs/command-harness.md).

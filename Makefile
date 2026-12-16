.PHONY: check check-core check-harbor check-run-isolation check-package-eval lint pr-intel verify

check: check-core check-harbor

check-core:
	uv run --locked --group gateway python script/check.py

check-harbor:
	uv run --isolated --locked --python 3.12 --group harbor python script/check.py --harbor-only

check-run-isolation:
	uv run --locked --group gateway python script/check-run-isolation.py --ipv6 $(if $(VERIFY_GATEWAY_IMAGE),--image $(VERIFY_GATEWAY_IMAGE))

check-package-eval:
	python3 script/check-package-interactive-eval.py $(if $(TOOLS_DIR),--tools $(TOOLS_DIR)) $(if $(VERIFY_GATEWAY_IMAGE),--gateway-image $(VERIFY_GATEWAY_IMAGE))

verify:
	python3 script/verify-runtime.py $(if $(filter 1,$(PROVE)),--prove)

lint:
	@RUFF_VER=$$(python3 -c 'import json; print(json.load(open("ratchets/versions.json"))["ruff"])'); \
	PYRIGHT_VER=$$(python3 -c 'import json; print(json.load(open("ratchets/versions.json"))["basedpyright"])'); \
	BASE_SHA=$$(git merge-base origin/main HEAD 2>/dev/null || echo origin/main); \
	GATEWAY_PY=$$(uv run --locked --group gateway python -c 'import sys; print(sys.executable)'); \
	uv run --locked --group gateway python ratchets/constraints.py "$$BASE_SHA" && \
	uvx --from "ruff==$$RUFF_VER" ruff check --config pyproject.toml . && \
	uvx --from "basedpyright==$$PYRIGHT_VER" basedpyright --baselinemode lock --pythonpath "$$GATEWAY_PY" --level error

pr-intel:
	python3 .agents/skills/create-pr/scripts/pr_intel.py --base origin/main $(if $(wildcard .verify/evidence.json),--evidence .verify/evidence.json)

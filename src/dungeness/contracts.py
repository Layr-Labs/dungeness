"""Public runtime capabilities, independent of execution and service imports."""
from __future__ import annotations

import json
from pathlib import Path
import runpy


def model_providers(root: Path, *, details: bool = False) -> dict:
    """Describe the actual gateway registry; no credentials or model calls.

    Used by the standalone CLI in a fresh process, so gateway imports cannot
    share module state with a different runtime checkout.
    """
    gateway = runpy.run_path(str(root / "services/gateway/model_access.py"))
    document = {"schema_version": 1, "runtime": "dungeness",
                "providers": sorted(gateway["MODEL_ACCESS"])}
    if details:
        from access_selection import public_policy, policy_digest
        registry = gateway["DEFAULT_MODEL_ACCESS"]
        document["access_policy"] = {**public_policy(registry), "sha256": policy_digest(registry)}
        document["access_routes"] = [
            {
                "id": name,
                "upstream": config["upstream_default"],
                "authentication": config.get("authentication_method", name),
                "execution_scope": config.get("execution_scope", "any"),
                "operations": sorted(config["routes"]),
                "credential_inputs": gateway["credential_requirements"]([name]),
            }
            for name, config in sorted(gateway["MODEL_ACCESS"].items())
        ]
    return document


def runtime_contract(root: Path) -> dict:
    """Read the capability declaration shipped with a runtime checkout."""
    document = json.loads((root / "runtime-contract.json").read_text())
    if (not isinstance(document, dict)
            or type(document.get("schema_version")) is not int
            or document["schema_version"] != 1
            or document.get("runtime") != "dungeness"):
        raise ValueError("Unsupported Dungeness runtime contract")
    capabilities = document.get("capabilities")
    if (not isinstance(capabilities, list)
            or any(not isinstance(item, str) or not item for item in capabilities)
            or len(set(capabilities)) != len(capabilities)):
        raise ValueError("Invalid Dungeness runtime capabilities")
    return document

---
name: audit-pr
description: Adversarially audit a PR title, body, and git diff across claim integrity, reader clarity, engineering razor, and architecture/review-tier consistency. Read-only single pass; never edits files, opens PRs, or loops back into create-pr.
---

# /audit-pr

## Purpose & Hard Rules

Single-pass read-only audit of a drafted PR body + `git diff <base>...<head>` + `pr_intel.py --format json`. Never edit files, commit, open PRs, or loop back into `create-pr`.

- **Axis A (Claim integrity):** Flag `OVERCLAIM`, `MISSING-BASELINE`, `UNSTATED-CONDITIONS`, `VAGUE-QUANTIFIER`, and `BURIED-CAVEAT`.
- **Axis B (Reader clarity):** Flag `BURIED-LEDE`, `FILLER`, `JARGON`, `TANGLED`, `CONTEXT-GAP`, `NAKED-IDENTIFIER`, and `WRONG-ALTITUDE`.
- **Axis C (Engineering razor):** Flag `ADDS-NONWORKING` (stubs/swallowed errors), `REMOVES-WITHOUT-PLAN` (deleted tests/ratchets without replacement), and `MISSING-DISCUSSANT` (Tier 3 boundary without named subsystem sign-off).
- **Axis D (Architecture & tier consistency):** Flag `UNDECLARED-ARCH-DELTA`, `TIER-DOWNGRADE` (hard block), and `TIER-UNDERESTIMATED` (escalate upward via `--escalate-to`). If a `Tier 1` PR has any `HIGH` code-level defect, explicitly mark it **`auto-merge ineligible`**.

## Procedure

1. Load inputs: read `BODY_FILE`, run `python3 .agents/skills/create-pr/scripts/pr_intel.py --base origin/main --format json` (or `--pr <N>`), and inspect `git diff <base_commit>...<head_commit>`.
2. Emit ranked findings (`HIGH` -> `MEDIUM` -> `LOW`) with file:line citations and shortest fixes.
3. Emit `## Tier Verdict` (`Script floor`, `Recommended final tier`, `Auto-merge eligibility`) and stop.

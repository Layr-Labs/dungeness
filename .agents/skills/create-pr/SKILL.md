---
name: create-pr
description: Draft and (only on explicit user authorization) open a pull request for this repository. Generates a verified scope table, backend/contract delta, test inventory, and deterministic 2-axis Review Tier via pr_intel.py, runs a single-pass audit-pr check, and verifies mechanical gates before printing or opening.
---

# /create-pr

## Refuse-to-open checklist

Hard gates. If any box cannot be checked, STOP — fix the gap or get explicit user sign-off.

- [ ] **Fresh remote base.** Compute the diff against `origin/main` (or the parent stack branch), never a stale local branch.
- [ ] **Generated scope, delta, and tier.** Run `python3 .agents/skills/create-pr/scripts/pr_intel.py` on current `HEAD` (auto-loading `.agents/pr-intel.json`, plus `--evidence .verify/evidence.json` when available). Never hand-tick the Scope table or `<!-- pr-review-meta -->`.
- [ ] **Local gates green.** Run `make lint` (`ruff` + `basedpyright` baseline + `ratchets/constraints.py origin/main`) and `make check` on `HEAD` and report exact counts in `## Tests`.
- [ ] **Pinned `<head-sha>` links.** Every file or doc link uses a full GitHub blob URL pinned to `<head-sha>`.
- [ ] **Env / secrets callout.** Whenever `pr_intel.py` flags runtime env/secret changes (`🔐` is `✅`), `## Notes for the reviewer` opens with a `> [!IMPORTANT]` manual-setup callout.
- [ ] **Single-pass `audit-pr` dispositioned.** Run `.agents/skills/audit-pr/SKILL.md` once on the drafted body + diff + `intel.json`, apply every `HIGH` prose finding, re-bake upward tier escalations via `--escalate-to`, and stop on `HIGH` code-level findings.
- [ ] **Mechanical body gate green.** `python3 .agents/skills/create-pr/scripts/pr_intel.py --verify-body <body.md>` exited `0`.
- [ ] **Explicit open authorization.** Only run `gh pr create` when explicitly authorized.

## Hard rules

- **Conventional title (`<= 70` chars):** `<type>(<scope>): <imperative summary>` (`feat`, `fix`, `refactor`, `docs`, `chore`, `test`, `ci`, `perf`, `build`), no `#123` number or commit hash.
- **Slim top of PR:** Open `## TL;DR` with the 1-line **Review tier** + a blank line + the generated Scope table directly visible (never inside `<details>`), followed by 2–4 short sentences + **What to review first** (2–3 bullets).
- **Single-pass `audit-pr`:** One compose -> one audit -> apply fixes -> verify. Never loop.
- **Upward-only Review Tier:** Escalate only upward via `--escalate-to <2|3> --escalate-reason "..."`, never downward.

## Review tiers & merge policy

| Tier | Scope | Required before merge |
| --- | --- | --- |
| **Tier 1 (Routine)** | `XS`/`S` docs, additive tests, or verify-loop fixes with `0` boundary changes and `0` removed tests. | Green CI + single-pass `audit-pr` + cross-family review (`auto-merge eligible`). |
| **Tier 2 (Standard)** | Normal features, bugfixes, skill edits, or changes replacing/removing an obsolete test. | Green CI + **1 human peer approval** (no auto-merge). |
| **Tier 3 (High-Impact)** | Gateway/budget/security/scoring/CI/deploy/ratchet boundaries or `L`/`XL` changes. | Green CI + **subsystem-owner sign-off** + security review + explicit rollback plan. |

## Procedure

1. Sync base: `git fetch origin --prune` and confirm `git status --porcelain` is clean.
2. Run intelligence:
   ```bash
   OUT="/tmp/create-pr-$(date +%s)" && mkdir -p "$OUT"
   python3 .agents/skills/create-pr/scripts/pr_intel.py --base origin/main --format json > "$OUT/intel.json"
   python3 .agents/skills/create-pr/scripts/pr_intel.py --base origin/main --format markdown > "$OUT/intel.md"
   ```
3. Run gates: `make lint && make check` (plus `make verify` / `PROVE=1` when touching runtime/gateway boundaries).
4. Compose `$OUT/body.md` following `body-template.md`, run `audit-pr` once, apply fixes, and verify:
   ```bash
   python3 .agents/skills/create-pr/scripts/pr_intel.py --base origin/main --verify-body "$OUT/body.md"
   ```
5. Print the draft (or open with `gh pr create --draft` when authorized).

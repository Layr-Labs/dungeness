# OpenRSI Pull Request Template

Keep every prose section short, plain, and non-repetitive. Keep all 8 level-2 headings below in order so `pr_intel.py --verify-body` passes. Put bulky tables, code-flow diagrams, and file lists inside `<details>` blocks.

## TL;DR

{2-4 short sentences: what users or operators can now do, what came before, and the single caveat that affects reviewer trust.}

**What to review first:**
- {Highest-risk file or invariant to check first.}
- {Second concrete thing to scrutinize (omit if only one).}

**Review tier:** {Paste exact 1-line Review tier callout from `pr_intel.py`.}

<details>
<summary>Scope</summary>

{Paste exact `| Area | Changed? | Files | Hand +/- | Generated +/- |` table from `pr_intel.py`.}

</details>

## Before and after

**Before: behavior**
{Observable behavior before.}
```mermaid
flowchart LR
  B1["Before"] --> B2["Previous result"]
```

**After: behavior**
{Observable behavior after.}
```mermaid
flowchart LR
  A1["After"] --> A2["New result"]
```

<details>
<summary>Code flow</summary>

**Before: code flow**
```mermaid
flowchart LR
  C1["Prior entry"] --> C2["Prior handler"]
```

**After: code flow**
```mermaid
flowchart LR
  D1["New entry"] --> D2["New handler"]
```

</details>

## Notes for the reviewer

{If `🔐 Env / Secrets` is `✅`, open with `> [!IMPORTANT]` manual-setup callout. For Tier 3 PRs, name which subsystem owner sign-off is needed before merge. Keep `<details><summary>Files touched</summary>` with pinned `<head-sha>` blob links from `pr_intel.py`.}

## Architecture & backend delta

{Paste/annotate `pr_intel.py` section 2, or keep `N/A — no backend routes, database schemas/migrations, lifecycles, background workers, dependencies, or runtime env boundaries changed.`}

## Tests

{Paste/complete `pr_intel.py` Test Inventory and list exact commands + pass counts executed at `<head>`.}

## Limitations

- Not covered: {What this PR intentionally leaves out and any unrun checks.}
- Who it touches: {Affected surfaces/callers and why the boundary is safe.}

## Refactor pass

Reviewer: {Fresh independent reviewer and `<head>` reviewed.}
- Critical review: {Model family + verdict + blocker count.}
- Code-quality review: {Model family + verdict + blocker count.}

## Blast radius & review tier

<details>
<summary>Review classification</summary>

{Paste exact classification table and `tier-override:` prompt from `pr_intel.py`.}

</details>

{Paste exact `<!-- pr-review-meta: {...} -->` HTML comment from `pr_intel.py`.}

- **Failure mode & rollback path if this regresses:** {Concrete runtime impact and rollback.}
- **Does this require ordered deploy, migration prechecks, or live backfill?** {Yes/No + details.}
- **Does it make the code harder to change, reason about, or test?** {Concrete answer.}

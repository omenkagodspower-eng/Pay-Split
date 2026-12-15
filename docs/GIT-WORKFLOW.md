# Git workflow

Mandatory from 2026-12-15. `main` is the protected production branch.

## The rule

| Allowed | Not allowed |
|---|---|
| Create a branch from the latest `main` | Commit directly to `main` |
| Push the branch | Push commits directly to `main` |
| Open a Pull Request against `main` | Merge your own Pull Request |
| Update the same PR after review | Force-push to `main`, or bypass protection |
| | Rewrite existing history |

**No PR approval, no merge. No CEO approval, no production merge.**

## Branch names

Start from the latest `main`, then one branch per logical task:

```
feature/<area>          feature/payment-integration, feature/kyc-integration,
                        feature/split-engine, feature/scheduler, feature/notifications
fix/<defect>            fix/ledger-reconciliation
docs/<topic>            docs/api-documentation
deployment/<target>     deployment/render-setup
chore/<task>            chore/dependency-updates
```

Keep a branch to one task. If a second task appears while the first is in review, branch
from `main` again rather than stacking.

## The sequence

```bash
git fetch origin
git checkout main && git pull --ff-only
git checkout -b feature/<area>
# implement, with tests
python -m pytest -q          # full suite, real PostgreSQL
python -m ruff check .       # lint
alembic upgrade head && alembic downgrade -1 && alembic upgrade head   # if migrations
git push -u origin feature/<area>
# open the PR against main, then report the link
```

Then it stops. The author does not merge.

## Review and merge authority

1. Author implements on the branch.
2. Author pushes and opens a PR against `main`.
3. Author reports the PR link and summary to the Lead Software Engineer.
4. Lead Software Engineer reviews.
5. CEO gives final merge approval.
6. Only then is the PR merged.

If changes are requested, push to the same branch. Do not open a duplicate PR.

## What a PR must contain

The repository has a PR template at `.github/pull_request_template.md`. Every PR
completes it: what changed, the problem, files touched, tests added, **actual** test
output, security and financial implications, known limitations, and deployment or
migration considerations.

A PR that claims a result without pasting the output is not ready for review.

## CI

Required before requesting approval, and enforced by branch protection on `main`:

| Check | Command |
|---|---|
| Lint | `ruff check .` |
| Migrations | `alembic upgrade head`, downgrade one revision, upgrade again |
| Tests | `pytest` against PostgreSQL 16 |
| Actions | `.github/workflows/ci.yml` green on the branch |

Do not request a merge while a required check is failing, and do not disable or skip a
check to get one green.

## Branch protection on `main`

Configured as: a pull request is required, the CI check must pass, force-pushes and
deletions are blocked, and the conversation must be resolved.

### Bypassing protection is forbidden for developers

**Developers must never bypass branch protection.** Not to fix a typo, not to unblock a
broken build, not because a deadline is close, and not because the change looks trivial.
A developer who finds `main` blocking them has one correct route: open a branch and a PR.
If protection itself seems wrong, raise it with the Lead Software Engineer; do not push
through it.

This applies to anyone with write access, whatever their local Git configuration allows.
The fact that a command succeeds is not permission to run it.

### The one exception, and who may use it

Only the **CEO** may use the administrator bypass, and only for an authorized final merge
when it is genuinely necessary. "Necessary" means the normal path cannot complete, not
that the normal path is slower than bypassing it.

The order is fixed and cannot be reordered:

1. The author implements on a branch and opens the PR.
2. The author reports the PR to the Lead Software Engineer.
3. The **Lead Software Engineer reviews the implementation** and requests changes or
   approves it.
4. The **CEO gives final merge approval**.
5. Only after both of those, and only if required, the CEO may use the administrator
   bypass to complete the merge.

Lead Software Engineer review and CEO approval come **before** any bypass. A bypass is
never a way to skip a review, to merge unreviewed work, or to resolve a disagreement. If
either approval is missing, the bypass must not be used.

### The one-approval requirement needs a second collaborator

GitHub does not allow anyone to approve their own Pull Request, including a repository
administrator. With a single owner account, the "1 approving review" requirement therefore
cannot be satisfied through the normal path: the PR author is the only person who could
click approve, and GitHub refuses.

That requires a **second authorized collaborator**: an account with write access that did
not author the PR and can submit the approving review. Once that collaborator exists, the
requirement works as intended and no bypass is needed.

Until it exists, the documented fallback is the CEO's administrator bypass, used only
after the Lead Software Engineer's review and the CEO's approval, as set out above. The
absence of a second collaborator is a reason to add one, not a standing licence to bypass.

## Financial changes get a higher bar

Anything touching the ledger, allocations, transfers, limits or reconciliation states
explicitly which invariant in `docs/FINANCIAL-REVIEW.md` it could break and which test
protects it. A financial change with no test is not ready, whatever the deadline is.

## Existing history

The commits already on `main` before this rule took effect (`490ccda`, `6bc47f2`,
`8a89bf8` and earlier) stay as they are. History is not rewritten, and this workflow
applies to everything after it. Those commits are described in the checkpoint reports in
`docs/`, including the two defects found and fixed in `6bc47f2`.

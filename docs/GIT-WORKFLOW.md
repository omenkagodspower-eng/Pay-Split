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
deletions are blocked, and the conversation must be resolved. Administrators may bypass
so that the CEO can merge after approval; the protection is there to make the process the
default, not to lock the owner out of their own repository.

## Financial changes get a higher bar

Anything touching the ledger, allocations, transfers, limits or reconciliation states
explicitly which invariant in `docs/FINANCIAL-REVIEW.md` it could break and which test
protects it. A financial change with no test is not ready, whatever the deadline is.

## Existing history

The commits already on `main` before this rule took effect (`490ccda`, `6bc47f2`,
`8a89bf8` and earlier) stay as they are. History is not rewritten, and this workflow
applies to everything after it. Those commits are described in the checkpoint reports in
`docs/`, including the two defects found and fixed in `6bc47f2`.

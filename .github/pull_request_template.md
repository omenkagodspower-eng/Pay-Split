## 1. What this changes

<!-- One paragraph. What is different after this PR, in plain language. -->

## 2. Problem addressed

<!-- The bug, gap or requirement. Link the checkpoint or instruction if there is one. -->

## 3. Files and components modified

<!-- Group by area so a reviewer can navigate. -->

| Area | Files |
|---|---|
|  |  |

## 4. Tests added or modified

<!-- Name the tests. If a behaviour changed and no test changed, explain why. -->

## 5. Test execution results

<!-- Paste the real output. A claim without output is not a result. -->

```
$ python -m pytest -q
...
$ python -m ruff check .
All checks passed!
$ alembic upgrade head && alembic downgrade -1 && alembic upgrade head
...
```

CI run: <!-- link, and confirm it is green -->

## 6. Security and financial implications

<!-- Required. Answer all four even when the answer is "none". -->

- **Money movement:** <!-- does this touch the ledger, allocations, transfers, limits, or reconciliation? -->
- **Invariants:** <!-- which of the ledger invariants in docs/FINANCIAL-REVIEW.md could this break, and which test protects it? -->
- **Authorization and data exposure:** <!-- new endpoints, ownership checks, PII, logging -->
- **Secrets:** <!-- confirm nothing new is committed, logged or echoed in CI -->

## 7. Known limitations

<!-- What this PR deliberately does not do, and any residual risk the reviewer should know. -->

## 8. Deployment and migration considerations

<!-- Migrations (name, reversible?), new or changed environment variables, effect on a
running deployment, rollback plan. Write "None" when there is nothing. -->

---

- [ ] Branch created from the latest `main`
- [ ] Complete test suite run locally against PostgreSQL
- [ ] `ruff check` clean
- [ ] Migrations apply and roll back
- [ ] GitHub Actions green
- [ ] No secrets, credentials or identity data added to the repository or logs
- [ ] Not merged by the author (awaiting Lead Software Engineer review and CEO approval)

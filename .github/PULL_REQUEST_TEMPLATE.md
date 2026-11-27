<!--
Thanks for the PR. Please read CONTRIBUTING.md first: this project asks for an Issue before a PR
unless the change is tiny (typo, comment, obvious one-line bug).
Keep this template's structure — reviewers rely on it.
-->

## What does this PR change?

<!-- One paragraph. What was wrong / missing, and what you changed. Link the files that matter. -->

## Related issue

<!-- e.g. Closes #123 — an Issue number is expected for anything non-trivial. Write "none" if there is genuinely none. -->

Closes #

## Type of change

- [ ] `feat` — new capability
- [ ] `fix` — bug fix
- [ ] `docs` — documentation only
- [ ] `test` — tests only
- [ ] `refactor` — no behavior change
- [ ] `chore` — build / dependencies / config

## Checklist

- [ ] `pytest tests -q` passes locally (184+ passed, no new warnings)
- [ ] New behavior is covered by tests; a bug fix ships a test that failed before it
- [ ] No `skip` / `xfail` added, no existing assertion deleted or weakened
- [ ] No new **runtime** dependency (`httpx` + `pyyaml` only; explain in this PR if unavoidable)
- [ ] `README.md` / `docs/` updated when CLI flags, config fields, or ledger/trace schema changed
- [ ] Ledger/trace schema changes stay readable for existing JSONL files
- [ ] No secrets, `.env`, `~/.gaoclaw/`, or workspace `.gaoclaw/` content committed
- [ ] Commit messages follow Conventional Commits (`feat:` / `fix:` / `docs:` / `test:` / `chore:` / `refactor:`)
- [ ] Windows-relevant changes keep `scripts/demo.ps1` as UTF-8 with BOM and report CLIs on UTF-8 stdout

## How was this verified?

<!--
Not "tests pass" — which tests, and what did you actually observe?
Commands you ran, output snippets, and the failure path you exercised.
If part of this is unverified (e.g. needs real Feishu credentials), say so explicitly.
-->

```text
<!-- paste the relevant pytest summary line or command output -->
```

## Anything reviewers should know?

<!-- Design trade-offs you rejected, follow-up work, or parts you are unsure about. -->

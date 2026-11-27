---
name: Bug report
about: Something broke — help me reproduce it quickly
title: "[bug] "
labels: bug
assignees: ""
---

<!--
Before you file:
- Search existing issues first: https://github.com/liuqig/GaoClaw/issues
- Security problems must NOT be reported here. Use a private advisory:
  https://github.com/liuqig/GaoClaw/security/advisories/new
- If you run into a design limitation, check ROADMAP.md — it may be a known boundary.
-->

## Environment

| Item | Value |
|------|-------|
| OS | <!-- e.g. Windows 11 23H2 / macOS 14.5 / Ubuntu 24.04 --> |
| Python version | <!-- output of `python -V` --> |
| GaoClaw version / commit | <!-- e.g. 0.3.0.dev0, or `git rev-parse --short HEAD` --> |
| Install method | <!-- `pip install -e ".[dev]"` / `pip install .` / running from source --> |
| Provider + model | <!-- e.g. anthropic / claude-sonnet-4-5 --> |

## Steps to reproduce

1.
2.
3.

<!-- A minimal command or script is far more useful than a prose description. -->

## Expected behavior

<!-- What you expected to happen. -->

## Actual behavior

<!-- What actually happened. Include the exact error text if there is one. -->

## Relevant logs

<!--
Best source of detail:
  1. Re-run with tracing on:  GAOCLAW_TRACE=1  (PowerShell: $env:GAOCLAW_TRACE="1")
     Trace defaults to ~/.gaoclaw/trace.jsonl; point it elsewhere with GAOCLAW_TRACE_FILE.
  2. Render it as a tree:  gaoclaw-trace
  Paste the failing turn (redact API keys, file paths you care about, and message content).

Without trace: paste the terminal output around the failure. "It doesn't work" is not reproducible.
-->

```text
<!-- paste logs / trace excerpt here -->
```

## Is a `routing:` policy configured?

<!--
This changes failover behavior a lot — delete the parts that don't apply.

- [ ] No `routing:` section (single model, no failover)
- [ ] Yes, with fallbacks — paste the policy below
- [ ] I only have `routing.disabled: true`
-->

```yaml
# paste the routing: section from models.yaml (remove any secrets)
```

## Anything else

<!-- Workarounds you found, when it started happening, whether it is flaky, etc. -->

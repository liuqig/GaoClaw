---
name: Feature request
about: Suggest a capability or an improvement — describe the problem, not just the solution
title: "[feat] "
labels: enhancement
assignees: ""
---

<!--
Before you file:
- Check ROADMAP.md first — the item may already be planned, with a difficulty and a completion criterion.
- Check existing issues: https://github.com/liuqig/GaoClaw/issues
- "This is not production-grade" is a known boundary, not a bug. See ROADMAP.md > 暂不支持 / 已知边界.
-->

## What problem are you trying to solve?

<!--
Describe the situation you hit, not the API you want.
Good: "My gateway returns 402 on exhausted quota; the router treats it as a hard error and the whole turn fails instead of trying the fallback."
Weak: "Add support for 402."
-->

## Proposed solution

<!-- What you would like to see happen. If it touches config, sketch the YAML / CLI flags. -->

```yaml
# optional: what the config or usage would look like
```

## Alternatives considered

<!--
What you tried or ruled out, and why. If a workaround exists today (env var, settings.json, wrapping the call),
say what it costs you — that is the strongest argument for changing the code.
-->

## Scope check

- [ ] This is a new capability, not a behavior change to something that already works
- [ ] I checked `ROADMAP.md` and this is not already listed there (or I am proposing a different approach to a listed item)
- [ ] I understand this project is Beta and deliberately keeps runtime dependencies at `httpx` + `pyyaml`

## Would you be willing to open a PR?

<!--
Any answer is fine — this only helps with sequencing.
- [ ] Yes, with guidance on where it should live
- [ ] Yes, I can do it independently
- [ ] No, I can only report / test
-->

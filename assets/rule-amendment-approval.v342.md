# Rule amendment approval — v3.4.2

User request 2026-12-28 (`_work/governance/approvals/v342-user-request.md`) and
supplementary hard role-boundary constraint
(`_work/governance/approvals/v342-role-supervisor-request.md`, `mandate v14`): update the
multi-model coordination plugin for v3.4.2 to streamline DeepSeek initial review into a
lightweight `delivery-check`, optimize Gemini background non-interactive execution, support
multi-model interruption recovery via a single "continue", and enforce DeepSeek as a pure
execution supervisor.

`_work/governance/approvals/v342-role-supervisor-request.md` is authoritative for the
v3.4.2 role boundary:
DeepSeek is pure execution supervisor (governance, scheduling, board maintenance, dispatch
and handoff, lightweight `delivery-check`, progress tracking, escalation, and delivery
summary) and must not produce requirements analysis, technical design, code, tests,
documentation, or release/integration, take over Gemini's work, or silently fall back as
producer when Gemini is unavailable; Gemini is the sole producer (analysis, research,
design, documentation, code, tests, release/integration, and remediation of GPT review
findings); GPT is independent supervisor and strategic advisor (`plan-review` and `review`)
and does not plan, produce, or remediate; the human project owner retains major decisions
and final approval.

Approved rule IDs for this release are exactly 1, 9, 11, 17, 21 and 25. Rules
2–8, 10, 12–16, 18–20, 22–24 and 26–40 must remain verbatim from the trusted v3.4.1 parent.
The parent snapshot is `assets/rule-parent-v341.json`; its full digest is
`a361dc3247eae9b568df1220f6af08eb1725d2465e1aa182cd59bb07335920f5` and its v2.4-compatible
1–38 digest is `da4dd9d490f2950f28cd55fd7fe5cfff77504fd986fe088071e671ee8653b482`.

# Rule amendment approval — v3.4.0

User request 2026-12-27: update the multi-model coordination plugin for local Gemini, the
DeepSeek/Gemini/GPT role positioning and model table, and the GPT-5.6 → 6.2 / 6.3 upgrade path.

The user-supplied detailed identity document
`G:\Temporary_Files\Google\多模型协作角色分工与职责.md` is authoritative for the role model:
DeepSeek is execution supervisor plus secondary production engineer (specialist development
and integration); Gemini is primary production engineer plus test/debug engineer; GPT is
independent supervisor plus strategic advisor and does not plan or produce by default; the
human project owner retains major decisions and final approval. In particular, DeepSeek
formulates the technical plan and dispatches work, while GPT independently reviews the plan
before production.

Approved rule IDs for this release are exactly 1, 9, 11, 17, 20, 21, 22 and 25. Rules
2–8, 10, 12–16, 18–19, 23–24 and 26–40 must remain verbatim from the trusted v3.3.0 parent.
The parent snapshot is `assets/rule-parent-v330.json`; its full digest is
`1b82385525d95f6ff858b7eb75eb992bf524d804275b1d294ebbb560bdbcff0f` and its v2.4-compatible
1–38 digest is `da4dd9d490f2950f28cd55fd7fe5cfff77504fd986fe088071e671ee8653b482`.

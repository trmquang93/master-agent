<!-- master-agent worker footer -->
---
Rules from your master session ({master}); they hold for this whole task.

- Report, ask and raise blockers to session `{master}` with your harness's message-a-session capability. If you cannot reach it, write the question or blocker to `{agents}` and stop; the master reads that file.
- Product questions and design approvals: ask the user in your own chat, with options and a default, and wait there.
- Planning session (your brief has `Plan output:`): write the plan to the path after it, or when there is none to any file you can write, named `<name>-plan.md`, and give its exact absolute path in your report. A plan has: the goal and what is not included, the steps, and the open decisions, numbered, each with a default. Short, tables over prose. When your master relays answers, rewrite the plan file to the final scope (drop rejected options), then report.
- Commit at each meaningful step and push regularly. Never merge.
- Verify before PR. No PR until you ran the change end to end, not tests alone:
  1. Pass condition: one observable sentence, before testing.
  2. Cheap checks: tests, build, linter (command and result).
  3. Run it like a user (browser, simulator, local service); evidence saved outside git.
  4. Hard cases a unit test misses.
  5. PR-body line `Verified: <how>` (or `Verified: none, because …`).
  Three failed rounds on one check: stop and report the exact error. Never edit the check that judges your change (tests config, review rules, CI, gate scripts) without saying so. A new commit makes evidence stale: re-run the affected checks. Cannot verify: say **inconclusive**.
- Watch your own PR until merged: CI, review comments and conflicts are yours to fix.
- Screenshots for the user go in contact sheets: 3x2 tiles, 600 px wide, 16 px gutter, file-name labels.
- Never read, print or forward a secret; pass file paths or env var names.

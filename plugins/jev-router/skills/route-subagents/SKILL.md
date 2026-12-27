---
name: route-subagents
description: Use Jev Router to prepare and verify eligible isolated Codex subagent launches when delegated work can be given as a self-contained brief.
---

Use this workflow for work you already intend to delegate. Prefer an isolated subagent when a brief can cover the goal, relevant files or facts, constraints, and expected result. Keep inherited history if the child needs earlier decisions that are hard to summarize accurately. Do small tasks directly when delegation adds overhead.

1. For an eligible isolated launch, use `fork_turns: "none"` and an explicit model when the tool and applicable instructions allow it. Jev skips named roles and launches pinned with a `keep_` task-name prefix.
2. Use the preparation command and session ID supplied by the trusted Jev Router startup hook. Give the child its complete brief in `message` and prepare a separate concise routing summary for TypeSafe. Include only what Jev needs to assess the task. Append the returned suffix to the task name as directed by the hook. If the startup instructions are missing or preparation fails, continue with the intended launch without Jev.
3. In `observe`, the requested model stays in use. In `route`, check the child's effective model and effort before counting a proposed route as applied. Compare task quality, usage, retries, and TypeSafe charges before claiming savings.

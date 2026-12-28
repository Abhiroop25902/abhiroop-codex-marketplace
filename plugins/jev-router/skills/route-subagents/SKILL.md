---
name: route-subagents
description: Use Jev Router to select and verify cheaper models for eligible Codex subagent launches, including launches that inherit history or omit the model.
---

Use this workflow for work you already intend to delegate. Prefer an isolated subagent when a brief can cover the goal, relevant files or facts, constraints, and expected result. Keep inherited history if the child needs earlier decisions that are hard to summarize accurately. Do small tasks directly when delegation adds overhead.

1. Keep the fork setting the task needs. If a launch omits `model`, Jev uses the current chat's model as the price benchmark when the local settings show no separate subagent model. Jev skips the TypeSafe request when it finds a configured subagent model or the applicable settings are unclear. Jev also skips named roles and launches pinned with a `keep_` task-name prefix.
2. Use the preparation command and session ID supplied by the trusted startup hook. Give the child its complete brief in `message` and prepare a separate concise routing summary for TypeSafe with the scope and required checks. Set `model` in the preparation payload only if the spawn supplies it. Append the returned suffix to the task name. If there is no startup guidance or preparation fails, continue with the original launch.
3. Check the child's effective model and effort after routing. Compare task quality, usage, retries, and TypeSafe charges before claiming savings.

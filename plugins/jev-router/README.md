# Jev Router

Jev Router asks TypeSafe's Jev to choose a suitable lower-cost model for eligible Codex subagent tasks. It uses the local model catalog and OpenAI's published credit rates to identify candidates. Actual usage depends on the work and any retries.

## Install

[Add the marketplace](../../README.md#add-the-marketplace), then install Jev Router.

```sh
codex plugin add jev-router@abhiroop-codex-marketplace
```

The hooks require Python 3.10+ on the Codex process's `PATH`. Routing launches that omit `model` requires Python 3.11+ to read Codex settings. No extra Python packages are needed.

## Configure Jev Router

Add these settings to `~/.codex/.env`.

```dotenv
TYPESAFE_API_KEY=your_typesafe_api_key
JEV_ROUTER_MODE=route
```

Replace the placeholder with your TypeSafe API key and choose a routing mode.

| `JEV_ROUTER_MODE` | Behavior |
| --- | --- |
| Unset or `off` | Let Codex select the model. The plugin makes no TypeSafe API calls. |
| `route` | Ask Jev about eligible calls and apply a qualifying lower-cost route. TypeSafe API usage may incur charges. |

Fully restart the desktop app or IDE extension after editing `.env`, then open a fresh local Codex session. Review and trust the plugin hooks in **Settings → Hooks** on desktop or with `/hooks` in the CLI. Restart again after changing the key or mode so the Codex process loads the new values.

### Launches that omit `model`

In a local Codex Desktop session, set `JEV_ROUTER_MODE=route`. To enable routing for launches that omit `model`, remove `default_subagent_model` from `[agents]` in the Codex configuration that applies to your session. After changing either setting, restart Codex Desktop and open a fresh chat.

| Codex setup | What happens when the launch omits `model` |
| --- | --- |
| A separate model is configured for subagents | Codex uses the configured model. Jev skips the TypeSafe request. |
| No separate model is configured for subagents | Jev uses the current chat's model as the price benchmark and asks TypeSafe if a cheaper compatible model is available and a routing summary is ready. |
| The applicable local settings are unclear | Codex handles the launch. Jev skips the TypeSafe request. |

Jev checks local configuration files, including saved profiles and the default agent role. A separate model in a saved profile can cause Jev to skip the request because the hook cannot tell which profile is active. Some CLI, per-session, and managed overrides are visible only to Codex at runtime.

## How routing works

Use `jev-router:route-subagents` from the skill picker for help preparing an eligible launch and checking its result. In `route` mode, the trusted startup hook adds a short reminder and the preparation command for that session. Review the hooks again after an update changes a hook script.

The router switches to Jev’s selected cheaper model when its probability is at least 80%. Codex proceeds with the original launch if Jev selects `keep`, the selected probability is below 80%, or the TypeSafe request fails, times out, or returns an unusable response.

Jev receives a separate task summary, a capability guide, and Standard token rates for the baseline and eligible alternatives. Include the task's scope and required checks so Jev can judge the work across model tiers. Codex keeps the full child brief in the spawn, which Desktop can send to the hook as an opaque value. When preparing a summary for a spawn that omits `model`, omit the model from the preparation payload too. The summary can appear in the parent session's tool history and a temporary local file. Local [decision logs](#decision-logs) record routing details and exclude task text and credentials.

Jev chooses a model or keeps the original launch. The router assigns each alternative Ultra when the catalog supports it, otherwise Max. A model needs at least one of those efforts to be eligible. Ultra can delegate additional work, which can affect total usage.

On Desktop builds that support model overrides for full-history forks, Jev preserves the fork setting, including Codex v2's default of full history when `fork_turns` is omitted. For these launches it considers models on the same subagent backend with at least the parent's published context capacity and input modalities. A smaller context window can rule out a model even when its rates are lower. The plugin skips named roles, unsupported speed tiers, and launches whose comparison model cannot be established. To pin a launch, prefix its task name with `keep_`.

The preparation step needs a writable temporary directory. In a read-only sandbox, the spawn continues with its requested model if preparation cannot create the temporary record. Unused records expire after five minutes and are removed during a later preparation.

The startup hook refreshes the local snapshot outside the spawn callback. Candidates must be no more expensive in each of uncached input, cached input, and output, with at least one lower rate. The comparison uses Standard Codex credit rates. Faster Codex speeds can change usage rates. Jev's API response time is separate. Published credit rates are a proxy for allowance use. Check results and retries before drawing conclusions about savings.

## Decision logs

Jev writes JSON Lines to `logs/DD_MM_YYYY.log` under its plugin data directory, normally `~/.codex/plugins/data/jev-router-abhiroop-codex-marketplace/`. Each filename uses the local calendar date, and each entry carries a timestamp with the local UTC offset.

At `SessionStart`, the hook creates today's file and prunes daily logs older than the previous 29 local dates. If a session crosses midnight, the next log entry creates the new day's file on append. The 30-day rule limits the age of the logs. Daily files continue accepting entries beyond the old 1 MiB write cutoff. The existing `decisions.jsonl` remains available as legacy history.

Entries include the outcome and reason, whether the hook attempted a TypeSafe call, and elapsed time. When available, they include the session and tool call IDs, the original and offered models with their effort and rates, the cutoff, the selected option, probabilities, confidence, and HTTP status. Task names, preparation tokens, and raw provider replies stay out of the log.

| Example outcome | What happened |
| --- | --- |
| Explicit keep | TypeSafe chose `keep`. |
| Below the cutoff | TypeSafe chose a cheaper model with a probability below 80%. |
| Accepted | The router proposed a cheaper model and its fixed reasoning effort. |
| Malformed response | TypeSafe returned an unusable answer. |
| Request failed | An HTTP or network error led Codex to proceed with the original launch. |
| Request timed out | The TypeSafe call timed out and Codex proceeded with the original launch. |
| Skipped | The hook reached an eligibility check, such as missing preparation or no eligible candidate, and made no TypeSafe request. |

To verify a route, check the spawned child's model and reasoning effort in Codex. The log records what the hook proposed.

## Verify locally

Run this from the marketplace repository root.

```sh
python3 -B -m unittest discover -s plugins/jev-router/tests -v
```

The tests use offline fixtures and mocked API responses. To check Desktop compatibility in a disposable Codex session, set `JEV_ROUTER_MODE=probe` and set `JEV_ROUTER_PROBE_MODEL` and `JEV_ROUTER_PROBE_EFFORT` to a supported pair different from the parent's. Ask Codex to spawn one subagent named `jev_router_probe` without setting `model` or `fork_turns`. Verify the child model, effort, and retained context. Probe mode makes no TypeSafe calls.

[Codex hooks](https://learn.chatgpt.com/docs/hooks) · [OpenAI Standard rates](https://learn.chatgpt.com/docs/pricing.md) · [TypeSafe Choice API](https://docs.typesafe.ai/primitives/choice)

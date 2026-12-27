# Jev Router

Jev Router asks TypeSafe's Jev to choose a suitable lower-cost model for eligible Codex subagent tasks. It uses the local model catalog and OpenAI's published credit rates to identify candidates. Actual usage depends on the work and any retries.

## Install

[Add the marketplace](../../README.md#add-the-marketplace), then install Jev Router.

```sh
codex plugin add jev-router@abhiroop-codex-marketplace
```

The hooks require Python 3.10+ on the Codex process's `PATH`. No extra Python packages are needed.

## Configure Jev Router

Add the following to `~/.codex/.env`:

```dotenv
TYPESAFE_API_KEY=your_typesafe_api_key
JEV_ROUTER_MODE=route
# Uncomment if unnamed subagents inherit the parent model.
# JEV_ROUTER_SUBAGENT_BASELINE=inherit
```

Replace the placeholder with your TypeSafe API key and choose a routing mode.

| `JEV_ROUTER_MODE` | Behavior |
| --- | --- |
| Unset or `off` | Let Codex select the model. The plugin makes no TypeSafe API calls. |
| `route` | Ask Jev about eligible calls and apply a qualifying lower-cost route. TypeSafe API usage may incur charges. |

For launches that omit `model`, set `JEV_ROUTER_SUBAGENT_BASELINE` to the effective default model slug from `[agents].default_subagent_model`, or to `inherit` if unnamed children always inherit the active parent model. Use this setting only in local sessions on the OpenAI provider where that rule holds. Leave it unset if a profile, workspace, or default agent role can select a different child model. The hook receives the active parent model, so the setting identifies which baseline is safe to compare. Explicit child models work without this setting.

Fully restart the desktop app or IDE extension after editing `.env`, then open a fresh local Codex session. Review and trust the plugin hooks in **Settings → Hooks** on desktop or with `/hooks` in the CLI. Restart again after changing the key or mode so the Codex process loads the new values.

## How routing works

Use `jev-router:route-subagents` from the skill picker for help preparing an eligible launch and checking its result. In `route` mode, the trusted startup hook adds a short reminder and the preparation command for that session. Review the hooks again after an update changes a hook script.

A synchronous TypeSafe call has a short timeout. Codex proceeds with its original launch if Jev chooses `keep`, times out, or returns an uncertain result.

Jev receives a separate task summary and public model descriptions. Codex keeps the full child brief in the spawn, which Desktop can send to the hook as an opaque value. When preparing a summary for a spawn that omits `model`, omit the model from the preparation payload too. The summary can appear in the parent session's tool history and a temporary local file. Decision logs contain model choices and timing only.

On Desktop builds that support model overrides for full-history forks, Jev preserves the fork setting, including Codex v2's default of full history when `fork_turns` is omitted. For these launches it considers models on the same subagent backend with at least the parent's published context capacity and input modalities. A smaller context window can rule out a model even when its rates are lower. The plugin skips named roles, unsupported speed tiers, and launches whose comparison model cannot be established. To pin a launch, prefix its task name with `keep_`.

The preparation step needs a writable temporary directory. In a read-only sandbox, the spawn continues with its requested model if preparation cannot create the temporary record. Unused records expire after five minutes and are removed during a later preparation.

The startup hook refreshes the local snapshot outside the spawn callback. Candidates must be no more expensive in each of uncached input, cached input, and output, with at least one lower rate. The comparison uses Standard Codex credit rates. Faster Codex speeds can change usage rates. Jev's API response time is separate. Published credit rates are a proxy for allowance use. Check results and retries before drawing conclusions about savings.

## Verify locally

Run this from the marketplace repository root.

```sh
python3 -B -m unittest discover -s plugins/jev-router/tests -v
```

The tests use offline fixtures and mocked API responses. To check Desktop compatibility in a disposable Codex session, set `JEV_ROUTER_MODE=probe` and set `JEV_ROUTER_PROBE_MODEL` and `JEV_ROUTER_PROBE_EFFORT` to a supported pair different from the parent's. Ask Codex to spawn one subagent named `jev_router_probe` without setting `model` or `fork_turns`. Verify the child model, effort, and retained context. Probe mode makes no TypeSafe calls.

[Codex hooks](https://learn.chatgpt.com/docs/hooks) · [OpenAI Standard rates](https://learn.chatgpt.com/docs/pricing.md) · [TypeSafe Choice API](https://docs.typesafe.ai/primitives/choice)

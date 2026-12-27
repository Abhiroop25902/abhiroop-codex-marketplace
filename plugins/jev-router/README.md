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
JEV_ROUTER_MODE=observe
```

Replace the placeholder with your TypeSafe API key and choose a routing mode.

| `JEV_ROUTER_MODE` | Behavior |
| --- | --- |
| Unset or `off` | Keep the requested model. The plugin makes no TypeSafe API calls. |
| `observe` | Ask Jev about eligible calls, record the proposed route locally, and keep the requested model. TypeSafe API usage may incur charges. |
| `route` | Ask Jev about eligible calls and apply a qualifying lower-cost route. TypeSafe API usage may incur charges. |

Fully restart the desktop app or IDE extension after editing `.env`, then open a fresh local Codex session. Review and trust the plugin hooks in **Settings → Hooks** on desktop or with `/hooks` in the CLI. Restart again after changing the key or mode so the Codex process loads the new values.

## How routing works

Use `jev-router:route-subagents` from the skill picker for help deciding when to use an isolated subagent, preparing an eligible launch, and checking its result. Codex reads the skill when it selects it. In `observe` or `route` mode, the trusted startup hook adds a short reminder and the preparation command for that session. Review the hooks again after an update changes a hook script.

If you choose `observe`, review the proposed choices in the plugin data directory and compare them with fixed-role results before switching to `route`. A synchronous call has a short timeout and leaves the spawn alone on error or uncertainty.

Jev receives a task summary prepared by the parent along with public model descriptions. The summary can include relevant parent context and is sent to TypeSafe. The preparation can also appear in the parent session's tool history and a temporary local file. Decision logs do not contain task text or API keys.

The plugin considers isolated subagent spawns with an explicit model. Subagents that inherit conversation history keep their Codex model and effort, and the plugin sends no context to TypeSafe for those launches. The plugin also preserves named roles, spawns without an identifiable requested model, and cases without reliable rates or a supported effort. To pin the model for a one-off spawn, ask Codex to prefix its task name with `keep_`.

The preparation step needs a writable temporary directory. In a read-only sandbox, the spawn continues with its requested model if preparation cannot create the temporary record. Unused records expire after five minutes and are removed during a later preparation.

The startup hook refreshes the local snapshot outside the spawn callback. Candidates must be no more expensive in each of uncached input, cached input, and output, with at least one lower rate. The comparison uses Standard Codex credit rates. Faster Codex speeds can change usage rates. Jev's API response time is separate. Published credit rates are a proxy for allowance use. Check results and retries before drawing conclusions about savings.

## Verify locally

Run this from the marketplace repository root.

```sh
python3 -B -m unittest discover -s plugins/jev-router/tests -v
```

The tests use offline fixtures and mocked API responses. To check compatibility in an isolated Codex session, set `JEV_ROUTER_MODE=probe` and set `JEV_ROUTER_PROBE_MODEL` and `JEV_ROUTER_PROBE_EFFORT` to a supported pair. Ask Codex to spawn exactly one subagent with task name `jev_router_probe`, `fork_turns: "none"`, and a different explicit model. Verify the child model and effort in the subagent activity. Probe mode uses no Jev calls.

[Codex hooks](https://learn.chatgpt.com/docs/hooks) · [OpenAI Standard rates](https://learn.chatgpt.com/docs/pricing.md) · [TypeSafe Choice API](https://docs.typesafe.ai/primitives/choice)

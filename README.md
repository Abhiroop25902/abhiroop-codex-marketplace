# Abhiroop's Codex Marketplace

Jev Router is a local Codex plugin for lowering the cost of eligible subagent spawns. It reads the client's model catalog and OpenAI's current Standard credit rates. A change in the active model, catalog, or relative prices can change which candidates qualify.

## Install

Run these commands from this directory in a terminal with Codex installed.

```sh
codex plugin marketplace add "$PWD"
codex plugin add jev-router@abhiroop-codex-marketplace
```

To install from GitHub once the marketplace is published, use the repo as the source.

```sh
codex plugin marketplace add Abhiroop25902/codex-marketplace
codex plugin add jev-router@abhiroop-codex-marketplace
```

Open a fresh local Codex session. Review and trust the two hooks in **Settings → Hooks** on desktop or with `/hooks` in the CLI. For the pilot, use Standard speed and Python 3.10 or later on the local Codex process's PATH. The plugin uses Python's standard library.

## Run the pilot

| `JEV_ROUTER_MODE` | Behavior |
| --- | --- |
| Unset | Preserve calls and skip network access. |
| `observe` | Ask Jev about eligible calls, record the proposed route locally, and preserve the spawn. |
| `route` | Apply a confident lower-cost route to an eligible call. |

Set the mode and `TYPESAFE_API_KEY` in the environment of the Codex process running the hooks. An environment variable set in a separate terminal does not reach an already running desktop process. Keep the key in your normal secret storage.

Start with `observe` in a test session. Review the proposed choices in the plugin data directory and compare them with fixed-role results before switching to `route`. A synchronous call has a short timeout and leaves the spawn alone on error or uncertainty.

Jev receives a coarse task category and public model descriptions. It never receives the subagent instructions, sealed payload, transcript, or files. The plugin preserves named roles, non-isolated forks, spawns without an identifiable requested model, and cases without reliable rates or a supported effort. To pin the model for a one-off spawn, ask Codex to prefix its task name with `keep_`.

The startup hook refreshes the local snapshot outside the spawn callback. Candidates must be no more expensive in each of uncached input, cached input, and output, with at least one lower rate. Published Standard credit rates are a proxy for allowance use. Check results and retries before drawing conclusions about savings.

## Verify locally

```sh
python3 -B -m unittest discover -s tests -v
```

The tests use offline fixtures and mocked API responses. To check compatibility in an isolated Codex session, set `JEV_ROUTER_MODE=probe` and set `JEV_ROUTER_PROBE_MODEL` and `JEV_ROUTER_PROBE_EFFORT` to a supported pair. Ask Codex to spawn exactly one subagent with task name `jev_router_probe`, `fork_turns: "none"`, and a different explicit model. Verify the child model and effort in the subagent activity. Probe mode uses no Jev calls.

[Codex plugin packaging](https://developers.openai.com/plugins/build/plugins) · [Codex hooks](https://learn.chatgpt.com/docs/hooks) · [OpenAI Standard rates](https://learn.chatgpt.com/docs/pricing.md) · [TypeSafe Choice API](https://docs.typesafe.ai/primitives/choice)

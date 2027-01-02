# agent-mesh

Antigravity plugin and Python CLI for multi-agent orchestration on top of [`agent-ctl`](https://github.com/eyjohn/agent-ctl).

Supports two patterns:

1. **`supervisor` (2-tier):** Persistent `supervisor` handling user comms, planning, and design; task-bound `research`, `build`, and adversarial `review` workers.
2. **`domain-mesh` (3-tier):** Persistent `orchestrator` managing user comms and routing; persistent `domain-expert` agents (peer mesh enabled) owning design/planning per domain; task-bound leaf workers owned strictly by their parent expert.

## Requirements

Requires the [`agent-ctl`](https://github.com/eyjohn/agent-ctl) Go binary installed on `PATH` (override via `agent_ctl_bin` in config).

## Install

```bash
uv tool install -e .
ln -sfn "$(pwd)" ~/.gemini/config/plugins/agent-mesh
```

## CLI

State is stored per workspace in `.agent-mesh/` (gitignored), indexed by `conversation_id`, with caller identity auto-detected from `ANTIGRAVITY_CONVERSATION_ID`.

- `agent-mesh spawn <role> <prompt>` — spawn a role-pinned worker (blocks until turn ends; `--no-tools`, `SIGINT`/`SIGTERM` cancels).
- `agent-mesh send <conv_id|parent> <prompt>` — send `--system` message (waits by default; `--detach` for fire-and-forget; `parent` is non-blocking).
- `agent-mesh wait <conv_id>` — wait for a detached/running turn to finish.
- `agent-mesh status [conv_id]` — show workspace mesh & sync with live hub.
- `agent-mesh stop <conv_id> [--tree]` — cancel active run without archiving.
- `agent-mesh close <conv_id> [--tree]` — stop and archive conversation(s).

See [skills/agent-mesh/SKILL.md](./skills/agent-mesh/SKILL.md) for usage details and [HANDOVER.md](./HANDOVER.md) for background design notes.

## License

MIT — see [LICENSE](./LICENSE).

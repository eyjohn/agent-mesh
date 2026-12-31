# agent-mesh

Antigravity plugin and Python MCP server for multi-agent orchestration on top of [`agent-ctl`](https://github.com/eyjohn/agent-ctl).

Supports two patterns:

1. **`supervisor` (2-tier):** Persistent supervisor handling user comms, planning, and design; task-bound `research`, `impl`, and adversarial `review` workers.
2. **`domain-mesh` (3-tier):** Persistent orchestrator managing user comms and routing; persistent `domain-expert` agents (peer mesh enabled) owning design/planning per domain; task-bound leaf workers owned strictly by their parent expert.

See [HANDOVER.md](./HANDOVER.md) for full context, settled design decisions, and next steps.

## License

MIT — see [LICENSE](./LICENSE).

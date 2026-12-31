# Handover: `agent-mesh`

## Source Conversation

- **Conversation ID:** `2c9acebd-2246-407c-9d66-9c536b909cf9`
- **Transcript:** `~/.gemini/antigravity/brain/2c9acebd-2246-407c-9d66-9c536b909cf9/.system_generated/logs/transcript.jsonl`
- **Bootstrapped:** 2026-12-31
- **Remote:** `https://github.com/eyjohn/agent-mesh` (public, MIT License)

Read the transcript above if you need exact command outputs or intermediate exploration details.

---

## Goal

Build `agent-mesh` as an Antigravity **plugin** + lightweight **Python MCP server** wrapping [`agent-ctl`](https://github.com/eyjohn/agent-ctl) so agents can run structured multi-agent workflows with:

- Model pinning across providers (especially **Claude Opus 5.5** for context-isolated adversarial review, which native `invoke_subagent` cannot pin).
- A persistent **registry** of agents (identity, role, domain, parent, conversation ID, pinned model, purpose, status) so callers do not have to memorize model strings or `agent-ctl` flags.
- Automatic child→parent **up-reporting** (primarily on cascade completion, optionally on a schedule/heartbeat for long runs).
- Conversation naming and archiving lifecycle via `agent-ctl`.

---

## Prerequisite Findings & `agent-ctl` Changes Already Made

### Verified capabilities
- **Custom agents:** `~/.gemini/config/agents/<name>.md` (and workspace `.agents/agents/` or plugin `agents/<name>.md`) are discovered natively. Frontmatter uses `name`, `description`, `mainAgent`, `subagent`, `tools`; the markdown body is the system prompt.
- **Opus models available** (confirmed in both `agent-ctl models` and `agy models`):
  - `claude-opus-5-5-low` (`MODEL_PLACEHOLDER_M400`)
  - `claude-opus-5-5-medium` (`MODEL_PLACEHOLDER_M401`)
  - `claude-opus-5-5-high` (`MODEL_PLACEHOLDER_M402`)
- **Why `agent-ctl` over `agy` CLI:** `agent-ctl` integrates directly with the main Antigravity hub (`~/.gemini/antigravity/daemon/hub_*.json`), giving UI visibility plus `rename`, `archive`, `unarchive`, `list`, `watch`, `cancel`, and `send --system`. `agy` uses a separate daemon/store (`~/.gemini/antigravity-cli`).

### Patches applied in `~/git/agent-ctl` (UNCOMMITTED — review & commit separately)
1. **Fixed `StreamCascade` pre-send `IDLE` race** in `internal/dispatch/client.go`:
   - Previously, `sawRunning` started as `opts.ExpectRun` (`true`). On a brand-new idle cascade, frame 1 arrived with `CASCADE_RUN_STATUS_IDLE` *before* `OnReady()` sent the prompt, causing immediate exit with empty stdout.
   - Now returns `nil` after `OnReady()` fires when status is not yet running. Regression test added in `internal/dispatch/dispatch_test.go`.
2. **Added custom agent discovery & `--agent` flag**:
   - New `internal/cli/agents.go` (+ `internal/cli/agents_test.go`): discovers `<name>.md` by precedence: workspace ancestor `.agents/agents/` (plus `.agent/`, `_agents/`, `_agent/` and their `plugins/*/agents/`) → `~/.gemini/config/agents/` → `~/.gemini/config/plugins/*/agents/`. Direct `.md` paths also work.
   - Added `agent-ctl agents [--workspace ...] [--json]`.
   - Added `--agent <name|path>` on `new`, `send` (rejected with `--system`), and `call` (sets/appends system prompt for `call`; prepends `<agent_instructions name="...">...</agent_instructions>` for `new`/`send`).
   - Updated `skill/SKILL.md`.
3. **Verified:** `make vet test install` passed (`go test -race ./...`), binary installed at `~/.local/bin/agent-ctl`, and live tested with a temp agent + `claude-opus-5-5-low` on `agents`, `call`, and `new --wait` (streamed output properly, archived cleanly).

### Known `agent-ctl` gotcha (not yet patched)
- On continuation (`agent-ctl send --conversation <id>`), omitting `--model` falls back to `models[0]` (currently `gemini-4-neon-high`) instead of preserving the conversation's previous model.
- Either pass `--model` explicitly on every continuation (which `agent-mesh`'s registry/MCP should enforce anyway) or patch `agent-ctl send` to preserve the conversation's last model when `--model` is omitted.

---

## Settled Architecture

### Shared Leaf Roles (used in both patterns)

| Role | Lifetime | Comms | Responsibilities | Non-goals |
|---|---|---|---|---|
| `research` | Task-bound (multi-turn OK) | Parent only | Gather facts, map codebase/docs/web, compare options, surface constraints & unknowns, cite evidence | No edits, no final design decisions |
| `impl` | Task-bound (multi-turn OK) | Parent only | Execute scoped plan/edits, run build/lint/test/dev cycle, report diff + verification | No broad re-architecture; escalate blockers |
| `review` | Task-bound (multi-turn OK) | Parent only | **Adversarial** critique (assumptions, edge cases, flaws, missing risks) of research, designs, code, or business ideas; severity-ranked findings | No rubber-stamping; no direct edits unless asked |

> Note: Design/planning is intentionally **not** a separate leaf role. It is bundled into `supervisor` (in 2-tier) and `domain-expert` (in 3-tier). Adversarial behavior lives inside the `review` role description rather than as a separate role.

### Pattern 1: `supervisor` (2-tier)

```text
User ── supervisor (persistent)
          ├── research (task-bound)
          ├── impl     (task-bound)
          └── review   (task-bound, adversarial, Opus-pinned)
```

- **`supervisor` (persistent):** Primary user interface; high-level and task design/planning; decomposes and delegates to leaf roles; resolves tradeoffs; integrates and verifies end-to-end; archives finished task conversations.

### Pattern 2: `domain-mesh` (3-tier)

```text
User ── orchestrator (persistent)
          ├── domain-expert A (persistent) ──┬── research / impl / review (task-bound)
          │         ↕ (peer mesh)            │
          └── domain-expert B (persistent) ──┴── research / impl / review (task-bound)
```

- **`orchestrator` (persistent):** Primary user interface; intake and framing; routes work to domains; cross-domain alignment and arbitration; tracks progress; synthesizes outcomes and final acceptance.
- **`domain-expert` (persistent):** Essentially a `supervisor` scoped to a theme, code area, or concept. Maintains continuity of thought; owns domain design and planning; negotiates interfaces/contracts with peer experts; delegates to its own leaf workers; reports outcomes and cross-domain decisions up to `orchestrator`.
- **Comms rule:** `orchestrator` and `domain-expert`s may cross-channel each other (mesh at tier 2), but only the owning `domain-expert` talks to its leaf subagents (strict tree at tier 3).

---

## Settled Design Decisions on Tradeoffs & Gaps

1. **Context rot:** Keep long-lived flow state in context and rely on compaction. Prompt each tier to maintain structured docs/artifacts naturally as it goes, without rigid binding of artifacts to agents. Maintain a lightweight **registry** only for identity, routing, and minimal internal state (`name`, `role`, `domain`, `parent`, `conversation_id`, `model`, `workspace`, `purpose`, `status`).
2. **Cross-channel visibility & blind spots:** Enforce **auto up-reporting** at every child→parent link — primarily on cascade completion (via `--wait` synchronously, or an async watcher sending `agent-ctl send --conversation <parent_id> --system`), plus optional scheduled heartbeat for long-running work.
3. **Merge conflicts:** Low risk by design — domains are mostly isolated and parallel work is rare/small. Supervisor/orchestrator watches for overlaps; no heavy locking/worktree machinery required by default.
4. **Role drift:** Prompt `supervisor` and `domain-expert` to operate mostly read-only (exception: trivial single-file edit). No rigid tool restriction required unless drift shows up in practice.
5. **Handoff contracts:** Light hints/structure only (`goal`, `refs`, `constraints` when non-obvious). Let modern models choose the appropriate depth rather than enforcing prescriptive templates.
6. **Adversarial review isolation:** Use a fresh `agent-ctl new` conversation pinned to a different model (`claude-opus-5-5-high`) so the reviewer does not inherit the author's reasoning chain.
7. **Plugin + Python MCP server:** Package custom agents, skill(s), and a thin Python stdio MCP server wrapping `agent-ctl` + registry state inside this repo so it is easy to inspect, iterate on, and symlink into `~/.gemini/config/plugins/agent-mesh`.
   - Marketplace check was done (`Boost` and `Elephant-Goldfish Model` exist conceptually, user chose to skip existing plugins and build `agent-mesh`).

---

## Suggested Implementation Plan (to revisit in next session)

1. **Define plugin agent specs** in `agents/`:
   - `orchestrator.md`, `supervisor.md`, `domain-expert.md`, `research.md`, `impl.md`, `review.md`
2. **Build Python MCP server** in `src/agent_mesh/`:
   - `registry.py`: JSON (or SQLite) registry storing persistent & active task agents, parent links, pinned models, purposes, statuses.
   - `ctl.py`: Thin subprocess wrapper around `agent-ctl` (`new`, `send`, `watch`, `rename`, `archive`, `models`, `agents`, `call`).
   - `server.py`: Stdio MCP server exposing concise tools (e.g., `spawn`, `ask`, `review`, `list_agents`, `status`, `close`, `report`).
   - Background/async completion up-reporting helper (watch child cascade → post `--system` report to parent).
3. **Add `mcp_config.json` and `skills/agent-mesh/SKILL.md`:**
   - Explain when to use `supervisor` vs `domain-mesh`, naming conventions, read-only default for supervisors/experts, and up-reporting expectations.
4. **Wire into Antigravity & `agy-config`:**
   - Symlink `~/git/agent-mesh` into `~/.gemini/config/plugins/agent-mesh` (or register as appropriate).
   - Commit & push the pending `~/git/agent-ctl` patch once verified/reviewed.

---

## Open Decisions to Confirm

- Exact default model mapping per role (tentative: `review` → `claude-opus-5-5-high`; `orchestrator` / `domain-expert` / `supervisor` → TBD; `research` / `impl` → `gemini-helium-medium` or native subagents).
- Registry location: global (`~/.gemini/config/agent-mesh/registry.json`), per-workspace (`.agents/agent-mesh.json`), or both (global default with optional workspace scoping).
- MCP dependency choice: lightweight `mcp` SDK via `uv` vs minimal zero-dep JSON-RPC stdio loop.
- Whether to also expose a tiny CLI entry point (`agent-mesh`) sharing the same Python module for manual inspection/debugging.
- Whether to patch `agent-ctl send` to preserve the conversation's previous model when `--model` is omitted.

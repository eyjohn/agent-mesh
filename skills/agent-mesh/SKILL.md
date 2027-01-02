---
name: agent-mesh
description: Orchestrate multi-agent workflows (2-tier supervisor or 3-tier domain-mesh) with workspace-local `.agent-mesh/` registry, model pinning (including Opus adversarial review), and blocking interruptible turns via the `agent-mesh` CLI.
---

# `agent-mesh`

Use `agent-mesh` to run structured multi-agent workflows backed by `agent-ctl`.
State lives per workspace in `.agent-mesh/` (gitignored), indexed by `conversation_id` (short unique prefixes accepted). Caller identity is auto-detected from `ANTIGRAVITY_CONVERSATION_ID`.

## Patterns & Roles

- **2-tier (`supervisor`):** persistent `supervisor` → task-bound `research`, `build`, `review`.
- **3-tier (`domain-mesh`):** persistent `orchestrator` ↔ peer-mesh `domain-expert`s → strict-tree leaves (`research`, `build`, `review`).
- **Default models:** `supervisor`/`domain-expert` → `gemini-4-neon-medium`; `orchestrator`/`research`/`build` → `gemini-helium-medium`; `review` → `claude-opus-5-5-medium`.

## Commands

`spawn` and child/peer `send` **wait by default** until the turn completes — presenting all explicit assistant content output together when finished (no tool chatter, no incremental mid-turn wakes; `SIGINT`/`SIGTERM` cancels cleanly). Run multiple `spawn`/`send` calls in parallel or backgrounded via `run_command` for async workflows. Use `--detach` on `send` sparingly for fire-and-forget when no response is needed.

```bash
# Spawn worker (blocks until turn finishes; auto-records caller as root on first spawn)
agent-mesh spawn research "Inspect token refresh and cite files"
agent-mesh spawn build --title "Fix refresh race" "Apply plan in ..."
agent-mesh spawn review "Critique diff and assumptions"        # isolated Opus review
agent-mesh spawn domain-expert --title "Auth" "Own auth flow"  # 3-tier expert

# Cross-agent messaging (unified `send` — defaults to `--system` agent messages)
agent-mesh send <conv_id> "Also check mobile token expiry"     # parent->child or peer->peer (waits by default; --detach for fire-and-forget)
agent-mesh send parent "Found race in refresh.py"              # child->parent (non-blocking up-report)

# Inspect, control & lifecycle
agent-mesh status [conv_id]        # tree + live hub sync (--all incl. archived)
agent-mesh wait <conv_id>          # wait on a previously --detach'd run (SIGINT cancels)
agent-mesh stop <conv_id> [--tree] # cancel active run, keep resumable
agent-mesh close <conv_id> [--tree]# stop + archive convo
```

Prompts accept literal text, `-` (stdin), or `@path`. All commands support `--json`.
Useful flags on `spawn`/`send`: `--model <id>` (on `send`, switches target's model via user turn & updates registry), `--title <t>`, `--workspace <dir>`, `--timeout <sec>`, `--attach <path>`, `--detach` / `--user` (on `send`).

## Rules

- **Auto-root & retitling:** if no active root (`orchestrator`/`supervisor`) exists in `.agent-mesh/`, the first `spawn` of a child auto-registers the calling conversation as root (`orchestrator` for `domain-expert`, else `supervisor`) and retitles it with `[orch]` / `[super]`. If an active root already exists, unregistered callers cannot auto-register a second root (spawn from the active root or pass `--parent` / `--force`). Spawning `orchestrator`/`supervisor` directly creates a standalone root (`parent=None`).
- **Comms:** `domain-expert`s may `send` to peers; only a leaf's `parent` may `send` to it; children use `send parent` for non-blocking `--system` updates.
- **Soft non-mutating:** non-`build` roles avoid persisting/committing repo edits; temporary setup/config or scratch checks to validate findings are fine.
- **Artifacts:** persistent roles (`orchestrator`, `supervisor`, `domain-expert`) maintain concise docs/artifacts as decisions evolve; `.agent-mesh/` tracks identity/state only.
- **State hygiene:** ensure `.agent-mesh/` is listed in `.gitignore` in git repos (local conversation state is per-host/user, not shared).
- **Cleanup:** `close` finished task-bound convos (use `--tree` on a `domain-expert` to close its leaves too).
- **Quota expiry:** pre-flight and runtime quota exhaustion auto-cancel the run and exit `3` with model + reset time. On quota hit (or low quota), ask the user whether to explicitly switch to a different model on the next `agent-mesh send <conv_id> --model <model>` (preserves conversation context) or wait for reset.

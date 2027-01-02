from __future__ import annotations

import io
import json
import os
import signal
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agent_mesh.cli import run_cli
from agent_mesh.config import DEFAULT_MODELS, MeshConfig, ensure_state_dir, resolve_state_dir
from agent_mesh.core import (
    CommsPolicyError,
    MeshService,
    QuotaExhaustedError,
    ValidationError,
)
from agent_mesh.ctl import AgentCtl, CtlResult, ModelInfo, is_quota_error
from agent_mesh.registry import AgentRecord, Registry, utc_now_iso


class FakeCtl(AgentCtl):
    """In-memory mock of AgentCtl recording all calls."""

    def __init__(self) -> None:
        super().__init__(binary="agent-ctl")
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._seq = 0
        self.models: list[ModelInfo] = [
            ModelInfo(
                id="gemini-4-neon-medium",
                label="Gemini 4 Neon Medium",
                model_enum="MODEL_NEON_MED",
                remaining_fraction=0.9,
            ),
            ModelInfo(
                id="gemini-helium-medium",
                label="Gemini Helium Medium",
                model_enum="MODEL_HELIUM_MED",
                remaining_fraction=0.85,
            ),
            ModelInfo(
                id="claude-opus-5-5-medium",
                label="Claude Opus 5.5 Medium",
                model_enum="MODEL_PLACEHOLDER_M401",
                remaining_fraction=0.75,
                reset_time="2027-01-01T05:00:00Z",
            ),
        ]
        self.conversations: list[dict[str, Any]] = []
        self.next_new_result: CtlResult | None = None
        self.next_send_result: CtlResult | None = None
        self.on_new_midflight: Callable[[str], None] | None = None
        self.on_send_midflight: Callable[[str], None] | None = None

    def _next_conv(self) -> str:
        self._seq += 1
        return f"c{self._seq:04d}-aaaa-bbbb"

    def new_conversation(
        self,
        workspace: str,
        *,
        model: str | None = None,
        agent: str | None = None,
        title: str | None = None,
        prompt: str | None = None,
        attach: Any = (),
        wait: bool = False,
        timeout: float | None = None,
        cancel_on_interrupt: bool = False,
        on_conv_id: Callable[[str], None] | None = None,
    ) -> CtlResult:
        self.calls.append(
            (
                "new_conversation",
                {
                    "workspace": workspace,
                    "model": model,
                    "agent": agent,
                    "title": title,
                    "prompt": prompt,
                    "attach": list(attach),
                    "wait": wait,
                    "timeout": timeout,
                    "cancel_on_interrupt": cancel_on_interrupt,
                },
            )
        )
        if self.next_new_result is not None:
            res = self.next_new_result
            self.next_new_result = None
            if on_conv_id is not None and res.conversation_id:
                on_conv_id(res.conversation_id)
            return res
        cid = self._next_conv()
        if on_conv_id is not None:
            on_conv_id(cid)
        if self.on_new_midflight is not None:
            self.on_new_midflight(cid)
        return CtlResult(
            conversation_id=cid,
            text="done" if wait else "",
            exit_code=0,
            raw={"type": "created", "conversation_id": cid},
        )

    def send_message(
        self,
        conversation_id: str,
        prompt: str,
        *,
        model: str | None = None,
        agent: str | None = None,
        attach: Any = (),
        wait: bool = False,
        timeout: float | None = None,
        cancel_on_interrupt: bool = False,
        on_conv_id: Callable[[str], None] | None = None,
    ) -> CtlResult:
        self.calls.append(
            (
                "send_message",
                {
                    "conversation_id": conversation_id,
                    "prompt": prompt,
                    "model": model,
                    "agent": agent,
                    "attach": list(attach),
                    "wait": wait,
                    "timeout": timeout,
                    "cancel_on_interrupt": cancel_on_interrupt,
                },
            )
        )
        if on_conv_id is not None:
            on_conv_id(conversation_id)
        if self.on_send_midflight is not None:
            self.on_send_midflight(conversation_id)
        if self.next_send_result is not None:
            res = self.next_send_result
            self.next_send_result = None
            return res
        return CtlResult(
            conversation_id=conversation_id,
            text="reply" if wait else "",
            exit_code=0,
            raw={"type": "sent", "conversation_id": conversation_id},
        )

    def send_system(
        self,
        conversation_id: str,
        prompt: str,
        *,
        sender: str = "agent-mesh",
        title: str | None = None,
        wait: bool = False,
        timeout: float | None = None,
        cancel_on_interrupt: bool = False,
        on_conv_id: Callable[[str], None] | None = None,
    ) -> CtlResult:
        self.calls.append(
            (
                "send_system",
                {
                    "conversation_id": conversation_id,
                    "prompt": prompt,
                    "sender": sender,
                    "title": title,
                    "wait": wait,
                    "timeout": timeout,
                    "cancel_on_interrupt": cancel_on_interrupt,
                },
            )
        )
        if wait:
            if on_conv_id is not None:
                on_conv_id(conversation_id)
            if self.on_send_midflight is not None:
                self.on_send_midflight(conversation_id)
            if self.next_send_result is not None:
                res = self.next_send_result
                self.next_send_result = None
                return res
            return CtlResult(
                conversation_id=conversation_id, text="sys wait reply", exit_code=0, raw=[]
            )
        return CtlResult(
            conversation_id=conversation_id,
            text="",
            exit_code=0,
            raw={"type": "sent", "conversation_id": conversation_id},
        )

    def watch(
        self,
        conversation_id: str,
        *,
        timeout: float | None = None,
        cancel_on_interrupt: bool = True,
    ) -> CtlResult:
        self.calls.append(
            (
                "watch",
                {
                    "conversation_id": conversation_id,
                    "timeout": timeout,
                    "cancel_on_interrupt": cancel_on_interrupt,
                },
            )
        )
        return CtlResult(conversation_id=conversation_id, text="waited ok", exit_code=0, raw=[])

    def list_conversations(
        self,
        *,
        workspace: str | None = None,
        all_workspaces: bool = False,
        include_archived: bool = False,
        archived_only: bool = False,
        running_only: bool = False,
        limit: int = 0,
    ) -> list[dict[str, Any]]:
        self.calls.append(
            (
                "list_conversations",
                {
                    "workspace": workspace,
                    "all_workspaces": all_workspaces,
                    "include_archived": include_archived,
                    "limit": limit,
                },
            )
        )
        return list(self.conversations)

    def archive(self, conversation_id: str) -> CtlResult:
        self.calls.append(("archive", {"conversation_id": conversation_id}))
        return CtlResult(conversation_id=conversation_id, text="", exit_code=0, raw={})

    def cancel(self, conversation_id: str, *, tree: bool = False) -> CtlResult:
        self.calls.append(("cancel", {"conversation_id": conversation_id, "tree": tree}))
        return CtlResult(conversation_id=conversation_id, text="", exit_code=0, raw={})

    def rename(self, conversation_id: str, title: str) -> CtlResult:
        self.calls.append(("rename", {"conversation_id": conversation_id, "title": title}))
        return CtlResult(conversation_id=conversation_id, text="", exit_code=0, raw={})

    def get_models(self) -> list[ModelInfo]:
        return list(self.models)


def _make_service(tmp_path: Path) -> tuple[MeshConfig, Registry, FakeCtl, MeshService]:
    state_dir = tmp_path / ".agent-mesh"
    state_dir.mkdir(parents=True, exist_ok=True)
    cfg = MeshConfig(state_dir=state_dir)
    reg = Registry(state_dir)
    ctl = FakeCtl()
    svc = MeshService(cfg, reg, ctl)
    return cfg, reg, ctl, svc


def test_state_dir_discovery_layering_and_gitignore_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("AGENT_MESH_STATE", raising=False)
    ws = tmp_path / "repo"
    sub = ws / "packages" / "auth"
    sub.mkdir(parents=True)

    # No existing .agent-mesh -> defaults to <cwd>/.agent-mesh
    assert resolve_state_dir(sub) == (sub / ".agent-mesh").resolve()

    # Existing ancestor .agent-mesh -> discovered from nested cwd
    ws_state = ws / ".agent-mesh"
    ws_state.mkdir()
    assert resolve_state_dir(sub) == ws_state.resolve()

    # Global + local config layering (legacy default_heartbeat_sec ignored if present)
    global_cfg = tmp_path / "global-config.json"
    global_cfg.write_text(
        json.dumps(
            {
                "models": {
                    "research": "gemini-4-neon-low",
                    "review": "claude-opus-5-5-medium",
                },
                "default_heartbeat_sec": 30,
                "agent_ctl_bin": "/usr/local/bin/agent-ctl",
            }
        ),
        encoding="utf-8",
    )
    (ws_state / "config.json").write_text(
        json.dumps(
            {
                "models": {"review": "claude-opus-5-5-high"},
                "hub_config": "~/.gemini/antigravity/daemon/hub_1.json",
            }
        ),
        encoding="utf-8",
    )
    cfg = MeshConfig.load(cwd=sub, global_config_path=global_cfg)
    assert cfg.state_dir == ws_state.resolve()
    assert cfg.model_for("research") == "gemini-4-neon-low"
    assert cfg.model_for("review") == "claude-opus-5-5-high"
    assert cfg.model_for("build") == DEFAULT_MODELS["build"]
    assert not hasattr(cfg, "default_heartbeat_sec")
    assert cfg.agent_ctl_bin == "/usr/local/bin/agent-ctl"
    assert cfg.hub_config == "~/.gemini/antigravity/daemon/hub_1.json"

    # AGENT_MESH_STATE env override
    override_dir = tmp_path / "env-state"
    monkeypatch.setenv("AGENT_MESH_STATE", str(override_dir))
    assert resolve_state_dir(sub) == override_dir

    # ensure_state_dir creates quietly (gitignore guidance lives in SKILL.md)
    new_state = tmp_path / "fresh" / ".agent-mesh"
    assert ensure_state_dir(new_state) is True
    assert ensure_state_dir(new_state) is False
    assert capsys.readouterr().err == ""


def test_registry_prefix_resolution_ambiguity_legacy_keys_and_tree(tmp_path: Path) -> None:
    reg = Registry(tmp_path / ".agent-mesh")
    now = utc_now_iso()

    # Tolerate legacy extra keys like watcher_pid in AgentRecord.from_dict
    legacy = AgentRecord.from_dict(
        {
            "conversation_id": "legacy-0001",
            "role": "research",
            "parent": None,
            "model": "gemini-helium-medium",
            "workspace": str(tmp_path),
            "title": "Legacy",
            "status": "idle",
            "watcher_pid": 99999,
            "extra_field": "ignored",
            "created_at": now,
            "updated_at": now,
        }
    )
    assert legacy.conversation_id == "legacy-0001"
    assert not hasattr(legacy, "watcher_pid")

    records = [
        AgentRecord(
            conversation_id="abcd1111-root",
            role="orchestrator",
            parent=None,
            model="",
            workspace=str(tmp_path),
            title="",
            status="running",
            created_at=now,
            updated_at=now,
        ),
        AgentRecord(
            conversation_id="abcd2222-expert",
            role="domain-expert",
            parent="abcd1111-root",
            model="gemini-4-neon-medium",
            workspace=str(tmp_path),
            title="[expert] Auth",
            status="idle",
            created_at=now,
            updated_at=now,
        ),
        AgentRecord(
            conversation_id="efgh3333-leaf",
            role="build",
            parent="abcd2222-expert",
            model="gemini-helium-medium",
            workspace=str(tmp_path),
            title="[build] Fix",
            status="idle",
            created_at=now,
            updated_at=now,
        ),
        AgentRecord(
            conversation_id="abcd9999-arch",
            role="review",
            parent="abcd1111-root",
            model="claude-opus-5-5-high",
            workspace=str(tmp_path),
            title="[review] Old",
            status="archived",
            created_at=now,
            updated_at=now,
        ),
    ]
    with reg.transaction() as view:
        for r in records:
            view.add(r)

    # Exact & unique prefix
    assert reg.resolve("abcd1111-root").conversation_id == "abcd1111-root"
    assert reg.resolve("efgh").conversation_id == "efgh3333-leaf"
    assert reg.resolve("abcd2").conversation_id == "abcd2222-expert"

    # Ambiguous prefix
    with pytest.raises(ValidationError, match="Ambiguous"):
        reg.resolve("abcd")

    # Missing or archived-when-excluded
    with pytest.raises(ValidationError, match="not found"):
        reg.resolve("zzzz")
    with pytest.raises(ValidationError, match="not found"):
        reg.resolve("abcd9999", include_archived=False)
    assert reg.resolve("abcd9999", include_archived=True).status == "archived"

    # Post-order descendants (leaf before parent)
    desc = reg.descendants_of("abcd1111-root", include_archived=False)
    assert [d.conversation_id for d in desc] == ["efgh3333-leaf", "abcd2222-expert"]


def test_spawn_blocking_midflight_persistence_and_topology(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, reg, ctl, svc = _make_service(tmp_path)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "root-sup-1234")

    midflight_seen: list[tuple[str, str]] = []

    def check_midflight(cid: str) -> None:
        mid_rec = reg.resolve(cid)
        mid_root = reg.resolve("root-sup-1234")
        midflight_seen.append((mid_rec.status, mid_root.role))

    ctl.on_new_midflight = check_midflight

    long_prompt = "Line one exceeds sixty characters in length so it gets truncated neatly\nLine two"
    res = svc.spawn("research", long_prompt)
    child_cid = res["agent"]["conversation_id"]
    assert res["status"] == "idle"
    assert res["exit_code"] == 0
    assert res["text"] == "done"

    # Mid-flight on_conv_id persisted running record + auto_root_rec BEFORE stream finished
    assert midflight_seen == [("running", "supervisor")]
    assert reg.resolve(child_cid).status == "idle"

    # Auto-registered root caller as supervisor and retitled with [super]
    root_rec = reg.resolve("root-sup-1234")
    assert root_rec.role == "supervisor"
    assert root_rec.parent is None
    assert root_rec.model == ""
    assert root_rec.title == "[super]"
    assert root_rec.status == "running"
    assert ("rename", {"conversation_id": "root-sup-1234", "title": "[super]"}) in ctl.calls

    # Always blocks with cancel_on_interrupt=True, minimal <mesh_context> and title
    new_calls = [c for c in ctl.calls if c[0] == "new_conversation"]
    _, kwargs = new_calls[0]
    assert kwargs["wait"] is True
    assert kwargs["cancel_on_interrupt"] is True
    assert kwargs["agent"] == "research"
    assert kwargs["model"] == DEFAULT_MODELS["research"]
    assert kwargs["title"].startswith("[research] ")
    assert len(kwargs["title"].split("] ", 1)[1]) <= 60
    assert kwargs["prompt"].startswith(
        "<mesh_context>\nrole: research\nparent: root-sup-1234\n</mesh_context>\n\n"
    )

    # Leaf cannot spawn without --force
    with pytest.raises(CommsPolicyError):
        svc.spawn("build", "hack", parent=child_cid[:8])
    ctl.on_new_midflight = None
    res_forced = svc.spawn("build", "forced child", parent=child_cid[:8], force=True)
    assert res_forced["status"] == "idle"
    assert ctl.calls[-1][1]["wait"] is True
    assert ctl.calls[-1][1]["cancel_on_interrupt"] is True

    # Unregistered caller cannot auto-register a second root while an active root exists
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "root-orch-9999")
    with pytest.raises(ValidationError):
        svc.spawn("domain-expert", "Own auth domain", title="Auth")

    # Closing existing root allows a fresh caller to auto-register as orchestrator (retitling hub title)
    svc.close("root-sup-1234", tree=True)
    ctl.conversations = [{"conversation_id": "root-orch-9999", "title": "My Project"}]
    svc.spawn("domain-expert", "Own auth domain", title="Auth")
    orch_rec = reg.resolve("root-orch-9999")
    assert orch_rec.role == "orchestrator"
    assert orch_rec.title == "[orch] My Project"
    assert ("rename", {"conversation_id": "root-orch-9999", "title": "[orch] My Project"}) in ctl.calls
    assert ctl.calls[-1][1]["title"] == "[expert] Auth"
    assert ctl.calls[-1][1]["model"] == DEFAULT_MODELS["domain-expert"]

    # Spawning root role (orchestrator) from unregistered launcher does NOT create phantom supervisor
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "launcher-conv-0000")
    orch_spawn = svc.spawn("orchestrator", "Coordinate", title="Orchestrator")
    assert ctl.calls[-1][1]["title"] == "[orch] Orchestrator"
    assert ctl.calls[-1][1]["model"] == "gemini-helium-medium"
    assert orch_spawn["agent"]["parent"] is None
    assert reg.get("launcher-conv-0000") is None


def test_send_child_to_parent_nonblocking_vs_parent_to_child_and_peer_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, reg, ctl, svc = _make_service(tmp_path)

    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "orch-0001")
    auth_exp = svc.spawn("domain-expert", "Own auth", title="Auth")["agent"]["conversation_id"]
    pay_exp = svc.spawn("domain-expert", "Own pay", title="Pay")["agent"]["conversation_id"]
    auth_leaf = svc.spawn("research", "Map auth", parent=auth_exp)["agent"]["conversation_id"]

    # 1. Child -> Parent via target='parent' -> non-blocking --system (wait=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", auth_leaf)
    r_up1 = svc.send("parent", "Found token race")
    assert r_up1 == {"mode": "system", "from": auth_leaf, "to": auth_exp}
    sys_name, sys_kw = ctl.calls[-1]
    assert sys_name == "send_system"
    assert sys_kw["wait"] is False
    assert sys_kw["conversation_id"] == auth_exp
    assert sys_kw["sender"] == f"research:{auth_leaf[:8]}"

    # 2. Child -> Parent via explicit parent conv_id (or prefix) -> non-blocking --system
    r_up2 = svc.send(auth_exp[:8], "Second update")
    assert r_up2 == {"mode": "system", "from": auth_leaf, "to": auth_exp}
    assert ctl.calls[-1][0] == "send_system"
    assert ctl.calls[-1][1]["wait"] is False

    # 3. Peer domain-expert <-> domain-expert allowed, defaults to blocking --system
    midflight_statuses: list[str] = []
    ctl.on_send_midflight = lambda cid: midflight_statuses.append(reg.resolve(cid).status)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", pay_exp)
    r_peer = svc.send(auth_exp[:8], "Share JWT schema")
    assert r_peer["mode"] == "system"
    assert r_peer["status"] == "idle"
    assert r_peer["text"] == "sys wait reply"
    assert midflight_statuses == ["running"]
    assert ctl.calls[-1][0] == "send_system"
    assert ctl.calls[-1][1]["wait"] is True
    assert ctl.calls[-1][1]["cancel_on_interrupt"] is True
    assert ctl.calls[-1][1]["sender"] == f"domain-expert:{pay_exp[:8]}"

    # 4. Cross-domain leaf rejection (peer expert & orchestrator cannot call auth_leaf)
    with pytest.raises(CommsPolicyError):
        svc.send(auth_leaf, "Steal leaf", from_conv=pay_exp)
    with pytest.raises(CommsPolicyError):
        svc.send(auth_leaf, "Bypass expert", from_conv="orch-0001")

    # --force bypasses leaf topology check
    svc.send(auth_leaf, "Forced call", from_conv="orch-0001", force=True)

    # 5. Owning parent -> leaf defaults to blocking --system with cancel_on_interrupt
    midflight_statuses.clear()
    r_child = svc.send(auth_leaf[:8], "Follow up", from_conv=auth_exp)
    assert r_child["mode"] == "system"
    assert r_child["status"] == "idle"
    assert midflight_statuses == ["running"]
    assert ctl.calls[-1][0] == "send_system"
    assert ctl.calls[-1][1]["wait"] is True
    assert ctl.calls[-1][1]["cancel_on_interrupt"] is True
    assert reg.resolve(auth_leaf).status == "idle"

    # 6. Explicit user=True falls back to blocking send_message preserving pinned model
    midflight_statuses.clear()
    r_user = svc.send(auth_leaf[:8], "User turn", from_conv=auth_exp, user=True)
    assert r_user["mode"] == "user"
    assert r_user["status"] == "idle"
    assert midflight_statuses == ["running"]
    assert ctl.calls[-1][0] == "send_message"
    assert ctl.calls[-1][1]["wait"] is True
    assert ctl.calls[-1][1]["cancel_on_interrupt"] is True
    assert ctl.calls[-1][1]["model"] == DEFAULT_MODELS["research"]

    # 7. Explicit detach=True fires non-blocking send_system without waiting; wait() attaches later
    r_det = svc.send(auth_leaf[:8], "Fire and forget", from_conv=auth_exp, detach=True)
    assert r_det["mode"] == "system"
    assert r_det["detached"] is True
    assert r_det["agent"]["status"] == "running"
    assert ctl.calls[-1][0] == "send_system"
    assert ctl.calls[-1][1]["wait"] is False
    assert reg.resolve(auth_leaf).status == "running"

    r_wait = svc.wait(auth_leaf[:8], timeout=30)
    assert r_wait["status"] == "idle"
    assert r_wait["text"] == "waited ok"
    assert ctl.calls[-1][0] == "watch"
    assert ctl.calls[-1][1]["cancel_on_interrupt"] is True
    assert reg.resolve(auth_leaf).status == "idle"

    # 8. --model on send switches model via user turn and updates registry
    r_sw = svc.send(
        auth_leaf[:8],
        "Switch to Pro",
        from_conv=auth_exp,
        model="gemini-4-neon-medium",
    )
    assert r_sw["mode"] == "user"
    assert r_sw["agent"]["model"] == "gemini-4-neon-medium"
    assert ctl.calls[-1][0] == "send_message"
    assert ctl.calls[-1][1]["model"] == "gemini-4-neon-medium"
    assert reg.resolve(auth_leaf).model == "gemini-4-neon-medium"


def test_stop_tree_close_tree_and_status_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cfg, reg, ctl, svc = _make_service(tmp_path)

    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "orch-tree-1")
    exp = svc.spawn("domain-expert", "Own domain")["agent"]["conversation_id"]
    leaf = svc.spawn("build", "Implement fix", parent=exp)["agent"]["conversation_id"]

    # stop --tree cancels with tree=True and marks paused
    stopped = svc.stop(exp[:8], tree=True)
    assert {r["conversation_id"] for r in stopped["stopped"]} == {leaf, exp}
    cancel_calls = [c[1] for c in ctl.calls if c[0] == "cancel"]
    assert all(c["tree"] is True for c in cancel_calls)
    assert reg.resolve(leaf).status == "paused"
    assert reg.resolve(exp).status == "paused"

    # status sync reconciles with ctl.list_conversations and has no watcher_alive field
    ctl.conversations = [
        {
            "conversation_id": exp,
            "status": "RUNNING",
            "is_running": True,
            "is_archived": False,
            "step_count": 4,
        },
        {
            "conversation_id": leaf,
            "status": "IDLE",
            "is_running": False,
            "is_archived": False,
            "step_count": 2,
        },
    ]
    rows = svc.status(sync=True)
    by_id = {r["conversation_id"]: r for r in rows}
    assert "watcher_alive" not in by_id[exp]
    assert by_id[exp]["status"] == "running"
    assert by_id[exp]["step_count"] == 4

    # close --tree closes post-order (leaf first, then exp)
    closed = svc.close(exp, tree=True)
    assert [r["conversation_id"] for r in closed["closed"]] == [leaf, exp]
    archive_order = [c[1]["conversation_id"] for c in ctl.calls if c[0] == "archive"]
    assert archive_order == [leaf, exp]
    assert reg.resolve(leaf).status == "archived"
    assert reg.resolve(exp).status == "archived"
    assert len(svc.status(include_archived=False, sync=False)) == 1  # only root orch-tree-1


def test_ctl_stream_no_tools_on_conv_id_sigint_and_sigterm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert hasattr(AgentCtl, "watch")

    # 1. Verify --no-tools & --cancel-on-interrupt on all streaming calls + line-by-line on_conv_id
    class StreamProc:
        def __init__(self, lines: list[str], stderr_text: str = "") -> None:
            self._lines = list(lines)
            self._idx = 0
            self.stderr = io.StringIO(stderr_text)
            self.returncode = 0
            self.stdout = self

        def readline(self) -> str:
            if self._idx < len(self._lines):
                line = self._lines[self._idx]
                self._idx += 1
                return line
            return ""

        def __iter__(self) -> StreamProc:
            return self

        def __next__(self) -> str:
            line = self.readline()
            if not line:
                raise StopIteration
            return line

        def close(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return self.returncode

        def poll(self) -> int:
            return self.returncode

    recorded_cmds: list[list[str]] = []
    callback_events: list[str] = []

    def fake_popen_stream(cmd: list[str], **_kw: Any) -> StreamProc:
        recorded_cmds.append(cmd)
        return StreamProc(
            [
                json.dumps({"type": "created", "conversation_id": "c-stream-1"}) + "\n",
                json.dumps({"type": "message", "delta": "hello "}) + "\n",
                json.dumps({"type": "message", "delta": "world"}) + "\n",
            ],
            stderr_text="debug stderr\n",
        )

    monkeypatch.setattr(subprocess, "Popen", fake_popen_stream)
    ctl = AgentCtl()

    r_new = ctl.new_conversation(
        "/ws",
        prompt="hi",
        wait=True,
        on_conv_id=lambda cid: callback_events.append(f"new:{cid}"),
    )
    assert "--no-tools" in recorded_cmds[-1]
    assert "--cancel-on-interrupt" in recorded_cmds[-1]
    assert "--wait" in recorded_cmds[-1]
    assert r_new.conversation_id == "c-stream-1"
    assert r_new.text == "hello world"

    r_send = ctl.send_message(
        "c-stream-1",
        "msg",
        wait=True,
        on_conv_id=lambda cid: callback_events.append(f"msg:{cid}"),
    )
    assert "--no-tools" in recorded_cmds[-1]
    assert "--cancel-on-interrupt" in recorded_cmds[-1]
    assert r_send.text == "hello world"

    r_sys = ctl.send_system(
        "c-stream-1",
        "sys",
        wait=True,
        on_conv_id=lambda cid: callback_events.append(f"sys:{cid}"),
    )
    assert "--no-tools" in recorded_cmds[-1]
    assert "--cancel-on-interrupt" in recorded_cmds[-1]
    assert r_sys.text == "hello world"
    assert callback_events == ["new:c-stream-1", "msg:c-stream-1", "sys:c-stream-1"]

    # 2. Verify SIGINT forwards signal.SIGINT to proc, kills if stuck, and ensures cancel
    cancelled_ids: list[str] = []
    monkeypatch.setattr(
        ctl,
        "cancel",
        lambda cid: (
            cancelled_ids.append(cid) or CtlResult(conversation_id=cid, text="", exit_code=0, raw={})
        ),
    )

    class InterruptProc:
        def __init__(self, *, hang_on_sigint: bool = False, trigger_sigterm: bool = False) -> None:
            self._hang = hang_on_sigint
            self._trigger_sigterm = trigger_sigterm
            self._step = 0
            self.stderr = io.StringIO("warn\n")
            self.stdout = self
            self.signals: list[int] = []
            self.killed = False
            self._done = False

        def poll(self) -> int | None:
            return 130 if self._done else None

        def send_signal(self, sig: int) -> None:
            self.signals.append(sig)
            if not self._hang:
                self._done = True

        def kill(self) -> None:
            self.killed = True
            self._done = True

        def wait(self, timeout: float | None = None) -> int:
            if self._hang and not self.killed:
                raise subprocess.TimeoutExpired(cmd="agent-ctl", timeout=timeout or 1.0)
            self._done = True
            return 130

        def readline(self) -> str:
            self._step += 1
            if self._step == 1:
                return json.dumps({"type": "created", "conversation_id": "c-int"}) + "\n"
            if self._trigger_sigterm:
                os.kill(os.getpid(), signal.SIGTERM)
                return ""
            raise KeyboardInterrupt()

        def __iter__(self) -> InterruptProc:
            return self

        def __next__(self) -> str:
            raise StopIteration

        def close(self) -> None:
            pass

    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: InterruptProc(hang_on_sigint=True))
    on_ids: list[str] = []
    res_int = ctl.new_conversation("/ws", prompt="go", wait=True, on_conv_id=on_ids.append)
    assert on_ids == ["c-int"]
    assert res_int.exit_code == 130
    assert res_int.conversation_id == "c-int"
    assert cancelled_ids == ["c-int"]

    # 3. Verify SIGTERM triggers clean SIGINT forwarding + remote cancel + restores handler
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    term_proc = InterruptProc(hang_on_sigint=False, trigger_sigterm=True)
    monkeypatch.setattr(subprocess, "Popen", lambda *_a, **_kw: term_proc)
    cancelled_ids.clear()
    res_term = ctl.send_system("c-term", "ping", wait=True)
    assert res_term.exit_code == 130
    assert term_proc.signals == [signal.SIGINT]
    assert cancelled_ids == ["c-int"]  # conv_id from first NDJSON line
    assert signal.getsignal(signal.SIGTERM) is prev_sigterm


def test_quota_preflight_and_runtime_abort(tmp_path: Path) -> None:
    _cfg, reg, ctl, svc = _make_service(tmp_path)
    assert is_quota_error("HTTP 429 RESOURCE_EXHAUSTED: quota")

    # 1. Pre-flight abort when quota is 0.0%
    ctl.models = [
        ModelInfo(
            id="claude-opus-5-5-medium",
            label="Claude Opus 5.5 Medium",
            model_enum="MODEL_PLACEHOLDER_M401",
            remaining_fraction=0.0,
            reset_time="2027-01-01T06:00:00Z",
        )
    ]
    with pytest.raises(QuotaExhaustedError) as exc_info:
        svc.spawn("review", "review code", parent="c-sup")
    assert exc_info.value.model == "claude-opus-5-5-medium"
    assert exc_info.value.reset_at == "2027-01-01T06:00:00Z"
    assert not [c for c in ctl.calls if c[0] == "new_conversation"]

    # 2. Runtime spawn quota error aborts run and marks quota_exhausted
    ctl.models = [
        ModelInfo(
            id="claude-opus-5-5-medium",
            label="Claude Opus 5.5 Medium",
            model_enum="MODEL_PLACEHOLDER_M401",
            remaining_fraction=0.2,
            reset_time="2027-01-01T06:00:00Z",
        )
    ]
    ctl.next_new_result = CtlResult(
        conversation_id="conv-q-spawn",
        text="429 RESOURCE_EXHAUSTED: quota exceeded",
        exit_code=1,
        raw=[{"type": "error", "delta": "429 RESOURCE_EXHAUSTED: quota exceeded"}],
    )
    with pytest.raises(QuotaExhaustedError):
        svc.spawn("review", "review code", parent="c-sup")
    assert any(c[0] == "cancel" and c[1]["conversation_id"] == "conv-q-spawn" for c in ctl.calls)
    assert reg.resolve("conv-q-spawn").status == "quota_exhausted"

    # 3. Runtime send quota error marks target quota_exhausted
    ctl.calls.clear()
    with reg.transaction() as view:
        r = view.resolve("conv-q-spawn")
        r.status = "idle"
    ctl.next_send_result = CtlResult(
        conversation_id="conv-q-spawn",
        text="",
        exit_code=1,
        raw=[{"type": "error", "delta": "Error: out of credits / quota exhausted"}],
    )
    with pytest.raises(QuotaExhaustedError):
        svc.send("conv-q-spawn", "retry", from_conv="c-sup")
    assert reg.resolve("conv-q-spawn").status == "quota_exhausted"
    assert any(c[0] == "cancel" and c[1]["conversation_id"] == "conv-q-spawn" for c in ctl.calls)


def test_cli_json_all_five_verbs_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cfg, _reg, ctl, svc = _make_service(tmp_path)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "cli-root-0001")

    # --state-dir, watch, --wait, --heartbeat must NOT exist on CLI
    for bad_argv in (
        ["--state-dir", str(tmp_path), "status"],
        ["watch", "abc"],
        ["spawn", "research", "hi", "--wait"],
        ["spawn", "research", "hi", "--heartbeat", "10"],
        ["send", "abc", "hi", "--wait"],
        ["send", "abc", "hi", "--heartbeat", "10"],
    ):
        with pytest.raises(SystemExit):
            run_cli(bad_argv, service=svc)
        capsys.readouterr()

    # 1. spawn (with @file prompt & --json after subcommand)
    prompt_file = tmp_path / "task.txt"
    prompt_file.write_text("Inspect auth module", encoding="utf-8")
    assert run_cli(["spawn", "research", f"@{prompt_file}", "--json"], service=svc) == 0
    spawn_out = json.loads(capsys.readouterr().out)
    cid = spawn_out["agent"]["conversation_id"]
    assert spawn_out["agent"]["role"] == "research"
    assert spawn_out["status"] == "idle"
    assert spawn_out["text"] == "done"

    # Non-JSON spawn prints [conv] <id> to stderr and text to stdout, returns exit_code
    ctl.next_new_result = CtlResult(
        conversation_id="c9999-nonjson", text="paused here", exit_code=2, raw=[]
    )
    assert run_cli(["spawn", "research", "Non-json test"], service=svc) == 2
    cap = capsys.readouterr()
    assert "[conv] c9999-nonjson" in cap.err
    assert "paused here" in cap.out

    # 2. send (stdin '-' & --json before subcommand, defaults to blocking --system)
    monkeypatch.setattr("sys.stdin", io.StringIO("Follow-up from stdin"))
    assert run_cli(["--json", "send", cid[:6], "-"], service=svc) == 0
    send_out = json.loads(capsys.readouterr().out)
    assert send_out["mode"] == "system"
    assert send_out["agent"]["status"] == "idle"
    assert send_out["text"] == "sys wait reply"

    # Non-JSON send returns stream exit_code (e.g. 124 timeout)
    ctl.next_send_result = CtlResult(conversation_id=cid, text="timed out", exit_code=124, raw=[])
    assert run_cli(["send", cid[:6], "Timed", "--timeout", "5"], service=svc) == 124
    assert "timed out" in capsys.readouterr().out

    # Child -> parent non-JSON send prints Sent system update and exits 0
    assert run_cli(["send", "parent", "All done", "--from", cid], service=svc) == 0
    assert f"Sent system update {cid} -> cli-root-0001" in capsys.readouterr().out

    # 3. status
    assert run_cli(["status", cid[:6], "--json"], service=svc) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert len(status_out) == 1
    assert status_out[0]["conversation_id"] == cid
    assert "watcher_alive" not in status_out[0]

    # 4. stop
    assert run_cli(["stop", cid[:6], "--json"], service=svc) == 0
    stop_out = json.loads(capsys.readouterr().out)
    assert stop_out["stopped"][0]["status"] == "paused"

    # 5. close
    assert run_cli(["close", cid[:6], "--json"], service=svc) == 0
    close_out = json.loads(capsys.readouterr().out)
    assert close_out["closed"][0]["status"] == "archived"

    # Quota exhausted returns exit code 3 + JSON payload
    ctl.models = [
        ModelInfo(
            id="claude-opus-5-5-medium",
            label="Claude Opus 5.5 Medium",
            model_enum="MODEL_PLACEHOLDER_M401",
            remaining_fraction=0.0,
            reset_time="2027-01-01T08:00:00Z",
        )
    ]
    rc_quota = run_cli(["spawn", "review", "Check it", "--json"], service=svc)
    assert rc_quota == 3
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["error"] == "quota_exhausted"

    # ValidationError returns exit code 1
    assert run_cli(["send", "parent", "no parent", "--json"], service=svc) == 1
    capsys.readouterr()

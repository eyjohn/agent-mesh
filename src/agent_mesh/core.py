from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agent_mesh.config import LEAF_ROLES, PERSISTENT_ROLES, ROLE_LABELS, ROLES, MeshConfig
from agent_mesh.ctl import (
    AgentCtl,
    CtlError,
    CtlResult,
    extract_error_text,
    is_quota_error,
)
from agent_mesh.errors import (
    AgentNotFoundError,
    CommsPolicyError,
    MeshError,
    QuotaExhaustedError,
    ValidationError,
)
from agent_mesh.registry import AgentRecord, Registry, utc_now_iso

__all__ = [
    "AgentNotFoundError",
    "CommsPolicyError",
    "MeshError",
    "MeshService",
    "QuotaExhaustedError",
    "ValidationError",
]


def _short_summary(prompt: str) -> str:
    for line in prompt.splitlines():
        stripped = line.strip()
        if stripped:
            if len(stripped) > 60:
                return stripped[:57].rstrip() + "..."
            return stripped
    return ""


def _format_title(role: str, title: str | None, prompt: str) -> str:
    label = ROLE_LABELS.get(role, role)
    explicit = (title or "").strip()
    if explicit:
        return f"[{label}] {explicit}"
    summary = _short_summary(prompt)
    if summary:
        return f"[{label}] {summary}"
    return f"[{label}]"


def _build_mesh_context(role: str, parent_conv_id: str | None) -> str:
    lines = ["<mesh_context>", f"role: {role}"]
    if parent_conv_id:
        lines.append(f"parent: {parent_conv_id}")
    lines.append("</mesh_context>")
    return "\n".join(lines)


def _status_from_stream_rc(rc: int) -> str:
    if rc in (0, 130):
        return "idle"
    if rc == 2:
        return "paused"
    return "error"


def _is_not_running_error(exc: CtlError) -> bool:
    text = f"{exc} {exc.stderr}".lower()
    return "not running" in text or "no active" in text or "idle" in text


def _caller_id_from_env(explicit: str | None) -> str | None:
    if explicit is not None and explicit.strip():
        return explicit.strip()
    env_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    return env_cid or None


def detect_runtime_quota_exhaustion(
    ctl: AgentCtl,
    model: str,
    result: CtlResult | None,
    exc: CtlError | None,
) -> tuple[bool, str | None, str]:
    """Check whether wait failed due to model quota exhaustion."""
    err_text = ""
    has_error = exc is not None
    if exc is not None:
        err_text = f"{exc}\n{exc.stderr}\n{exc.stdout}".strip()
    elif result is not None:
        extracted = extract_error_text(result).strip()
        err_text = extracted or result.text.strip()
        if result.exit_code == 1 or bool(extracted):
            has_error = True

    if not has_error:
        return False, None, err_text

    quota_msg = is_quota_error(err_text)
    reset_at: str | None = None
    zero_quota = False
    try:
        models = ctl.get_models()
    except (CtlError, OSError):
        models = []

    for info in models:
        if info.matches(model):
            reset_at = info.reset_time
            if info.remaining_fraction is not None and info.remaining_fraction <= 0.0:
                zero_quota = True
            break

    if quota_msg or zero_quota:
        return True, reset_at, err_text
    return False, reset_at, err_text


class MeshService:
    """Pure service layer for agent-mesh orchestration (no stdout/sys.exit)."""

    def __init__(self, config: MeshConfig, registry: Registry, ctl: AgentCtl) -> None:
        self.config = config
        self.registry = registry
        self.ctl = ctl

    def _preflight_quota(self, model: str) -> None:
        try:
            models = self.ctl.get_models()
        except (CtlError, OSError):
            return
        if not models:
            return
        for info in models:
            if info.matches(model):
                if info.remaining_fraction is not None and info.remaining_fraction <= 0.0:
                    raise QuotaExhaustedError(
                        model=model,
                        reset_at=info.reset_time,
                        detail="remaining quota is 0.0%",
                    )
                return

    def _try_resolve_caller(self, caller_input: str | None) -> AgentRecord | None:
        if not caller_input:
            return None
        try:
            return self.registry.resolve(caller_input, include_archived=True)
        except ValidationError as exc:
            if "not found" in str(exc):
                return None
            raise

    def _handle_wait_outcome(
        self,
        *,
        conv_id: str,
        model: str,
        result: CtlResult | None,
        exc: CtlError | None,
    ) -> tuple[str, int, str]:
        quota_hit, reset_at, err_text = detect_runtime_quota_exhaustion(
            self.ctl, model, result, exc
        )
        if quota_hit:
            try:
                self.ctl.cancel(conv_id)
            except (CtlError, OSError):
                pass
            raise QuotaExhaustedError(model=model, reset_at=reset_at, detail=err_text)
        if exc is not None:
            raise exc
        assert result is not None
        status = _status_from_stream_rc(result.exit_code)
        text = result.text or extract_error_text(result)
        return status, result.exit_code, text

    def _cancel_best_effort(self, conversation_id: str, *, tree: bool = False) -> None:
        try:
            self.ctl.cancel(conversation_id, tree=tree)
        except CtlError as exc:
            if not _is_not_running_error(exc):
                raise

    def spawn(
        self,
        role: str,
        prompt: str = "",
        *,
        parent: str | None = None,
        model: str | None = None,
        title: str | None = None,
        workspace: str | None = None,
        attach: Sequence[str] = (),
        timeout: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if role not in ROLES:
            raise ValidationError(f"Invalid role {role!r}; expected one of {ROLES}")
        if not prompt.strip() and not attach:
            raise ValidationError("Prompt or attachment is required for spawn")

        is_root_role = role in ("orchestrator", "supervisor")
        explicit_parent = parent is not None and bool(parent.strip())
        caller_input = _caller_id_from_env(parent) if (explicit_parent or not is_root_role) else None
        caller_rec = self._try_resolve_caller(caller_input)
        auto_root_rec: AgentRecord | None = None
        parent_conv_id: str | None = None

        if caller_rec is not None:
            if caller_rec.status == "archived":
                raise ValidationError(
                    f"Caller conversation {caller_rec.conversation_id!r} is archived"
                )
            if caller_rec.role in LEAF_ROLES and not force:
                raise CommsPolicyError(
                    f"Leaf role {caller_rec.role!r} ({caller_rec.conversation_id}) "
                    "cannot spawn sub-agents without --force"
                )
            parent_conv_id = caller_rec.conversation_id
        elif caller_input is not None:
            existing_roots = [
                r
                for r in self.registry.list_agents(include_archived=False)
                if r.role in ("orchestrator", "supervisor")
            ]
            if existing_roots and not force:
                existing = existing_roots[0]
                raise ValidationError(
                    f"Active root already exists ({existing.conversation_id}, {existing.role}); "
                    "spawn from that conversation or pass --parent / --force"
                )
            parent_conv_id = caller_input
            now_root = utc_now_iso()
            root_role = "orchestrator" if role == "domain-expert" else "supervisor"
            root_label = ROLE_LABELS.get(root_role, root_role)
            existing_title = ""
            try:
                for item in self.ctl.list_conversations(
                    all_workspaces=True, include_archived=False, limit=0
                ):
                    if item.get("conversation_id") == parent_conv_id:
                        raw_t = item.get("title")
                        if isinstance(raw_t, str):
                            existing_title = raw_t.strip()
                        break
            except (CtlError, OSError):
                existing_title = ""
            prefix = f"[{root_label}]"
            if existing_title.lower().startswith(prefix.lower()):
                root_title = existing_title
            elif existing_title:
                root_title = f"{prefix} {existing_title}"
            else:
                root_title = prefix
            try:
                self.ctl.rename(parent_conv_id, root_title)
            except (CtlError, OSError):
                pass
            auto_root_rec = AgentRecord(
                conversation_id=parent_conv_id,
                role=root_role,
                parent=None,
                model="",
                workspace=os.getcwd(),
                title=root_title,
                status="running",
                created_at=now_root,
                updated_at=now_root,
            )

        resolved_ws = (
            str(Path(workspace).expanduser().resolve())
            if workspace
            else (
                caller_rec.workspace
                if caller_rec is not None and caller_rec.workspace
                else os.getcwd()
            )
        )
        pinned_model = self.config.model_for(role, model)
        hub_title = _format_title(role, title, prompt)
        ctx_block = _build_mesh_context(role, parent_conv_id)
        full_prompt = f"{ctx_block}\n\n{prompt}" if prompt else ctx_block

        if not force:
            self._preflight_quota(pinned_model)

        seen_conv_id = ""

        def _on_conv_id(conv_id: str) -> None:
            nonlocal seen_conv_id
            seen_conv_id = conv_id
            now = utc_now_iso()
            rec = AgentRecord(
                conversation_id=conv_id,
                role=role,
                parent=parent_conv_id,
                model=pinned_model,
                workspace=resolved_ws,
                title=hub_title,
                status="running",
                created_at=now,
                updated_at=now,
            )
            with self.registry.transaction() as view:
                if auto_root_rec is not None and view.get(auto_root_rec.conversation_id) is None:
                    view.add(auto_root_rec)
                if view.get(conv_id) is None:
                    view.add(rec)

        wait_res: CtlResult | None = None
        wait_exc: CtlError | None = None
        try:
            wait_res = self.ctl.new_conversation(
                resolved_ws,
                model=pinned_model,
                agent=role,
                title=hub_title,
                prompt=full_prompt,
                attach=attach,
                wait=True,
                timeout=timeout,
                cancel_on_interrupt=True,
                on_conv_id=_on_conv_id,
            )
        except CtlError as exc:
            wait_exc = exc

        conv_id = (wait_res.conversation_id if wait_res is not None else "") or seen_conv_id
        try:
            final_status, exit_code, text = self._handle_wait_outcome(
                conv_id=conv_id,
                model=pinned_model,
                result=wait_res,
                exc=wait_exc,
            )
        except QuotaExhaustedError:
            if conv_id:
                now = utc_now_iso()
                with self.registry.transaction() as view:
                    if auto_root_rec is not None and view.get(auto_root_rec.conversation_id) is None:
                        view.add(auto_root_rec)
                    stored = view.get(conv_id, include_archived=True)
                    if stored is not None:
                        stored.status = "quota_exhausted"
                        stored.updated_at = now
                    else:
                        view.add(
                            AgentRecord(
                                conversation_id=conv_id,
                                role=role,
                                parent=parent_conv_id,
                                model=pinned_model,
                                workspace=resolved_ws,
                                title=hub_title,
                                status="quota_exhausted",
                                created_at=now,
                                updated_at=now,
                            )
                        )
            raise
        except CtlError:
            if conv_id:
                now = utc_now_iso()
                with self.registry.transaction() as view:
                    stored = view.get(conv_id, include_archived=True)
                    if stored is not None:
                        stored.status = "error"
                        stored.updated_at = now
            raise

        if not conv_id:
            raise CtlError("agent-ctl new --wait did not return a conversation_id")

        now = utc_now_iso()
        with self.registry.transaction() as view:
            if auto_root_rec is not None and view.get(auto_root_rec.conversation_id) is None:
                view.add(auto_root_rec)
            stored = view.get(conv_id, include_archived=True)
            if stored is not None:
                stored.status = final_status
                stored.updated_at = now
                rec = AgentRecord.from_dict(stored.to_dict())
            else:
                rec = AgentRecord(
                    conversation_id=conv_id,
                    role=role,
                    parent=parent_conv_id,
                    model=pinned_model,
                    workspace=resolved_ws,
                    title=hub_title,
                    status=final_status,
                    created_at=now,
                    updated_at=now,
                )
                view.add(rec)
        return {
            "agent": rec.to_dict(),
            "exit_code": exit_code,
            "text": text,
            "status": final_status,
        }

    def _enforce_send_topology(self, caller: AgentRecord, target: AgentRecord) -> None:
        if target.role in LEAF_ROLES:
            if caller.conversation_id != target.parent:
                raise CommsPolicyError(
                    f"Leaf {target.conversation_id} ({target.role}) may only be called by its "
                    f"parent {target.parent!r}, not {caller.conversation_id!r}"
                )
            return

        if target.role == "domain-expert":
            if caller.conversation_id != target.parent and caller.role != "domain-expert":
                raise CommsPolicyError(
                    f"domain-expert {target.conversation_id} may only be called by its parent "
                    f"or another domain-expert, not {caller.conversation_id!r} ({caller.role})"
                )
            return

        if target.role in PERSISTENT_ROLES and caller.role in LEAF_ROLES:
            raise CommsPolicyError(
                f"Leaf {caller.conversation_id} ({caller.role}) cannot directly message "
                f"{target.conversation_id} ({target.role}); use 'send parent'"
            )

    def send(
        self,
        target: str,
        prompt: str = "",
        *,
        from_conv: str | None = None,
        model: str | None = None,
        title: str | None = None,
        attach: Sequence[str] = (),
        user: bool = False,
        detach: bool = False,
        timeout: float | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if not prompt.strip() and not attach:
            raise ValidationError("Prompt or attachment is required for send")

        caller_input = _caller_id_from_env(from_conv)
        caller = self._try_resolve_caller(caller_input)

        is_up_report = False
        parent_conv_id: str | None = None
        target_rec: AgentRecord | None = None

        if target == "parent":
            if caller is None or not caller.parent:
                raise ValidationError("Caller has no registered parent conversation_id")
            is_up_report = True
            parent_conv_id = caller.parent
        elif caller is not None and caller.parent == target:
            is_up_report = True
            parent_conv_id = caller.parent
        else:
            target_rec = self.registry.resolve(target, include_archived=False)
            if caller is not None and caller.parent == target_rec.conversation_id:
                is_up_report = True
                parent_conv_id = caller.parent

        if is_up_report:
            assert caller is not None and parent_conv_id is not None
            if not prompt.strip():
                raise ValidationError("Prompt text is required when sending to parent")
            sender_label = f"{caller.role}:{caller.conversation_id[:8]}"
            self.ctl.send_system(
                parent_conv_id,
                prompt,
                sender=sender_label,
                title=title or f"Mesh update ({caller.role})",
                wait=False,
            )
            return {
                "mode": "system",
                "from": caller.conversation_id,
                "to": parent_conv_id,
            }

        assert target_rec is not None
        if caller is not None and not force:
            self._enforce_send_topology(caller, target_rec)

        model_override = model.strip() if model and model.strip() else None
        effective_model = model_override or target_rec.model

        if not force and effective_model:
            self._preflight_quota(effective_model)

        use_user_turn = bool(user or attach or model_override)
        send_model = effective_model or None
        sender_label = (
            f"{caller.role}:{caller.conversation_id[:8]}"
            if caller is not None
            else (caller_input[:8] if caller_input else "agent-mesh")
        )
        msg_title = title or (f"Mesh message ({caller.role})" if caller is not None else None)
        mode_label = "user" if use_user_turn else "system"

        with self.registry.transaction() as view:
            stored = view.get(target_rec.conversation_id, include_archived=False)
            if stored is None:
                raise AgentNotFoundError(
                    f"Active conversation {target_rec.conversation_id!r} not found"
                )
            stored.status = "running"
            if model_override:
                stored.model = model_override
            stored.updated_at = utc_now_iso()
            running_rec = AgentRecord.from_dict(stored.to_dict())

        if detach:
            if use_user_turn:
                self.ctl.send_message(
                    target_rec.conversation_id,
                    prompt,
                    model=send_model,
                    attach=attach,
                    wait=False,
                    cancel_on_interrupt=False,
                )
            else:
                self.ctl.send_system(
                    target_rec.conversation_id,
                    prompt,
                    sender=sender_label,
                    title=msg_title,
                    wait=False,
                    cancel_on_interrupt=False,
                )
            return {
                "mode": mode_label,
                "detached": True,
                "agent": running_rec.to_dict(),
            }

        ctl_res: CtlResult | None = None
        wait_exc: CtlError | None = None
        try:
            if use_user_turn:
                ctl_res = self.ctl.send_message(
                    target_rec.conversation_id,
                    prompt,
                    model=send_model,
                    attach=attach,
                    wait=True,
                    timeout=timeout,
                    cancel_on_interrupt=True,
                )
            else:
                ctl_res = self.ctl.send_system(
                    target_rec.conversation_id,
                    prompt,
                    sender=sender_label,
                    title=msg_title,
                    wait=True,
                    timeout=timeout,
                    cancel_on_interrupt=True,
                )
        except CtlError as exc:
            wait_exc = exc

        try:
            final_status, exit_code, text = self._handle_wait_outcome(
                conv_id=target_rec.conversation_id,
                model=effective_model,
                result=ctl_res,
                exc=wait_exc,
            )
        except QuotaExhaustedError:
            with self.registry.transaction() as view:
                stored = view.get(target_rec.conversation_id, include_archived=False)
                if stored is not None:
                    stored.status = "quota_exhausted"
                    stored.updated_at = utc_now_iso()
            raise
        except CtlError:
            with self.registry.transaction() as view:
                stored = view.get(target_rec.conversation_id, include_archived=False)
                if stored is not None:
                    stored.status = "error"
                    stored.updated_at = utc_now_iso()
            raise

        with self.registry.transaction() as view:
            stored = view.get(target_rec.conversation_id, include_archived=False)
            if stored is None:
                raise AgentNotFoundError(
                    f"Active conversation {target_rec.conversation_id!r} not found"
                )
            stored.status = final_status
            stored.updated_at = utc_now_iso()
            updated = AgentRecord.from_dict(stored.to_dict())
        return {
            "mode": mode_label,
            "agent": updated.to_dict(),
            "exit_code": exit_code,
            "text": text,
            "status": final_status,
        }

    def wait(self, target: str, *, timeout: float | None = None) -> dict[str, Any]:
        rec = self.registry.resolve(target, include_archived=False)
        ctl_res: CtlResult | None = None
        wait_exc: CtlError | None = None
        try:
            ctl_res = self.ctl.watch(
                rec.conversation_id,
                timeout=timeout,
                cancel_on_interrupt=True,
            )
        except CtlError as exc:
            wait_exc = exc

        try:
            final_status, exit_code, text = self._handle_wait_outcome(
                conv_id=rec.conversation_id,
                model=rec.model,
                result=ctl_res,
                exc=wait_exc,
            )
        except QuotaExhaustedError:
            with self.registry.transaction() as view:
                stored = view.get(rec.conversation_id, include_archived=False)
                if stored is not None:
                    stored.status = "quota_exhausted"
                    stored.updated_at = utc_now_iso()
            raise
        except CtlError:
            with self.registry.transaction() as view:
                stored = view.get(rec.conversation_id, include_archived=False)
                if stored is not None:
                    stored.status = "error"
                    stored.updated_at = utc_now_iso()
            raise

        with self.registry.transaction() as view:
            stored = view.get(rec.conversation_id, include_archived=False)
            if stored is None:
                raise AgentNotFoundError(
                    f"Active conversation {rec.conversation_id!r} not found"
                )
            stored.status = final_status
            stored.updated_at = utc_now_iso()
            updated = AgentRecord.from_dict(stored.to_dict())
        return {
            "agent": updated.to_dict(),
            "exit_code": exit_code,
            "text": text,
            "status": final_status,
        }

    def status(
        self,
        target: str | None = None,
        *,
        include_archived: bool = False,
        sync: bool = True,
    ) -> list[dict[str, Any]]:
        conv_map: dict[str, dict[str, Any]] = {}
        if sync:
            try:
                summaries = self.ctl.list_conversations(
                    all_workspaces=True,
                    include_archived=True,
                    limit=0,
                )
                for item in summaries:
                    cid = item.get("conversation_id")
                    if isinstance(cid, str) and cid:
                        conv_map[cid] = item
            except (CtlError, OSError):
                conv_map = {}

            if self.registry.path.is_file():
                with self.registry.transaction() as view:
                    for rec in view.records:
                        if rec.status == "archived":
                            continue
                        changed = False
                        summary = conv_map.get(rec.conversation_id)
                        if summary is not None:
                            if summary.get("is_archived"):
                                rec.status = "archived"
                                changed = True
                            elif summary.get("is_running"):
                                if rec.status != "running":
                                    rec.status = "running"
                                    changed = True
                            elif rec.status == "running":
                                rec.status = "idle"
                                changed = True
                        if changed:
                            rec.updated_at = utc_now_iso()

        if target is not None:
            records = [self.registry.resolve(target, include_archived=include_archived)]
        else:
            records = self.registry.list_agents(include_archived=include_archived)

        out: list[dict[str, Any]] = []
        for rec in records:
            entry = rec.to_dict()
            summary = conv_map.get(rec.conversation_id)
            if summary is not None:
                entry["remote_status"] = summary.get("status")
                entry["remote_is_running"] = bool(summary.get("is_running", False))
                entry["remote_is_archived"] = bool(summary.get("is_archived", False))
                entry["step_count"] = summary.get("step_count")
            out.append(entry)
        return out

    def _collect_targets(self, target: str, *, tree: bool) -> list[AgentRecord]:
        root = self.registry.resolve(target, include_archived=False)
        if not tree:
            return [root]
        targets = self.registry.descendants_of(root.conversation_id, include_archived=False)
        targets.append(root)
        return targets

    def stop(self, target: str, *, tree: bool = False) -> dict[str, Any]:
        targets = self._collect_targets(target, tree=tree)
        for t in targets:
            self._cancel_best_effort(t.conversation_id, tree=tree)

        target_ids = [t.conversation_id for t in targets]
        updated: list[dict[str, Any]] = []
        now = utc_now_iso()
        with self.registry.transaction() as view:
            for cid in target_ids:
                rec = view.get(cid, include_archived=False)
                if rec is not None:
                    rec.status = "paused"
                    rec.updated_at = now
                    updated.append(rec.to_dict())
        return {"stopped": updated}

    def close(self, target: str, *, tree: bool = False) -> dict[str, Any]:
        targets = self._collect_targets(target, tree=tree)
        for t in targets:
            self._cancel_best_effort(t.conversation_id, tree=tree)
            self.ctl.archive(t.conversation_id)

        target_ids = [t.conversation_id for t in targets]
        closed: list[dict[str, Any]] = []
        now = utc_now_iso()
        with self.registry.transaction() as view:
            for cid in target_ids:
                rec = view.get(cid, include_archived=False)
                if rec is not None:
                    rec.status = "archived"
                    rec.updated_at = now
                    closed.append(rec.to_dict())
        return {"closed": closed}

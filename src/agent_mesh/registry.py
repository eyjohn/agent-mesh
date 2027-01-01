from __future__ import annotations

import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agent_mesh.config import ensure_state_dir
from agent_mesh.errors import ValidationError


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 Z format."""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(slots=True)
class AgentRecord:
    """Persistent metadata for a mesh conversation keyed by conversation_id."""

    conversation_id: str
    role: str
    parent: str | None
    model: str
    workspace: str
    title: str
    status: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentRecord:
        return cls(
            conversation_id=str(data["conversation_id"]),
            role=str(data["role"]),
            parent=str(data["parent"]) if data.get("parent") is not None else None,
            model=str(data.get("model", "")),
            workspace=str(data.get("workspace", "")),
            title=str(data.get("title", "")),
            status=str(data["status"]),
            created_at=str(data["created_at"]),
            updated_at=str(data["updated_at"]),
        )


class RegistryView:
    """Mutable collection of AgentRecord instances inside a Registry transaction."""

    def __init__(self, records: list[AgentRecord]) -> None:
        self.records = records

    def get(self, conversation_id: str, *, include_archived: bool = True) -> AgentRecord | None:
        for rec in self.records:
            if rec.conversation_id == conversation_id and (
                include_archived or rec.status != "archived"
            ):
                return rec
        return None

    def resolve(
        self, conv_id_or_prefix: str, *, include_archived: bool = True
    ) -> AgentRecord:
        """Resolve exact conversation_id or unique prefix; raise ValidationError otherwise."""
        query = conv_id_or_prefix.strip()
        if not query:
            raise ValidationError("conversation_id cannot be empty")

        candidates = [
            rec for rec in self.records if include_archived or rec.status != "archived"
        ]
        for rec in candidates:
            if rec.conversation_id == query:
                return rec

        matches = [rec for rec in candidates if rec.conversation_id.startswith(query)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            ids = ", ".join(m.conversation_id for m in matches)
            raise ValidationError(
                f"Ambiguous conversation_id prefix {query!r}; matches: {ids}"
            )
        raise ValidationError(f"Conversation {query!r} not found in registry")

    def add(self, record: AgentRecord) -> None:
        if not record.conversation_id.strip():
            raise ValidationError("conversation_id cannot be empty")
        if self.get(record.conversation_id, include_archived=True) is not None:
            raise ValidationError(
                f"Conversation {record.conversation_id!r} already exists in registry"
            )
        self.records.append(record)

    def children_of(
        self, conv_id: str, *, include_archived: bool = False
    ) -> list[AgentRecord]:
        return [
            rec
            for rec in self.records
            if rec.parent == conv_id and (include_archived or rec.status != "archived")
        ]

    def descendants_of(
        self, conv_id: str, *, include_archived: bool = False
    ) -> list[AgentRecord]:
        """Return descendants in bottom-up post-order (leaves before parents)."""
        ordered: list[AgentRecord] = []
        visited: set[str] = set()

        def _visit(parent_id: str) -> None:
            for child in self.children_of(parent_id, include_archived=include_archived):
                if child.conversation_id in visited:
                    continue
                visited.add(child.conversation_id)
                _visit(child.conversation_id)
                ordered.append(child)

        _visit(conv_id)
        return ordered

    def list_agents(self, *, include_archived: bool = False) -> list[AgentRecord]:
        return [
            rec for rec in self.records if include_archived or rec.status != "archived"
        ]

    def validate_unique_conv_ids(self) -> None:
        seen: set[str] = set()
        for rec in self.records:
            if rec.conversation_id in seen:
                raise ValidationError(
                    f"Duplicate conversation_id in registry: {rec.conversation_id!r}"
                )
            seen.add(rec.conversation_id)


class Registry:
    """File-backed agent registry protected by flock and atomic os.replace writes."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.path = state_dir / "registry.json"
        self.lock_path = state_dir / "registry.lock"

    def _read_unlocked(self) -> list[AgentRecord]:
        if not self.path.is_file():
            return []
        raw_text = self.path.read_text(encoding="utf-8").strip()
        if not raw_text:
            return []
        data = json.loads(raw_text)
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = data.get("agents", [])
        else:
            raise TypeError(f"Invalid registry format in {self.path}")
        return [AgentRecord.from_dict(item) for item in items if isinstance(item, dict)]

    def _write_atomic(self, records: list[AgentRecord]) -> None:
        payload = {"version": 2, "agents": [rec.to_dict() for rec in records]}
        encoded = json.dumps(payload, indent=2) + "\n"
        ensure_state_dir(self.state_dir)
        fd, tmp_name = tempfile.mkstemp(prefix=".registry.", suffix=".tmp", dir=self.state_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @contextmanager
    def transaction(self) -> Iterator[RegistryView]:
        ensure_state_dir(self.state_dir)
        with self.lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                view = RegistryView(self._read_unlocked())
                yield view
                view.validate_unique_conv_ids()
                self._write_atomic(view.records)
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _snapshot(self) -> RegistryView:
        if not self.path.is_file():
            return RegistryView([])
        ensure_state_dir(self.state_dir)
        with self.lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_SH)
            try:
                return RegistryView(self._read_unlocked())
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def get(self, conversation_id: str, *, include_archived: bool = True) -> AgentRecord | None:
        return self._snapshot().get(conversation_id, include_archived=include_archived)

    def resolve(
        self, conv_id_or_prefix: str, *, include_archived: bool = True
    ) -> AgentRecord:
        return self._snapshot().resolve(
            conv_id_or_prefix, include_archived=include_archived
        )

    def list_agents(self, *, include_archived: bool = False) -> list[AgentRecord]:
        return self._snapshot().list_agents(include_archived=include_archived)

    def children_of(
        self, conv_id: str, *, include_archived: bool = False
    ) -> list[AgentRecord]:
        return self._snapshot().children_of(conv_id, include_archived=include_archived)

    def descendants_of(
        self, conv_id: str, *, include_archived: bool = False
    ) -> list[AgentRecord]:
        return self._snapshot().descendants_of(conv_id, include_archived=include_archived)

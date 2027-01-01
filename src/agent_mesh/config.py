from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROLES: tuple[str, ...] = (
    "orchestrator",
    "supervisor",
    "domain-expert",
    "research",
    "build",
    "review",
)
LEAF_ROLES: tuple[str, ...] = ("research", "build", "review")
PERSISTENT_ROLES: tuple[str, ...] = ("orchestrator", "supervisor", "domain-expert")
ROLE_LABELS: dict[str, str] = {
    "orchestrator": "orch",
    "supervisor": "super",
    "domain-expert": "expert",
    "research": "research",
    "build": "build",
    "review": "review",
}
STATUSES: tuple[str, ...] = (
    "idle",
    "running",
    "paused",
    "archived",
    "error",
    "quota_exhausted",
)

DEFAULT_MODELS: dict[str, str] = {
    "orchestrator": "gemini-helium-medium",
    "supervisor": "gemini-4-neon-medium",
    "domain-expert": "gemini-4-neon-medium",
    "research": "gemini-helium-medium",
    "build": "gemini-helium-medium",
    "review": "claude-opus-5-5-medium",
}

STATE_DIR_NAME = ".agent-mesh"
GLOBAL_CONFIG_PATH: Path = Path.home() / ".gemini" / "config" / "agent-mesh" / "config.json"


def resolve_state_dir(cwd: Path | str | None = None) -> Path:
    """Resolve state directory from AGENT_MESH_STATE or nearest ancestor `.agent-mesh/`."""
    env_dir = os.environ.get("AGENT_MESH_STATE", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()

    start = (Path(cwd).expanduser() if cwd is not None else Path.cwd()).resolve()
    for parent in (start, *start.parents):
        candidate = parent / STATE_DIR_NAME
        if candidate.is_dir():
            return candidate
    return start / STATE_DIR_NAME


def _maybe_warn_gitignore(state_dir: Path) -> None:
    parent = state_dir.parent
    if not parent.is_dir():
        return
    try:
        rev = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=parent,
            capture_output=True,
            text=True,
            check=False,
        )
        if rev.returncode != 0 or rev.stdout.strip() != "true":
            return
        ign = subprocess.run(
            ["git", "check-ignore", "-q", str(state_dir)],
            cwd=parent,
            capture_output=True,
            check=False,
        )
        if ign.returncode != 0:
            print("Note: consider adding .agent-mesh/ to .gitignore", file=sys.stderr)
    except OSError:
        return


def ensure_state_dir(state_dir: Path) -> bool:
    """Create state_dir if missing; warn on stderr if unignored inside a git work tree."""
    existed = state_dir.exists()
    state_dir.mkdir(parents=True, exist_ok=True)
    if not existed:
        _maybe_warn_gitignore(state_dir)
    return not existed


def _apply_config_file(cfg: MeshConfig, cfg_path: Path) -> None:
    if not cfg_path.is_file():
        return
    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Expected JSON object in {cfg_path}")

    raw_models = raw.get("models")
    if isinstance(raw_models, dict):
        for role, model in raw_models.items():
            if isinstance(role, str) and isinstance(model, str) and model.strip():
                cfg.models[role] = model.strip()

    ctl_bin = raw.get("agent_ctl_bin")
    if isinstance(ctl_bin, str) and ctl_bin.strip():
        cfg.agent_ctl_bin = ctl_bin.strip()

    hub_cfg = raw.get("hub_config")
    if isinstance(hub_cfg, str) and hub_cfg.strip():
        cfg.hub_config = hub_cfg.strip()


@dataclass(slots=True)
class MeshConfig:
    """Runtime configuration layered from defaults, global config, and local config."""

    state_dir: Path = field(default_factory=resolve_state_dir)
    models: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_MODELS))
    agent_ctl_bin: str = "agent-ctl"
    hub_config: str | None = None

    @classmethod
    def load(
        cls,
        state_dir: Path | str | None = None,
        *,
        cwd: Path | str | None = None,
        global_config_path: Path | None = None,
    ) -> MeshConfig:
        resolved_dir = (
            Path(state_dir).expanduser() if state_dir is not None else resolve_state_dir(cwd)
        )
        cfg = cls(state_dir=resolved_dir)
        global_path = (
            global_config_path if global_config_path is not None else GLOBAL_CONFIG_PATH
        )
        _apply_config_file(cfg, global_path)

        local_path = resolved_dir / "config.json"
        if local_path.resolve() != global_path.resolve():
            _apply_config_file(cfg, local_path)

        return cfg

    def model_for(self, role: str, override: str | None = None) -> str:
        """Return explicit model override or configured default model for role."""
        if override is not None and override.strip():
            return override.strip()
        if role not in self.models:
            raise ValueError(f"Unknown role: {role!r}")
        return self.models[role]

    def to_dict(self) -> dict[str, Any]:
        return {
            "state_dir": str(self.state_dir),
            "models": dict(self.models),
            "agent_ctl_bin": self.agent_ctl_bin,
            "hub_config": self.hub_config,
        }

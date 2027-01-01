from __future__ import annotations

from typing import Any


class MeshError(RuntimeError):
    """Base error for agent-mesh service operations."""


class ValidationError(MeshError):
    """Invalid input arguments, lookup, or state transition."""


class AgentNotFoundError(ValidationError):
    """Referenced conversation does not exist in registry."""


class CommsPolicyError(MeshError):
    """Topology communication rule violation."""


class QuotaExhaustedError(MeshError):
    """Raised when target model quota is exhausted."""

    def __init__(self, model: str, reset_at: str | None = None, detail: str = "") -> None:
        self.model = model
        self.reset_at = reset_at
        self.detail = detail
        reset_note = f" (resets at {reset_at})" if reset_at else ""
        msg = f"Quota exhausted for model {model!r}{reset_note}"
        if detail:
            msg = f"{msg}: {detail}"
        super().__init__(msg)

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": "quota_exhausted",
            "model": self.model,
            "reset_at": self.reset_at,
            "detail": self.detail,
        }

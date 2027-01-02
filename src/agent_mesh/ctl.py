from __future__ import annotations

import json
import re
import signal
import subprocess
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import FrameType
from typing import Any

_QUOTA_PATTERN = re.compile(
    r"RESOURCE_EXHAUSTED|quota|exhausted|rate[\s_-]?limit|\b429\b|out of credits|"
    r"usage[\s_-]?limit|too many requests",
    re.IGNORECASE,
)


def is_quota_error(text: str) -> bool:
    """Return True if text indicates model quota exhaustion or rate-limit failure."""
    if not text:
        return False
    return bool(_QUOTA_PATTERN.search(text))


class CtlError(RuntimeError):
    """Raised when agent-ctl returns a non-recoverable failure or invalid output."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = 1,
        stderr: str = "",
        stdout: str = "",
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.stderr = stderr
        self.stdout = stdout


@dataclass(slots=True)
class CtlResult:
    """Structured result from an agent-ctl CLI invocation."""

    conversation_id: str
    text: str
    exit_code: int
    raw: Any


@dataclass(slots=True)
class ModelInfo:
    """Model metadata and optional quota status returned by `agent-ctl models --json`."""

    id: str
    label: str
    model_enum: str
    remaining_fraction: float | None = None
    reset_time: str | None = None

    def matches(self, target: str) -> bool:
        t = target.strip()
        return t in (self.id, self.label, self.model_enum)


class _Interrupted(BaseException):
    """Internal sentinel raised on SIGINT/SIGTERM during streaming."""


def _prompt_args(prompt: str | None) -> list[str]:
    if prompt is None or prompt == "":
        return []
    if prompt.startswith("-"):
        return ["--", prompt]
    return [prompt]


def extract_error_text(result: CtlResult) -> str:
    """Extract error message text from a streaming CtlResult."""
    if isinstance(result.raw, list):
        errs = [
            str(item["delta"])
            for item in result.raw
            if isinstance(item, dict) and item.get("type") == "error" and item.get("delta")
        ]
        if errs:
            return "\n".join(errs)
    return result.text


class AgentCtl:
    """Subprocess wrapper around the `agent-ctl` Go CLI."""

    def __init__(self, binary: str = "agent-ctl", hub_config: str | None = None) -> None:
        self.binary = binary
        self.hub_config = hub_config

    def _base_cmd(self, subcommand: str) -> list[str]:
        cmd = [self.binary, subcommand, "--json"]
        if self.hub_config:
            cmd.extend(["--hub-config", self.hub_config])
        return cmd

    def _run_json(self, args: list[str]) -> tuple[int, Any, str]:
        try:
            proc = subprocess.run(args, capture_output=True, text=True, check=False)
        except OSError as exc:
            raise CtlError(f"Failed to execute {self.binary}: {exc}") from exc

        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
            raise CtlError(
                f"{' '.join(args[:2])} failed: {detail}",
                exit_code=proc.returncode,
                stderr=proc.stderr,
                stdout=proc.stdout,
            )

        out = proc.stdout.strip()
        if not out:
            return proc.returncode, {}, proc.stderr
        try:
            parsed = json.loads(out)
        except json.JSONDecodeError as exc:
            raise CtlError(
                f"Invalid JSON from {self.binary} {args[1]}: {exc}",
                exit_code=proc.returncode,
                stderr=proc.stderr,
                stdout=proc.stdout,
            ) from exc
        return proc.returncode, parsed, proc.stderr

    def _run_stream(
        self,
        args: list[str],
        *,
        fallback_conv_id: str = "",
        on_conv_id: Callable[[str], None] | None = None,
    ) -> CtlResult:
        try:
            proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            raise CtlError(f"Failed to execute {self.binary}: {exc}") from exc

        stderr_chunks: list[str] = []

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                stderr_chunks.append(proc.stderr.read())
            except (OSError, ValueError):
                pass
            finally:
                try:
                    proc.stderr.close()
                except OSError:
                    pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        stdout_lines: list[str] = []
        chunks: list[dict[str, Any]] = []
        conv_id = ""
        notified_conv_id = False
        message_parts: list[str] = []
        last_msg_step: int | None = None
        error_parts: list[str] = []

        def _process_line(line: str) -> None:
            nonlocal conv_id, notified_conv_id, last_msg_step
            stripped = line.strip()
            if not stripped:
                return
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                return
            if not isinstance(obj, dict):
                return
            chunks.append(obj)
            if not conv_id:
                cid = obj.get("conversation_id")
                if isinstance(cid, str) and cid:
                    conv_id = cid
                    if on_conv_id is not None and not notified_conv_id:
                        notified_conv_id = True
                        on_conv_id(conv_id)
            kind = obj.get("type")
            delta = obj.get("delta")
            if kind == "message" and isinstance(delta, str):
                step_idx = obj.get("step_index")
                if (
                    message_parts
                    and isinstance(step_idx, int)
                    and last_msg_step is not None
                    and step_idx != last_msg_step
                ):
                    message_parts.append("\n\n")
                message_parts.append(delta)
                if isinstance(step_idx, int):
                    last_msg_step = step_idx
            elif kind == "error" and isinstance(delta, str) and delta:
                error_parts.append(delta)

        is_main = threading.current_thread() is threading.main_thread()
        prev_term: Any = None
        if is_main:

            def _on_sigterm(_signum: int, _frame: FrameType | None) -> None:
                raise _Interrupted()

            prev_term = signal.signal(signal.SIGTERM, _on_sigterm)

        interrupted = False
        rc = 0
        try:
            if proc.stdout is not None:
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    stdout_lines.append(line)
                    _process_line(line)
            rc = proc.wait()
        except (KeyboardInterrupt, _Interrupted):
            interrupted = True
            if proc.poll() is None:
                try:
                    proc.send_signal(signal.SIGINT)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=6.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if proc.stdout is not None:
                try:
                    for rem_line in proc.stdout:
                        stdout_lines.append(rem_line)
                        _process_line(rem_line)
                except (OSError, ValueError):
                    pass
            rc = 130
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            stderr_thread.join(timeout=1.0)
            raise
        finally:
            if is_main:
                signal.signal(signal.SIGTERM, prev_term)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            stderr_thread.join(timeout=2.0)

        if not conv_id:
            conv_id = fallback_conv_id

        text = "".join(message_parts)
        stdout = "".join(stdout_lines)
        stderr = "".join(stderr_chunks)

        if interrupted:
            if conv_id:
                try:
                    self.cancel(conv_id)
                except (CtlError, OSError):
                    pass
            return CtlResult(conversation_id=conv_id, text=text, exit_code=130, raw=chunks)

        if rc == 1 and not chunks and not text:
            detail = stderr.strip() or stdout.strip() or "stream failed"
            raise CtlError(
                f"{' '.join(args[:2])} failed: {detail}",
                exit_code=rc,
                stderr=stderr,
                stdout=stdout,
            )
        if rc not in (0, 1, 2, 124, 130):
            detail = stderr.strip() or "\n".join(error_parts) or f"exit code {rc}"
            raise CtlError(
                f"{' '.join(args[:2])} failed: {detail}",
                exit_code=rc,
                stderr=stderr,
                stdout=stdout,
            )

        if not text and error_parts and rc == 1:
            text = "\n".join(error_parts)
        return CtlResult(conversation_id=conv_id, text=text, exit_code=rc, raw=chunks)

    def new_conversation(
        self,
        workspace: str,
        *,
        model: str | None = None,
        agent: str | None = None,
        title: str | None = None,
        prompt: str | None = None,
        attach: Sequence[str] = (),
        wait: bool = False,
        timeout: float | None = None,
        cancel_on_interrupt: bool = False,
        on_conv_id: Callable[[str], None] | None = None,
    ) -> CtlResult:
        cmd = self._base_cmd("new")
        cmd.extend(["--workspace", workspace])
        if model:
            cmd.extend(["--model", model])
        if agent:
            cmd.extend(["--agent", agent])
        if title:
            cmd.extend(["--title", title])
        for path in attach:
            cmd.extend(["--attach", path])
        if wait:
            cmd.extend(["--wait", "--no-tools", "--cancel-on-interrupt", "--fully-idle"])
        elif cancel_on_interrupt:
            cmd.append("--cancel-on-interrupt")
        if timeout is not None and timeout > 0:
            cmd.extend(["--timeout", str(timeout)])
        cmd.extend(_prompt_args(prompt))

        if wait:
            return self._run_stream(cmd, on_conv_id=on_conv_id)

        rc, parsed, _ = self._run_json(cmd)
        conv_id = str(parsed.get("conversation_id", "")) if isinstance(parsed, dict) else ""
        return CtlResult(conversation_id=conv_id, text="", exit_code=rc, raw=parsed)

    def send_message(
        self,
        conversation_id: str,
        prompt: str,
        *,
        model: str | None = None,
        agent: str | None = None,
        attach: Sequence[str] = (),
        wait: bool = False,
        timeout: float | None = None,
        cancel_on_interrupt: bool = False,
        on_conv_id: Callable[[str], None] | None = None,
    ) -> CtlResult:
        cmd = self._base_cmd("send")
        cmd.extend(["--conversation", conversation_id])
        if model:
            cmd.extend(["--model", model])
        if agent:
            cmd.extend(["--agent", agent])
        for path in attach:
            cmd.extend(["--attach", path])
        if wait:
            cmd.extend(["--wait", "--no-tools", "--cancel-on-interrupt", "--fully-idle"])
        elif cancel_on_interrupt:
            cmd.append("--cancel-on-interrupt")
        if timeout is not None and timeout > 0:
            cmd.extend(["--timeout", str(timeout)])
        cmd.extend(_prompt_args(prompt))

        if wait:
            return self._run_stream(
                cmd,
                fallback_conv_id=conversation_id,
                on_conv_id=on_conv_id,
            )

        rc, parsed, _ = self._run_json(cmd)
        cid = (
            str(parsed.get("conversation_id", conversation_id))
            if isinstance(parsed, dict)
            else conversation_id
        )
        return CtlResult(conversation_id=cid, text="", exit_code=rc, raw=parsed)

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
        cmd = self._base_cmd("send")
        cmd.extend(["--conversation", conversation_id, "--system", "--sender", sender])
        if title:
            cmd.extend(["--title", title])
        if wait:
            cmd.extend(["--wait", "--no-tools", "--cancel-on-interrupt", "--fully-idle"])
        elif cancel_on_interrupt:
            cmd.append("--cancel-on-interrupt")
        if timeout is not None and timeout > 0:
            cmd.extend(["--timeout", str(timeout)])
        cmd.extend(_prompt_args(prompt))

        if wait:
            return self._run_stream(
                cmd,
                fallback_conv_id=conversation_id,
                on_conv_id=on_conv_id,
            )

        rc, parsed, _ = self._run_json(cmd)
        cid = (
            str(parsed.get("conversation_id", conversation_id))
            if isinstance(parsed, dict)
            else conversation_id
        )
        return CtlResult(conversation_id=cid, text="", exit_code=rc, raw=parsed)

    def watch(
        self,
        conversation_id: str,
        *,
        timeout: float | None = None,
        cancel_on_interrupt: bool = True,
    ) -> CtlResult:
        cmd = self._base_cmd("watch")
        cmd.extend(["--no-tools", "--fully-idle"])
        if cancel_on_interrupt:
            cmd.append("--cancel-on-interrupt")
        if timeout is not None and timeout > 0:
            cmd.extend(["--timeout", str(timeout)])
        cmd.append(conversation_id)
        return self._run_stream(cmd, fallback_conv_id=conversation_id)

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
        cmd = self._base_cmd("list")
        if workspace:
            cmd.extend(["--workspace", workspace])
        if all_workspaces:
            cmd.append("--all")
        if include_archived:
            cmd.append("--include-archived")
        if archived_only:
            cmd.append("--archived")
        if running_only:
            cmd.append("--running")
        cmd.extend(["--limit", str(limit)])

        _, parsed, _ = self._run_json(cmd)
        if not isinstance(parsed, list):
            return []
        return [item for item in parsed if isinstance(item, dict)]

    def archive(self, conversation_id: str) -> CtlResult:
        cmd = self._base_cmd("archive")
        cmd.append(conversation_id)
        rc, parsed, _ = self._run_json(cmd)
        return CtlResult(conversation_id=conversation_id, text="", exit_code=rc, raw=parsed)

    def cancel(self, conversation_id: str, *, tree: bool = False) -> CtlResult:
        cmd = self._base_cmd("cancel")
        if tree:
            cmd.append("--tree")
        cmd.append(conversation_id)
        rc, parsed, _ = self._run_json(cmd)
        return CtlResult(conversation_id=conversation_id, text="", exit_code=rc, raw=parsed)

    def rename(self, conversation_id: str, title: str) -> CtlResult:
        cmd = self._base_cmd("rename")
        cmd.extend([conversation_id, title])
        rc, parsed, _ = self._run_json(cmd)
        return CtlResult(conversation_id=conversation_id, text="", exit_code=rc, raw=parsed)

    def get_models(self) -> list[ModelInfo]:
        cmd = self._base_cmd("models")
        _, parsed, _ = self._run_json(cmd)
        if not isinstance(parsed, list):
            return []
        models: list[ModelInfo] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            mid = str(item.get("id", ""))
            lbl = str(item.get("label", ""))
            menum = str(item.get("modelEnum", ""))
            rem: float | None = None
            reset_at: str | None = None
            raw_q = item.get("quota")
            if isinstance(raw_q, dict):
                rf = raw_q.get("remainingFraction")
                if isinstance(rf, (int, float)) and not isinstance(rf, bool):
                    rem = float(rf)
                rt = raw_q.get("resetTime")
                if isinstance(rt, str) and rt:
                    reset_at = rt
            models.append(
                ModelInfo(
                    id=mid,
                    label=lbl,
                    model_enum=menum,
                    remaining_fraction=rem,
                    reset_time=reset_at,
                )
            )
        return models

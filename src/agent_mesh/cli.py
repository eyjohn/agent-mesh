from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from agent_mesh.config import ROLES, MeshConfig
from agent_mesh.core import MeshError, MeshService, QuotaExhaustedError, ValidationError
from agent_mesh.ctl import AgentCtl, CtlError
from agent_mesh.registry import Registry


def _read_prompt(raw: str | None, *, required: bool = True) -> str:
    if raw is None:
        if not sys.stdin.isatty():
            data = sys.stdin.read()
            if data.strip() or not required:
                return data
        if required:
            raise ValidationError("Prompt argument is required (text, '-', or '@path')")
        return ""
    if raw == "-":
        return sys.stdin.read()
    if raw.startswith("@"):
        path = Path(raw[1:]).expanduser()
        if not path.is_file():
            raise ValidationError(f"Prompt file not found: {path}")
        return path.read_text(encoding="utf-8")
    return raw


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2))


def _build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", default=False, help="JSON output")

    parser = argparse.ArgumentParser(
        prog="agent-mesh",
        description="Multi-agent orchestration via workspace-local .agent-mesh/ and agent-ctl.",
    )
    parser.add_argument(
        "--json", dest="root_json", action="store_true", default=False, help="JSON output"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_spawn = sub.add_parser("spawn", parents=[common], help="Spawn a new mesh agent")
    p_spawn.add_argument("role", choices=ROLES)
    p_spawn.add_argument("prompt", nargs="?", default=None)
    p_spawn.add_argument("--model", default=None)
    p_spawn.add_argument("--title", default=None)
    p_spawn.add_argument("--workspace", default=None)
    p_spawn.add_argument("--parent", default=None)
    p_spawn.add_argument("--attach", action="append", default=[])
    p_spawn.add_argument("--timeout", type=float, default=None)
    p_spawn.add_argument("--force", action="store_true")

    p_send = sub.add_parser("send", parents=[common], help="Send message to peer/child or parent")
    p_send.add_argument("target")
    p_send.add_argument("prompt", nargs="?", default=None)
    p_send.add_argument("--from", dest="from_conv", default=None)
    p_send.add_argument("--model", default=None, help="Switch target conversation model (uses user turn)")
    p_send.add_argument("--title", default=None)
    p_send.add_argument("--attach", action="append", default=[])
    p_send.add_argument("--user", action="store_true", help="Send as user turn instead of system message")
    p_send.add_argument("--detach", action="store_true", help="Fire-and-forget without waiting for turn completion")
    p_send.add_argument("--timeout", type=float, default=None)
    p_send.add_argument("--force", action="store_true")

    p_stat = sub.add_parser("status", parents=[common], help="Show & sync mesh conversations")
    p_stat.add_argument("conv_id", nargs="?", default=None)
    p_stat.add_argument("--all", dest="include_archived", action="store_true")
    p_stat.add_argument("--no-sync", dest="sync", action="store_false", default=True)

    p_wait = sub.add_parser("wait", parents=[common], help="Wait for a detached/running turn to finish")
    p_wait.add_argument("conv_id")
    p_wait.add_argument("--timeout", type=float, default=None)

    p_stop = sub.add_parser("stop", parents=[common], help="Cancel active run without archiving")
    p_stop.add_argument("conv_id")
    p_stop.add_argument("--tree", action="store_true")

    p_close = sub.add_parser("close", parents=[common], help="Stop and archive conversation")
    p_close.add_argument("conv_id")
    p_close.add_argument("--tree", action="store_true")

    return parser


def _default_service() -> MeshService:
    cfg = MeshConfig.load()
    reg = Registry(cfg.state_dir)
    ctl = AgentCtl(binary=cfg.agent_ctl_bin, hub_config=cfg.hub_config)
    return MeshService(cfg, reg, ctl)


def run_cli(argv: list[str] | None = None, service: MeshService | None = None) -> int:
    parser = _build_parser()
    ns = parser.parse_args(argv)
    json_mode = bool(getattr(ns, "json", False) or getattr(ns, "root_json", False))
    svc = service or _default_service()

    try:
        cmd = ns.command
        if cmd == "spawn":
            prompt = _read_prompt(ns.prompt, required=not ns.attach)
            res = svc.spawn(
                ns.role,
                prompt,
                parent=ns.parent,
                model=ns.model,
                title=ns.title,
                workspace=ns.workspace,
                attach=ns.attach,
                timeout=ns.timeout,
                force=ns.force,
            )
            if json_mode:
                _print_json(res)
            else:
                print(f"[conv] {res['agent']['conversation_id']}", file=sys.stderr)
                if res.get("text"):
                    print(res["text"])
            return int(res.get("exit_code", 0))

        if cmd == "send":
            prompt = _read_prompt(ns.prompt, required=not ns.attach)
            res = svc.send(
                ns.target,
                prompt,
                from_conv=ns.from_conv,
                model=ns.model,
                title=ns.title,
                attach=ns.attach,
                user=ns.user,
                detach=ns.detach,
                timeout=ns.timeout,
                force=ns.force,
            )
            if json_mode:
                _print_json(res)
            elif "agent" not in res:
                print(f"Sent system update {res['from']} -> {res['to']}")
            elif res.get("detached"):
                ag = res["agent"]
                print(f"Sent (detached) to {ag['conversation_id']}")
            elif res.get("text"):
                print(res["text"])
            return int(res.get("exit_code", 0)) if ("agent" in res and not res.get("detached")) else 0

        if cmd == "status":
            items = svc.status(
                ns.conv_id,
                include_archived=ns.include_archived,
                sync=ns.sync,
            )
            if json_mode:
                _print_json(items)
            elif not items:
                print("No registered conversations.")
            else:
                for it in items:
                    parent_s = it["parent"][:8] if it["parent"] else "-"
                    print(
                        f"{it['conversation_id'][:8]}\t{it['role']}\t{it['status']}\t"
                        f"{it['model']}\tparent={parent_s}\t{it['title']}"
                    )
            return 0

        if cmd == "wait":
            res = svc.wait(ns.conv_id, timeout=ns.timeout)
            if json_mode:
                _print_json(res)
            elif res.get("text"):
                print(res["text"])
            return int(res.get("exit_code", 0))

        if cmd == "stop":
            res = svc.stop(ns.conv_id, tree=ns.tree)
            if json_mode:
                _print_json(res)
            else:
                ids = ", ".join(item["conversation_id"] for item in res["stopped"])
                print(f"Stopped: {ids}")
            return 0

        if cmd == "close":
            res = svc.close(ns.conv_id, tree=ns.tree)
            if json_mode:
                _print_json(res)
            else:
                ids = ", ".join(item["conversation_id"] for item in res["closed"])
                print(f"Closed: {ids}")
            return 0

        raise ValidationError(f"Unknown command: {cmd}")
    except QuotaExhaustedError as exc:
        if json_mode:
            _print_json(exc.to_dict())
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 3
    except (MeshError, CtlError, ValueError) as exc:
        if json_mode:
            _print_json({"error": str(exc)})
        else:
            print(f"Error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if json_mode:
            _print_json({"error": "interrupted"})
        else:
            print("Interrupted.", file=sys.stderr)
        return 130


def main() -> int:
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())

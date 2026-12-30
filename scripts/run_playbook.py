"""Controlled Ansible playbook runner with allowlist, check-mode default, and audit log.

This wrapper never accepts arbitrary Ansible flags, inventory paths, or shell
commands (especially not from LLM output). Only whitelisted playbook keys may
be executed, and real changes require both `--apply` and `--confirm`.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ANSIBLE_DIR = PROJECT_ROOT / "ansible"
DEFAULT_AUDIT_LOG = PROJECT_ROOT / "output" / "ansible_audit.log"

PLAYBOOK_ALLOWLIST: Dict[str, Path] = {
    "site": ANSIBLE_DIR / "playbooks" / "site.yml",
}


class PlaybookError(ValueError):
    pass


def build_command(
    playbook_key: str,
    *,
    apply: bool = False,
    confirm: bool = False,
) -> List[str]:
    key = playbook_key.strip()
    if key not in PLAYBOOK_ALLOWLIST:
        raise PlaybookError(
            f"Playbook '{key}' is not in allowlist. Allowed: {sorted(PLAYBOOK_ALLOWLIST)}"
        )
    if apply and not confirm:
        raise PlaybookError(
            "Applying real changes requires both --apply and --confirm."
        )
    playbook_path = PLAYBOOK_ALLOWLIST[key]
    if not playbook_path.is_file():
        raise PlaybookError(f"Playbook file not found: {playbook_path}")

    cmd = [
        "ansible-playbook",
        "-i",
        str(ANSIBLE_DIR / "inventory.ini"),
        str(playbook_path),
    ]
    if not apply:
        cmd.append("--check")
    return cmd


def append_audit_log(
    entry: Dict[str, object],
    audit_log_path: Path = DEFAULT_AUDIT_LOG,
) -> None:
    audit_log_path.parent.mkdir(parents=True, exist_ok=True)
    with audit_log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def run_playbook(
    playbook_key: str,
    *,
    apply: bool = False,
    confirm: bool = False,
    audit_log_path: Path = DEFAULT_AUDIT_LOG,
    runner: Optional[Callable[..., subprocess.CompletedProcess]] = None,
) -> int:
    cmd = build_command(playbook_key, apply=apply, confirm=confirm)
    mode = "apply" if apply else "check"
    started = datetime.now(timezone.utc).isoformat()
    actor = os.getenv("USER") or os.getenv("USERNAME") or "unknown"

    if runner is None and shutil.which("ansible-playbook") is None:
        entry = {
            "timestamp": started,
            "actor": actor,
            "playbook": playbook_key,
            "mode": mode,
            "command": cmd,
            "exit_code": 127,
            "status": "error",
            "message": "ansible-playbook binary not found on PATH; run inside a controller container.",
        }
        append_audit_log(entry, audit_log_path)
        print(entry["message"], file=sys.stderr)
        return 127

    exec_fn = runner or subprocess.run
    result = exec_fn(
        cmd,
        cwd=str(ANSIBLE_DIR),
        shell=False,
        capture_output=True,
        text=True,
    )
    entry = {
        "timestamp": started,
        "actor": actor,
        "playbook": playbook_key,
        "mode": mode,
        "command": cmd,
        "exit_code": result.returncode,
        "status": "ok" if result.returncode == 0 else "failed",
    }
    append_audit_log(entry, audit_log_path)

    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr, file=sys.stderr)
    return int(result.returncode)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run a whitelisted Ansible playbook (defaults to --check)."
    )
    parser.add_argument(
        "playbook",
        help=f"Whitelisted playbook key. Allowed: {', '.join(sorted(PLAYBOOK_ALLOWLIST))}",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply changes instead of dry-run --check (requires --confirm).",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Explicit confirmation required when using --apply.",
    )
    parser.add_argument(
        "--audit-log",
        default=str(DEFAULT_AUDIT_LOG),
        help="Path to JSONL audit log file.",
    )
    args = parser.parse_args(argv)
    try:
        return run_playbook(
            args.playbook,
            apply=args.apply,
            confirm=args.confirm,
            audit_log_path=Path(args.audit_log),
        )
    except PlaybookError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

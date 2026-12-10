"""Use the managed local launcher's existing site-isolated exit command."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from factory_hmi.client import is_loopback_gateway


def site_exit_command(gateway: str, managed: bool) -> list[str] | None:
    if not managed or not is_loopback_gateway(gateway):
        return None
    root = Path(os.environ.get("RP1_HMI_STATE_ROOT", ""))
    launcher = Path(os.environ.get("RP1_HMI_LAUNCHER_PATH", ""))
    if not root.is_absolute() or not launcher.is_absolute() or not launcher.is_file():
        return None
    try:
        data = json.loads((root / "run/launcher.json").read_text())
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or data.get("site_isolated_stop") is not True
            or data.get("gateway") != gateway or data.get("pid") != os.getppid()
            or not isinstance(data.get("desktop_pids"), list) or os.getpid() not in data["desktop_pids"]
            or not isinstance(data.get("start"), str) or not data["start"].isdigit()):
        return None
    return [sys.executable, str(launcher), "stop", "--site-isolated", "--state-dir", str(root),
            "--expected-launcher", f'{data["pid"]}:{data["start"]}']


def request_site_exit(command: list[str]) -> None:
    result = subprocess.run(command, capture_output=True, text=True, timeout=19, check=False)
    if result.returncode:
        # The private launcher handshake already preserves the first failing
        # shutdown stage. Read that result without sending another request.
        root = Path(command[command.index("--state-dir") + 1])
        try:
            data = json.loads((root / "run/launcher.json").read_text())
            expected = command[command.index("--expected-launcher") + 1]
            detail = (data.get("shutdown") or {}).get("detail") if f'{data.get("pid")}:{data.get("start")}' == expected else None
        except (OSError, ValueError, AttributeError):
            detail = None
        errors = result.stderr.strip().splitlines()
        raise RuntimeError(detail or (errors[-1] if errors else "启动器仍在等待退出确认"))

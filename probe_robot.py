#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读探测机器人播放状态（日志/命令文件/dmesg/进程计数）。"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

# Avoid opening a console window when launched from a GUI parent on Windows.
_NO_WIN = (
    {"creationflags": subprocess.CREATE_NO_WINDOW}
    if sys.platform == "win32"
    else {}
)

CONFIG_PATH = Path(
    os.environ.get("ZHI_BAN_CONFIG")
    or str(Path.home() / ".zhiban-speaker" / "config.json")
)

INNER = r'''
echo "==CMD=="; cat /tmp/sair_cmd.json 2>/dev/null || echo NONE
echo "==LOG=="; tail -n 60 /var/upgrade/xiaozhi.log 2>/dev/null || true
echo "==DMESG=="; dmesg 2>/dev/null | grep -i "file formate" | tail -10 || true
echo "==PROC=="; P=$(pidof sair_main); P=${P%% *}; if [ -n "$P" ] && [ -r /proc/$P/stat ]; then cat /proc/$P/stat; else echo NOPROC; fi
'''


def main() -> None:
    cfg = json.loads(CONFIG_PATH.read_text("utf-8"))
    remote = f"{cfg['adb_path']} shell {shlex.quote(INNER)}"
    argv = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=6",
        cfg["ssh_host"],
        remote,
    ]
    done = subprocess.run(argv, capture_output=True, timeout=30, **_NO_WIN)
    raw = done.stdout.decode("utf-8", "replace")
    sections: dict[str, str] = {}
    current = "other"
    for line in raw.splitlines():
        if line.startswith("==") and line.endswith("=="):
            current = line.strip("=")
            sections[current] = ""
        else:
            sections.setdefault(current, "")
            sections[current] += line + "\n"
    log_text = sections.get("LOG", "")
    keywords = ["电台流起播", "电台流已停止", "PLAYER", "STATE", "MEM"]
    selected = [ln for ln in log_text.splitlines() if any(k in ln for k in keywords)]
    proc = sections.get("PROC", "").strip()
    result = {
        "returncode": done.returncode,
        "command_file": sections.get("CMD", "").strip(),
        "log_matches": selected[-18:],
        "dmesg_format": sections.get("DMESG", "").strip().splitlines(),
        "proc_stat_raw": proc,
    }
    if proc and proc != "NOPROC":
        fields = proc.split(") ", 1)[-1].split()
        # /proc/<pid>/stat: after comm, fields 3.. ; utime=field14, stime=15, rss=24
        try:
            result["proc"] = {
                "state": fields[0],
                "utime": int(fields[11]),
                "stime": int(fields[12]),
                "rss_pages": int(fields[21]),
            }
        except Exception:
            result["proc"] = {"parse_error": True}
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()

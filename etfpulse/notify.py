"""系统通知：macOS 用 osascript，Linux 用 notify-send，其余只打印到终端。"""
from __future__ import annotations

import shutil
import subprocess
import sys
from typing import List


def _applescript_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def send(title: str, body: str, subtitle: str = "") -> bool:
    print("[通知] %s %s\n%s" % (title, subtitle, body), flush=True)
    try:
        if sys.platform == "darwin" and shutil.which("osascript"):
            script = "display notification %s with title %s" % (_applescript_str(body), _applescript_str(title))
            if subtitle:
                script += " subtitle " + _applescript_str(subtitle)
            script += ' sound name "Glass"'
            subprocess.run(["osascript", "-e", script], check=False, timeout=10,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True
        if shutil.which("notify-send"):
            subprocess.run(["notify-send", "-a", "etfpulse", title, body], check=False, timeout=10)
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def test() -> bool:
    return send("etfpulse 测试通知", "看到这条，说明盘中异动提醒可以正常弹出。")


def batch(events: List[dict]) -> None:
    """把一批新的重点信号合并成一条通知（最多列 5 条）。"""
    if not events:
        return
    first = events[0]
    title = "%d 条新异动" % len(events) if len(events) > 1 else "%s · %s" % (first["name"], first["kind"])
    lines = []
    for e in events[:5]:
        side = " " + e["side"] if e.get("side") else ""
        lines.append("%s %s · %s%s" % (e["time"][11:16], e["name"], e["kind"], side))
    if len(events) > 5:
        lines.append("更多记录请打开异动页")
    if len(events) == 1:
        lines = [first["detail"].split("\n")[0]]
    send(title, "\n".join(lines), "etfpulse")

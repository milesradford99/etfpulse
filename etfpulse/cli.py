"""命令行入口：python3 -m etfpulse"""
from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser

from . import __version__


def default_dir() -> str:
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/etfpulse")
    return os.path.join(os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share"), "etfpulse")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="etfpulse", description="A 股宽基指数与 ETF 盘中异动监测（本机运行）")
    p.add_argument("--port", type=int, default=8765, help="本机网页端口，默认 8765；0 表示随机")
    p.add_argument("--data-dir", default=default_dir(), help="本机数据目录")
    p.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    p.add_argument("--no-notify", action="store_true", help="关闭系统通知（界面里也能开关）")
    p.add_argument("--test-notify", action="store_true", help="发一条测试通知后退出")
    p.add_argument("--version", action="version", version="etfpulse " + __version__)
    args = p.parse_args(argv)

    if args.test_notify:
        from . import notify
        ok = notify.send("etfpulse 测试通知", "看到这条，说明盘中异动提醒可以正常弹出。")
        return 0 if ok else 1

    from .engine import Engine
    from .server import serve

    engine = Engine(args.data_dir)
    if args.no_notify:
        engine.set_notify(False, persist=False)
    try:
        httpd = serve(engine, args.port)
    except OSError as e:
        print("端口 %d 无法使用（%s）。可以换一个：python3 -m etfpulse --port 8766" % (args.port, e), file=sys.stderr)
        return 2
    url = "http://127.0.0.1:%d/" % httpd.server_address[1]
    engine.start()
    print("etfpulse %s 已启动：%s\n数据目录：%s\n按 Ctrl+C 退出。" % (__version__, url, args.data_dir), flush=True)
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        engine.stop()
        httpd.server_close()
    return 0

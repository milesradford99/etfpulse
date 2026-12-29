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
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("watch", "position"):
        from . import book
        return book.main(argv, default_dir())
    p = argparse.ArgumentParser(prog="etfpulse", description="A 股宽基 ETF 国家队动向与盘中异动监测",
                                epilog="维护自选和持仓：etfpulse watch --help，etfpulse position --help")
    p.add_argument("--port", type=int, default=8765, help="本机网页端口，默认 8765；0 表示随机")
    p.add_argument("--host", default="127.0.0.1",
                   help="监听地址，默认只有本机能打开；0.0.0.0 表示局域网可访问（无登录，网页只读）")
    p.add_argument("--low-power", action="store_true", help="省电模式：降低抓取频率，不抓成交明细")
    p.add_argument("--data-dir", default=default_dir(), help="本机数据目录")
    p.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    p.add_argument("--no-notify", action="store_true", help="关闭提醒（系统通知和飞书）")
    p.add_argument("--test-notify", action="store_true", help="发一条测试通知后退出")
    p.add_argument("--version", action="version", version="etfpulse " + __version__)
    args = p.parse_args(argv)

    from .feishu import Feishu
    feishu = Feishu.from_env()
    if args.test_notify:
        from . import notify
        return 0 if (feishu.test() if feishu else notify.test()) else 1

    from .engine import Engine
    from .server import serve

    engine = Engine(args.data_dir, low_power=args.low_power, feishu=feishu)
    if args.no_notify:
        engine.set_notify(False, persist=False)
    try:
        httpd = serve(engine, args.port, args.host)
    except OSError as e:
        print("端口 %d 无法使用（%s）。可以换一个：python3 -m etfpulse --port 8766" % (args.port, e), file=sys.stderr)
        return 2
    url = "http://%s:%d/" % ("127.0.0.1" if args.host == "0.0.0.0" else args.host, httpd.server_address[1])
    engine.start()
    print("etfpulse %s 已启动：%s\n数据目录：%s\n提醒方式：%s\n按 Ctrl+C 退出。"
          % (__version__, url, args.data_dir, "飞书" if feishu else "系统通知"), flush=True)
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

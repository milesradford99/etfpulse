"""自选和持仓：两个本机 JSON 文件，以及维护它们的命令行。

- watchlist.json：自选，每只可以设价位（above 上穿、below 下破）和提醒范围（all 全部，key 只推价位、涨跌停、停牌）。
- positions.json：持仓股数和成本，只有本人可读。持仓自动算自选，并且推全部提醒；占比很小的由 watch.py 减少提醒，
  在自选里写明 all 的除外。
程序每次查询前检查文件有没有变，改完不用重启。网页没有登录，所以股数、成本和盈亏都不放到网页上。
"""
from __future__ import annotations

import argparse
import json
import os
from typing import Dict, List, NamedTuple, Optional, Tuple

from . import market


class Item(NamedTuple):
    code: str
    name: str
    alerts: str                      # all / key
    above: Tuple[float, ...] = ()
    below: Tuple[float, ...] = ()
    shares: Optional[float] = None
    cost: Optional[float] = None
    held: bool = False
    pinned: bool = False             # 自选里写明了 all，占比再小也推全部


def _levels(v) -> Tuple[float, ...]:
    out = tuple(sorted({float(x) for x in v or ()}))
    if any(x <= 0 for x in out):
        raise ValueError("价位必须大于 0")
    return out


def _amount(v) -> Optional[float]:
    if v is None:
        return None
    if float(v) <= 0:
        raise ValueError("股数和成本必须大于 0")
    return float(v)


class Book:
    def __init__(self, folder: str):
        self.watch_path = os.path.join(folder, "watchlist.json")
        self.position_path = os.path.join(folder, "positions.json")
        self.items: Dict[str, Item] = {}
        self.error = ""
        self._seen: Optional[tuple] = None
        self.reload()

    def _stamp(self) -> tuple:
        out = []
        for p in (self.watch_path, self.position_path):
            try:
                out.append(os.stat(p).st_mtime_ns)
            except OSError:
                out.append(0)
        return tuple(out)

    @staticmethod
    def _read(path: str) -> List[dict]:
        try:
            with open(path, encoding="utf-8") as f:
                return list(json.load(f)["items"])
        except FileNotFoundError:
            return []

    def reload(self) -> bool:
        """文件有变化时重新读取。内容写错时保留原来的，并在 error 里说明。"""
        stamp = self._stamp()
        if stamp == self._seen:
            return False
        self._seen = stamp
        try:
            items = {}
            for r in self._read(self.watch_path):
                code = market.normalize(r["code"])
                alerts = r.get("alerts", "key")
                if alerts not in ("all", "key"):
                    raise ValueError("%s 的 alerts 只能是 all 或 key" % code)
                items[code] = Item(code, str(r.get("name") or code), alerts, _levels(r.get("above")), _levels(r.get("below")),
                                   pinned=alerts == "all")
            for r in self._read(self.position_path):
                code = market.normalize(r["code"])
                old = items.get(code) or Item(code, str(r.get("name") or code), "all")
                items[code] = old._replace(alerts="all", held=True, shares=_amount(r.get("shares")), cost=_amount(r.get("cost")))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            self.error = "自选或持仓文件有错，沿用之前的内容：%s" % e
            return False
        self.items, self.error = items, ""
        return True

    def edit(self, path: str, code: str, change: Optional[dict]) -> None:
        """更新一项（change 里的字段覆盖原值）；change 为 None 时删除。"""
        rows = {market.normalize(r["code"]): r for r in self._read(path)}
        if change is None:
            rows.pop(code, None)
        else:
            rows[code] = dict(rows.get(code, {}), code=code, **change)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump({"items": list(rows.values())}, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        self.reload()


# ---------- 命令行 ----------

def _table(book: Book) -> None:
    if book.error:
        print(book.error)
    if not book.items:
        print("自选是空的。添加：python3 -m etfpulse watch add 601857 00700.HK AAPL")
    for i in book.items.values():
        text = "%-10s %s　%s" % (i.code, i.name, "持仓" if i.held else "全部提醒" if i.alerts == "all" else "只推价位和涨跌停")
        text += "".join("　上穿 %g" % x for x in i.above) + "".join("　下破 %g" % x for x in i.below)
        text += "　%g 股" % i.shares if i.shares else ""
        text += "　成本 %g" % i.cost if i.cost else ""
        print(text)


def main(argv: List[str], default_dir: str) -> int:
    folder = argparse.ArgumentParser(add_help=False, allow_abbrev=False)   # 写在前面后面都认
    folder.add_argument("--data-dir", default=default_dir, help="本机数据目录")
    where, argv = folder.parse_known_args(argv)
    p = argparse.ArgumentParser(prog="etfpulse", description="维护自选和持仓，改完立即生效，不用重启", parents=[folder])
    top = p.add_subparsers(dest="what", required=True)
    actions = {}
    for what, text in (("watch", "自选"), ("position", "持仓")):
        s = top.add_parser(what, help=text)
        actions[what] = s.add_subparsers(dest="action")
        actions[what].add_parser("list", help="列出（默认）")
        r = actions[what].add_parser("remove", help="删除")
        r.add_argument("codes", nargs="+")
    a = actions["watch"].add_parser("add", help="添加或修改自选")
    a.add_argument("codes", nargs="+", help="601857、510300、00700.HK、AAPL；指数写 sh000300、HSI、SPX")
    a.add_argument("--above", type=float, nargs="*", help="涨到这些价位时提醒；只写 --above 表示清空")
    a.add_argument("--below", type=float, nargs="*", help="跌到这些价位时提醒；只写 --below 表示清空")
    a.add_argument("--alerts", choices=("all", "key"), help="all 推全部提醒，占比很小的持仓也一样；key 只推价位、涨跌停和停牌（默认）")
    t = actions["watch"].add_parser("test", help="用当前行情发一张测试卡片到飞书")
    t.add_argument("codes", nargs="+")
    s = actions["position"].add_parser("set", help="设置一只持仓，股数和成本可以不填")
    s.add_argument("code")
    s.add_argument("--shares", type=float, help="股数")
    s.add_argument("--cost", type=float, help="每股成本")
    args = p.parse_args(argv)

    book = Book(where.data_dir)
    try:
        if args.action in (None, "list"):
            _table(book)
            return 0
        path = book.watch_path if args.what == "watch" else book.position_path
        codes = [market.normalize(c) for c in ([args.code] if args.action == "set" else args.codes)]
        if args.action == "remove":
            for c in codes:
                book.edit(path, c, None)
            _table(book)
            return 0
        ticks = market.fetch_ticks(codes)
        missing = [c for c in codes if c not in ticks]
        if missing:
            print("查不到行情，没有修改：" + "、".join(missing))
            return 1
        if args.action == "test":
            from .watch import send_test
            return send_test(where.data_dir, codes)
        for c in codes:
            fields = {k: getattr(args, k) for k in ("above", "below", "alerts", "shares", "cost")
                      if getattr(args, k, None) is not None}
            for k in ("above", "below"):
                _levels(fields.get(k))
            for k in ("shares", "cost"):
                _amount(fields.get(k))
            book.edit(path, c, dict(fields, name=ticks[c].name))
    except (ValueError, OSError) as e:
        print("没有修改：%s" % e)
        return 1
    _table(book)
    return 0

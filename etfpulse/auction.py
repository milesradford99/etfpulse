"""开盘集合竞价小结：9:25 撮合出结果后，每个交易日发一条。

- 9:15–9:20 可以撤单，挂单不作数；9:20–9:25 不能撤单，从这时起记录没有匹配上的买卖量。
- 9:25 撮合的成交额与最近几个交易日（最多 20 天，至少 3 天）同一批 ETF 的中位数比较。
竞价只占这 22 只 ETF 全天成交的 0.2%–0.3%，而且和当天净申购几乎无关（见 README），
所以它只说明开盘强弱，不参与“国家队”的判断。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from typing import Dict, List, NamedTuple, Optional

from . import config as C
from . import net, quotes
from .flow import median
from .quotes import Quote

HOT, COLD = 2.0, 0.5     # 相对基准的倍数：放量、缩量
GAP = 0.002              # 按成交额加权的开盘涨跌幅超过它才算高开 / 低开
KEEP_DAYS, MIN_DAYS = 20, 3
NOTE = "竞价只占全天成交的 0.3% 左右，历史上与国家队当天净申购几乎无关，只作开盘强弱参考。"
_LINE = re.compile(r'var hq_str_((?:sh|sz)[0-9]{6})="([^"]*)"')


class Book(NamedTuple):
    buy: float    # 没匹配上的买单金额
    sell: float   # 没匹配上的卖单金额


def parse_books(text: str, today: dt.date) -> Dict[str, Book]:
    """新浪报价在 9:20–9:25 的虚拟盘口：买一卖一是虚拟撮合价和已匹配量，买二 / 卖二是剩下的量。"""
    out = {}
    for m in _LINE.finditer(text):
        code = m.group(1)[2:]
        f = m.group(2).split(",")
        try:
            if code not in C.TRACKS or f[30] != today.isoformat() or not "09:20:00" <= f[31] < "09:25:00":
                continue
            price = float(f[11])
            if price > 0 and f[11] == f[21] and float(f[3]) == 0:
                out[code] = Book(float(f[12]) * price, float(f[22]) * price)
        except (ValueError, IndexError):
            continue
    return out


def parse_history(text: str, code: str) -> Dict[str, float]:
    """腾讯五日分时：每天 0930 那一行就是 9:25 的撮合成交 -> {日期: 成交额}。"""
    out = {}
    for d in json.loads(text)["data"][C.symbol(code)]["data"]:
        f = d["data"][0].split() if d["data"] else []
        if len(f) >= 4 and f[0] == "0930":
            out["%s-%s-%s" % (d["date"][:4], d["date"][4:6], d["date"][6:])] = float(f[3])
    return out


class Auction:
    def __init__(self, folder: str):
        self.path = os.path.join(folder, "auctions.json")
        self.date: Optional[dt.date] = None
        self.books: Dict[str, Book] = {}
        self.done: Dict[str, Quote] = {}
        self.loaded = False
        try:
            with open(self.path, encoding="utf-8") as f:
                self.history: Dict[str, Dict[str, float]] = json.load(f)  # 日期 -> 代码 -> 成交额
        except (OSError, ValueError):
            self.history = {}

    def load_history(self, today: dt.date) -> None:
        """每天取一次最近几天的竞价成交额，和已存的合并，逐日累积。"""
        for code in C.ETF_CODES:
            try:
                got = parse_history(net.get("https://web.ifzq.gtimg.cn/appstock/app/day/query?code=" + C.symbol(code),
                                            net.QQ_REF), code)
            except (net.FetchError, ValueError, KeyError, IndexError, TypeError):
                continue
            for day, v in got.items():
                if day < today.isoformat():
                    self.history.setdefault(day, {})[code] = v
        for day in sorted(self.history)[:-KEEP_DAYS]:
            del self.history[day]
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.history, f)
        os.replace(tmp, self.path)

    def feed(self, text: str, now: dt.datetime) -> None:
        if self.date != now.date():
            self.date, self.books, self.done, self.loaded = now.date(), {}, {}, False
        self.books.update(parse_books(text, now.date()))
        for code, q in quotes.parse_sina(text).items():
            if code in C.TRACKS and q.time.date() == now.date() and dt.time(9, 25) <= q.time.time() < dt.time(9, 30):
                self.done[code] = q

    def base(self, codes: List[str]) -> List[float]:
        """最近各日同一批 ETF 的竞价成交额；缺了数据的日子不算。"""
        return [sum(d[c] for c in codes) for _, d in sorted(self.history.items()) if all(c in d for c in codes)]

    def event(self, now: dt.datetime) -> Optional[dict]:
        codes = [c for c in C.ETF_CODES if c in self.done]
        if not codes:
            return None
        total = sum(self.done[c].amount for c in codes)
        days = self.base(codes)
        times = total / median(days) if len(days) >= MIN_DAYS and median(days) > 0 else None
        gap = sum(q.amount * (q.price / q.prev - 1) for q in self.done.values()) / total
        way = 1 if gap >= GAP else -1 if gap <= -GAP else 0
        size = "竞价" if times is None else "竞价放量" if times >= HOT else "竞价缩量" if times <= COLD else "竞价量正常"
        kind = size + "，" + {1: "高开", -1: "低开", 0: "平开"}[way]
        hot = times is not None and times >= HOT
        up = sum(1 for q in self.done.values() if q.price > q.prev)
        down = sum(1 for q in self.done.values() if q.price < q.prev)
        fields = [["竞价成交", C.cash(total)],
                  ["相对近 %d 日中位数" % len(days), "%.2f 倍" % times if times is not None else "历史不足"],
                  ["加权开盘涨跌", "%+.2f%%" % (gap * 100)], ["高开 / 低开", "%d 只 / %d 只" % (up, down)]]
        if self.books:
            fields += [["撮合前未匹配买单", C.cash(sum(b.buy for b in self.books.values()))],
                       ["撮合前未匹配卖单", C.cash(sum(b.sell for b in self.books.values()))]]
        rows, lines = [], []
        for c in sorted(codes, key=lambda x: -self.done[x].amount)[:6]:
            q, past = self.done[c], [d[c] for d in self.history.values() if c in d]
            ratio = "　%.1f 倍" % (q.amount / median(past)) if len(past) >= MIN_DAYS and median(past) > 0 else ""
            change = (q.price / q.prev - 1) * 100
            lines.append("%s　%s%s　%+.2f%%" % (C.name(c), C.cash(q.amount), ratio, change))
            rows.append([C.name(c), C.cash(q.amount), (change > 0) - (change < 0), q.amount / 1e4])
        detail = ["%s：%s" % (k, v) for k, v in fields] + lines + [NOTE]
        return {"time": C.stamp(now), "code": "竞价", "kind": kind, "amount": round(total, 2), "alert": True,
                "side": {1: "偏强", -1: "偏弱", 0: ""}[way] if hot else "", "detail": "\n".join(detail),
                "card": {"fields": fields, "title": "竞价成交最多的 ETF（红高开，绿低开）", "rows": rows, "note": NOTE}}

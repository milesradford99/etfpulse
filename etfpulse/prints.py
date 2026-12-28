"""ETF 成交明细信号（腾讯分页成交明细，约 3 秒一段的合并成交）。

只看单段成交额 ≥ 100 万或 ≥ 5000 手、且标为 B（主买）或 S（主卖）的明细，排除 9:31 前和 14:57 后。
- 重复规模：120 秒内同方向 ≥ 3 段的手数（或金额）彼此相差 ±3% 以内；合计 ≥ 500 万，≥ 1000 万为重点。
- 固定节奏：同方向最近 4 段在 180 秒内，3 个间隔都在 9–60 秒，且偏离中间值不超过 min(3 秒, 20%)。
注意：B/S 是行情站按成交价推断的方向，一段可能合并了多笔成交，不代表单一委托或账户。
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from . import config as C
from . import net
from .flow import Signal, median

PAGE = 70


@dataclass
class Print:
    time: int      # 当日秒数
    price: float
    lots: int      # 手
    amount: float  # 元
    side: str      # B / S / M


def _feed(text: str, prefix: str) -> list:
    text = text.strip()
    if not text.startswith(prefix) or len(text) > 64000:
        raise ValueError("成交明细格式异常")
    return json.loads(text[len(prefix):])


def parse_directory(sym: str, text: str, date: int) -> List[int]:
    """分页目录 -> 每页起始秒数。"""
    d = _feed(text, "v_detail_time_%s=" % sym)
    if int(d[0]) != date:
        raise ValueError("成交明细日期不符")
    starts = []
    for part in d[1].split("|"):
        if len(part) != 17 or part[8] != "~":
            raise ValueError("分页区间异常")
        a, b = (C.sec(dt.datetime.strptime(x, "%H:%M:%S")) for x in (part[:8], part[9:]))
        if a < 32400 or a > b or b > 54060 or (starts and a < starts[-1]):
            raise ValueError("分页时间异常")
        starts.append(a)
    if not 1 <= len(starts) <= 96:
        raise ValueError("分页数量异常")
    return starts


def parse_page(sym: str, text: str, page: int, start: int) -> List[Print]:
    d = _feed(text, "v_detail_data_%s=" % sym)
    rows = d[1].split("|")
    if int(d[0]) != page or not 1 <= len(rows) <= PAGE:
        raise ValueError("分页不符")
    out: List[Print] = []
    last = start
    for i, row in enumerate(rows):
        f = row.split("/")
        if len(f) != 7 or int(f[0]) != page * PAGE + i or len(f[1]) != 8:
            raise ValueError("明细序号异常")
        p = Print(C.sec(dt.datetime.strptime(f[1], "%H:%M:%S")), float(f[2]), int(f[4]), float(f[5]), f[6])
        if p.time < last or (i == 0 and p.time != start) or not 0 < p.price < 1e6 or p.lots < 0 \
                or not 0 <= p.amount <= 1e15 or p.side not in ("B", "S", "M"):
            raise ValueError("明细数据异常")
        out.append(p)
        last = p.time
    return out


Fetch = Callable[[str], str]


def _http(url: str) -> str:
    return net.get(url, net.QQ_REF, "ascii")


@dataclass
class Book:
    """一只 ETF 的明细抓取进度。"""
    starts: Optional[List[int]] = None
    checked: int = -1
    page: int = -1
    tail: List[Print] = field(default_factory=list)
    previous: List[Print] = field(default_factory=list)
    recent: List[Print] = field(default_factory=list)
    last: int = 0  # 已经检测过的最新一段
    date: int = 0  # 进度所属的交易日

    def reset(self) -> None:
        self.starts, self.page, self.previous, self.tail = None, -1, [], []

    def roll(self, date: int) -> None:
        """换到新的交易日时清空全部进度，避免沿用前一天的页码和检测位置。"""
        if self.date == date:
            return
        self.date = date
        self.reset()
        self.checked, self.recent, self.last = -1, [], 0


def recent_prints(code: str, book: Book, now: dt.datetime, get: Fetch = _http) -> List[Print]:
    """取最近 270 秒的明细（必要时连同上一页）。数据不新鲜时返回空。"""
    sym = C.symbol(code)
    base = "https://stock.gtimg.cn/data/index.php?appn=detail&action="
    date = C.date_int(now.date())
    book.roll(date)
    s_now = C.sec(now)

    def directory() -> List[int]:
        book.starts = parse_directory(sym, get(base + "page&c=" + sym), date)
        book.checked = s_now
        return book.starts

    def page(i: int) -> List[Print]:
        return parse_page(sym, get(base + "data&c=%s&p=%d" % (sym, i)), i, starts[i])

    starts = book.starts
    if starts is None or s_now - book.checked >= 120 or s_now < book.checked or len(book.tail) == PAGE:
        starts = directory()
    n = len(starts) - 1
    rows = page(n)
    if len(rows) == PAGE and book.checked < s_now:  # 末页已满，可能翻页了
        starts = directory()
        if n != len(starts) - 1:
            n = len(starts) - 1
            rows = page(n)
    if book.page == n and len(book.tail) > len(rows):
        raise ValueError("明细回退")
    if book.page < n:
        book.previous = book.tail if (book.page + 1 == n and len(book.tail) == PAGE) else []
        book.page = n
    book.tail = rows
    newest = rows[-1].time
    if newest < s_now - 90 or newest > s_now + 8 or C.session(newest) != C.session(s_now):
        return []
    merged: Dict[int, Print] = {p.time: p for p in book.recent}
    if n > 0 and starts[n] >= s_now - 270:
        if not book.previous or book.previous[0].time != starts[n - 1]:
            prev = page(n - 1)
            if len(prev) != PAGE or prev[-1].time > starts[n]:
                raise ValueError("明细分页不连续")
            book.previous = prev
        merged.update({p.time: p for p in book.previous})
    merged.update({p.time: p for p in rows})
    book.recent = [p for t, p in sorted(merged.items())
                   if s_now - 270 <= t <= s_now and C.session(t) == C.session(s_now) and p.lots > 0 and p.amount > 0]
    return book.recent


# ---------- 检测 ----------

def _emit(out: List[Signal], code: str, prints: List[Print], kind: str, desc: str) -> None:
    total = sum(p.amount for p in prints)
    if total < 5e6:
        return
    last = prints[-1]
    lines = ["%d 段 · %s" % (len(prints), desc)]
    lines += ["%s　%.3f 元　%s 手　%s" % (C.hm(p.time), p.price, format(p.lots, ","), C.cash(p.amount))
              for p in prints]
    lines.append("腾讯合并成交，标签不代表单一委托或账户。")
    out.append(Signal(last.time, code, kind, "偏买" if last.side == "B" else "偏卖", total, "\n".join(lines),
                      total >= 1e7))


def _size(p: Print, by_lots: bool) -> float:
    return p.lots if by_lots else p.amount


def _repeats(out: List[Signal], code: str, same_side: List[Print], by_lots: bool) -> bool:
    last = same_side[-1]
    near = [p for p in same_side
            if last.time - p.time <= 120 and abs(_size(p, by_lots) / _size(last, by_lots) - 1) <= 0.03000001]
    if len(near) < 3:
        return False
    mid = median([_size(p, by_lots) for p in near])
    group = [p for p in near if abs(_size(p, by_lots) / mid - 1) <= 0.03000001]
    if len(group) < 3 or group[-1] is not last:
        return False
    desc = ("约%s手/段" % format(round(mid), ",")) if by_lots else ("约%s/段" % C.cash(mid))
    _emit(out, code, group, "重复规模", desc)
    return True


def detect(code: str, prints: List[Print], seen: int) -> List[Signal]:
    out: List[Signal] = []
    buys: List[Print] = []
    sells: List[Print] = []
    for p in prints:
        if p.time < 34260 or 41400 < p.time < 46800 or p.time >= 53820:
            continue
        if p.amount < 1e6 and p.lots < 5000:
            continue
        if p.side not in ("B", "S"):
            continue
        group = buys if p.side == "B" else sells
        group.append(p)
        if p.time <= seen:
            continue
        if not _repeats(out, code, group, True):
            _repeats(out, code, group, False)
        if len(group) >= 4:
            four = group[-4:]
            if p.time - four[0].time <= 180:
                gaps = [four[1].time - four[0].time, four[2].time - four[1].time, p.time - four[2].time]
                lo, hi = min(gaps), max(gaps)
                mid = sum(gaps) - lo - hi
                if lo >= 9 and hi <= 60 and max(hi - mid, mid - lo) <= min(3.0, mid * 0.2):
                    _emit(out, code, four, "固定节奏", "间隔 %d/%d/%d 秒" % tuple(gaps))
    return out

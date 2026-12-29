"""自选监测：A 股、港股、美股共用一套规则，盘中每 10 秒一次请求取全部报价。

| 信号 | 条件 | 范围 |
| 到价 | 当天从另一侧越过自己设的价位 | 全部 |
| 涨停 / 跌停 / 打开、停牌 / 复牌 | 交易所涨跌停价、停牌标记 | A 股个股和 ETF |
| 涨跌超过 ATR | 现价离昨收 ≥ 1.5 / 2.5 倍 ATR(14)，扣掉大盘涨跌后仍 ≥ 1 倍 | 设为“全部提醒”的 |
| 随大盘涨跌 | 同上，但扣掉大盘涨跌后不到 1 倍；每个市场攒成一张卡片 | 同上 |
| 20 日新高 / 新低 | 越过前 20 日高低点，且前 5 日没有越过 | 同上 |
| 放量急涨 / 急跌 | 5 分钟成交量 ≥ 平时同一时刻 3 倍，同时价格变动 ≥ 0.25 倍 ATR；当天同向涨跌 ≥ 1 倍 ATR 才提醒，不到的只记录 | 同上，指数除外 |
| ETF 溢价 / 折价 | 离实时参考净值 ≥ 1% | A 股 ETF |
| A 股持仓合计 | 当天涨跌达到 ±2%，每个方向每天一次；只发飞书，不留记录 | 填了股数的 A 股持仓 |

市值不到总持仓 0.5% 的持仓只推到价、涨跌停、停牌和 2.5 倍 ATR。
开盘前 45 分钟发一张新公告和近期事件（A 股和港股合一张，美股一张），没有新内容就不发，见 news.py。

ATR 用 Wilder 平滑，只用当天之前的日线（前复权）。每种信号每只每天一次。
1.5 倍的依据：16 只三地标的最近一年里，每只约 8% 的交易日触及；1 倍有 28%，太多。
同一只 5 分钟内的多条合成一张卡片；3 只以上同时触发也合成一张。到价、涨跌停、停牌不等。
大盘用沪深300、恒生指数、标普500，按同涨同跌直接相减，不另算每只的敏感度。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from . import cards, market, net, news
from . import config as C
from .book import Book, Item
from .feishu import Feishu
from .flow import median
from .market import Bar, Day, Tick

ATR_DAYS, ATR_STEPS = 14, (1.5, 2.5)
BREAK_DAYS, BREAK_QUIET = 20, 5
SURGE_MINUTES, SURGE_TIMES, SURGE_MOVE = 5, 3.0, 0.25
SURGE_DAY = 1.0                 # 当天涨跌到几倍 ATR，放量才提醒
OWN = 1.0                       # 扣掉大盘后还有几倍 ATR，算自己在动
INDEX = {"A": ("sh000300", "沪深300"), "HK": ("hkHSI", "恒生指数"), "US": ("us.INX", "标普500")}
TIDE_WAIT, TIDE_GAP = 300, 1800 # 随大盘涨跌的攒几秒再发；同一市场两张至少隔几秒
SMALL = 0.005                   # 市值占总持仓不到这个比例，减少提醒
RATE = {"A": 1.0, "HK": 0.85, "US": 6.67}   # 折成人民币的大概汇率，只用来分大小仓位
BOOK_MOVE = 0.02                # A 股持仓合计涨跌多少提醒
PREMIUM = 0.01
KEEP_DAYS, MIN_DAYS = 20, 3     # 同刻成交量基准：最多 / 最少几天
WARM = 15                       # 开盘前几分钟开始准备历史数据
MERGE_SECONDS = 300
LATE_SLOT = 3                   # 开盘几分钟后才第一次看到，已经成立的状态只记录不提醒
SUMMARY_MINUTES = 180           # 收盘小结最晚补发到收盘后多久
BRIEF_MINUTES = 45              # 开盘前几分钟发公告和事件
BRIEF_DAYS = 7                  # 往后看几天的事件
NEWS_KEEP = 600                 # 公告查询结果用几秒


class Levels(NamedTuple):
    atr: float
    high: float                 # 前 20 日最高、最低
    low: float
    fresh_high: bool            # 前 5 日没有创过 20 日新高
    fresh_low: bool
    closes: List[Tuple[str, float]]


def wilder_atr(rows: List[Bar], n: int = ATR_DAYS) -> Optional[float]:
    tr = [max(b.high, a.close) - min(b.low, a.close) for a, b in zip(rows, rows[1:])]
    if len(tr) < n:
        return None
    v = sum(tr[:n]) / n
    for x in tr[n:]:
        v = (v * (n - 1) + x) / n
    return v


def levels(rows: List[Bar], day: str, prev: Optional[float]) -> Optional[Levels]:
    """day 之前的日线算出的 ATR 和区间。prev 是交易所给的昨收，除权日会和日线不一致，按比例换算过来。"""
    rows = [r for r in rows if r.date < day]
    atr = wilder_atr(rows)
    if len(rows) < BREAK_DAYS + BREAK_QUIET or not atr:
        return None
    k = prev / rows[-1].close if prev else 1.0

    def quiet(better) -> bool:
        n = len(rows)
        return not any(better(rows[i], rows[i - BREAK_DAYS:i]) for i in range(max(BREAK_DAYS, n - BREAK_QUIET), n))
    last = rows[-BREAK_DAYS:]
    return Levels(atr * k, max(r.high for r in last) * k, min(r.low for r in last) * k,
                  quiet(lambda r, past: r.high > max(p.high for p in past)),
                  quiet(lambda r, past: r.low < min(p.low for p in past)),
                  [(r.date, r.close * k) for r in rows[-40:]])


class Trigger(NamedTuple):
    key: str        # 当天去重用
    kind: str
    way: int        # 1 涨、-1 跌、0 中性
    detail: str
    urgent: bool = False
    quiet: bool = False     # 只在网页上记录，不提醒


def typical(base: List[List[float]], i: int, span: int = 0) -> Optional[float]:
    """平时到第 i 分钟的累计成交量；span > 0 时是其中最后 span 分钟的量。取各日中位数。"""
    if len(base) < MIN_DAYS:
        return None
    v = median([d[i] - (d[i - span] if span else 0) for d in base])
    return v if v > 0 else None


def volume_ratio(day: Optional[Day], base: List[List[float]], i: int, span: int = 0) -> Optional[float]:
    if day is None or day.volumes[i] is None or i < span or (span and day.volumes[i - span] is None):
        return None
    usual = typical(base, i, span)
    return (day.volumes[i] - (day.volumes[i - span] if span else 0)) / usual if usual else None


def detect(item: Item, t: Tick, lv: Optional[Levels], day: Optional[Day], base: List[List[float]], i: int,
           fired: Set[str], index: Optional[float] = None, small: bool = False) -> List[Trigger]:
    """当前报价成立、当天还没报过的信号。index 是大盘今天的涨跌幅，small 表示占比很小的持仓。"""
    out: List[Trigger] = []

    def add(key: str, *rest, **kw) -> None:
        if key not in fired:
            out.append(Trigger(key, *rest, **kw))

    change = t.price / t.prev - 1
    for x in item.above:
        if t.price >= x and min(t.prev, t.low) < x:
            add("above/%g" % x, "上穿 %g" % x, 1, "现价 %g，你设的价位 %g" % (t.price, x), urgent=True)
    for x in item.below:
        if t.price <= x and max(t.prev, t.high) > x:
            add("below/%g" % x, "下破 %g" % x, -1, "现价 %g，你设的价位 %g" % (t.price, x), urgent=True)
    for key, name, way, at in (("up", "涨停", 1, t.limit_up > 0 and t.price >= t.limit_up - 1e-6),
                               ("down", "跌停", -1, t.limit_down > 0 and t.price <= t.limit_down + 1e-6)):
        if at:
            add(key, name, way, "封在 %g" % t.price, urgent=True)
        elif key in fired:
            add(key + "-open", name + "打开", -way, "现价 %g" % t.price, urgent=True)
    if item.alerts != "all":
        return out

    if lv:
        move = (t.price - t.prev) / lv.atr
        way = 1 if move > 0 else -1
        hit = [k for k in ATR_STEPS if abs(move) >= k and not (small and k < ATR_STEPS[-1])]
        if hit:
            name = "%s超 %g 倍 ATR" % ("涨" if way > 0 else "跌", hit[-1])
            text = "今天 %+.2f%%，是平时一天波动的 %.1f 倍" % (change * 100, abs(move))
            own = move * way
            if index is not None and t.type != "指数":
                own = (change - index) * t.prev / lv.atr * way
                text += "；%s %+.2f%%，扣掉后%s" % (INDEX[market.market_of(t.code).key][1], index * 100,
                                              "是 %.1f 倍" % own if own > 0 else "并没有%s" % ("涨" if way > 0 else "跌"))
            if own >= OWN:
                add("atr/%g/%d" % (hit[-1], way), name, way, text)
            else:
                add("tide/%g/%d" % (hit[-1], way), "随大盘" + name, way, text)
        if small:
            return out
        if t.price > lv.high and lv.fresh_high:
            add("high", "创 %d 日新高" % BREAK_DAYS, 1, "越过前高 %g" % round(lv.high, 3))
        if t.price < lv.low and lv.fresh_low:
            add("low", "创 %d 日新低" % BREAK_DAYS, -1, "跌破前低 %g" % round(lv.low, 3))
        closing = market.market_of(t.code).key == "A" and i >= len(market.SLOTS["A"]) - 3  # 收盘集合竞价
        ratio = None if t.type == "指数" or closing else volume_ratio(day, base, i, SURGE_MINUTES)
        if ratio is not None and ratio >= SURGE_TIMES and day.prices[i - SURGE_MINUTES]:
            past = day.prices[i - SURGE_MINUTES]
            if abs(t.price - past) >= SURGE_MOVE * lv.atr:
                way = 1 if t.price > past else -1
                key, quiet = "surge/%d" % way, move * way < SURGE_DAY
                if key not in fired:        # 先记录过，后来当天涨跌够大了，仍然提醒一次
                    add(key + "/quiet" * quiet, "放量急涨" if way > 0 else "放量急跌", way, "%d 分钟 %+.2f%%，成交是平时同一时刻的 %.1f 倍"
                        % (SURGE_MINUTES, (t.price / past - 1) * 100, ratio), quiet=quiet)
    if t.iopv > 0 and PREMIUM <= abs(t.price / t.iopv - 1) < 0.3:
        p = t.price / t.iopv - 1
        add("premium/%d" % (1 if p > 0 else -1), "溢价" if p > 0 else "折价", 0, "比参考净值%s %.2f%%" % ("高" if p > 0 else "低", abs(p) * 100))
    return out


def _beijing(m: market.Market, day: str, minute: int) -> dt.datetime:
    """某市场当地 day 这天第几分钟，换成北京时间。"""
    t = dt.datetime.strptime(day, "%Y-%m-%d") + dt.timedelta(minutes=minute)
    return t.replace(tzinfo=m.zone).astimezone(C.CN).replace(tzinfo=None)


class Watcher:
    def __init__(self, folder: str):
        self.folder = folder
        self.book = Book(folder)
        self.lock = threading.RLock()
        self.ticks: Dict[str, Tick] = {}
        self.rows: Dict[str, List[Bar]] = {}
        self.day: Dict[str, str] = {}               # 代码 -> 历史数据是为哪个交易日准备的
        self.today: Dict[str, Tuple[str, Day]] = {}
        self.retry: Dict[str, float] = {}
        self.seen: Set[Tuple[str, str]] = set()
        self.holiday: Dict[str, str] = {}
        self.pending: Dict[str, List[Trigger]] = {}
        self.summaries: List[str] = []
        self.index: Dict[str, Tick] = {}            # 市场 -> 大盘报价
        self.tide: Dict[str, Dict[str, Trigger]] = {}       # 市场 -> 随大盘涨跌、等着合成一张的
        self.tide_from: Dict[str, float] = {}       # 市场 -> 这一批从什么时候开始攒
        self.tide_sent: Dict[str, float] = {}
        self.moved: List[int] = []                  # A 股持仓合计涨跌达标的方向，等着发
        self.notices: Dict[str, Tuple[float, Optional[List[news.Notice]]]] = {}     # 代码 -> (查询时间, 公告)
        self.sent: Dict[str, float] = {}
        self.error = ""
        self.volumes: Dict[str, Dict[str, List[float]]] = self._load("watch-volume.json", {})  # 代码 -> 日期 -> 每分钟累计量
        self.state = self._load("watch-state.json", {})
        self.state.setdefault("fired", {})          # 代码 -> [日期, [当天报过的信号]]
        self.state.setdefault("halted", [])
        self.state.setdefault("summed", {})         # 市场 -> 已发收盘小结的日期
        self.state.setdefault("brief", {})          # 盘前卡片 -> 上次查到什么时候

    def _load(self, name: str, default):
        try:
            with open(os.path.join(self.folder, name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def _save(self, name: str, data) -> None:
        path = os.path.join(self.folder, name)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(path + ".tmp", path)

    # ---------- 数据 ----------

    def _phase(self, m: market.Market, now: dt.datetime) -> str:
        """open 盘中，warm 开盘前准备，settle 等着发收盘小结，其余为空。"""
        t = market.local(m, now)
        day = t.date().isoformat()
        if t.weekday() >= 5 or self.holiday.get(m.key) == day:
            return ""
        if market.slot(m, t) is not None:
            return "open"
        minute = t.hour * 60 + t.minute
        if m.sessions[0][0] - WARM <= minute < m.sessions[0][0]:
            return "warm"
        close = m.sessions[-1][1] + m.settle
        if close <= minute < close + SUMMARY_MINUTES and self.state["summed"].get(m.key) != day:
            return "settle"
        return ""

    def _prepare(self, t: Tick, day: str) -> None:
        """为 day 这个交易日准备日线、同刻成交量基准和当天已有的分时。"""
        rows = market.fetch_daily(t)
        days: Dict[str, Day] = {}
        try:
            days = market.fetch_minutes(t)
        except Exception:   # 没有分时只影响放量判断和走势图，其余照常
            pass
        with self.lock:
            self.rows[t.code], self.day[t.code] = rows, day
            past = self.volumes.setdefault(t.code, {})
            for d, x in days.items():
                if d < day and None not in x.volumes:
                    past[d] = [int(v) for v in x.volumes]
            for d in sorted(past)[:-KEEP_DAYS]:
                del past[d]
            if day in days:
                self.today[t.code] = (day, days[day])
        self._save("watch-volume.json", {c: v for c, v in self.volumes.items() if c in self.book.items})

    def _base(self, code: str) -> List[List[float]]:
        day = self.day.get(code, "")
        return [v for d, v in self.volumes.get(code, {}).items() if d < day]

    def _levels(self, t: Tick) -> Optional[Levels]:
        day = self.day.get(t.code)
        if not day:
            return None
        return levels(self.rows[t.code], day, t.prev if t.time.date().isoformat() == day else None)

    def _record(self, t: Tick, day: str, i: int) -> Day:
        """把这次报价记到当天的分时里。断了不超过 3 分钟就沿用上一个值补齐。"""
        if self.today.get(t.code, ("",))[0] != day:
            self.today[t.code] = (day, market.empty_day(market.market_of(t.code)))
        d = self.today[t.code][1]
        last = next((j for j in range(i - 1, max(-1, i - 5), -1) if d.prices[j] is not None), None)
        if last is not None:
            for j in range(last + 1, i):
                d.prices[j], d.volumes[j] = d.prices[last], d.volumes[last]
        d.prices[i], d.volumes[i] = t.price, t.volume
        return d

    def _fired(self, code: str, day: str) -> Set[str]:
        d, keys = self.state["fired"].get(code, ("", []))
        return set(keys) if d == day else set()

    # ---------- 轮询 ----------

    def poll(self, now: dt.datetime) -> List[dict]:
        """该查才联网，返回新信号。没有市场开着、历史数据也齐了就什么都不做。"""
        self.book.reload()
        items = self.book.items
        phases = {k: self._phase(m, now) for k, m in market.MARKETS.items()}
        due = [c for c in items if time.time() >= self.retry.get(c, 0)]
        want = []
        for c in items:
            m = market.market_of(c)
            day = market.local(m, now).date().isoformat()
            phase = phases[m.key]
            if phase in ("open", "settle") or (c in due and (c not in self.ticks or self._stale(c, phase, day))):
                want.append(c)
        with self.lock:
            for c in [c for c in self.ticks if c not in items]:
                del self.ticks[c]
        if not want:
            return []
        index = {k: INDEX[k][0] for k in market.MARKETS if any(market.market_of(c).key == k for c in want) and phases[k] == "open"}
        try:
            ticks = market.fetch_ticks(want + [c for c in index.values() if c not in want])
        except net.FetchError:
            ticks = {}
        self.index.update({k: ticks[c] for k, c in index.items() if c in ticks})
        ticks = {c: t for c, t in ticks.items() if c in want}
        self.error = "" if ticks else "自选行情暂时取不到，正在重试"
        for c in want:
            if c not in ticks:          # 退市、代码失效或断网：非交易时段 2 分钟后再试
                self.retry[c] = time.time() + 120
        with self.lock:
            self.ticks.update(ticks)
        loads = 0
        for c, t in ticks.items():
            m = market.market_of(c)
            day = market.local(m, now).date().isoformat()
            if loads < 6 and c in due and self._stale(c, phases[m.key], day):
                loads += 1   # 每轮最多准备 6 只，免得开盘时耽误报价
                try:
                    self._prepare(t, day if phases[m.key] else t.time.date().isoformat())
                except Exception:
                    self.retry[c] = time.time() + 120
        events: List[dict] = []
        with self.lock:
            for key, m in market.MARKETS.items():
                got = {c: t for c, t in ticks.items() if market.market_of(c).key == key}
                if got and phases[key] == "open":
                    events += self._session(m, got, now)
                elif got and phases[key] == "settle" and not any(
                        self._stale(c, "settle", market.local(m, now).date().isoformat()) and time.time() >= self.retry.get(c, 0)
                        for c in got):      # 刚启动时等历史数据备齐再发小结；取失败的不等
                    events += self._close(m, got, now)
        if events:
            self._save("watch-state.json", self.state)
        return events

    def _stale(self, code: str, phase: str, day: str) -> bool:
        return code not in self.day or (bool(phase) and self.day[code] != day)

    def _session(self, m: market.Market, ticks: Dict[str, Tick], now: dt.datetime) -> List[dict]:
        here = market.local(m, now)
        day, i = here.date().isoformat(), market.slot(m, here)
        if i is None:
            return []
        # A 股 9:25 的撮合价就是开盘价；其余市场开盘前的报价不算
        opening = dt.time(9, 25) if m.key == "A" else dt.time(9, 30)
        live = {c: t for c, t in ticks.items() if t.time.date() == here.date() and t.time.time() >= opening}
        if not live:
            if i >= 10 and all(t.time.date() < here.date() for t in ticks.values()):
                self.holiday[m.key] = day   # 开盘 10 分钟后报价都还停在以前：休市
            return []
        out = []
        big = self.index.get(m.key)
        big = big.price / big.prev - 1 if big and big.time.date() == here.date() else None
        small = self._small()
        for c, t in live.items():
            item = self.book.items.get(c)
            if item is None:
                continue
            first = (c, day) not in self.seen
            if self.day.get(c) == day:      # 历史数据备好后才算看过，免得把早已成立的状态当成刚发生
                self.seen.add((c, day))
            fired = self._fired(c, day)
            if t.halted != (c in self.state["halted"]):
                (self.state["halted"].append if t.halted else self.state["halted"].remove)(c)
                found = [Trigger("halt" if t.halted else "resume", "停牌" if t.halted else "复牌", 0, "现价 %g" % t.price, True)]
            elif t.halted:
                continue
            else:
                found = detect(item, t, self._levels(t) if self.day.get(c) == day else None,
                               self._record(t, day, i), self._base(c), i, fired, big, c in small)
            for x in found:
                fired.add(x.key)
                if x.key.startswith(("atr/", "tide/")):     # 直接越过高档时，低档不再补报；自己在动的报过了，随大盘的也不再报
                    kind, step, way = x.key.split("/")
                    fired.update("%s/%g/%s" % (n, k, way) for n in {kind, "tide"} for k in ATR_STEPS if k <= float(step))
                out.append(self._event(c, item.name, x, now, day, review=first and i > LATE_SLOT and not x.urgent))
            self.state["fired"][c] = [day, sorted(fired)]
        if m.key == "A":
            self._total(live, day)
        return out

    def _small(self) -> Set[str]:
        """市值占比很小的持仓。没填股数的、自选里写明 all 的不算。"""
        value = {c: x.shares * self.ticks[c].price * RATE[market.market_of(c).key]
                 for c, x in self.book.items.items() if x.shares and c in self.ticks}
        total = sum(value.values())
        return {c for c, v in value.items() if v < SMALL * total and not self.book.items[c].pinned}

    def _holdings(self, day: str) -> List[Tuple[str, float, float]]:
        """填了股数的 A 股持仓：(代码, 昨天市值, 今天盈亏)。今天没有报价的（停牌）盈亏算 0。"""
        out = []
        for c, x in self.book.items.items():
            t = self.ticks.get(c)
            if x.shares and t and market.market_of(c).key == "A":
                out.append((c, x.shares * t.prev, x.shares * (t.price - t.prev) if t.time.date().isoformat() == day else 0.0))
        return out

    def _total(self, live: Dict[str, Tick], day: str) -> None:
        """A 股持仓合计涨跌达标时记下来等着发。盈亏不能进网页和 events.json，所以不产生事件。"""
        rows = self._holdings(day)
        base = sum(b for _, b, _ in rows)
        move = sum(g for _, _, g in rows) / base if base else 0.0
        way = 1 if move > 0 else -1
        fired = self._fired("合计", day)
        if abs(move) >= BOOK_MOVE and str(way) not in fired:
            self.state["fired"]["合计"] = [day, sorted(fired | {str(way)})]
            self.moved.append(way)
            self._save("watch-state.json", self.state)

    def _event(self, code: str, name: str, x: Trigger, now: dt.datetime, day: str, review: bool = False) -> dict:
        return {"time": C.stamp(now), "code": code, "name": name, "kind": x.kind, "way": x.way, "side": "", "amount": 0,
                "detail": x.detail, "alert": not x.quiet, "review": review, "session": day, "trigger": list(x)}

    def _close(self, m: market.Market, ticks: Dict[str, Tick], now: dt.datetime) -> List[dict]:
        day = market.local(m, now).date().isoformat()
        self.state["summed"][m.key] = day
        rows = [t for t in ticks.values() if t.time.date().isoformat() == day and not t.halted]
        if not rows:
            self._save("watch-state.json", self.state)
            return []
        up = sum(1 for t in rows if t.price > t.prev)
        down = sum(1 for t in rows if t.price < t.prev)
        x = Trigger("summary/" + m.key, "%s收盘小结" % m.name, 0, "%d 只上涨，%d 只下跌" % (up, down))
        return [self._event("自选", "自选", x, now, day)]

    # ---------- 推送 ----------

    def hold(self, events: List[dict]) -> None:
        """把要提醒的信号放进待发队列。"""
        with self.lock:
            for e in events:
                x = Trigger(*e["trigger"])
                if e["code"] == "自选":
                    self.summaries.append(x.key.split("/")[1])
                    continue
                wait = self.tide.setdefault(market.market_of(e["code"]).key, {})
                if x.key.startswith("tide/"):
                    wait[e["code"]] = x
                    continue
                if x.key.startswith("atr/"):    # 自己也动起来了，单独发就够
                    wait.pop(e["code"], None)
                self.pending.setdefault(e["code"], []).append(x)

    def flush(self, now: dt.datetime, clock: float) -> List[dict]:
        """取出现在该发的卡片。"""
        with self.lock:
            ready = [c for c, xs in self.pending.items() if c in self.ticks
                     and (any(x.urgent for x in xs) or clock - self.sent.get(c, -MERGE_SECONDS) >= MERGE_SECONDS)]
        texts = self._news_text(ready, clock)       # 要联网，不能占着锁
        with self.lock:
            shots = [self.shot(c, self.pending.pop(c))._replace(news=texts.get(c, "")) for c in ready]
            for c in ready:
                self.sent[c] = clock
            out = [cards.many(shots, now)] if len(shots) >= 3 else [cards.single(s, now) for s in shots]
            for key, wait in self.tide.items():
                for c in [c for c in wait if c not in self.ticks or c not in self.book.items]:
                    del wait[c]
                if not wait:
                    self.tide_from.pop(key, None)
                    continue
                since = self.tide_from.setdefault(key, clock)
                if clock - since >= TIDE_WAIT and clock - self.tide_sent.get(key, -TIDE_GAP) >= TIDE_GAP:
                    t = self.index[key]
                    out.append(cards.tide(market.MARKETS[key].name, INDEX[key][1], t.price / t.prev - 1,
                                          [self.shot(c, [x]) for c, x in wait.items()], now))
                    wait.clear()
                    self.tide_sent[key] = clock
            for way in self.moved:
                rows = self._holdings(now.date().isoformat())
                base = sum(b for _, b, _ in rows)
                if base:
                    rows.sort(key=lambda r: -r[2] * way)
                    big = self.index.get("A")
                    out.append(cards.total(sum(g for _, _, g in rows) / base, big and big.price / big.prev - 1,
                                           [self.shot(c, []) for c, _, g in rows if g * way > 0], len(rows), now))
            self.moved = []
            for key in self.summaries:
                day = market.local(market.MARKETS[key], now).date()
                mine = [self.shot(c, []) for c in self.book.items if c in self.ticks
                        and market.market_of(c).key == key and self.ticks[c].time.date() == day]
                if mine:
                    out.append(cards.summary(market.MARKETS[key].name, mine, now))
            self.summaries = []
        return out

    # ---------- 公告 ----------

    def _news_text(self, codes: List[str], clock: float) -> Dict[str, str]:
        """卡片上的公告一栏：上一个交易日收盘以来的公告。只有个股有。"""
        codes = [c for c in codes if self.ticks[c].type == "股票"]
        old = [c for c in codes if clock - self.notices.get(c, (-NEWS_KEEP,))[0] >= NEWS_KEEP]
        if old:
            found, failed = news.fetch_notices(old)
            for c in old:
                self.notices[c] = (clock, None if c in failed else [n for n in found if n.code == c])
        out = {}
        for c in codes:
            rows = self.notices[c][1]
            past = [r for r in self.rows.get(c, []) if r.date < self.day.get(c, "")]
            if rows is None:
                out[c] = "公告暂时查不到"
            elif past:
                m = market.market_of(c)
                since = _beijing(m, past[-1].date, m.sessions[-1][1])
                out[c] = cards.notices(news.group([n for n in rows if n.time >= since]).get(c, [])) or "上一交易日收盘以来没有查到公告"
        return out

    def brief(self, now: dt.datetime, clock: float) -> List[dict]:
        """盘前卡片：上次以来的新公告和近期事件。没有新公告、最近也没有事件就不发。"""
        out = []
        for name, keys in (("A 股和港股", ("A", "HK")), ("美股", ("US",))):
            m = market.MARKETS[keys[0]]
            here = market.local(m, now)
            day, left = here.date(), m.sessions[0][0] - (here.hour * 60 + here.minute)
            last = self.state["brief"].get(keys[0], "")
            if here.weekday() >= 5 or not 0 < left <= BRIEF_MINUTES or clock < self.retry.get("盘前" + name, 0):
                continue
            start = _beijing(m, day.isoformat(), m.sessions[0][0] - BRIEF_MINUTES)
            if last and C.parse_stamp(last) >= start:
                continue
            with self.lock:
                small = self._small()
                codes = [c for c, x in self.book.items.items() if x.alerts == "all" and c not in small and c in self.ticks
                         and self.ticks[c].type == "股票" and market.market_of(c).key in keys]
                names = {c: self.ticks[c].name for c in codes}
            if not codes:
                continue
            found, failed = news.fetch_notices(codes)
            events, lost = news.fetch_events(codes, day.isoformat(), (day + dt.timedelta(days=BRIEF_DAYS)).isoformat())
            bad = [names[c] for c in codes if c in failed or c in lost]
            if bad and left > 15:       # 还有时间，过几分钟再查
                self.retry["盘前" + name] = clock + 300
                continue
            back = 3 if day.weekday() == 0 else 1
            since = max(C.parse_stamp(last), start - dt.timedelta(days=BRIEF_DAYS)) if last else start - dt.timedelta(days=back)
            fresh = news.group([n for n in found if since <= n.time <= now])
            soon = (day + dt.timedelta(days=3 if day.weekday() == 4 else 1)).isoformat()     # 下一个工作日
            with self.lock:
                self.state["brief"][keys[0]] = C.stamp(now)
                self._save("watch-state.json", self.state)
            if fresh or bad or any(e.date <= soon for e in events):
                out.append(cards.brief(name, day, names, fresh, events, bad, now))
        return out

    def shot(self, code: str, triggers: List[Trigger]) -> "cards.Shot":
        """画卡片要用的一只的全部数据。"""
        t, item = self.ticks[code], self.book.items[code]
        day = t.time.date().isoformat()
        lv, base = self._levels(t), self._base(code)
        d = self.today.get(code, ("", None))
        d = d[1] if d[0] == day else None
        i = max((j for j, v in enumerate(d.prices) if v is not None), default=None) if d else None
        buckets = []
        if d is not None and i is not None and i >= SURGE_MINUTES:
            for j in range(i, SURGE_MINUTES - 1, -SURGE_MINUTES):
                ratio, usual = volume_ratio(d, base, j, SURGE_MINUTES), typical(base, j, SURGE_MINUTES)
                if ratio is None or usual is None or len(buckets) >= 12:
                    break
                buckets.append((C.hm(market.SLOTS[market.market_of(code).key][j] * 60), ratio))
        return cards.Shot(item, t, lv.atr if lv else None, lv.high if lv else None, lv.low if lv else None,
                          lv.closes if lv else [], d, volume_ratio(d, base, i) if d and i is not None else None,
                          buckets[::-1], [cards.Mark(x.key, x.kind, x.way, x.detail) for x in triggers],
                          sorted(k for k in self._fired(code, day) if not k.endswith("/quiet")), ATR_STEPS[0], SURGE_TIMES)

    # ---------- 网页 ----------

    def view(self, now: dt.datetime) -> dict:
        """给网页的数据。网页没有登录，所以不含股数、成本、盈亏，也不标哪些是持仓。"""
        rows = []
        with self.lock:
            for c, item in self.book.items.items():
                m = market.market_of(c)
                row = {"code": c, "name": item.name, "market": m.name, "alerts": item.alerts,
                       "above": item.above, "below": item.below, "state": "待更新"}
                if c in self.ticks:
                    s = self.shot(c, [])
                    here = market.local(m, now)
                    fresh = -60 <= (here - s.tick.time).total_seconds() <= 180
                    row.update(type=s.tick.type, price=s.tick.price, prev=s.tick.prev, time=s.tick.time.strftime("%m-%d %H:%M"),
                               state="停牌" if s.tick.halted else "收盘" if market.slot(m, here) is None or here.weekday() >= 5
                               else "实时" if fresh else "延迟",
                               atr=s.atr, move=s.move, high=s.high, low=s.low, ratio=s.ratio, spark=[p for _, p in s.points(40)])
                rows.append(row)
            return {"rows": rows, "error": self.book.error or self.error, "steps": ATR_STEPS}


def send_test(folder: str, codes: List[str]) -> int:
    """命令行 watch test：用当前行情发测试卡片，不写数据目录。"""
    feishu = Feishu.from_env()
    if feishu is None:
        print("没有配置飞书 webhook（环境变量 ETFPULSE_FEISHU_WEBHOOK）")
        return 1
    ok = True
    for c in preview(folder, codes):
        ok = feishu.send({"msg_type": "interactive", "card": c}, waits=()) and ok
    print("已发送" if ok else "发送失败：" + feishu.error)
    return 0 if ok else 1


def preview(folder: str, codes: List[str]) -> List[dict]:
    w = Watcher(folder)
    w._save = lambda name, data: None
    w.ticks = market.fetch_ticks(codes)
    for c, t in w.ticks.items():
        w.book.items.setdefault(c, Item(c, t.name, "all"))
        w._prepare(t, t.time.date().isoformat())
    marks = [Trigger("test", "测试样例", 0, "非真实信号")]
    return [cards.single(w.shot(c, marks), C.now()) for c in w.ticks]

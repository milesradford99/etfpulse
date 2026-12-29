"""自选监测：A 股、港股、美股共用一套规则，盘中每 10 秒一次请求取全部报价。

| 信号 | 条件 | 范围 |
| 到价 | 当天从另一侧越过自己设的价位 | 全部 |
| 涨停 / 跌停 / 打开、停牌 / 复牌 | 交易所涨跌停价、停牌标记 | A 股个股和 ETF |
| 涨跌超过 ATR | 现价离昨收 ≥ 1.5 / 2.5 倍 ATR(14) | 设为“全部提醒”的 |
| 20 日新高 / 新低 | 越过前 20 日高低点，且前 5 日没有越过 | 同上 |
| 放量急涨 / 急跌 | 5 分钟成交量 ≥ 平时同一时刻 3 倍，同时价格变动 ≥ 0.25 倍 ATR | 同上，指数除外 |
| ETF 溢价 / 折价 | 离实时参考净值 ≥ 1% | A 股 ETF |

ATR 用 Wilder 平滑，只用当天之前的日线（前复权）。每种信号每只每天一次。
1.5 倍的依据：16 只三地标的最近一年里，每只约 8% 的交易日触及；1 倍有 28%，太多。
同一只 5 分钟内的多条合成一张卡片；3 只以上同时触发也合成一张。到价、涨跌停、停牌不等。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from typing import Dict, List, NamedTuple, Optional, Set, Tuple

from . import cards, market, net
from . import config as C
from .book import Book, Item
from .feishu import Feishu
from .flow import median
from .market import Bar, Day, Tick

ATR_DAYS, ATR_STEPS = 14, (1.5, 2.5)
BREAK_DAYS, BREAK_QUIET = 20, 5
SURGE_MINUTES, SURGE_TIMES, SURGE_MOVE = 5, 3.0, 0.25
PREMIUM = 0.01
KEEP_DAYS, MIN_DAYS = 20, 3     # 同刻成交量基准：最多 / 最少几天
WARM = 15                       # 开盘前几分钟开始准备历史数据
MERGE_SECONDS = 300
LATE_SLOT = 3                   # 开盘几分钟后才第一次看到，已经成立的状态只记录不提醒
SUMMARY_MINUTES = 180           # 收盘小结最晚补发到收盘后多久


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
           fired: Set[str]) -> List[Trigger]:
    """当前报价成立、当天还没报过的信号。"""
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
        hit = [k for k in ATR_STEPS if abs(move) >= k]
        if hit:
            add("atr/%g/%d" % (hit[-1], way), "%s超 %g 倍 ATR" % ("涨" if way > 0 else "跌", hit[-1]), way,
                "今天 %+.2f%%，是平时一天波动的 %.1f 倍" % (change * 100, abs(move)))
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
                add("surge/%d" % way, "放量急涨" if way > 0 else "放量急跌", way, "%d 分钟 %+.2f%%，成交是平时同一时刻的 %.1f 倍"
                    % (SURGE_MINUTES, (t.price / past - 1) * 100, ratio))
    if t.iopv > 0 and PREMIUM <= abs(t.price / t.iopv - 1) < 0.3:
        p = t.price / t.iopv - 1
        add("premium/%d" % (1 if p > 0 else -1), "溢价" if p > 0 else "折价", 0, "比参考净值%s %.2f%%" % ("高" if p > 0 else "低", abs(p) * 100))
    return out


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
        self.sent: Dict[str, float] = {}
        self.error = ""
        self.volumes: Dict[str, Dict[str, List[float]]] = self._load("watch-volume.json", {})  # 代码 -> 日期 -> 每分钟累计量
        self.state = self._load("watch-state.json", {})
        self.state.setdefault("fired", {})          # 代码 -> [日期, [当天报过的信号]]
        self.state.setdefault("halted", [])
        self.state.setdefault("summed", {})         # 市场 -> 已发收盘小结的日期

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
        try:
            ticks = market.fetch_ticks(want)
        except net.FetchError:
            ticks = {}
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
                               self._record(t, day, i), self._base(c), i, fired)
            for x in found:
                fired.add(x.key)
                if x.key.startswith("atr/"):    # 直接越过高档时，低档不再补报
                    _, step, way = x.key.split("/")
                    fired.update("atr/%g/%s" % (k, way) for k in ATR_STEPS if k <= float(step))
                out.append(self._event(c, item.name, x, now, day, review=first and i > LATE_SLOT and not x.urgent))
            self.state["fired"][c] = [day, sorted(fired)]
        return out

    def _event(self, code: str, name: str, x: Trigger, now: dt.datetime, day: str, review: bool = False) -> dict:
        return {"time": C.stamp(now), "code": code, "name": name, "kind": x.kind, "way": x.way, "side": "", "amount": 0,
                "detail": x.detail, "alert": True, "review": review, "session": day, "trigger": list(x)}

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
                else:
                    self.pending.setdefault(e["code"], []).append(x)

    def flush(self, now: dt.datetime, clock: float) -> List[dict]:
        """取出现在该发的卡片。"""
        with self.lock:
            ready = [c for c, xs in self.pending.items() if c in self.ticks
                     and (any(x.urgent for x in xs) or clock - self.sent.get(c, -MERGE_SECONDS) >= MERGE_SECONDS)]
            shots = [self.shot(c, self.pending.pop(c)) for c in ready]
            for c in ready:
                self.sent[c] = clock
            out = [cards.many(shots, now)] if len(shots) >= 3 else [cards.single(s, now) for s in shots]
            for key in self.summaries:
                day = market.local(market.MARKETS[key], now).date()
                mine = [self.shot(c, []) for c in self.book.items if c in self.ticks
                        and market.market_of(c).key == key and self.ticks[c].time.date() == day]
                if mine:
                    out.append(cards.summary(market.MARKETS[key].name, mine, now))
            self.summaries = []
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
                          sorted(self._fired(code, day)), ATR_STEPS[0], SURGE_TIMES)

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

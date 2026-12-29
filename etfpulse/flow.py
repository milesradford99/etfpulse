"""ETF 成交量异动。

基准：过去最多 20 个交易日、同一分钟成交量的中位数（1 分钟线至少 5 天样本，5 分钟线至少 10 天）。
倍数 = 今天这一分钟的成交量 ÷ 基准。只采用“可信”的历史日：当天 1 分钟量加总后与 5 分钟线逐根一致。

信号：
- 1 分钟放量：倍数 ≥ 3 且成交额 ≥ 1000 万；倍数 ≥ 5 且 ≥ 5000 万记为重点。
- 5 分钟放量：倍数 ≥ 2.5 且 ≥ 3000 万；倍数 ≥ 3 且 ≥ 1.5 亿记为重点。
- 同步放量：同一分钟 ≥ 3 只各自倍数 ≥ 2、成交额 ≥ 500 万，合计 ≥ 5000 万；合计 ≥ 1.5 亿记为重点。
"""
from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import dataclass, field
from typing import Dict, List, NamedTuple, Optional

from . import config as C
from . import net

MINUTES = range(571, 901)
# 新浪分钟线的 datalen 是线的根数，且上限为 1970（再大接口返回 null）。
# 5 分钟线每天 48 根，1970 根覆盖 41 天；1 分钟线每天 240 根，一次最多约 8 天，
# 不足 20 天的部分靠 Samples 本机缓存逐日累积。
HISTORY_BARS = 1970
Bars = Dict[int, "Bar"]          # 分钟编号 -> Bar
Volumes = Dict[int, float]       # 分钟编号 -> 成交量（基准只需要量）


class Bar(NamedTuple):
    volume: float
    amount: float
    open: float = 0.0
    close: float = 0.0


@dataclass
class Signal:
    t: int            # 当日秒数
    code: str         # ETF 代码，或“组合”
    kind: str
    side: str
    amount: float
    detail: str
    urgent: bool


# ---------- 分钟线解析 ----------

def parse_minutes(text: str, scale: int, now: dt.datetime) -> Dict[int, Bars]:
    """新浪分钟线 -> {日期整数: {分钟: Bar}}。只保留已走完的线，并做量价一致性校验。"""
    rows = json.loads(net.jsonp_body(text))
    ref = now - dt.timedelta(seconds=10)
    today, cutoff = C.date_int(ref.date()), C.sec(ref) // 60
    out: Dict[int, Bars] = {}
    for r in rows:
        day = r.get("day", "")
        if len(day) != 19 or day[10] != " " or not day.endswith(":00"):
            continue
        d = dt.date.fromisoformat(day[:10])
        if d.weekday() > 4:
            continue
        di = C.date_int(d)
        minute = int(day[11:13]) * 60 + int(day[14:16])
        if di > today or (di == today and minute > cutoff) or not C.grid(minute, scale):
            continue
        try:
            o, h, l, c = (float(r[k]) for k in ("open", "high", "low", "close"))
            vol, amt = float(r["volume"]), float(r["amount"])
        except (KeyError, ValueError):
            continue
        if not (l > 0 and h >= max(o, c) and l <= min(o, c) and h < 1e6 and 0 <= vol < 1e14
                and vol == int(vol) and 0 <= amt < 1e16):
            continue
        if vol > 0 and amt > 0 and not (l * 0.995 - 0.002 <= amt / vol <= h * 1.005 + 0.002):
            continue
        out.setdefault(di, {})[minute] = Bar(vol, amt, o, c)
    return out


def fetch_minutes(code: str, scale: int, count: int, now: dt.datetime) -> Dict[int, Bars]:
    url = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData"
           "?symbol=%s&scale=%d&ma=no&datalen=%d" % (C.symbol(code), scale, count))
    return parse_minutes(net.get(url, net.SINA_REF), scale, now)


# ---------- 基准 ----------

def confirmed(one: Optional[Bars], five: Optional[Bars]) -> bool:
    """1 分钟线加总与 5 分钟线逐根一致，且至少 36 根 5 分钟线。"""
    if not one or not five or 575 not in five or 900 not in five:
        return False
    hits = 0
    for m in range(575, 901, 5):
        if not C.grid(m, 5):
            continue
        parts = [one[i].volume for i in range(m - 4, m + 1) if i in one]
        if m not in five:
            if parts:
                return False
            continue
        if not parts or five[m].volume != sum(parts):
            return False
        hits += 1
    return hits >= 36


def full(five: Optional[Bars]) -> bool:
    return bool(five) and all(m in five for m in range(575, 901, 5) if C.grid(m, 5))


def median(xs: List[float]) -> float:
    xs = sorted(xs)
    n = len(xs)
    return (xs[n // 2] + xs[(n - 1) // 2]) / 2


@dataclass
class Base:
    n: Dict[int, int] = field(default_factory=dict)
    ref: Dict[int, float] = field(default_factory=dict)


def stats(days: List[Volumes], k: int) -> Base:
    base = Base()
    days = days[-20:]
    for m in MINUTES:
        if not C.comparable(m, k):
            continue
        vals = [d[m] for d in days if m in d]
        if vals:
            base.n[m] = len(vals)
            base.ref[m] = median(vals)
    return base


def ratio(bar: Optional[Bar], base: Base, m: int, k: int) -> float:
    if bar is None or not C.comparable(m, k):
        return -1.0
    if base.n.get(m, 0) < (5 if k == 1 else 10) or base.ref.get(m, 0) <= 0:
        return -1.0
    return round(bar.volume / base.ref[m], 5)


class DayData:
    """某只 ETF 当天的分钟线和基准。"""

    def __init__(self, one_ref: Base, five_ref: Base):
        self.one_ref, self.five_ref = one_ref, five_ref
        self.one: Bars = {}
        self.five: Bars = {}
        self.last_one = 0
        self.last_five = 0

    def merge(self, one: Optional[Bars], five: Optional[Bars]) -> None:
        for m in MINUTES:
            if one and m in one:
                self.one[m] = one[m]
                self.last_one = max(self.last_one, m)
            if five and m in five:
                self.five[m] = five[m]
                self.last_five = max(self.last_five, m)
            # 5 分钟线还没出来时，用 5 根 1 分钟线拼
            if C.grid(m, 5) and m not in self.five and m <= self.last_one \
                    and all(i in self.one for i in range(m - 4, m + 1)):
                parts = [self.one[i] for i in range(m - 4, m + 1)]
                self.five[m] = Bar(sum(b.volume for b in parts), sum(b.amount for b in parts),
                                   parts[0].open, parts[-1].close)
                self.last_five = max(self.last_five, m)


class Samples:
    """本机缓存的历史分钟量（每只 ETF 一个文件，最多 20 天）。"""

    def __init__(self):
        self.asof = 0
        self.one: Dict[int, Volumes] = {}
        self.five: Dict[int, Volumes] = {}

    @staticmethod
    def _vol(bars: Bars, k: int) -> Volumes:
        return {m: b.volume for m, b in bars.items() if C.comparable(m, k)}

    def update(self, one: Dict[int, Bars], five: Dict[int, Bars], today: int) -> None:
        if self.one and max(self.one) not in one:  # 缓存与新数据接不上，重建
            self.one.clear()
            self.five.clear()
        for d in sorted(five):
            if d >= today:
                continue
            ok = confirmed(one.get(d), five[d])
            if ok:
                self.one[d] = self._vol(one[d], 1)
            if ok or full(five[d]):
                self.five[d] = self._vol(five[d], 5)
        for store in (self.one, self.five):
            for d in sorted(store)[:-20]:
                del store[d]
        self.asof = today

    def day_data(self) -> Optional[DayData]:
        # 1 分钟与 5 分钟样本按各自的日期集合计算：某天 1 分钟线校验失败时
        # 只缺这一天的 1 分钟样本，不应让整只 ETF 当天都没有基准。
        if len(self.one) < 5 or len(self.five) < 5:
            return None
        return DayData(stats([self.one[d] for d in sorted(self.one)], 1),
                       stats([self.five[d] for d in sorted(self.five)], 5))

    def to_json(self) -> dict:
        return {"asof": self.asof,
                "one": {str(d): {str(m): v for m, v in x.items()} for d, x in self.one.items()},
                "five": {str(d): {str(m): v for m, v in x.items()} for d, x in self.five.items()}}

    @classmethod
    def from_json(cls, d: dict) -> "Samples":
        s = cls()
        s.asof = int(d.get("asof", 0))
        s.one = {int(k): {int(m): float(v) for m, v in x.items()} for k, x in d.get("one", {}).items()}
        s.five = {int(k): {int(m): float(v) for m, v in x.items()} for k, x in d.get("five", {}).items()}
        return s


# ---------- 检测 ----------

def _volume_signal(out: List[Signal], code: str, bar: Bar, base: Base, m: int, k: int, r: float) -> None:
    if k == 1:
        if r < 3 or bar.amount < 1e7:
            return
        urgent = r >= 5 and bar.amount >= 5e7
    else:
        if r < 2.5 or bar.amount < 3e7:
            return
        urgent = r >= 3 and bar.amount >= 1.5e8
    detail = "同刻 %.2f 倍 · %d 日中位数\n成交量 %s 份，中位数 %s 份\n新浪财经 · 已完成分钟线" % (
        r, base.n[m], format(int(bar.volume), ","), format(round(base.ref[m]), ","))
    out.append(Signal(m * 60, code, "%d分钟放量" % k, "", bar.amount, detail, urgent))


def detect_minutes(funds: Dict[str, DayData], start: int, end: int) -> List[Signal]:
    out: List[Signal] = []
    for m in range(max(571, start), min(end, 900) + 1):
        if not C.grid(m, 1):
            continue
        hot = []
        for code, d in funds.items():
            bar = d.one.get(m)
            r = ratio(bar, d.one_ref, m, 1)
            if r >= 2 and bar.amount >= 5e6:
                hot.append((code, bar, r))
            if r >= 3:
                _volume_signal(out, code, bar, d.one_ref, m, 1, r)
            if m % 5 == 0:
                r5 = ratio(d.five.get(m), d.five_ref, m, 5)
                if r5 >= 2.5:
                    _volume_signal(out, code, d.five[m], d.five_ref, m, 5, r5)
        total = sum(b.amount for _, b, _ in hot)
        if len(hot) >= 3 and total >= 5e7:
            hot.sort(key=lambda x: -x[1].amount)
            lines = ["%d 只同一分钟放量 · 合计 %s" % (len(hot), C.cash(total))]
            lines += ["%s %s　%.2f 倍　%s" % (c, C.tracked(c), r, C.cash(b.amount)) for c, b, r in hot]
            lines.append("新浪财经 · 已完成分钟线，成交额不等于净流入。")
            same = len({C.tracked(c) for c, _, _ in hot}) == 1
            out.append(Signal(m * 60, "组合", "同指数同步" if same else "跨指数同步", "", total,
                              "\n".join(lines), total >= 1.5e8))
    return out


def score(date: dt.date, d: DayData, k: int, now: dt.datetime) -> dict:
    """给界面用：最新一根 k 分钟线的量、额和倍数。"""
    bars, base = (d.one, d.one_ref) if k == 1 else (d.five, d.five_ref)
    last = d.last_one if k == 1 else d.last_five
    if last >= 898:  # 收盘集合竞价那几根不比较，显示最后一根可比的
        alt = 897 if k == 1 else 895
        if alt in bars:
            last = alt
    if last <= 0 or last not in bars:
        return {}
    bar = bars[last]
    r = ratio(bar, base, last, k)
    if C.active(now):
        t = last * 60
        if C.session(t) != C.session(C.sec(now)) or C.sec(now) - t > k * 60 + 45:
            r = -1
    return {("minuteTime" if k == 1 else "time5"): "%s %s" % (date.isoformat(), C.hm(last * 60)),
            "volume%d" % k: bar.volume, "amount%d" % k: bar.amount, "n%d" % k: base.n.get(last, 0),
            "ratio%d" % k: (r if r >= 0 else None)}


def record(date: dt.date, last_seen: Dict[str, int], start: int, signals: List[Signal],
           backfill: bool, now: dt.datetime) -> List[dict]:
    """去重（同一品种同类信号 5 分钟内只记一次），并区分实时提醒与补记复盘。"""
    out = []
    s_now = C.sec(now)
    for s in sorted(signals, key=lambda x: x.t):
        key = "%s/%s/%s" % (s.code, s.kind, s.side)
        prev = last_seen.get(key)
        if prev is not None and s.t - prev < 300:
            continue
        review = (backfill or s.t < start or not C.active(now) or s_now < s.t or s_now - s.t > 75
                  or C.session(s.t) != C.session(s_now))
        out.append({"time": "%s %02d:%02d:%02d" % (date.isoformat(), s.t // 3600, s.t // 60 % 60, s.t % 60),
                    "kind": s.kind, "code": s.code, "side": s.side, "amount": round(s.amount, 2),
                    "detail": s.detail, "review": review, "alert": (not review) and s.urgent})
        last_seen[key] = s.t
    return out


# ---------- 状态 ----------

class FundState:
    def __init__(self, code: str):
        self.code = code
        self.data: Optional[DayData] = None
        self.loaded_at = 0
        self.retry = 0


class MinuteFlow:
    """管理 22 只 ETF 的分钟线与基准缓存。"""

    def __init__(self, folder: str):
        self.cache = os.path.join(folder, "etf-baselines")
        os.makedirs(self.cache, exist_ok=True)
        self.date: Optional[dt.date] = None
        self.funds: Dict[str, FundState] = {}
        self.last_seen: Dict[str, int] = {}
        self.start = 0

    def roll(self, now: dt.datetime) -> None:
        if self.date != now.date():
            self.date = now.date()
            self.funds = {c: FundState(c) for c in C.ETF_CODES}
            self.last_seen = {}
            self.start = C.sec(now)

    def _path(self, code: str) -> str:
        return os.path.join(self.cache, code + ".json")

    def _restore(self, code: str) -> Samples:
        try:
            with open(self._path(code), encoding="utf-8") as f:
                return Samples.from_json(json.load(f))
        except (OSError, ValueError, KeyError):
            return Samples()

    def _store(self, code: str, s: Samples) -> None:
        tmp = self._path(code) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(s.to_json(), f)
        os.replace(tmp, self._path(code))

    def load(self, code: str, now: dt.datetime) -> Optional[DayData]:
        today = C.date_int(now.date())
        samples = self._restore(code)
        data = samples.day_data() if samples.asof == today else None
        if data is not None:
            if now.weekday() < 5 and C.sec(now) >= 34270:
                one = fetch_minutes(code, 1, 243, now).get(today)
                five = fetch_minutes(code, 5, 51, now).get(today)
                data.merge(one, five)
            return data
        five = fetch_minutes(code, 5, HISTORY_BARS, now)
        one = fetch_minutes(code, 1, HISTORY_BARS, now)
        samples.update(one, five, today)
        data = samples.day_data()
        if data is not None:
            self._store(code, samples)
            data.merge(one.get(today), five.get(today))
        return data

    def update_recent(self, code: str, now: dt.datetime) -> None:
        f = self.funds[code]
        today = C.date_int(now.date())
        one = fetch_minutes(code, 1, 13, now).get(today)
        five = None
        minute = C.sec(now) // 60
        if minute % 5 == 0 or f.data.last_five < minute // 5 * 5 - 5:
            five = fetch_minutes(code, 5, 6, now).get(today)
        f.data.merge(one, five)
        f.loaded_at = C.sec(now)

    def ready(self) -> Dict[str, DayData]:
        return {c: f.data for c, f in self.funds.items() if f.data is not None}

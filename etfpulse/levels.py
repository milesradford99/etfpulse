"""日线序列：均线、量比，以及“支撑区 / 压力区”。

支撑压力区的算法：
1. 收集候选价位并给权重：MA5/MA10（1）、MA20/MA60（2）、近 1/2/5/20/60 日最高最低（2）、
   近 42 日的局部高低点（1.4）、近 42 日未回补缺口的上下沿（1.3）。
2. 用 ATR14（下限为收盘价的 0.3%）做尺度。
3. 只看离收盘价超过 0.065×ATR 的候选；0.14×ATR 以内的归为一簇；
   得分 = (自身权重 + 0.65 × 簇内权重和) ÷ (1 + 距离/ATR)^1.5，得分最高那一簇的范围就是该区。
4. 区间太窄（< 0.04×ATR）时两边各放宽 0.025×ATR；一个候选都没有时取收盘价 ± 0.72×ATR。
"""
from __future__ import annotations

from typing import List, Optional, Sequence, Tuple

Row = list  # [date, open, high, low, close, volume|None]


def rnd(v: float, k: int) -> float:
    return round(v * k) / k


def _avg(xs: Sequence[float], n: int) -> float:
    return sum(xs[-n:]) / n


def atr14(highs, lows, closes) -> float:
    n = len(closes)
    tr = [max(highs[i], closes[i - 1]) - min(lows[i], closes[i - 1]) for i in range(n - 14, n)]
    return max(sum(tr) / 14, closes[-1] * 0.003)


def candidates(highs: List[float], lows: List[float], closes: List[float]) -> List[Tuple[float, float]]:
    n = len(closes)
    out = [(_avg(closes, k), 1.0 if k < 20 else 2.0) for k in (5, 10, 20, 60)]
    for k in (1, 2, 5, 20, 60):
        out.append((min(lows[n - k:]), 2.0))
        out.append((max(highs[n - k:]), 2.0))
    for i in range(n - 42, n - 2):
        if highs[i] == max(highs[i - 2:i + 3]):
            out.append((highs[i], 1.4))
        if lows[i] == min(lows[i - 2:i + 3]):
            out.append((lows[i], 1.4))
        # 向上跳空且至今未回补
        if lows[i] > highs[i - 1] and min(lows[i:]) > highs[i - 1]:
            out += [(lows[i], 1.3), (highs[i - 1], 1.3)]
        # 向下跳空且至今未回补
        if highs[i] < lows[i - 1] and max(highs[i:]) < lows[i - 1]:
            out += [(highs[i], 1.3), (lows[i - 1], 1.3)]
    return out


def band(cands: List[Tuple[float, float]], close: float, atr: float, side: int) -> List[float]:
    """side=+1 求压力区，-1 求支撑区。"""
    lo = hi = close + side * atr * 0.72
    best = -1.0
    near = 0.065 * atr
    for price, weight in cands:
        if (price - close) * side <= near:
            continue
        cluster = {}
        c_lo = c_hi = price
        for p2, w2 in cands:
            if (p2 - close) * side > near and abs(p2 - price) <= 0.14 * atr:
                cluster[p2] = w2
                c_lo, c_hi = min(c_lo, p2), max(c_hi, p2)
        score = (weight + 0.65 * sum(cluster.values())) / ((abs(price - close) / atr + 1) ** 1.5)
        if score > best:
            best, lo, hi = score, c_lo, c_hi
    if hi - lo < 0.04 * atr:
        lo, hi = lo - 0.025 * atr, hi + 0.025 * atr
    return [rnd(lo, 100), rnd(hi, 100)]


class Series:
    """一个指数截至某个交易日的日线，以及由此算出的观察位。"""

    def __init__(self, rows: List[Row], source: str):
        if len(rows) < 61:
            raise ValueError("日线不足")
        self.rows = rows
        self.source = source
        self.date = rows[-1][0]
        self.fetched = ""
        self.watch: Optional[dict] = None
        tail = rows[-61:]
        highs = [float(r[2]) for r in tail]
        lows = [float(r[3]) for r in tail]
        closes = [float(r[4]) for r in tail]
        self.close = closes[-1]
        self.previous = closes[-2]
        self.ma20 = rnd(_avg(closes, 20), 10000)
        self.ma60 = rnd(_avg(closes, 60), 10000)
        vols = [r[5] if len(r) > 5 else None for r in rows[-6:]]
        if all(v and v > 0 for v in vols):
            self.relative_volume = vols[-1] * 5 / sum(vols[:-1])  # 当日量 ÷ 前 5 日均量
        else:
            self.relative_volume = 0.0
        atr = atr14(highs, lows, closes)
        cands = candidates(highs, lows, closes)
        self.atr = atr
        self.support = band(cands, self.close, atr, -1)
        self.pressure = band(cands, self.close, atr, 1)

    def carry(self, prev: Optional["Series"]) -> None:
        """继承前一交易日的“突破 / 破位区”，用于次日观察回踩或反抽。"""
        if prev is None:
            return
        if prev.date == self.date:
            self.watch = prev.watch
            return
        if len(self.rows) < 2 or self.rows[-2][0] != prev.date:
            return
        last = self.rows[-1]
        if prev.watch:
            lo, hi = prev.watch["zone"]
            up = prev.watch["side"] == "up"
            if (up and last[3] > hi) or (not up and last[2] < lo) or lo <= self.close <= hi:
                self.watch = prev.watch
        if self.close > prev.pressure[1] and self.relative_volume > 1:
            self.watch = {"since": self.date, "side": "up", "zone": list(prev.pressure)}
        elif self.close < prev.support[0]:
            self.watch = {"since": self.date, "side": "down", "zone": list(prev.support)}

    def describe(self) -> dict:
        d = {"base": self.date, "ma20": self.ma20, "ma60": self.ma60, "support": self.support,
             "pressure": self.pressure, "baseClose": self.close, "dailySource": self.source}
        if self.watch:
            d["watch"] = self.watch
        if self.relative_volume > 0:
            d["volumeRatio"] = rnd(self.relative_volume, 10000)
        return d

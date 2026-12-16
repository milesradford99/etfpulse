"""指数信号：上破压力 / 跌破支撑、前次突破区回踩、MA20/MA60 穿越。每种信号每天每个指数只发一次。"""
from __future__ import annotations

import datetime as dt
import json
import os
from typing import List

from . import config as C
from .levels import Series
from .quotes import Quote


def close_to(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.025, b * 2.5e-5)


def _price(v: float) -> str:
    return "%.2f" % v


class IndexTracker:
    def __init__(self, folder: str):
        self.path = os.path.join(folder, "idx_alerts.json")
        try:
            with open(self.path, encoding="utf-8") as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {}

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False)
        os.replace(tmp, self.path)

    def _emit(self, st: dict, out: List[dict], q: Quote, s: Series, key: str, kind: str, level: float) -> None:
        if st.get(key):
            return
        st[key] = True
        out.append({
            "time": C.stamp(q.time), "code": q.code, "name": C.name(q.code), "kind": kind, "side": "",
            "price": q.price, "level": level, "source": q.source, "base": s.date, "alert": True,
            "detail": "现价 %s，观察位 %s，基准日 %s" % (_price(q.price), _price(level), s.date),
        })

    def _average(self, st: dict, out: List[dict], q: Quote, s: Series, label: str, ma: float) -> None:
        side = 1 if q.price > ma else -1 if q.price < ma else 0
        crossed = side != 0 and st.get(label + "Side", 1 if s.close >= ma else -1) != side
        if crossed and st.get(label + "Confirm"):  # 连续两次报价确认，过滤来回抖动
            self._emit(st, out, q, s, label + str(side), ("上穿" if side > 0 else "下穿") + label, ma)
            st[label + "Side"] = side
            crossed = False
        st[label + "Confirm"] = crossed

    def observe(self, q: Quote, s: Series, now: dt.datetime) -> List[dict]:
        today = now.date().isoformat()
        out: List[dict] = []
        if not C.recent(q.time, now) or s.date >= today or not close_to(q.prev, s.close):
            return out
        if self.state.get("date") != today:
            self.state = {"date": today}
        st = self.state.setdefault(q.code, {})
        t = C.stamp(q.time)
        if t <= st.get("time", ""):
            return out
        st["time"] = t
        for side in (1, -1):
            up = side > 0
            base = "up" if up else "down"
            level = s.pressure[1] if up else s.support[0]
            gap = (q.price - level) * side
            if gap > 0:
                self._emit(st, out, q, s, base, "上破压力" if up else "跌破支撑", level)
            elif not st.get(base):
                if side * ((q.high if up else q.low) - level) > 0:
                    self._emit(st, out, q, s, "seen_" + base, "曾上破后回落" if up else "曾跌破后收回", level)
            elif gap < 0:
                self._emit(st, out, q, s, "back_" + base, "回落至压力线下" if up else "收回支撑线", level)
        if s.watch:
            lo, hi = s.watch["zone"]
            if s.watch["side"] == "up":
                if q.price < lo:
                    self._emit(st, out, q, s, "lost_old", "跌穿前次突破区", lo)
                elif q.price <= hi:
                    self._emit(st, out, q, s, "test_old", "回踩前次突破区", hi)
                elif q.low <= hi:
                    self._emit(st, out, q, s, "held_old", "回踩后重回原压力区上方", hi)
            else:
                if q.price > hi:
                    self._emit(st, out, q, s, "recovered_old", "收复前次破位区", hi)
                elif q.price >= lo:
                    self._emit(st, out, q, s, "test_old", "反抽前次破位区", lo)
                elif q.high >= lo:
                    self._emit(st, out, q, s, "failed_old", "反抽后仍在原支撑区下方", lo)
        self._average(st, out, q, s, "MA20", s.ma20)
        self._average(st, out, q, s, "MA60", s.ma60)
        return out

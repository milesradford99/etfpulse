import datetime as dt
import os

from etfpulse import config as C
from etfpulse.flow import Bar

FIX = os.path.join(os.path.dirname(__file__), "fixtures")


def fixture(name: str) -> str:
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


def trading_days(end: dt.date, n: int):
    days, d = [], end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= dt.timedelta(days=1)
    return sorted(days)


def flat_day(volume: float = 1000.0, price: float = 4.0):
    """一天完整的 1 分钟线和对应的 5 分钟线，每分钟量相同。"""
    one = {m: Bar(volume, volume * price) for m in range(571, 901) if C.grid(m, 1)}
    five = {m: Bar(volume * 5, volume * 5 * price) for m in range(575, 901, 5) if C.grid(m, 5)}
    return one, five


def daily_rows(n: int = 130, start: float = 100.0, step: float = 0.0, end: dt.date = dt.date(2026, 12, 15)):
    """n 根日线：收盘价按 step 线性变化，振幅固定 1%。"""
    rows = []
    for i, d in enumerate(trading_days(end, n)):
        c = start + step * i
        rows.append([d.isoformat(), c, c * 1.005, c * 0.995, c, 1000000])
    return rows

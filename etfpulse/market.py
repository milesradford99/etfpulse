"""自选用的三地市场（A 股、港股、美股）：代码写法、交易时段、报价和历史数据的解析。

- 代码统一写成 sh601857、hk00700、usAAPL；指数写成 sh000300、hkHSI、us.INX。
- 报价时间是当地时间；Session 里的分钟编号与 config.py 一致，一分钟用它的结束时刻编号。
- 三地都用腾讯接口，一次请求可以混查。成交量单位各市场不同，只拿来和同一品种自己比较。
"""
from __future__ import annotations

import datetime as dt
import json
import re
from typing import Dict, List, NamedTuple, Optional, Tuple
from zoneinfo import ZoneInfo

from . import config as C
from . import net


class Market(NamedTuple):
    key: str
    name: str
    zone: dt.tzinfo
    sessions: Tuple[Tuple[int, int], ...]  # 当地时间的分钟数
    settle: int                            # 收盘后几分钟收盘价才确定（港股有收盘竞价）


MARKETS = {
    "A": Market("A", "A 股", C.CN, ((570, 690), (780, 900)), 3),
    "HK": Market("HK", "港股", ZoneInfo("Asia/Hong_Kong"), ((570, 720), (780, 960)), 12),
    "US": Market("US", "美股", ZoneInfo("America/New_York"), ((570, 960),), 5),
}
SLOTS = {k: [m for a, b in v.sessions for m in range(a + 1, b + 1)] for k, v in MARKETS.items()}
ALIAS = {"HSI": "hkHSI", "HSTECH": "hkHSTECH", "HSCEI": "hkHSCEI", "SPX": "us.INX", "IXIC": "us.IXIC",
         "DJI": "us.DJI", "NDX": "us.NDX"}


def market_of(code: str) -> Market:
    return MARKETS[{"hk": "HK", "us": "US"}.get(code[:2], "A")]


def normalize(text: str) -> str:
    """把常见写法统一成内部代码；认不出来就抛 ValueError。纯 6 位数字按股票或 ETF 处理，指数要写 sh / sz。"""
    s = text.strip()
    if re.match(r"^us\.?[A-Z][A-Z.]*$", s):  # 小写 us 开头、后面大写，才当作前缀，免得和 USB 这类代码混淆
        return s
    s = s.upper()
    if s[:2] == "HK" and s[2:] in ALIAS:
        s = s[2:]
    if s in ALIAS:
        return ALIAS[s]
    m = re.match(r"^(SH|SZ|BJ)([0-9]{6})$", s)
    if m:
        return m.group(1).lower() + m.group(2)
    m = re.match(r"^([0-9]{6})(?:\.(SH|SS|SZ|BJ))?$", s)
    if m:
        n = m.group(1)
        place = {"SS": "sh"}.get(m.group(2) or "", (m.group(2) or "").lower())
        return (place or ("bj" if n[0] in "48" or n[:2] == "92" else "sh" if n[0] in "569" else "sz")) + n
    m = re.match(r"^(?:HK)?([0-9]{1,5})(?:\.HK)?$", s)
    if m:
        return "hk" + m.group(1).zfill(5)
    m = re.match(r"^([A-Z]{1,5}(?:\.[A-Z])?)(?:\.US)?$", s)
    if m:
        return "us" + m.group(1)
    raise ValueError("认不出代码 %s。写法示例：601857、00700.HK、AAPL，指数写 sh000300、HSI、SPX" % text)


# ---------- 时间 ----------

def local(market: Market, now: dt.datetime) -> dt.datetime:
    """北京时间 -> 当地时间，都不带时区。夏令时由系统的时区数据处理。"""
    return now.replace(tzinfo=C.CN).astimezone(market.zone).replace(tzinfo=None)


def slot(market: Market, t: dt.datetime) -> Optional[int]:
    """当地时间 t 落在当天第几个交易分钟（从 0 开始）；不在交易时段返回 None。收盘后 1 分钟内算最后一分钟。"""
    s = C.sec(t)
    for a, b in market.sessions:
        if a * 60 <= s < b * 60 + 60:
            return SLOTS[market.key].index(min(s // 60 + 1, b))
    return None


# ---------- 报价 ----------

class Tick(NamedTuple):
    code: str
    name: str
    type: str                # 股票 / ETF / 指数
    time: dt.datetime        # 当地时间
    price: float
    prev: float
    open: float
    high: float
    low: float
    volume: float
    feed: str                # 查历史数据用的代码，美股要带交易所后缀
    limit_up: float = 0.0    # 只有 A 股有涨跌停价，没有时为 0
    limit_down: float = 0.0
    halted: bool = False
    iopv: float = 0.0        # ETF 实时参考净值，没有时为 0


_LINE = re.compile(r'v_(?:r_)?([A-Za-z0-9.]+)="([^"]*)"')
_TIME = ("%Y%m%d%H%M%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S")


def _time(s: str) -> dt.datetime:
    for f in _TIME:
        try:
            return dt.datetime.strptime(s, f)
        except ValueError:
            continue
    raise ValueError("时间格式不对: %s" % s)


def _num(f: List[str], i: int) -> float:
    try:
        return max(0.0, float(f[i]))
    except (ValueError, IndexError):
        return 0.0


def parse_ticks(text: str) -> Dict[str, Tick]:
    out = {}
    for m in _LINE.finditer(text):
        code, f = m.group(1), m.group(2).split("~")
        try:
            key = market_of(code).key
            kind = f[{"A": 61, "HK": 63, "US": 56}[key]]
            price, prev = float(f[3]), float(f[4])
            if price <= 0 or prev <= 0:
                continue
            type_ = "指数" if kind == "ZS" else "ETF" if "ETF" in kind or "FUND" in kind else "股票"
            a = key == "A" and type_ != "指数"
            name = re.sub(r"ETF-.+$", "ETF", f[1].replace(" ", ""))     # 美股 ETF 名称带发行商，太长
            out[code] = Tick(code, name, type_, _time(f[30]), price, prev, _num(f, 5),
                             _num(f, 33) or price, _num(f, 34) or price, _num(f, 6),
                             "us" + f[2] if key == "US" else code,
                             _num(f, 47) if a else 0.0, _num(f, 48) if a else 0.0, a and f[40] == "S",
                             _num(f, 78) if a and type_ == "ETF" else 0.0)
        except (ValueError, IndexError):
            continue
    return out


def fetch_ticks(codes: List[str]) -> Dict[str, Tick]:
    out = {}
    for i in range(0, len(codes), 50):
        # 港股的普通接口慢 15 分钟，带 r_ 的才是实时
        q = ",".join("r_" + c if c.startswith("hk") else c for c in codes[i:i + 50])
        out.update(parse_ticks(net.get("https://qt.gtimg.cn/q=" + q, net.QQ_REF, "gb18030")))
    return {c: t for c, t in out.items() if c in codes}


# ---------- 历史 ----------

class Bar(NamedTuple):
    date: str
    open: float
    close: float
    high: float
    low: float


class Day(NamedTuple):
    """一天里每个交易分钟的价格和当日累计成交量；还没走到的分钟是 None。"""
    prices: List[Optional[float]]
    volumes: List[Optional[float]]


def parse_daily(text: str, feed: str) -> List[Bar]:
    d = json.loads(text)["data"][feed]
    rows = [Bar(r[0], *(float(x) for x in r[1:5])) for r in d.get("qfqday") or d.get("day") or []]
    return [r for r in rows if min(r[1:]) > 0 and r.high >= r.low]


def fetch_daily(t: Tick) -> List[Bar]:
    key = market_of(t.code).key
    path = "fqkline" if key == "A" or t.type == "指数" else key.lower() + "fqkline"
    return parse_daily(net.get("https://web.ifzq.gtimg.cn/appstock/app/%s/get?param=%s,day,,,120,qfq" % (path, t.feed),
                               net.QQ_REF), t.feed)


def empty_day(market: Market) -> Day:
    n = len(SLOTS[market.key])
    return Day([None] * n, [None] * n)


def parse_minutes(text: str, feed: str) -> Dict[str, Day]:
    """五日分时 -> {日期: Day}。中间没有成交的分钟沿用上一分钟。"""
    market = market_of(feed)
    where = {m: i for i, m in enumerate(SLOTS[market.key])}
    out = {}
    for d in json.loads(text)["data"][feed]["data"]:
        day = empty_day(market)
        last = -1
        for row in d["data"]:
            f = row.split()
            i = where.get(int(f[0][:2]) * 60 + int(f[0][2:]))
            if i is None or i <= last or float(f[1]) <= 0:
                continue
            for j in range(last + 1, i):
                day.prices[j] = day.prices[last] if last >= 0 else float(f[1])
                day.volumes[j] = day.volumes[last] if last >= 0 else 0.0
            day.prices[i], day.volumes[i] = float(f[1]), float(f[2])
            last = i
        if last >= 0:
            out["%s-%s-%s" % (d["date"][:4], d["date"][4:6], d["date"][6:])] = day
    return out


def fetch_minutes(t: Tick) -> Dict[str, Day]:
    path = "dayus" if market_of(t.code).key == "US" else "day"
    return parse_minutes(net.get("https://web.ifzq.gtimg.cn/appstock/app/%s/query?code=%s" % (path, t.feed), net.QQ_REF), t.feed)

"""实时报价：新浪、腾讯并发抓取，取时间最新的一条；中证独有的指数用中证官网补。"""
from __future__ import annotations

import datetime as dt
import json
import re
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from . import config as C
from . import net

_LINE = re.compile(r'(?:var hq_str_|v_)((?:sh|sz|bj)[0-9]{6})="([^"]*)"')
# 新浪、腾讯批量接口里要请求的代码（中证独有指数不在其中）
SYMBOLS = {C.symbol(c): c for c in C.INDEX_CODES if not C.csi_only(c)}
SYMBOLS.update({C.symbol(c): c for c in C.ETF_CODES})


def valid_ohlc(o: float, h: float, l: float, c: float) -> bool:
    return min(o, h, l, c) > 0 and h >= max(o, c) and l <= min(o, c) and h < 1e7


@dataclass
class Quote:
    code: str
    source: str
    time: dt.datetime
    price: float
    prev: float
    open: float
    high: float
    low: float
    volume: float = 0.0   # 份 / 股
    amount: float = 0.0   # 元

    def check(self) -> "Quote":
        if not valid_ohlc(self.open, self.high, self.low, self.price) or self.prev <= 0:
            raise ValueError("报价异常")
        if C.is_etf(self.code):
            # 成交额不能明显低于 成交量 × 最低价
            slack = (100 * self.high if self.source == "腾讯行情" else 0) + 2
            if self.volume <= 0 or self.amount <= 0 or self.amount < self.volume * self.low - slack:
                raise ValueError("成交量异常")
        return self

    def to_json(self) -> dict:
        d = {"price": self.price, "prev": self.prev, "time": C.stamp(self.time), "source": self.source,
             "open": self.open, "high": self.high, "low": self.low}
        if self.volume > 0:
            d["volume"] = self.volume
        if self.amount > 0:
            d["amount"] = self.amount
        return d


def _f(x: str) -> float:
    return float(x)


def parse_sina(text: str) -> Dict[str, Quote]:
    out = {}
    for m in _LINE.finditer(text):
        code = SYMBOLS.get(m.group(1))
        if not code:
            continue
        f = m.group(2).split(",")
        try:
            if not C.is_etf(code) and C.name(code) != f[0].replace(" ", ""):
                continue
            t = dt.datetime.strptime(f[30] + " " + f[31], "%Y-%m-%d %H:%M:%S")
            mult = 100 if m.group(1).startswith("sh") and not C.is_etf(code) else 1
            out[code] = Quote(code, "新浪财经", t, _f(f[3]), _f(f[2]), _f(f[1]), _f(f[4]), _f(f[5]),
                              mult * _f(f[8]), _f(f[9])).check()
        except (ValueError, IndexError):
            continue
    return out


def parse_qq(text: str) -> Dict[str, Quote]:
    out = {}
    for m in _LINE.finditer(text):
        sym = m.group(1)
        code = "000985" if sym == "sh000985" else SYMBOLS.get(sym)
        if not code:
            continue
        f = m.group(2).split("~")
        try:
            if f[2] != code or (not C.is_etf(code) and C.name(code) != f[1].replace(" ", "")):
                continue
            pva = f[35].split("/")
            if C.is_etf(code) and (_f(pva[0]) != _f(f[3]) or _f(pva[1]) != _f(f[6])):
                continue
            t = dt.datetime.strptime(f[30], "%Y%m%d%H%M%S")
            amount = _f(pva[2]) if len(pva) > 2 else 0.0
            out[code] = Quote(code, "腾讯行情", t, _f(f[3]), _f(f[4]), _f(f[5]), _f(f[33]), _f(f[34]),
                              100 * _f(f[6]), amount).check()
        except (ValueError, IndexError):
            continue
    return out


def parse_csi(code: str, text: str) -> Quote:
    d = json.loads(text)["data"]
    head, last = d["intraDayHeader"], d["intraDayPerfList"][-1]
    if head["indexCode"] != code or last["indexCode"] != code or last["indexName"] != C.name(code) \
            or head["tradeDate"] != last["tradeDate"]:
        raise ValueError("中证标的或日期不符")
    t = dt.datetime.strptime(last["tradeDate"] + " " + last["tradeTime"], "%Y-%m-%d %H:%M:%S")
    return Quote(code, "中证指数", t, float(last["current"]), float(head["closePre"]), float(head["openToday"]),
                 float(last["high"]), float(last["low"]), float(head.get("tradingVol") or 0)).check()


def sina_text() -> str:
    return net.get("https://hq.sinajs.cn/list=" + ",".join(SYMBOLS), net.SINA_REF, "gb18030")


def fetch_sina() -> Dict[str, Quote]:
    return parse_sina(sina_text())


def fetch_qq() -> Dict[str, Quote]:
    return parse_qq(net.get("https://qt.gtimg.cn/q=sh000985," + ",".join(SYMBOLS), net.QQ_REF, "gb18030"))


def fetch_csi(code: str) -> Quote:
    url = "https://www.csindex.com.cn/csindex-home/perf/index-perf-oneday?indexCode=" + code
    return parse_csi(code, net.get(url, net.CSI_REF))


def merge(into: Dict[str, Quote], q: Optional[Quote], ref: dt.datetime) -> None:
    """同一品种有多家报价时，保留最新的一条。"""
    if q is None or q.time > ref + dt.timedelta(seconds=5) or q.time.date() < ref.date() - dt.timedelta(days=16):
        return
    old = into.get(q.code)
    if (old is None or (C.recent(q.time, ref) and not C.recent(old.time, ref))
            or q.time.date() > old.time.date()
            or (C.active(ref) and q.time > old.time + dt.timedelta(seconds=3))):
        into[q.code] = q


def snapshot(pool: ThreadPoolExecutor, sources: Optional[List[Callable[[], Dict[str, Quote]]]] = None) -> Dict[str, Quote]:
    sources = sources or [fetch_sina, fetch_qq]
    out: Dict[str, Quote] = {}
    futures = [pool.submit(f) for f in sources]
    done, _ = wait(futures, timeout=6)
    for fu in done:
        try:
            for q in fu.result().values():
                merge(out, q, C.now())
        except Exception:
            pass
    ref = C.now()
    need = [c for c in C.INDEX_CODES if (C.csi_only(c) or c == "899050")
            and (c not in out or (C.active(ref) and not C.recent(out[c].time, ref)))]
    futures = [pool.submit(fetch_csi, c) for c in need]
    done, _ = wait(futures, timeout=8)
    for fu in done:
        try:
            merge(out, fu.result(), C.now())
        except Exception:
            pass
    return out

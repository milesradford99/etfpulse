"""指数日线：腾讯 / 新浪 / 中证官网，按指数选来源，缓存到本机。"""
from __future__ import annotations

import datetime as dt
import json
import os
from typing import Dict, List, Optional

from . import config as C
from . import net
from .levels import Series
from .quotes import valid_ohlc


def last_complete_day(now: dt.datetime) -> dt.date:
    """最近一个已收盘的交易日（15:05 之前的当天不算，周末顺延到周五）。"""
    d = now.date()
    if now.weekday() < 5 and now.time() >= dt.time(15, 5):
        return d
    d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def _build(rows: List[list], end: dt.date, source: str) -> Series:
    items: Dict[str, list] = {}
    for r in rows:
        day = dt.date.fromisoformat(r[0])
        if day > end or day.weekday() > 4:
            continue
        o, h, l, c = (float(x) for x in r[1:5])
        if not valid_ohlc(o, h, l, c) or r[0] in items:
            raise ValueError("日线校验失败")
        v = r[5] if len(r) > 5 and r[5] and float(r[5]) > 0 else None
        items[r[0]] = [r[0], o, h, l, c, round(float(v)) if v else None]
    keys = sorted(items)
    if len(keys) < 120 or (end - dt.date.fromisoformat(keys[-1])).days > 15:
        raise ValueError("公开行情不完整")
    return Series([items[k] for k in keys[-520:]], source)


def parse_qq(code: str, text: str) -> List[list]:
    sym = C.symbol(code)
    d = json.loads(text)["data"][sym]
    qt = d["qt"][sym]
    if qt[2] != code or qt[1].replace(" ", "") != C.name(code):
        raise ValueError("腾讯标的不符")
    # 腾讯日线列顺序：日期 开 收 高 低 量(手)
    return [[r[0], r[1], r[3], r[4], r[2], float(r[5]) * 100 if len(r) > 5 else None] for r in d["day"]]


def parse_sina(text: str) -> List[list]:
    rows = json.loads(net.jsonp_body(text))
    return [[r["day"], r["open"], r["high"], r["low"], r["close"], r.get("volume")] for r in rows]


def parse_csi(code: str, text: str) -> List[list]:
    d = json.loads(text)
    rows = d["data"]
    if str(d.get("code")) != "200" or not rows or rows[-1].get("indexNameCn") != C.name(code):
        raise ValueError("中证标的未核对")
    out = []
    for r in rows:
        if r["indexCode"] != code:
            raise ValueError("中证标的不符")
        t = r["tradeDate"]
        out.append(["%s-%s-%s" % (t[:4], t[4:6], t[6:]), r["open"], r["high"], r["low"], r["close"], r.get("tradingVol")])
    return out


def fetch(code: str, source: str, end: dt.date) -> Series:
    sym = C.symbol(code)
    if source == "腾讯行情":
        rows = parse_qq(code, net.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=%s,day,,,522," % sym, net.QQ_REF))
    elif source == "新浪财经":
        rows = parse_sina(net.get("https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData"
                                  "?symbol=%s&scale=240&ma=no&datalen=522" % sym, net.SINA_REF))
    else:
        start = (end - dt.timedelta(days=900)).strftime("%Y%m%d")
        rows = parse_csi(code, net.get("https://www.csindex.com.cn/csindex-home/perf/index-perf?indexCode=%s"
                                       "&startDate=%s&endDate=%s" % (code, start, end.strftime("%Y%m%d")), net.CSI_REF))
    return _build(rows, end, source)


def sources(code: str) -> List[str]:
    if code == "000985":
        return ["中证指数", "腾讯行情"]
    if C.csi_only(code):
        return ["中证指数"]
    if code == "899050":
        return ["新浪财经", "中证指数"]
    if code.startswith("39"):
        return ["新浪财经", "腾讯行情"]
    return ["新浪财经", "腾讯行情", "中证指数"]


class DailyStore:
    def __init__(self, folder: str):
        self.folder = os.path.join(folder, "daily")
        os.makedirs(self.folder, exist_ok=True)

    def _path(self, code: str) -> str:
        return os.path.join(self.folder, "idx_%s.json" % code)

    def load(self, code: str) -> Optional[Series]:
        try:
            with open(self._path(code), encoding="utf-8") as f:
                d = json.load(f)
            s = Series(d["bars"], d["source"])
            s.watch = d.get("watch")
            s.fetched = d.get("fetched", "")
            return s
        except (OSError, ValueError, KeyError):
            return None

    def save(self, code: str, s: Series) -> None:
        tmp = self._path(code) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"code": code, "source": s.source, "bars": s.rows, "watch": s.watch, "fetched": s.fetched},
                      f, ensure_ascii=False)
        os.replace(tmp, self._path(code))

    def refresh(self, code: str, old: Optional[Series], now: dt.datetime) -> Optional[Series]:
        """必要时重新下载；返回新序列，不需要或失败时返回 None。"""
        end = last_complete_day(now)
        if old is not None and old.date >= end.isoformat() and old.fetched == now.date().isoformat():
            return None
        best: Optional[Series] = None
        for src in sources(code):
            try:
                s = fetch(code, src, end)
            except Exception:
                continue
            if best is None or s.date > best.date:
                best = s
            if best.date >= end.isoformat():
                break
        if best is None:
            return None
        best.carry(old)
        best.fetched = now.date().isoformat()
        self.save(code, best)
        return best

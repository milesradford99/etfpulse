"""指数分时：腾讯分时为主，中证独有指数用中证官网，新浪 1 分钟线兜底。"""
from __future__ import annotations

import datetime as dt
import json
from typing import Dict, Optional

from . import config as C
from . import net


class Day:
    def __init__(self, source: str):
        self.source = source
        self.date: Optional[dt.date] = None
        self.prices: Dict[str, float] = {}
        self.last: Optional[dt.datetime] = None

    def add(self, t: dt.datetime, price: float, now: dt.datetime) -> None:
        if t > now + dt.timedelta(seconds=5) or price <= 0:
            return
        if self.date is None:
            self.date = t.date()
        if t.date() != self.date:
            raise ValueError("跨日数据")
        self.prices[t.strftime("%H:%M")] = price
        if self.last is None or t > self.last:
            self.last = t

    def result(self, code: str) -> dict:
        return {"code": code, "source": self.source, "date": self.date.isoformat() if self.date else "",
                "rows": [[k, v] for k, v in sorted(self.prices.items())]}


def parse_qq(code: str, text: str, now: dt.datetime) -> Day:
    sym = C.symbol(code)
    d = json.loads(text)
    if d.get("code") != 0:
        raise ValueError("分时查询失败")
    body = d["data"][sym]
    qt = body["qt"][sym]
    date = body["data"]["date"]
    if qt[2] != code or qt[1].replace(" ", "") != C.name(code) or not qt[30].startswith(date):
        raise ValueError("标的或日期不符")
    day = Day("腾讯行情")
    base = dt.datetime.strptime(date, "%Y%m%d")
    for row in body["data"]["data"]:
        f = row.split()
        if len(f) >= 2 and len(f[0]) == 4:
            day.add(base.replace(hour=int(f[0][:2]), minute=int(f[0][2:])), float(f[1]), now)
    return day


def parse_csi(code: str, text: str, now: dt.datetime) -> Day:
    d = json.loads(text)
    if str(d.get("code")) != "200":
        raise ValueError("中证分时暂不可用")
    data = d["data"]
    if data["intraDayHeader"]["indexCode"] != code:
        raise ValueError("中证代码不符")
    date = data["intraDayHeader"]["tradeDate"]
    day = Day("中证指数")
    for r in data["intraDayPerfList"]:
        if r["tradeDate"] != date or r["indexCode"] != code or r["indexName"] != C.name(code):
            raise ValueError("中证标的或日期不符")
        day.add(dt.datetime.strptime(date + " " + r["tradeTime"], "%Y-%m-%d %H:%M:%S"), float(r["current"]), now)
    return day


def parse_sina(text: str, now: dt.datetime) -> Day:
    day = Day("新浪财经")
    for r in json.loads(net.jsonp_body(text)):
        c, h, l = float(r["close"]), float(r["high"]), float(r["low"])
        if l > 0 and l <= c <= h:
            t = dt.datetime.strptime(r["day"], "%Y-%m-%d %H:%M:%S")
            if day.date is not None and t.date() != day.date:
                day = Day("新浪财经")  # 只要最后一天
            day.add(t, c, now)
    return day


def fetch(code: str) -> dict:
    if code not in C.INDEX_CODES:
        return {}
    sym = C.symbol(code)
    if code.startswith("93"):
        order = ["csi"]
    elif code == "000985":
        order = ["qq", "csi"]
    elif code.startswith("39"):
        order = ["qq", "sina"]
    else:
        order = ["qq", "sina", "csi"]
    best = Day("")
    for src in order:
        now = C.now()
        try:
            if src == "qq":
                day = parse_qq(code, net.get("https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=" + sym,
                                             net.QQ_REF), now)
            elif src == "sina":
                day = parse_sina(net.get("https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService."
                                         "getKLineData?symbol=%s&scale=1&ma=no&datalen=245" % sym, net.SINA_REF), now)
            else:
                day = parse_csi(code, net.get("https://www.csindex.com.cn/csindex-home/perf/index-perf-oneday"
                                              "?indexCode=" + code, net.CSI_REF), now)
        except Exception:
            continue
        if day.last is not None and (best.last is None or day.last > best.last):
            best = day
        if best.last is not None and (not C.active(now) or best.last >= now - dt.timedelta(minutes=3)):
            break
    return best.result(code)

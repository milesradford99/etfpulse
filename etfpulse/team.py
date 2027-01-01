"""国家队动向：盘中看宽基 ETF 集中放量（疑似），晚上用交易所公布的 ETF 份额确认。

没有任何公开渠道实时披露国家队的买卖，这里给的是两级证据：
- 盘中（疑似）：把 22 只 ETF 当天所有“5 分钟放量”（门槛同 flow.py）的成交额累加，
  累计越过 100 / 200 / 400 / 800 亿元时各记一次。正在走的这一根用实时报价累计（见 Live），不等它走完。
- 收盘后（确认）：当日份额 − 上一交易日份额，乘以收盘价，得到净申购 / 净赎回金额。
  份额是交易所的清算数据，但不披露申购人，所以仍是“全市场净申赎”，不等于国家队一家。

盘中方向：放量那几根线的涨跌（按成交额加权）与最近 3 个已确认交易日的净申赎方向一致才给方向，
否则写“方向不明”。单看涨跌判断方向不可靠，回测数字见 README。
"""
from __future__ import annotations

import datetime as dt
import json
import os
from typing import Callable, Dict, List, NamedTuple, Optional

from . import config as C
from . import flow, net
from .quotes import Quote

LEVELS = (100, 200, 400, 800)  # 亿元
TREND_DAYS = 3
KEEP_DAYS = 8                  # 保存多少个交易日的份额
FRESH_MINUTES = 10             # 越档的那根线超过这么久才看到，就只记录不提醒

Fetch = Callable[..., str]


def sign(v: float) -> int:
    return (v > 0) - (v < 0)


def yi(v: float) -> str:
    return "%.1f 亿元" % (abs(v) / 1e8)


# ---------- 盘中 ----------

class Live:
    """用实时报价的当日累计量，算出正在走的 5 分钟线已经成交了多少。

    每根线从“开始后的第一次报价”起算，所以只会少算、不会多算：
    它一旦达到放量门槛，走完的整根线必然也达到，提前提醒不会增加误报。
    """

    def __init__(self) -> None:
        self.date: Optional[dt.date] = None
        self.first: Dict[str, tuple] = {}             # 代码 -> (分钟编号, 起点报价)
        self.bars: Dict[str, Dict[int, flow.Bar]] = {}  # 正式的分钟线抓到之前先用它

    def roll(self, day: dt.date) -> None:
        if self.date != day:
            self.date, self.first, self.bars = day, {}, {}

    def feed(self, quotes: Dict[str, Quote], now: dt.datetime) -> int:
        """返回这次有多少只 ETF 的报价是实时的。"""
        self.roll(now.date())
        fresh = 0
        for code, q in quotes.items():
            if code not in C.TRACKS or not C.recent(q.time, now):
                continue
            fresh += 1
            m = C.sec(q.time) // 300 * 5 + 5
            if code not in self.first or self.first[code][0] != m:
                self.first[code] = (m, q)
            a = self.first[code][1]
            if q.volume > a.volume and q.amount > a.amount:
                self.bars.setdefault(code, {})[m] = flow.Bar(q.volume - a.volume, q.amount - a.amount, a.price, q.price)
        return fresh


class Surge(NamedTuple):
    total: float                # 累计放量成交额
    signed: float               # 上涨的线记正、下跌的线记负
    last: int                   # 最近一根放量线的分钟编号
    funds: Dict[str, List[float]]  # 代码 -> [成交额, 带方向的成交额]


def surge(funds: Dict[str, flow.DayData], live: Optional[Live] = None, day: Optional[dt.date] = None) -> Surge:
    use_live = live is not None and (day is None or live.date == day)
    total = signed = 0.0
    last = 0
    by: Dict[str, List[float]] = {}
    for code, d in funds.items():
        bars = dict(live.bars.get(code, {})) if use_live else {}
        bars.update(d.five)  # 正式的分钟线优先
        for m, bar in bars.items():
            if bar.amount < 3e7 or flow.ratio(bar, d.five_ref, m, 5) < 2.5:
                continue
            s = sign(bar.close - bar.open) * bar.amount
            total += bar.amount
            signed += s
            last = max(last, m)
            row = by.setdefault(code, [0.0, 0.0])
            row[0] += bar.amount
            row[1] += s
    return Surge(total, signed, last, by)


def direction(signed: float, trend: Optional[float]) -> int:
    return sign(signed) if trend is not None and sign(signed) == sign(trend) else 0


def level_of(total: float) -> int:
    return max([x for x in LEVELS if total >= x * 1e8], default=0)


def surge_event(s: Surge, trend: Optional[float], reached: int, now: dt.datetime) -> Optional[dict]:
    """累计放量越过新的一档时给出一条记录。一次越过多档只记最高的。"""
    level = level_of(s.total)
    if level <= reached:
        return None
    way = direction(s.signed, trend)
    price = "偏涨" if s.signed > 0 else "偏跌" if s.signed < 0 else "涨跌相抵"
    asof = C.hm(min(s.last * 60, C.sec(now)))
    lines = ["截至 %s，宽基 ETF 当天累计异常放量 %s（越过 %d 亿元）" % (asof, yi(s.total), level),
             "放量时价格%s；%s" % (price, trend_text(trend))]
    top = sorted(s.funds.items(), key=lambda x: -x[1][0])[:5]
    lines += ["%s %s　%s%s" % (c, C.name(c), yi(a), "　涨" if g > 0 else "　跌" if g < 0 else "") for c, (a, g) in top]
    lines.append("盘中推断，无法辨认买卖方；以当晚交易所公布的份额为准。")
    lag = C.sec(now) // 60 - s.last
    review = (not C.active(now)) or lag < -5 or lag > FRESH_MINUTES
    return {"time": C.stamp(now), "code": "国家队", "level": level, "amount": round(s.total, 2),
            "kind": {1: "疑似买入", -1: "疑似卖出", 0: "大额异动"}[way],
            "side": {1: "买入", -1: "卖出", 0: "方向不明"}[way],
            "detail": "\n".join(lines), "alert": True,
            "review": review,
            "card": {"fields": [["当天累计放量", yi(s.total)], ["截至（北京时间）", asof], ["放量时价格", price],
                                ["近 %d 日已确认" % TREND_DAYS, "数据不足" if trend is None else signed_yi(trend)]],
                     "title": "放量最多的 ETF",
                     "rows": [[C.name(c), yi(a), sign(g), a / 1e8] for c, (a, g) in top],
                     "note": lines[-1]}}


def signed_yi(v: float) -> str:
    return "净%s %s" % ("申购" if v >= 0 else "赎回", yi(v))


def trend_text(trend: Optional[float]) -> str:
    if trend is None:
        return "近 %d 日份额数据不足" % TREND_DAYS
    return "近 %d 个已确认交易日合计净%s %s" % (TREND_DAYS, "申购" if trend >= 0 else "赎回", yi(trend))


# ---------- 份额 ----------

def parse_sse(text: str, day: str) -> Dict[str, float]:
    """上交所某一天全部 ETF 的份额（万份 -> 份）。还没公布时返回空。"""
    out = {}
    for r in json.loads(text)["result"]:
        if r["STAT_DATE"] == day and r["SEC_CODE"] in C.TRACKS and float(r["TOT_VOL"]) > 0:
            out[r["SEC_CODE"]] = float(r["TOT_VOL"]) * 1e4
    return out


def parse_szse(text: str, code: str) -> Dict[str, float]:
    """深交所某只 ETF 一段日期的份额 -> {日期: 份}。"""
    out = {}
    for r in json.loads(text)[0]["data"]:
        v = float(r["current_size"].replace(",", ""))
        if r["fund_code"].strip() == code and v > 0:  # 有的行代码后面带空格
            out[r["size_date"]] = v * 1e4
    return out


def parse_closes(text: str) -> Dict[str, float]:
    return {r["day"][:10]: float(r["close"]) for r in json.loads(net.jsonp_body(text)) if float(r["close"]) > 0}


SSE = ("https://query.sse.com.cn/commonQuery.do?isPagination=true&pageHelp.pageSize=2000&pageHelp.pageNo=1"
       "&pageHelp.beginPage=1&pageHelp.cacheSize=1&pageHelp.endPage=1"
       "&sqlId=COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L&STAT_DATE=")
SZSE = ("https://www.szse.cn/api/report/ShowReport/data?SHOWTYPE=JSON&CATALOGID=scsj_fund_jjgm&TABKEY=tab1"
        "&jjlb=ETF&txtDm=%s&txtStart=%s&txtEnd=%s")
CLOSES = ("https://quotes.sina.cn/cn/api/jsonp_v2.php/=/CN_MarketDataService.getKLineData"
          "?symbol=%s&scale=240&ma=no&datalen=15")
SH = [c for c in C.ETF_CODES if C.symbol(c).startswith("sh")]
SZ = [c for c in C.ETF_CODES if C.symbol(c).startswith("sz")]


class Shares:
    """最近几个交易日的 ETF 份额和收盘价，存在 shares.json。"""

    def __init__(self, folder: str):
        self.path = os.path.join(folder, "shares.json")
        self.shares: Dict[str, Dict[str, float]] = {}   # 日期 -> 代码 -> 份
        self.closes: Dict[str, Dict[str, float]] = {}   # 日期 -> 代码 -> 元
        self.reported = ""                              # 已发到哪一步：日期/1 沪市，日期/2 两市到齐
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            self.shares, self.closes, self.reported = d["shares"], d["closes"], d["reported"]
        except (OSError, ValueError, KeyError):
            pass

    def save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"shares": self.shares, "closes": self.closes, "reported": self.reported}, f)
        os.replace(tmp, self.path)

    def lacks(self, day: str, codes: List[str]) -> List[str]:
        have, px = self.shares.get(day, {}), self.closes.get(day, {})
        return [c for c in codes if c not in have or c not in px]

    def refresh(self, days: List[str], get: Fetch = net.get) -> bool:
        """补齐 days（升序的交易日）里缺的份额。单个来源失败不影响其余。返回是否有新数据。"""
        fresh: Dict[str, Dict[str, float]] = {}
        for day in days:
            if any(c not in self.shares.get(day, {}) for c in SH):
                try:
                    fresh.setdefault(day, {}).update(parse_sse(get(SSE + day, net.SSE_REF), day))
                except (net.FetchError, ValueError, KeyError, TypeError):
                    pass
        for code in SZ:
            missing = [d for d in days if code not in self.shares.get(d, {})]
            if not missing:
                continue
            try:
                got = parse_szse(get(SZSE % (code, missing[0], missing[-1]), net.SZSE_REF), code)
            except (net.FetchError, ValueError, KeyError, IndexError, TypeError):
                continue
            for d in missing:
                if d in got:
                    fresh.setdefault(d, {})[code] = got[d]
            if not any(d in got for d in missing):
                break  # 深交所统一公布，第一只还没有就不必再问其余的
        changed = False
        for d, x in fresh.items():
            for c, v in x.items():
                if self.shares.setdefault(d, {}).get(c) != v:
                    self.shares[d][c] = v
                    changed = True
        for code in C.ETF_CODES:
            need = [d for d in days if code in self.shares.get(d, {}) and code not in self.closes.get(d, {})]
            if not need:
                continue
            try:
                px = parse_closes(get(CLOSES % C.symbol(code), net.SINA_REF))
            except (net.FetchError, ValueError, KeyError, TypeError):
                continue
            for d in need:
                if d in px:
                    self.closes.setdefault(d, {})[code] = px[d]
                    changed = True
        if changed:
            for store in (self.shares, self.closes):
                for d in sorted(store)[:-KEEP_DAYS]:
                    del store[d]
            self.save()
        return changed

    def net(self, day: str, prev: str) -> Dict[str, float]:
        """每只 ETF 在 day 的净申购金额（负数为净赎回）。

        价格单日变动超过 21%（涨跌停上限是 20%）说明发生了份额拆分或合并，这一天不计算这只。
        """
        out = {}
        a, b, pa, pb = (x.get(d, {}) for x, d in
                        ((self.shares, prev), (self.shares, day), (self.closes, prev), (self.closes, day)))
        for c in C.ETF_CODES:
            if c in a and c in b and c in pa and c in pb and abs(pb[c] / pa[c] - 1) <= 0.21:
                out[c] = (b[c] - a[c]) * pb[c]
        return out

    def days(self, calendar: List[str]) -> List[dict]:
        """最近各交易日的净申赎，新的在前。日期必须在 calendar 里相邻，避免跨日相减。"""
        out = []
        for prev, day in zip(calendar, calendar[1:]):
            x = self.net(day, prev)
            if x:
                out.append({"date": day, "net": sum(x.values()), "funds": x,
                            "missing": [c for c in C.ETF_CODES if c not in x],
                            "complete": not self.lacks(day, C.ETF_CODES) and not self.lacks(prev, C.ETF_CODES)})
        return out[::-1]


def trend(days: List[dict], today: str) -> Optional[float]:
    done = [d["net"] for d in days if d["date"] < today and d["complete"]][:TREND_DAYS]
    return sum(done) if len(done) == TREND_DAYS else None


def confirm_event(d: dict, days: List[dict], now: dt.datetime) -> dict:
    """d 是最新交易日。上交所通常当晚先公布，深交所更晚，所以可能先只有沪市。"""
    x, total = d["funds"], d["net"]
    buy = total >= 0
    word = "净申购" if buy else "净赎回"
    scope = "宽基 ETF" if d["complete"] else "沪市 %d 只宽基 ETF（深市待公布）" % len(x)
    lines = ["%s %s合计%s %s" % (d["date"], scope, word, yi(total))]
    ranked = sorted(x.items(), key=lambda i: -i[1])
    ins = ["%s +%.1f 亿" % (C.name(c), v / 1e8) for c, v in ranked if v >= 1e8][:5]
    outs = ["%s −%.1f 亿" % (C.name(c), -v / 1e8) for c, v in reversed(ranked) if v <= -1e8][:5]
    if ins:
        lines.append("净申购：" + "，".join(ins))
    if outs:
        lines.append("净赎回：" + "，".join(outs))
    past = [(y["date"][5:], sum(v for c, v in y["funds"].items() if c in x)) for y in days if y["date"] < d["date"]]
    if past:
        lines.append("同口径前几日：" + "，".join("%s %+.0f 亿" % (day, v / 1e8) for day, v in past[:4]))
    if d["complete"] and d["missing"]:
        lines.append("疑似份额拆分，未计入 %d 只：%s" % (len(d["missing"]), "、".join(C.name(c) for c in d["missing"])))
    lines.append("交易所份额 × 收盘价估算；交易所不披露申购人，不等于国家队一家的买卖。")
    fields = [["交易日", d["date"]], ["合计", signed_yi(total)],
              ["范围", "两市 %d 只" % len(x) if d["complete"] else "沪市 %d 只，深市待公布" % len(x)]]
    if past:
        fields.append(["前一日（同口径）", signed_yi(past[0][1])])
    moves = sorted(((c, v) for c, v in x.items() if abs(v) >= 1e8), key=lambda i: -abs(i[1]))[:8]
    note = lines[-1] if not (d["complete"] and d["missing"]) else lines[-2] + "。" + lines[-1]
    return {"card": {"fields": fields, "title": "变动最大的 ETF", "note": note,
                     "rows": [[C.name(c), "%+.1f 亿" % (v / 1e8), sign(v), v / 1e8] for c, v in moves],
                     "past": [[day, v / 1e8] for day, v in past[:5][::-1]] + [[d["date"][5:], total / 1e8]]},
            "time": C.stamp(now), "code": "国家队", "kind": "份额" + word, "side": "买入" if buy else "卖出",
            "amount": round(abs(total), 2), "detail": "\n".join(lines), "alert": True, "day": d["date"],
            "partial": not d["complete"]}

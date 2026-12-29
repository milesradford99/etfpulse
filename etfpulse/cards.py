"""飞书卡片：能画图的不写字。图用飞书卡片自带的图表组件（VChart），不用上传图片。

限制：请求体不能超过 20 KB，所以走势图最多取 60 个点；图表组件不支持函数，文字标签都写进分类名里。
颜色沿用 A 股习惯：红涨绿跌、红买绿卖。这对红绿经过色弱区分检查，同时总配有正负号。
"""
from __future__ import annotations

import datetime as dt
from typing import Dict, List, NamedTuple, Optional, Tuple

from . import config as C
from . import market
from .book import Item
from .market import Day, Tick
from .news import Event, Notice

UP, DOWN, GREY = "#C8322B", "#2FA872", "#8A94A3"
LINE, AVERAGE = "#3B7DDD", "#C98A1B"
POINTS = 60


class Mark(NamedTuple):
    key: str
    kind: str
    way: int
    detail: str


class Shot(NamedTuple):
    item: Item
    tick: Tick
    atr: Optional[float]
    high: Optional[float]
    low: Optional[float]
    closes: List[Tuple[str, float]]
    day: Optional[Day]
    ratio: Optional[float]                  # 到现在的累计成交量是平时同一时刻的几倍
    buckets: List[Tuple[str, float]]        # 最近每 5 分钟的倍数
    marks: List[Mark]
    fired: List[str]                        # 当天触发过的信号
    step: float                             # 提醒门槛：几倍 ATR、几倍成交量，画成参考线
    times: float
    news: str = ""                          # 公告一栏，写好的 markdown；ETF 和指数为空

    @property
    def change(self) -> float:
        return self.tick.price / self.tick.prev - 1

    @property
    def move(self) -> Optional[float]:
        return (self.tick.price - self.tick.prev) / self.atr if self.atr else None

    def points(self, limit: int = POINTS) -> List[Tuple[str, float]]:
        if self.day is None:
            return []
        slots = market.SLOTS[market.market_of(self.tick.code).key]
        rows = [(C.hm(slots[i] * 60), p) for i, p in enumerate(self.day.prices) if p is not None]
        step = -(-len(rows) // limit) or 1
        return rows[::-1][::step][::-1]     # 从最新的往前取，保证最后一点在图上


# ---------- 组件 ----------

def tone(way: float) -> str:
    return "red" if way > 0 else "green" if way < 0 else "grey"


def paint(text: str, way: float) -> str:
    return "<font color='%s'>%s</font>" % (tone(way), text)


def plain(s: str) -> str:
    """名称里的 * 会被当成加粗（例如 *ST）。"""
    return s.replace("*", "＊")


def kpis(items: List[Tuple[str, str, float]]) -> dict:
    """一排大数字：(标题, 数值, 涨跌方向)。"""
    return {"tag": "column_set", "flex_mode": "trisect" if len(items) == 3 and max(len(v) for _, v, _ in items) < 10 else "bisect", "horizontal_spacing": "small", "columns": [
        {"tag": "column", "width": "weighted", "weight": 1, "elements": [
            {"tag": "markdown", "text_size": "notation", "content": paint(k, 0)},
            {"tag": "markdown", "text_size": "heading-3", "content": "**%s**" % (paint(v, way) if way else v)}]}
        for k, v, way in items]}


def note(text: str, now: str) -> dict:
    return {"tag": "note", "elements": [{"tag": "plain_text", "content": "%s\n%s · etfpulse" % (text, C.both_clocks(now))}]}


def wrap(title: str, color: str, elements: List[dict]) -> dict:
    return {"config": {"wide_screen_mode": True}, "elements": elements,
            "header": {"template": color, "title": {"tag": "plain_text", "content": title}}}


def _chart(title: str, spec: dict, height: int) -> dict:
    head = {"text": title, "textStyle": {"fontSize": 13}, "padding": {"top": 0, "bottom": 8}}
    return {"tag": "chart", "aspect_ratio": "16:9", "height": "%dpx" % height,
            "chart_spec": dict(spec, title=head, padding={"top": 4, "bottom": 4, "left": 4, "right": 12})}


def _sign_color() -> dict:
    return {"type": "ordinal", "domain": ["涨", "跌", "平"], "range": [UP, DOWN, GREY]}


def _sign(v: float) -> str:
    return "涨" if v > 0 else "跌" if v < 0 else "平"


def bars(title: str, rows: List[Tuple[str, float, float]], guides: Tuple[float, ...] = ()) -> dict:
    """横向条形图：(带数值的分类名, 长度, 颜色方向)，第一行在最上面。"""
    values = [{"n": n, "v": round(v, 3), "s": _sign(way)} for n, v, way in rows]
    ends = [0.0] + [v for _, v, _ in rows] + list(guides)
    scale = {"min": round(min(ends) * 1.1, 3), "max": round(max(ends) * 1.1, 3), "nice": False} if guides else {}
    return _chart(title, {
        "type": "bar", "direction": "horizontal",
        "data": [{"id": "d", "values": values}], "xField": "v", "yField": "n", "seriesField": "s", "color": _sign_color(),
        "barMaxWidth": 14, "bar": {"style": {"cornerRadius": 3}}, "legends": {"visible": False},
        "axes": [{"orient": "left", "type": "band", "maxWidth": "50%", "domainLine": {"visible": False}, "tick": {"visible": False},
                  "label": {"style": {"fontSize": 12}}},
                 dict(scale, orient="bottom", type="linear", grid={"visible": True}, label={"visible": bool(guides)})],
        "markLine": [{"x": g, "endSymbol": {"visible": False}, "label": {"visible": False},
                      "line": {"style": {"stroke": GREY, "lineDash": [3, 3], "lineWidth": 1}}} for g in guides],
    }, (64 if guides else 40) + 26 * len(rows))


LABEL = {"visible": True, "position": "outside", "overlap": False, "style": {"fontSize": 11, "fill": GREY, "lineWidth": 0}}


def _headroom(values: List[float]) -> dict:
    """隐藏的纵轴，两端给柱子外面的数值留出位置。"""
    hi, lo = max([0.0] + values), min([0.0] + values)
    room = (hi - lo) * 0.18
    return {"orient": "left", "type": "linear", "visible": False, "nice": False,
            "max": round(hi + room if hi > 0 else 0, 3), "min": round(lo - room if lo < 0 else 0, 3)}


def _corner(pts: List[Tuple[str, float]], y: float, span: float) -> str:
    """参考线的文字放在线上方的左、中、右哪一处，挡住的曲线最少。"""
    n = max(1, len(pts) * 3 // 10)
    middle = (len(pts) - n) // 2

    def hidden(part: List[Tuple[str, float]]) -> int:
        return sum(1 for _, v in part if 0 <= v - y <= span * 0.14)
    places = {"Start": pts[:n], "End": pts[-n:], "Middle": pts[middle:middle + n]}
    return "inside%sTop" % min(places, key=lambda k: hidden(places[k]))


def columns(title: str, rows: List[Tuple[str, float]]) -> dict:
    """竖向柱状图，正负两色，数值直接标出。"""
    return _chart(title, {
        "type": "bar",
        "data": [{"id": "d", "values": [{"n": n, "v": round(v, 1), "s": _sign(v)} for n, v in rows]}],
        "xField": "n", "yField": "v", "seriesField": "s", "color": _sign_color(), "barMaxWidth": 26,
        "bar": {"style": {"cornerRadius": 3}}, "legends": {"visible": False}, "label": LABEL,
        "axes": [_headroom([v for _, v in rows]), {"orient": "bottom", "type": "band"}],
    }, 170)


def lines(title: str, series: List[Tuple[str, str, List[Tuple[str, float]]]], guides: List[Tuple[str, float, str]]) -> dict:
    """折线图：series 是 (名称, 颜色, 点)，guides 是横向参考线 (文字, 价位, 颜色)。"""
    ys = [v for _, _, pts in series for _, v in pts] + [g[1] for g in guides]
    pad = (max(ys) - min(ys)) * 0.12 or max(ys) * 0.002
    span = max(ys) - min(ys) + 2 * pad
    ink = [p for same in zip(*(pts for _, _, pts in series)) for p in same]     # 按时间排好的全部点
    digits = 3 if max(ys) < 20 else 2
    return _chart(title, {
        "type": "line",
        "data": [{"id": "d", "values": [{"t": t, "v": round(v, 4), "s": n} for n, _, pts in series for t, v in pts]}],
        "xField": "t", "yField": "v", "seriesField": "s",
        "color": {"type": "ordinal", "domain": [n for n, _, _ in series], "range": [c for _, c, _ in series]},
        "point": {"visible": False}, "line": {"style": {"lineWidth": 2}},
        "legends": {"visible": len(series) > 1, "orient": "bottom", "padding": {"top": 6}},
        "axes": [{"orient": "left", "min": round(min(ys) - pad, 4), "max": round(max(ys) + pad, 4), "zero": False, "nice": False},
                 {"orient": "bottom", "type": "band", "label": {"autoHide": True}, "tick": {"visible": False}}],
        "markLine": [{"y": round(y, 4), "endSymbol": {"visible": False},
                      "line": {"style": {"stroke": c, "lineDash": [4, 4], "lineWidth": 1}},
                      "label": {"text": "%s %s" % (text, ("%.*f" % (digits, y))), "position": _corner(ink, y, span),
                                "labelBackground": {"visible": False}, "style": {"fill": c, "fontSize": 11}}}
                     for text, y, c in guides],
    }, 220)


# ---------- 自选 ----------

def _average(day: Day) -> List[Optional[float]]:
    """当日均价线：每分钟价格按成交量加权。"""
    out, money, last = [], 0.0, 0.0
    for p, v in zip(day.prices, day.volumes):
        if p is None or v is None:
            out.append(None)
            continue
        money += p * max(0.0, v - last)
        last = max(last, v)
        out.append(money / last if last > 0 else p)
    return out


def intraday(s: Shot) -> Optional[dict]:
    pts = s.points()
    if len(pts) < 2:
        return None
    t = s.tick
    series = [("价格", LINE, pts)]
    if t.type != "指数":
        slots = market.SLOTS[market.market_of(t.code).key]
        avg = {C.hm(slots[i] * 60): v for i, v in enumerate(_average(s.day)) if v is not None}
        series.append(("均价", AVERAGE, [(x, avg[x]) for x, _ in pts]))
    guides = [("昨收", t.prev, GREY)]
    keys = [m.key for m in s.marks]
    lo, hi = min([t.low, t.prev]), max([t.high, t.prev])
    if s.atr:
        for k in keys:
            if k.startswith("atr/"):
                _, n, way = k.split("/")
                guides.append(("%s%s 倍 ATR" % ("+" if int(way) > 0 else "−", n), t.prev + int(way) * float(n) * s.atr, UP if int(way) > 0 else DOWN))
    near = max(hi - lo, (s.atr or 0) * 0.5)
    guides += [("设定", x, UP) for x in s.item.above if lo - near <= x <= hi + near]
    guides += [("设定", x, DOWN) for x in s.item.below if lo - near <= x <= hi + near]
    if s.item.cost and lo - near <= s.item.cost <= hi + near:
        guides.append(("成本", s.item.cost, AVERAGE))
    return lines("今日走势", series, guides)


def daily(s: Shot) -> Optional[dict]:
    if not s.closes or s.high is None or s.low is None:
        return None
    pts = [(d[5:], v) for d, v in s.closes] + [(s.tick.time.strftime("%m-%d"), s.tick.price)]
    return lines("近 40 日收盘", [("收盘价", LINE, pts)], [("前 20 日高", s.high, UP), ("前 20 日低", s.low, DOWN)])


def surge(s: Shot) -> Optional[dict]:
    if not s.buckets:
        return None
    rows = [{"t": t, "v": round(v, 1)} for t, v in s.buckets]
    return _chart("每 5 分钟成交量是平时同一时刻的几倍（虚线 %g 倍）" % s.times, {
        "type": "bar",
        "data": [{"id": "d", "values": rows}], "xField": "t", "yField": "v", "color": [LINE], "barMaxWidth": 20,
        "bar": {"style": {"cornerRadius": 3}}, "label": LABEL, "legends": {"visible": False},
        "axes": [_headroom([v for _, v in s.buckets] + [s.times]), {"orient": "bottom", "type": "band"}],
        "markLine": [{"y": s.times, "endSymbol": {"visible": False}, "label": {"visible": False},
                      "line": {"style": {"stroke": GREY, "lineDash": [4, 4], "lineWidth": 1}}}],
    }, 170)


def _facts(s: Shot) -> List[Tuple[str, str, float]]:
    out = [("今日涨跌", "%+.2f%%" % (s.change * 100), s.change),
           ("相当于平时波动", "%.1f 倍 ATR" % abs(s.move) if s.move is not None else "—", 0),
           ("成交量比平时", "%.1f 倍" % s.ratio if s.ratio is not None else "—", 0)]
    if s.item.cost:
        gain = s.tick.price / s.item.cost - 1
        out.append(("持仓盈亏", "%+.1f%%" % (gain * 100), gain))
    return out


def _delay(s: Shot, now: dt.datetime) -> str:
    """美股等行情可能有延迟，超过 3 分钟就写明。盘后不算。"""
    m = market.market_of(s.tick.code)
    here = market.local(m, now)
    late = (here - s.tick.time).total_seconds() / 60
    return "行情延迟约 %d 分钟。" % late if market.slot(m, here) is not None and late > 3 else ""


def _tilt(marks: List[Mark]) -> int:
    total = sum(m.way for m in marks)
    return (total > 0) - (total < 0)


def single(s: Shot, now: dt.datetime) -> dict:
    keys = [m.key.split("/")[0] for m in s.marks]
    title = "%s %g｜%s" % (s.tick.name, s.tick.price, "，".join(m.kind for m in s.marks))
    charts = [intraday(s)]
    if "high" in keys or "low" in keys:
        charts.append(daily(s))
    if "surge" in keys:
        charts.append(surge(s))
    color = {1: "red", -1: "green", 0: "blue"}[_tilt(s.marks)]
    text = "；".join(m.detail for m in s.marks) + "。"
    news = [{"tag": "markdown", "content": s.news}] if s.news else []
    return wrap(title, color, [kpis(_facts(s))] + [c for c in charts if c] + news + [note(text + _delay(s, now), C.stamp(now))])


def _row(s: Shot) -> Tuple[str, float, float]:
    return "%s  %+.2f%%" % (s.tick.name, s.change * 100), s.move or 0.0, s.change


def notices(rows: List[Notice], limit: int = 2) -> str:
    """一只股票的公告：最重要的几条带链接，其余只写数量。"""
    def short(s: str) -> str:
        s = plain(s).replace("[", "［").replace("]", "］")
        return s if len(s) <= 40 else s[:39] + "…"
    out = ["%s [%s](%s)" % (paint(n.time.strftime("%m-%d %H:%M"), 0), short(n.title), n.link) for n in rows[:limit]]
    if len(rows) > limit:
        out.append(paint("另有 %d 份" % (len(rows) - limit), 0))
    return "\n".join(out)


def brief(name: str, day: dt.date, names: Dict[str, str], fresh: Dict[str, List[Notice]], events: List[Event],
          failed: List[str], now: dt.datetime) -> dict:
    """盘前的公告和事件。"""
    def when(date: str) -> str:
        n = (dt.date.fromisoformat(date) - day).days
        return "**今天**" if n == 0 else "**明天**" if n == 1 else "%s 周%s" % (date[5:], "一二三四五六日"[dt.date.fromisoformat(date).weekday()])
    out: List[dict] = [kpis([("有新公告", "%d 只" % len(fresh), 0), ("7 天内的事件", "%d 个" % len(events), 0)])]
    if events:
        out.append({"tag": "markdown", "content": "\n".join("%s　%s　**%s**　%s" % (
            when(e.date), plain(names[e.code]), e.kind, paint(plain(e.detail[:30]), 0) if e.detail else "") for e in events[:20])})
    if events and fresh:
        out.append({"tag": "hr"})
    order = sorted(fresh, key=lambda c: (not fresh[c][0].major, list(names).index(c)))
    out += [{"tag": "markdown", "content": "**%s**\n%s" % (plain(names[c]), notices(fresh[c]))} for c in order[:25]]
    text = "例行文件已略去。" + ("美股的财报日没有数据来源，不在上面。" if name == "美股" else "")
    if failed:
        text = "没有查全：%s。" % "、".join(failed[:8]) + text
    return wrap("%s盘前｜公告和事件" % name, "blue", out + [note(text, C.stamp(now))])


def tide(name: str, index: str, move: float, shots: List[Shot], now: dt.datetime) -> dict:
    """随大盘涨跌的合成一张。"""
    shots = sorted(shots, key=lambda s: -(s.move or 0))
    way = _tilt([m for s in shots for m in s.marks])
    return wrap("%s｜%d 只随大盘%s" % (name, len(shots), {1: "上涨", -1: "下跌", 0: "波动"}[way]), {1: "red", -1: "green", 0: "blue"}[way], [
        kpis([(index + "今日", "%+.2f%%" % (move * 100), move), ("一起动的", "%d 只" % len(shots), 0)]),
        bars("今日涨跌是平时波动的几倍（ATR）", [_row(s) for s in shots], (-shots[0].step, shots[0].step)),
        note("触发时扣掉%s的涨跌，各只自己的变动都不到 1 倍 ATR。" % index, C.stamp(now))])


def total(move: float, index: Optional[float], shots: List[Shot], count: int, now: dt.datetime) -> dict:
    """A 股持仓合计涨跌。各只只写自己的涨跌幅，不写占比和金额。"""
    facts: List[Tuple[str, str, float]] = [("A 股持仓今日", "%+.2f%%" % (move * 100), move)]
    if index is not None:
        facts.append(("沪深300", "%+.2f%%" % (index * 100), index))
    word = "上涨" if move > 0 else "下跌"
    facts.append((word + "的", "%d / %d 只" % (len(shots), count), 0))
    top = shots[:6]
    return wrap("A 股持仓今日 %+.1f%%" % (move * 100), "red" if move > 0 else "green", [
        kpis(facts), bars("影响最大的几只今日涨跌（%）", [("%s  %+.2f%%" % (s.tick.name, s.change * 100), s.change * 100, s.change) for s in top]),
        note("按对持仓合计的影响从大到小排。每个方向每天只提醒一次。", C.stamp(now))])


def many(shots: List[Shot], now: dt.datetime) -> dict:
    shots = sorted(shots, key=lambda s: -(s.move or 0))
    rows = "\n".join("**%s**　%s" % (plain(s.tick.name), "　".join(paint(m.kind, m.way) if m.way else m.kind for m in s.marks))
                     + ("　" + s.news.split("\n")[0] if "](" in s.news else "") for s in shots)
    color = {1: "red", -1: "green", 0: "blue"}[_tilt([m for s in shots for m in s.marks])]
    return wrap("自选 %d 只同时异动" % len(shots), color, [
        bars("今日涨跌是平时波动的几倍（ATR）", [_row(s) for s in shots], (-shots[0].step, shots[0].step)), {"tag": "markdown", "content": rows},
        note("虚线是 ±%g 倍 ATR。" % shots[0].step + "".join(sorted({_delay(s, now) for s in shots})), C.stamp(now))])


def summary(name: str, shots: List[Shot], now: dt.datetime) -> dict:
    shots = sorted(shots, key=lambda s: -(s.move or 0))
    up, down = sum(1 for s in shots if s.change > 0), sum(1 for s in shots if s.change < 0)
    held = [s for s in shots if s.item.held and s.item.shares]
    facts: List[Tuple[str, str, float]] = [("上涨 / 下跌", "%d / %d" % (up, down), 0)]
    if held:
        base = sum(s.item.shares * s.tick.prev for s in held)
        gain = sum(s.item.shares * (s.tick.price - s.tick.prev) for s in held) / base
        facts.append(("持仓今日", "%+.2f%%" % (gain * 100), gain))
    most = max(shots, key=lambda s: s.ratio or 0)
    if most.ratio:
        facts.append(("放量最多", "%s %.1f 倍" % (plain(most.tick.name), most.ratio), 0))
    fired = [s for s in shots if s.fired]
    facts.append(("今天有信号", "%d 只" % len(fired), 0))
    return wrap("%s收盘｜自选 %d 只" % (name, len(shots)), "blue", [
        kpis(facts), bars("今日涨跌是平时波动的几倍（ATR）", [_row(s) for s in shots], (-shots[0].step, shots[0].step)),
        note("虚线是 ±%g 倍 ATR，超过才算不寻常。" % shots[0].step, C.stamp(now))])

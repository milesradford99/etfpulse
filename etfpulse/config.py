"""品种清单与交易时段工具。

时间一律使用北京时间的 naive datetime，避免依赖本机时区。
分钟编号 = 当日第几分钟（9:31 -> 571，15:00 -> 900），一根分钟线用它的结束时刻编号。
"""
from __future__ import annotations

import datetime as _dt

CN = _dt.timezone(_dt.timedelta(hours=8))

INDEX = [
    ("000001", "上证指数"), ("399001", "深证成指"), ("000985", "中证全指"),
    ("000016", "上证50"), ("000010", "上证180"), ("399330", "深证100"),
    ("930050", "中证A50"), ("000903", "中证A100"), ("000300", "沪深300"),
    ("000510", "中证A500"), ("000906", "中证800"), ("000905", "中证500"),
    ("000852", "中证1000"), ("932000", "中证2000"), ("399303", "国证2000"),
    ("399006", "创业板指"), ("399673", "创业板50"), ("000688", "科创50"),
    ("000698", "科创100"), ("000680", "科创综指"), ("931643", "科创创业50"),
    ("899050", "北证50"),
]

# (代码, 名称, 跟踪指数)
ETF = [
    ("510300", "沪深300ETF华泰柏瑞", "沪深300"), ("510310", "沪深300ETF易方达", "沪深300"),
    ("510330", "沪深300ETF华夏", "沪深300"), ("159919", "沪深300ETF嘉实", "沪深300"),
    ("510050", "上证50ETF华夏", "上证50"), ("510180", "上证180ETF华安", "上证180"),
    ("510210", "上证指数ETF富国", "上证指数"), ("159901", "深证100ETF易方达", "深证100"),
    ("510500", "中证500ETF南方", "中证500"), ("512510", "中证500ETF华泰柏瑞", "中证500"),
    ("512100", "中证1000ETF南方", "中证1000"), ("159845", "中证1000ETF华夏", "中证1000"),
    ("560010", "中证1000ETF广发", "中证1000"), ("563300", "中证2000ETF华泰柏瑞", "中证2000"),
    ("159531", "中证2000ETF南方", "中证2000"), ("159338", "中证A500ETF国泰", "中证A500"),
    ("563360", "A500ETF华泰柏瑞", "中证A500"), ("159352", "A500ETF南方", "中证A500"),
    ("159915", "创业板ETF易方达", "创业板指"), ("588000", "科创50ETF华夏", "科创50"),
    ("588080", "科创50ETF易方达", "科创50"), ("588800", "科创100ETF华夏", "科创100"),
]

INDEX_CODES = [c for c, _ in INDEX]
ETF_CODES = [c for c, _, _ in ETF]
NAMES = {c: n for c, n in INDEX}
NAMES.update({c: n for c, n, _ in ETF})
TRACKS = {c: t for c, _, t in ETF}


def name(code: str) -> str:
    return NAMES.get(code, code)


def tracked(code: str) -> str:
    return TRACKS.get(code, name(code))


def is_etf(code: str) -> bool:
    return code in TRACKS


def csi_only(code: str) -> bool:
    """新浪、腾讯没有可靠行情、只能从中证指数官网取的指数。"""
    return code.startswith("93") or code == "000985"


def symbol(code: str) -> str:
    """交易所前缀：sh / sz / bj。"""
    if code.startswith("89"):
        return "bj" + code
    if code.startswith(("39", "15")):
        return "sz" + code
    return "sh" + code


def now() -> _dt.datetime:
    return _dt.datetime.now(CN).replace(tzinfo=None, microsecond=0)


def stamp(t: _dt.datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M:%S")


def both_clocks(s: str) -> str:
    """给人看的时间：北京时间，本机不在东八区时再附上本机时间（夏令时由系统处理）。"""
    t = parse_stamp(s).replace(tzinfo=CN)
    local = t.astimezone()
    text = "北京时间 " + s
    return text if local.utcoffset() == t.utcoffset() else text + local.strftime("（本地 %m-%d %H:%M %Z）")


def parse_stamp(s: str) -> _dt.datetime:
    return _dt.datetime.strptime(s, "%Y-%m-%d %H:%M:%S")


def sec(t: _dt.datetime) -> int:
    return t.hour * 3600 + t.minute * 60 + t.second


def session(s: int) -> int:
    """秒数所在时段：1 上午，2 下午，0 非连续竞价时段（各放宽 40 秒等待最后一笔）。"""
    if 34200 <= s <= 41440:
        return 1
    if 46800 <= s <= 54040:
        return 2
    return 0


def active(t: _dt.datetime) -> bool:
    return t.weekday() < 5 and session(sec(t)) != 0


def same_phase(a: _dt.datetime, b: _dt.datetime) -> bool:
    return a.date() == b.date() and active(a) and active(b) and (a.hour < 12) == (b.hour < 12)


def recent(t: _dt.datetime, ref: _dt.datetime) -> bool:
    """报价是否算“实时”：不超前 5 秒、不落后 30 秒，且同一交易时段。"""
    d = (ref - t).total_seconds()
    return -5 <= d <= 30 and same_phase(t, ref)


def grid(minute: int, k: int) -> bool:
    """minute 是否是 k 分钟线的一个收线时刻。"""
    return minute % k == 0 and (570 < minute <= 690 or 780 < minute <= 900)


def comparable(minute: int, k: int) -> bool:
    """可与历史同刻比较的线：去掉开盘第一根和 14:58 之后（收盘集合竞价）。"""
    return grid(minute, k) and minute != k + 570 and minute < 898


def hm(seconds: int) -> str:
    return "%02d:%02d" % (seconds // 3600, seconds // 60 % 60)


def date_int(d: _dt.date) -> int:
    return d.year * 10000 + d.month * 100 + d.day


def cash(v: float) -> str:
    return "%.2f亿元" % (v / 1e8) if v >= 1e8 else "%.1f万元" % (v / 1e4)

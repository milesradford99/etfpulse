"""公告和公司事件：盘前卡片用，异动卡片也用它标明有没有新公告。只看个股，ETF 和指数没有。

都来自东方财富：
| 市场 | 公告 | 事件 |
| A 股 | 去掉核查意见、制度、月报表等例行文件 | 财报预约日、除息日、解禁日 |
| 港股 | 同上 | 除息日；业绩日看“董事会召开日期”这类公告 |
| 美股 | SEC 申报，只留 8-K、6-K、季报、年报、举牌和业绩材料 | 除息日（财报日没有可用的来源） |
"""
from __future__ import annotations

import datetime as dt
import json
import re
import urllib.parse
from typing import Dict, List, NamedTuple, Tuple

from . import market, net

REF = "https://data.eastmoney.com/"
LIST = "https://np-anotice-stock.eastmoney.com/api/security/ann?sr=-1&page_size=100&page_index=1&client_source=web"
DATA = "https://datacenter-web.eastmoney.com/api/data/v1/get?pageSize=100"
FAILURES = (net.FetchError, ValueError, KeyError, TypeError, IndexError, AttributeError)

# 例行文件，不影响判断
ROUTINE = re.compile(r"核查意见|独立意见|法律意见|专项说明|管理办法|制度|议事规则|工作规则|会议资料|会议材料|验资报告|见证"
                     r"|月报表|月報表|翌日披露|H股公告|H股市场公告|证券变动|證券變動|三方监管|专户存储|募集资金使用情况|货币选择|貨幣選擇|会议决议|董事会决议|监事会")
MAJOR = re.compile(r"业绩|預告|预告|快报|年度报告|季度报告|季报|年报|减持|增持|回购|分红|派息|股息|重组|收购|合并|停牌|复牌|问询|处罚|诉讼|仲裁|立案"
                   r"|解禁|中标|合同|董事会会议日期|董事会召开|盈利|盈警|风险提示|异常波动|终止|举牌")
FORMS = {"6-K": "境外公司公告", "10-Q": "季报", "10-K": "年报", "20-F": "年报", "SC 13D": "举牌", "SCHEDULE 13D": "举牌"}
ITEMS = {"1.01": "签订重大合同", "1.02": "终止重大合同", "1.03": "破产", "2.01": "完成收购或出售", "2.02": "业绩", "2.03": "新增债务",
         "2.05": "重组裁员", "2.06": "资产减值", "3.01": "退市风险", "4.02": "以前的财报不可信", "5.01": "控制权变更", "5.02": "高管变动",
         "5.07": "股东投票结果", "7.01": "自愿披露", "8.01": "其他事项"}


class Notice(NamedTuple):
    code: str
    time: dt.datetime       # 北京时间
    title: str
    link: str = ""

    @property
    def major(self) -> bool:
        return bool(MAJOR.search(self.title))


class Event(NamedTuple):
    code: str
    date: str               # 当地日期
    kind: str
    detail: str = ""


def _clean(title: str) -> str:
    """去掉公司名称和“关于……的公告”这类套话。接口给的标题以“简称:”开头。"""
    name, s = re.match(r"^(?:([^:：]{2,12})[:：])?(.*)$", title.strip(), re.S).groups()
    s = re.sub(r"^.{2,30}?(?:股份有限公司|有限公司)(?=.)", "", s)
    s = re.sub(r"^.{0,12}?关于", "", s)
    if name and s.startswith(name):
        s = s[len(name):]
    s = re.sub(r"的?(?:提示性)?公告$", "", s)
    return s.strip() or title.strip()


def _filing(form: str, title: str) -> str:
    """SEC 申报的中文标题；不看的表格返回空。8-K 按条目写明是什么事。"""
    form = form.split("/")[0].strip()
    if form == "8-K":
        found = [ITEMS[x] for x in re.findall(r"\d\.\d\d", title) if x in ITEMS]
        return "%s（8-K）" % ("、".join(found) or "重大事项")
    if form == "PRESENTATION":
        return title
    return "%s（%s）" % (FORMS[form], form) if form in FORMS else ""


def parse_notices(text: str, codes: List[str]) -> List[Notice]:
    where = {c[2:]: c for c in codes}
    out = []
    for r in json.loads(text)["data"]["list"]:
        code = next((where[x["stock_code"]] for x in r["codes"] if x["stock_code"] in where), "")
        kind = r["columns"][0]["column_name"] if r.get("columns") else ""
        if not code or not r.get("display_time"):      # 有些旧的美股申报没有时间
            continue
        if market.market_of(code).key == "US":
            title = _filing(kind, r["title"])
        else:
            title = "" if ROUTINE.search(r["title"]) or ROUTINE.search(kind) else _clean(r["title"])
        if title:
            out.append(Notice(code, dt.datetime.strptime(r["display_time"][:16], "%Y-%m-%d %H:%M"), title,
                              "https://data.eastmoney.com/notices/detail/%s/%s.html" % (code[2:], r["art_code"])))
    return out


def _split(codes: List[str]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for c in codes:
        out.setdefault(market.market_of(c).key, []).append(c)
    return out


def fetch_notices(codes: List[str]) -> Tuple[List[Notice], List[str]]:
    """每只最近的公告，以及查询失败的代码。"""
    out: List[Notice] = []
    failed: List[str] = []
    for key, mine in _split(codes).items():
        # 美股高管买卖申报很多，合在一页里会挤掉别的，所以一只一查
        for part in ([[c] for c in mine] if key == "US" else [mine]):
            try:
                out += parse_notices(net.get("%s&ann_type=%s&stock_list=%s" % (
                    LIST, {"HK": "H", "US": "U"}.get(key, "A"), ",".join(c[2:] for c in part)), REF), part)
            except FAILURES:
                failed += part
    return out, failed


def _rows(report: str, codes: List[str], date: str = "", day: str = "", until: str = "") -> List[Tuple[str, dict]]:
    rule = "(SECURITY_CODE in (%s))" % ",".join('"%s"' % c[2:] for c in codes)
    if date:
        rule += "(%s>='%s')(%s<='%s')" % (date, day, date, until)
    d = json.loads(net.get("%s&reportName=%s&columns=ALL&filter=%s" % (DATA, report, urllib.parse.quote(rule)), REF))
    if not d.get("result") and d.get("code") != 9201:      # 9201 是“没有数据”
        raise net.FetchError("东方财富返回 %s" % d.get("message"))
    where = {c[2:]: c for c in codes}
    return [(where[r["SECURITY_CODE"]], r) for r in (d.get("result") or {}).get("data") or []]


def _china(codes: List[str], day: str, until: str) -> List[Event]:
    out = [Event(c, r["APPOINT_PUBLISH_DATE"][:10], "财报", r["REPORT_TYPE_NAME"].replace(" ", ""))
           for c, r in _rows("RPT_PUBLIC_BS_APPOIN", codes, "APPOINT_PUBLISH_DATE", day, until)]
    out += [Event(c, r["EX_DIVIDEND_DATE"][:10], "除息", (r.get("IMPL_PLAN_PROFILE") or "").split("(")[0])
            for c, r in _rows("RPT_SHAREBONUS_DET", codes, "EX_DIVIDEND_DATE", day, until)]
    out += [Event(c, r["FREE_DATE"][:10], "解禁", r.get("FREE_SHARES_TYPE") or "")
            for c, r in _rows("RPT_LIFT_STAGE", codes, "FREE_DATE", day, until)]
    return out


def _hongkong(codes: List[str], day: str, until: str) -> List[Event]:
    # 这张表的日期是 2026/09/10 这样的文本，接口不支持按它筛选；默认按公告日从新到旧
    return [Event(c, r["EX_DIVIDEND_DATE"].replace("/", "-"), "除息", r.get("PLAN_EXPLAIN") or "")
            for c, r in _rows("RPT_HKF10_MAIN_DIVBASIC", codes) if r.get("EX_DIVIDEND_DATE")]


def _america(codes: List[str], day: str, until: str) -> List[Event]:
    return [Event(c, r["EX_DIVIDEND_DATE"][:10], "除息", r.get("PLAN_EXPLAIN") or "")
            for c, r in _rows("RPT_USF10_INFO_DIVIDEND", codes, "EX_DIVIDEND_DATE", day, until)]


def fetch_events(codes: List[str], day: str, until: str) -> Tuple[List[Event], List[str]]:
    """day 到 until（含）之间的事件，按日期排好；以及查询失败的代码。"""
    out: List[Event] = []
    failed: List[str] = []
    for key, mine in _split(codes).items():
        try:
            out += {"HK": _hongkong, "US": _america}.get(key, _china)(mine, day, until)
        except FAILURES:
            failed += mine
    return sorted({e for e in out if day <= e.date <= until}, key=lambda e: (e.date, e.code, e.kind)), failed


def group(notices: List[Notice]) -> Dict[str, List[Notice]]:
    """按股票分组，重要的在前，同样重要的从新到旧。标题相同的只留一条。"""
    out: Dict[str, List[Notice]] = {}
    for n in sorted(notices, key=lambda n: (n.major, n.time), reverse=True):
        mine = out.setdefault(n.code, [])
        if all(n.title != x.title for x in mine):
            mine.append(n)
    return out

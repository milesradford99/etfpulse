"""公告和事件：解析、过滤、分组。样例按真实接口的格式写，不联网。"""
import datetime as dt
import json
import unittest
import urllib.parse
from unittest import mock

from etfpulse import net, news


def notice(code, title, kind="其他", at="2026-12-28 18:57:12:123", art="AN1"):
    return {"codes": [{"stock_code": "999999"}, {"stock_code": code}], "columns": [{"column_name": kind}],
            "title": title, "display_time": at, "art_code": art}


def listing(*rows):
    return json.dumps({"data": {"list": list(rows)}})


class NewsTest(unittest.TestCase):
    def test_china_notices(self):
        got = news.parse_notices(listing(
            notice("601899", "紫金矿业:紫金矿业集团股份有限公司关于控股股东减持股份计划的公告"),
            notice("601899", "紫金矿业:中信证券关于紫金矿业的核查意见"),
            notice("601899", "紫金矿业:董事会议事规则"),
            notice("601899", "紫金矿业:第八届董事会第二次会议决议公告"),
            notice("600000", "别的股票")), ["sh601899"])
        self.assertEqual(got, [news.Notice("sh601899", dt.datetime(2026, 12, 28, 18, 57), "控股股东减持股份计划",
                                           "https://data.eastmoney.com/notices/detail/601899/AN1.html")])
        self.assertTrue(got[0].major)
        for title, short in (("兆易创新:兆易创新关于股东增持股份结果的公告", "股东增持股份结果"), ("龙源电力:龙源电力2025年度发行情况报告书", "2025年度发行情况报告书"),
                             ("没有简称的标题", "没有简称的标题")):
            self.assertEqual(news._clean(title), short)

    def test_us_filings(self):
        got = news.parse_notices(listing(
            notice("NVDA", "Current report, items 2.02 and 9.01", "8-K"),
            notice("NVDA", "Statement of changes in beneficial ownership of securities", "4"),
            notice("NVDA", "Report of proposed sale of securities", "144"),
            notice("NVDA", "[Amend] Quarterly report", "10-Q/A"),
            notice("NVDA", "Report of foreign issuer", "6-K", at="")), ["usNVDA"])      # 旧申报可能没有时间
        self.assertEqual([n.title for n in got], ["业绩（8-K）", "季报（10-Q）"])

    def test_group_puts_major_first(self):
        at = lambda d: dt.datetime(2026, 12, d)
        rows = [news.Notice("a", at(3), "聘任秘书"), news.Notice("a", at(1), "股份回购"), news.Notice("a", at(2), "聘任秘书")]
        self.assertEqual([(n.title, n.time.day) for n in news.group(rows)["a"]], [("股份回购", 1), ("聘任秘书", 3)])

    def test_events(self):
        answers = {"RPT_PUBLIC_BS_APPOIN": [{"SECURITY_CODE": "601857", "APPOINT_PUBLISH_DATE": "2026-12-30 00:00:00", "REPORT_TYPE_NAME": "2026年 年报"}],
                   "RPT_SHAREBONUS_DET": [{"SECURITY_CODE": "601857", "EX_DIVIDEND_DATE": "2026-12-29 00:00:00", "IMPL_PLAN_PROFILE": "10派2.60元(含税)"}],
                   "RPT_HKF10_MAIN_DIVBASIC": [{"SECURITY_CODE": "00883", "EX_DIVIDEND_DATE": d, "PLAN_EXPLAIN": "每股派"} for d in (None, "2026/12/31", "2026/09/10")]}

        def get(url, *_):
            self.assertIn(urllib.parse.urlsplit(url).hostname, net.HOSTS)
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            if "usX" == "us" + q["filter"][0].split('"')[1]:
                raise net.FetchError("断网")
            rows = answers.get(q["reportName"][0])
            return json.dumps({"result": {"data": rows}, "code": 0} if rows else {"result": None, "code": 9201, "message": "返回数据为空"})
        with mock.patch.object(net, "get", get):
            got, failed = news.fetch_events(["sh601857", "hk00883", "usX"], "2026-12-29", "2027-01-05")
        self.assertEqual(got, [news.Event("sh601857", "2026-12-29", "除息", "10派2.60元"), news.Event("sh601857", "2026-12-30", "财报", "2026年年报"),
                               news.Event("hk00883", "2026-12-31", "除息", "每股派")])
        self.assertEqual(failed, ["usX"])

    def test_one_us_failure_does_not_lose_the_rest(self):
        def get(url, *_):
            if url.endswith("BAD"):
                raise net.FetchError("x")
            return listing(notice(url.rsplit("=", 1)[1].split(",")[0], "股份回购" if "ann_type=A" in url else "Annual report", "10-K"))
        with mock.patch.object(net, "get", get):
            got, failed = news.fetch_notices(["sh601857", "usBAD", "usNVDA"])
        self.assertEqual(([n.code for n in got], failed), (["sh601857", "usNVDA"], ["usBAD"]))


if __name__ == "__main__":
    unittest.main()

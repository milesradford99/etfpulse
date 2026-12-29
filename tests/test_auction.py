import datetime as dt
import json
import tempfile
import unittest
from unittest import mock

from etfpulse import auction, config as C
from etfpulse import engine as engine_mod
from etfpulse import feishu

DAY = dt.date(2026, 12, 29)
# 2026-12-29 竞价时段的真实返回，时间改为参数
VIRTUAL = ('var hq_str_sz159915="创业板,0.000,2.214,0.000,0.000,0.000,2.218,2.218,0,0.000,764800,2.218,0,0.000,0,0.000,'
           '0,0.000,0,0.000,764800,2.218,78700,0.000,0,0.000,0,0.000,0,0.000,2026-12-29,%s,00";')


def matched(volume=1000000, price="4.040", prev="4.000", time="09:25:03"):
    """9:25 撮合后全部 22 只 ETF 的报价：开高低收都是撮合价。"""
    out = []
    for c in C.ETF_CODES:
        f = [C.name(c), price, prev, price, price, price, price, price, str(volume), str(volume * float(price))]
        out.append('var hq_str_%s="%s";' % (C.symbol(c), ",".join(f + ["0"] * 20 + ["2026-12-29", time, "00"])))
    return "\n".join(out)


class AuctionTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name

    def test_books_only_after_cancel_window(self):
        self.assertEqual(auction.parse_books(VIRTUAL % "09:19:58", DAY), {})
        self.assertEqual(auction.parse_books(VIRTUAL % "09:25:00", DAY), {})
        self.assertEqual(auction.parse_books(VIRTUAL % "09:20:03", dt.date(2026, 12, 30)), {})
        b = auction.parse_books(VIRTUAL % "09:20:03", DAY)["159915"]
        self.assertEqual((b.buy, round(b.sell, 1)), (0, 174556.6))

    def test_history_uses_only_the_0930_row(self):
        text = json.dumps({"data": {"sh510300": {"data": [
            {"date": "20261228", "data": ["0930 3.970 43723 17358031.00", "0931 3.976 250684 99655693.00"]},
            {"date": "20261229", "data": []}]}}})
        self.assertEqual(auction.parse_history(text, "510300"), {"2026-12-28": 17358031.0})

    def summary(self, base, **kw):
        a = auction.Auction(self.dir)
        a.history = {"2026-12-%d" % d: {c: base for c in C.ETF_CODES} for d in (24, 25, 28)}
        a.feed(matched(**kw), dt.datetime(2026, 12, 29, 9, 25, 6))
        return a.event(dt.datetime(2026, 12, 29, 9, 25, 6))

    def test_judgement(self):
        e = self.summary(1e6)  # 今天每只 404 万
        self.assertEqual((e["kind"], e["side"]), ("竞价放量，高开", "偏强"))
        e = self.summary(1e6, price="3.960")
        self.assertEqual((e["kind"], e["side"]), ("竞价放量，低开", "偏弱"))
        e = self.summary(4e6)
        self.assertEqual((e["kind"], e["side"]), ("竞价量正常，高开", ""))
        e = self.summary(1e7, price="4.000")
        self.assertEqual((e["kind"], e["side"]), ("竞价缩量，平开", ""))
        self.assertIsNone(self.summary(1e6, time="09:24:59"))

    def test_engine_sends_once_a_day(self):
        clock = [dt.datetime(2026, 12, 29, 9, 24, 0)]
        sent = []
        with mock.patch.object(C, "now", lambda: clock[0]), \
                mock.patch.object(auction.Auction, "load_history", lambda s, today: None):
            e = engine_mod.Engine(self.dir, notifier=lambda ev: sent.extend(ev))
            self.addCleanup(e.stop)
            with mock.patch.object(engine_mod.quotes, "sina_text", lambda: VIRTUAL % "09:23:57"):
                e._auction()
            self.assertEqual(sent, [])
            clock[0] = dt.datetime(2026, 12, 29, 9, 25, 8)
            partial = "\n".join(matched().split("\n")[1:])
            with mock.patch.object(engine_mod.quotes, "sina_text", lambda: partial):
                e._auction()
                self.assertEqual(sent, [])  # 还差一只，再等几秒
            clock[0] = dt.datetime(2026, 12, 29, 9, 25, 16)
            with mock.patch.object(engine_mod.quotes, "sina_text", lambda: partial):
                e._auction()
                self.assertEqual(len(sent), 1)
            with mock.patch.object(engine_mod.quotes, "sina_text", matched):
                e._auction()
                e._auction()
                again = engine_mod.Engine(self.dir, notifier=lambda ev: sent.extend(ev))
                self.addCleanup(again.stop)
                again._auction()
        self.assertEqual([(x["kind"], x["group"], x["alert"]) for x in sent], [("竞价，高开", "auction", True)])
        self.assertIn("开盘竞价｜宽基 ETF", feishu.card(sent[0])["header"]["title"]["content"])


if __name__ == "__main__":
    unittest.main()

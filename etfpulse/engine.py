"""调度：每秒检查一次，到点的任务交给线程池。

任务与频率：
- 报价：盘中 10 秒；其余时间 30 分钟。
- 指数日线：每小时；15:05 之后每 20 分钟，直到当天日线入库。
- ETF 分钟线：盘中每分钟第 14 秒（上一根线已走完）；开盘、午后和首次启动时重建基准。
- ETF 成交明细：盘中每 45 秒。
- ETF 实时累计量（国家队提醒用）：盘中每 5 秒，一次请求取全部；连续 3 分钟取不到就提醒行情中断。
- 开盘竞价：9:20–9:30 每 5 秒，9:25 撮合后发一条小结。
- ETF 份额：缺最近交易日的数据时，每 10 分钟查一次（盘中 30 分钟）；不缺就不联网。
- 自选（A 股、港股、美股）：每 10 秒检查一次，只在各自盘中联网，一次请求取全部，见 watch.py。

省电模式（low_power）：报价 20 秒；不抓成交明细。
工作日开盘后报价仍停在以前的日期，视为休市，按非交易时段的频率运行。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional

from . import config as C
from . import auction, daily, flow, intraday, notify, prints, quotes, team
from .feishu import Feishu, outage_card
from .index_signals import IndexTracker, close_to
from .levels import Series
from .watch import Watcher

MAX_EVENTS = 3000
OUTAGE = 180  # 盘中连续多少秒没有实时报价算行情中断


class Engine:
    def __init__(self, folder: str, notifier: Callable[[List[dict]], None] = notify.batch,
                 low_power: bool = False, feishu: Optional[Feishu] = None):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)
        self.feishu = feishu
        self.notifier = feishu.batch if feishu else notifier
        self.low_power = low_power
        self.lock = threading.RLock()
        self.pool = ThreadPoolExecutor(8, thread_name_prefix="etfpulse")
        self.jobs = ThreadPoolExecutor(4, thread_name_prefix="etfpulse-job")
        self.daily = daily.DailyStore(folder)
        self.tracker = IndexTracker(folder)
        self.flow = flow.MinuteFlow(folder)
        self.shares = team.Shares(folder)
        self.live = team.Live()
        self.auction = auction.Auction(folder)
        self.watch = Watcher(folder)
        self.reached = ("", 0)  # (日期, 已提醒到的档位)
        self.live_ok = 0.0       # 最近一次拿到实时报价的时间
        self.outage = False
        self.books: Dict[str, prints.Book] = {}
        self.histories: Dict[str, Series] = {}
        self.quotes: Dict[str, quotes.Quote] = {}
        self.charts: Dict[str, dict] = {}
        self.busy = [False] * 8
        self.due = [0.0] * 8
        self.phase = ""
        self.closed: Optional[dt.date] = None  # 休市的工作日
        self.daily_kind = ""
        self.flow_day = ""
        self.error = ""
        self.updated = ""
        self.since = C.now()
        self.observed: set = set()  # 本次启动后已看过一次报价的指数
        self.events: List[dict] = []
        self.known = set()
        self.settings = {"notify": True}
        self._stop = threading.Event()
        self._load_files()

    # ---------- 持久化 ----------

    def _path(self, name: str) -> str:
        return os.path.join(self.folder, name)

    def _load_files(self) -> None:
        for code in C.INDEX_CODES:
            s = self.daily.load(code)
            if s is not None:
                self.histories[code] = s
        try:
            with open(self._path("events.json"), encoding="utf-8") as f:
                self.events = json.load(f)
        except (OSError, ValueError):
            self.events = []
        self.known = {self._key(e) for e in self.events}
        try:
            with open(self._path("settings.json"), encoding="utf-8") as f:
                self.settings.update(json.load(f))
        except (OSError, ValueError):
            pass

    def _save_json(self, name: str, data) -> None:
        tmp = self._path(name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self._path(name))

    @staticmethod
    def _key(e: dict) -> str:
        return "%s/%s/%s/%s" % (e.get("time"), e.get("code"), e.get("kind"), e.get("side"))

    # ---------- 生命周期 ----------

    def start(self) -> None:
        threading.Thread(target=self._loop, name="etfpulse-tick", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.jobs.shutdown(wait=False, cancel_futures=True)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # 调度本身不能停
                self.error = "正在重试数据更新（%s）" % e
            self._stop.wait(5 if self.phase == "rest" else 1)

    def refresh(self) -> None:
        self.due[0] = 0
        self.due[1] = 0
        for c in self.charts.values():
            c["check"] = 0

    def set_notify(self, on: bool, persist: bool = True) -> None:
        with self.lock:
            self.settings["notify"] = bool(on)
            if on:
                self.since = C.now()
            if persist:
                self._save_json("settings.json", self.settings)

    def test_notify(self) -> bool:
        return self.feishu.test() if self.feishu else notify.test()

    def _run(self, slot: int, job: Callable[[], None]) -> None:
        if self.busy[slot]:
            return
        self.busy[slot] = True

        def wrap():
            try:
                job()
            except Exception as e:
                if slot == 0:
                    self.error = "行情连接暂时失败，正在重试（%s）" % e
                if slot in (1, 2):
                    self.due[slot] = time.time() + 120
            finally:
                self.busy[slot] = False
        self.jobs.submit(wrap)

    def _live(self, now: dt.datetime) -> bool:
        return C.active(now) and self.closed != now.date()

    def tick(self) -> None:
        now = C.now()
        t = time.time()
        live = self._live(now)
        phase = ("am" if now.hour < 12 else "pm") if live else "rest"
        if phase != self.phase:
            self.phase = phase
            self.live_ok = t
            self.due[5] = 0
            self.due[0] = self.due[2] = self.due[3] = 0
        kind = now.date().isoformat() + ("-pre" if now.time() < dt.time(15, 5) else "-post")
        if kind != self.daily_kind:
            self.daily_kind = kind
            self.due[1] = 0
        if t >= self.due[0] and not self.busy[0]:
            self.due[0] = t + ((20 if self.low_power else 10) if live else 1800)
            self._run(0, self._quotes)
        if t >= self.due[1] and not self.busy[1]:
            self.due[1] = t + (1200 if kind.endswith("post") else 3600)
            self._run(1, self._daily)
        if t >= self.due[2] and not self.busy[2]:
            history = self.flow_day != now.date().isoformat() + phase
            self.due[2] = t + ((14 - now.second) % 60 + 1 if live else 600)
            if history:
                self.flow_day = now.date().isoformat() + phase
            self._run(2, lambda: self._minutes(history))
        if live and not self.low_power and t >= self.due[3] and not self.busy[3]:
            self.due[3] = t + 45
            self._run(3, self._prints)
        if t >= self.due[4] and not self.busy[4]:
            self.due[4] = t + (1800 if live else 600)
            self._run(4, self._shares)
        if live and t >= self.due[5] and not self.busy[5]:
            self.due[5] = t + 5
            self._run(5, self._watch)
        if now.weekday() < 5 and dt.time(9, 20) <= now.time() < dt.time(9, 30) and t >= self.due[6] and not self.busy[6]:
            self.due[6] = t + 5
            self._run(6, self._auction)
        if t >= self.due[7] and not self.busy[7]:
            self.due[7] = t + 10
            self._run(7, self._watchlist)

    # ---------- 任务 ----------

    def _quotes(self) -> None:
        snap = quotes.snapshot(self.pool)
        now = C.now()
        live = C.active(now)
        events: List[dict] = []
        with self.lock:
            for code, q in snap.items():
                old = self.quotes.get(code)
                if old is None or q.time >= old.time or q.time.date() > old.time.date():
                    self.quotes[code] = q
            for code in C.INDEX_CODES:
                q, s = self.quotes.get(code), self.histories.get(code)
                if q is not None and s is not None and C.recent(q.time, now):
                    found = self.tracker.observe(q, s, now)
                    if code not in self.observed:
                        # 启动后第一次看到的状态可能早已发生（比如上午就上穿了均线），只记录不提醒
                        for e in found:
                            e["review"] = True
                        self.observed.add(code)
                    events += found
            if events:
                self.tracker.save()
            codes = C.INDEX_CODES + C.ETF_CODES
            if live:
                # 盘中只认 30 秒内的报价；断线后留存的旧报价不算有效
                fresh = sum(1 for c in codes if self.quotes.get(c) is not None and C.recent(self.quotes[c].time, now))
                got = any(C.recent(q.time, now) for q in snap.values())
            else:
                fresh = sum(1 for c in codes if c in snap)
                got = bool(snap)
        total = len(codes)
        if live and now.time() >= dt.time(9, 35) and len(snap) * 2 > total:
            self.closed = now.date() if all(q.time.date() < now.date() for q in snap.values()) else None
        if self.closed == now.date():
            self.error = "今日休市"
        else:
            self.error = "" if fresh >= total else ("未获取到有效报价，请检查网络" if fresh == 0 else "部分报价缺失，正在重试")
        if got:
            self.updated = C.stamp(now)
        elif not live:
            self.due[0] = min(self.due[0], time.time() + 120)
        self._accept(events, "index")

    def _daily(self) -> None:
        now = C.now()

        def one(code: str):
            s = self.daily.refresh(code, self.histories.get(code), now)
            if s is not None:
                with self.lock:
                    self.histories[code] = s
        list(self.pool.map(one, C.INDEX_CODES))
        if sum(1 for c in C.INDEX_CODES if c in self.histories) < len(C.INDEX_CODES):
            self.due[1] = time.time() + 180

    def _minutes(self, history: bool) -> None:
        now = C.now()
        s_now = C.sec(now)
        live = C.active(now)
        with self.lock:
            fresh_day = self.flow.date != now.date()
            self.flow.roll(now)
            self.live.roll(now.date())
            if fresh_day:
                self._seed_last_seen(now.date())
        mark = 54010 if s_now >= 54010 else 41410 if s_now >= 41410 else 0
        reloaded = []

        def one(code: str):
            f = self.flow.funds[code]
            stale = (s_now - f.loaded_at > 720) if live else (f.loaded_at < mark)
            if history or stale or f.data is None:
                if history or s_now >= f.retry:
                    try:
                        data = self.flow.load(code, now)
                    except Exception:
                        f.retry = s_now + 90
                        raise
                    if data is not None:
                        f.data, f.loaded_at, f.retry = data, s_now, 0
                        reloaded.append(code)
            elif live:
                self.flow.update_recent(code, now)

        for fu in [self.pool.submit(one, c) for c in C.ETF_CODES]:
            try:
                fu.result(timeout=60)
            except Exception:
                pass
        with self.lock:
            start = 571 if (history or reloaded) else s_now // 60 - 13
            sig = flow.detect_minutes(self.flow.ready(), start, s_now // 60)
            events = flow.record(now.date(), self.flow.last_seen, self.flow.start, sig, history, now)
        self._accept(events, "etf")
        self._team_alarm(C.now())

    def _watch(self) -> None:
        """盘中每 5 秒：用实时累计量更新正在走的 5 分钟线，越档立即提醒。"""
        snap: Dict[str, quotes.Quote] = {}
        for source in (quotes.fetch_sina, quotes.fetch_qq):
            try:
                snap = source() or snap
            except Exception:
                continue
            if any(C.recent(q.time, C.now()) for q in snap.values()):
                break
        now = C.now()
        with self.lock:
            fresh = self.live.feed(snap, now)
        if fresh:
            self.live_ok = time.time()
            self._team_alarm(now)
        # 开盘和午后的头几分钟，报价时间可能还停在上一时段；live_ok 在换时段时重置，所以有 3 分钟宽限
        # 全部报价都停在以前的日期是休市，不是中断
        holiday = bool(snap) and all(q.time.date() < now.date() for q in snap.values())
        down = time.time() - self.live_ok > OUTAGE and not holiday
        if down != self.outage:
            self.outage = down
            if self.feishu and self.settings.get("notify"):
                text = "已超过 3 分钟没有拿到实时报价，恢复前不会有盘中提醒。" if down else "实时报价已恢复，继续监测。"
                self.feishu.push([outage_card("%s\n%s" % (C.both_clocks(C.stamp(now)), text), ok=not down)])

    def _watchlist(self) -> None:
        now = C.now()
        alerts = self._accept(self.watch.poll(now), "watch")
        on = bool(self.feishu and self.settings.get("notify"))
        if not on:
            self.watch.moved.clear()    # 持仓盈亏不发系统通知，那会打印到日志里
        if self.feishu:
            self.watch.hold(alerts)
            t = time.time()
            self.feishu.push(self.watch.flush(now, t) + (self.watch.brief(now, t) if on else []))

    def _auction(self) -> None:
        now = C.now()
        today = now.date().isoformat()
        with self.lock:
            if any(e["code"] == "竞价" and e["time"].startswith(today) for e in self.events):
                return
        self.auction.feed(quotes.sina_text(), now)
        if not self.auction.loaded and self.auction.books:  # 有当天的盘口才说明今天开市
            self.auction.load_history(now.date())
            self.auction.loaded = True
        now = C.now()
        # 个别小 ETF 竞价可能没有成交，所以最多等到 9:25:15
        if now.time() < dt.time(9, 25, 5) or (len(self.auction.done) < len(C.ETF_CODES) and now.time() < dt.time(9, 25, 15)):
            return
        if not self.auction.loaded:
            self.auction.load_history(now.date())
            self.auction.loaded = True
        event = self.auction.event(now)
        if event:
            self._accept([event], "auction")

    def _team_alarm(self, now: dt.datetime) -> None:
        today = now.date().isoformat()
        with self.lock:
            if self.flow.date != now.date():
                return
            if self.reached[0] != today:  # 新的一天或刚重启：从记录里恢复
                self.reached = (today, max([e["level"] for e in self.events
                                            if e.get("level") and e["time"].startswith(today)], default=0))
            event = team.surge_event(team.surge(self.flow.ready(), self.live, now.date()), self._trend(today),
                                     self.reached[1], now)
            if event is None:
                return
            self.reached = (today, event["level"])
        self._accept([event], "team")

    def _calendar(self) -> List[str]:
        """最近的交易日（来自上证指数日线，天然不含节假日）。"""
        s = self.histories.get("000001")
        return [r[0] for r in s.rows[-team.KEEP_DAYS:]] if s is not None else []

    def _trend(self, today: str) -> Optional[float]:
        return team.trend(self.shares.days(self._calendar()), today)

    def _shares(self) -> None:
        with self.lock:
            days = self._calendar()
        if not days:
            self.due[4] = time.time() + 60
            return
        if not any(self.shares.lacks(d, C.ETF_CODES) for d in days):
            return
        self.shares.refresh(days)
        with self.lock:
            table = self.shares.days(days)
            if self.shares.lacks(days[-1], team.SH) or not table or table[0]["date"] != days[-1]:
                return
            stage = "%s/%d" % (days[-1], 2 if table[0]["complete"] else 1)
            if self.shares.reported >= stage:
                return
            self.shares.reported = stage
            self.shares.save()
            event = team.confirm_event(table[0], table, C.now())
        self._accept([event], "team")

    def _prints(self) -> None:
        now = C.now()
        if not C.active(now):
            return
        found: Dict[str, List[prints.Print]] = {}

        def one(code: str):
            book = self.books.setdefault(code, prints.Book())
            book.roll(C.date_int(now.date()))
            try:
                rows = prints.recent_prints(code, book, now)
            except Exception:
                book.reset()
                raise
            if rows:
                found[code] = rows

        for fu in [self.pool.submit(one, c) for c in C.ETF_CODES]:
            try:
                fu.result(timeout=40)
            except Exception:
                pass
        sig: List[flow.Signal] = []
        with self.lock:
            for code, rows in found.items():
                book = self.books[code]
                if rows[-1].time > book.last:
                    sig += prints.detect(code, rows, book.last)
                    book.last = rows[-1].time
            if self.flow.date != now.date():
                self.flow.roll(now)
            events = flow.record(now.date(), self.flow.last_seen, self.flow.start, sig, False, now)
        self._accept(events, "etf")

    def _seed_last_seen(self, day: dt.date) -> None:
        """重启后从记录里恢复去重状态，避免同一信号重复记。"""
        prefix = day.isoformat() + " "
        for e in self.events:
            if e.get("group") == "etf" and str(e.get("time", "")).startswith(prefix):
                key = "%s/%s/%s" % (e["code"], e["kind"], e.get("side", ""))
                t = C.sec(C.parse_stamp(e["time"]))
                if t > self.flow.last_seen.get(key, -1):
                    self.flow.last_seen[key] = t

    def _accept(self, events: List[dict], group: str) -> List[dict]:
        """记录并提醒，返回要提醒的。自选配了飞书时由 _watchlist 画卡片，这里不发。"""
        if not events:
            return []
        now = C.now()
        alerts = []
        with self.lock:
            added = False
            for e in events:
                if self._key(e) in self.known:
                    continue
                self.known.add(self._key(e))
                e["group"] = group
                if group != "watch":
                    e["name"] = "多只 ETF" if e["code"] == "组合" else "宽基 ETF" if e["code"] in ("国家队", "竞价") else C.name(e["code"])
                e.setdefault("side", "")
                try:
                    t = C.parse_stamp(e["time"])
                    late = not (-5 <= (now - t).total_seconds() <= 80) or t < self.since
                except ValueError:
                    late = True
                e["review"] = bool(e.get("review")) or late
                e["alert"] = bool(e.get("alert")) and not e["review"]
                if e["alert"] and self.settings.get("notify"):
                    alerts.append(e)
                self.events.append(e)
                added = True
            if added:
                self.events.sort(key=lambda x: x.get("time", ""), reverse=True)
                del self.events[MAX_EVENTS:]
                try:
                    self._save_json("events.json", self.events)
                except OSError:
                    self.error = "本机记录保存失败"
        if alerts and not (group == "watch" and self.feishu):
            self.notifier(alerts)
        return alerts

    # ---------- 给界面的数据 ----------

    def _row(self, code: str, now: dt.datetime) -> dict:
        row = {"code": code, "name": C.name(code)}
        s = self.histories.get(code)
        if C.is_etf(code):
            row["tracked"] = C.tracked(code)
        elif s is not None:
            row.update(s.describe())
        q = self.quotes.get(code)
        live = C.active(now)
        if q is not None and C.recent(q.time, now):
            row.update(q.to_json())
            row["state"] = "实时"
            if s is not None and s.date < now.date().isoformat() and not close_to(q.prev, s.close):
                row["warning"] = "日线与昨收不符，暂停提醒"
        elif q is not None:
            row.update(q.to_json())
            row["state"] = "延迟" if live else ("收盘" if q.time.time() >= dt.time(15, 0) else "休市")
        elif s is not None and not live:
            row.update({"price": s.close, "prev": s.previous, "source": s.source, "time": s.date + " 15:00:00",
                        "state": "收盘"})
        else:
            row["state"] = "待更新"
        if not C.is_etf(code) and s is None:
            row["warning"] = "等待日线"
        return row

    def view(self) -> dict:
        now = C.now()
        with self.lock:
            idx = [self._row(c, now) for c in C.INDEX_CODES]
            etfs = []
            for code in C.ETF_CODES:
                row = self._row(code, now)
                f = self.flow.funds.get(code)
                row["ready"] = bool(f and f.data)
                if f and f.data and self.flow.date:
                    row.update(flow.score(self.flow.date, f.data, 1, now))
                    row.update(flow.score(self.flow.date, f.data, 5, now))
                book = self.books.get(code)
                if book and book.last and book.date == C.date_int(now.date()):
                    row["tickTime"] = C.hm(book.last) + ":%02d" % (book.last % 60)
                etfs.append(row)
            today = now.date().isoformat()
            s = team.surge(self.flow.ready(), self.live, now.date()) if self.flow.date == now.date() else team.Surge(0.0, 0.0, 0, {})
            trend = self._trend(today)
            loading = not self.updated or sum(1 for c in C.INDEX_CODES if c in self.histories) == 0
            return {"now": C.stamp(now), "updated": self.updated, "active": C.active(now),
                    "notify": bool(self.settings.get("notify")), "loading": loading, "error": self.error,
                    "indices": idx, "etfs": etfs, "watch": self.watch.view(now),
                    "push": {"feishu": self.feishu is not None, "error": self.feishu.error if self.feishu else ""},
                    "team": {"total": s.total, "signed": s.signed, "way": team.direction(s.signed, trend),
                             "last": C.hm(min(s.last * 60, C.sec(now))) if s.last else "", "funds": s.funds, "trend": trend,
                             "levels": team.LEVELS, "days": self.shares.days(self._calendar())},
                    "events": [e for e in self.events if str(e.get("time", "")).startswith(today)],
                    "history": sorted({str(e.get("time", ""))[:10] for e in self.events}, reverse=True)[:30]}

    def events_on(self, day: str) -> List[dict]:
        with self.lock:
            return [e for e in self.events if str(e.get("time", "")).startswith(day + " ")]

    def bars(self, code: str) -> List[list]:
        """日线（含今天盘中的这一根）。"""
        with self.lock:
            s = self.histories.get(code)
            if s is None:
                return []
            rows = [list(r) for r in s.rows]
            q = self.quotes.get(code)
        if q is not None and q.time.date().isoformat() > rows[-1][0] and close_to(q.prev, rows[-1][4]):
            rows.append([q.time.date().isoformat(), q.open, q.high, q.low, q.price,
                         q.volume if q.volume > 0 else None])
        return rows

    def intraday(self, code: str) -> dict:
        if code not in C.INDEX_CODES:
            return {}
        now = C.now()
        with self.lock:
            c = self.charts.setdefault(code, {"json": None, "check": 0, "busy": False, "day": ""})
            if c["day"] != now.date().isoformat():
                c.update(json=None, check=0, day=now.date().isoformat())
            if not c["busy"] and time.time() >= c["check"]:
                c["busy"] = True

                def job():
                    data: Optional[dict] = None
                    try:
                        data = intraday.fetch(code)
                    except Exception:
                        pass
                    ok = bool(data and data.get("rows"))
                    with self.lock:
                        c["busy"] = False
                        c["check"] = time.time() + (20 if not ok else 30 if C.active(C.now()) else 180)
                        c["json"] = data if ok else {"code": code, "loading": False,
                                                     "error": "暂未取到分时数据，稍后自动重试"}
                self.pool.submit(job)
            return c["json"] or {"code": code, "loading": True, "error": ""}

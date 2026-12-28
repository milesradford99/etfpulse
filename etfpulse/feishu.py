"""飞书推送：群里“自定义机器人”的 webhook。只推国家队动向，其余信号留在网页上看。

地址和签名密钥只从环境变量读，不写进数据目录、日志和网页接口。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import threading
import time
from typing import List, Optional

from . import net

RETRY_AFTER = (3, 15, 60)  # 秒


def signature(secret: str, timestamp: int) -> str:
    key = "%d\n%s" % (timestamp, secret)
    return base64.b64encode(hmac.new(key.encode("utf-8"), b"", hashlib.sha256).digest()).decode("ascii")


def card(e: dict) -> dict:
    # 沿用 A 股习惯：红色买入、绿色卖出
    color = {"买入": "red", "卖出": "green"}.get(e.get("side", ""), "orange")
    stage = "盘中" if not e.get("day") else "已确认（沪市）" if e.get("partial") else "已确认"
    title = "%s｜国家队动向 · %s %.0f 亿元" % (stage, e["kind"], e.get("amount", 0) / 1e8)
    return {"config": {"wide_screen_mode": True},
            "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
            "elements": [{"tag": "div", "text": {"tag": "plain_text", "content": e["detail"]}},
                         {"tag": "note", "elements": [{"tag": "plain_text", "content": "etfpulse · " + e["time"]}]}]}


class Feishu:
    def __init__(self, url: str, secret: str = ""):
        self.url, self.secret = url, secret
        self.error = ""  # 最近一次推送失败的原因，成功后清空

    @classmethod
    def from_env(cls) -> Optional["Feishu"]:
        url = os.environ.get("ETFPULSE_FEISHU_WEBHOOK", "").strip()
        return cls(url, os.environ.get("ETFPULSE_FEISHU_SECRET", "").strip()) if url else None

    def _post(self, body: dict) -> None:
        if self.secret:
            now = int(time.time())
            body = dict(body, timestamp=str(now), sign=signature(self.secret, now))
        r = net.post_json(self.url, body)
        if r.get("code", r.get("StatusCode", -1)) != 0:  # 飞书出错时也返回 HTTP 200
            raise net.FetchError("飞书返回 %s：%s" % (r.get("code"), r.get("msg")))

    def send(self, body: dict, waits=RETRY_AFTER) -> bool:
        for wait in tuple(waits) + (None,):
            try:
                self._post(body)
                self.error = ""
                return True
            except net.FetchError as e:
                self.error = str(e)
                print("[飞书] 推送失败：%s" % e, flush=True)
            if wait is not None:
                time.sleep(wait)
        return False

    def test(self) -> bool:
        return self.send({"msg_type": "text", "content": {
            "text": "etfpulse 测试消息：看到这条，说明国家队动向提醒可以正常送达。"}}, waits=())

    def batch(self, events: List[dict]) -> None:
        """在单独的线程里发送，重试不拖慢行情任务。"""
        cards = [card(e) for e in events if e.get("group") == "team"]
        if cards:
            threading.Thread(target=lambda: [self.send({"msg_type": "interactive", "card": c}) for c in cards],
                             name="etfpulse-feishu", daemon=True).start()

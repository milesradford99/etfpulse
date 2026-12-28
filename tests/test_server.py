import http.client
import json
import threading
import unittest
from unittest import mock

from etfpulse import server
from etfpulse.server import serve


class FakeEngine:
    def __init__(self):
        self.refreshed = 0
        self.notify = None

    def view(self):
        return {"ok": True}

    def bars(self, code):
        return [[code]]

    def intraday(self, code):
        return {"code": code}

    def events_on(self, day):
        return [day]

    def refresh(self):
        self.refreshed += 1

    def set_notify(self, on):
        self.notify = on

    def test_notify(self):
        return True


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = FakeEngine()
        cls.httpd = serve(cls.engine, 0)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def req(self, method, path, headers=None, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = {"Host": "127.0.0.1:%d" % self.port}
        h.update(headers or {})
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data, r

    def test_state(self):
        status, data, _ = self.req("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(data), {"ok": True, "readonly": False})

    def test_static(self):
        status, data, r = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"etfpulse", data)
        self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))
        self.assertEqual(self.req("GET", "/../server.py")[0], 404)
        self.assertEqual(self.req("GET", "/%2e%2e/server.py")[0], 404)

    def test_bad_host_rejected(self):
        self.assertEqual(self.req("GET", "/api/state", {"Host": "evil.example:%d" % self.port})[0], 403)

    def test_post_requires_header(self):
        self.assertEqual(self.req("POST", "/api/refresh", body=b"{}")[0], 403)
        status, _, _ = self.req("POST", "/api/refresh", {"X-Etfpulse": "1"}, b"{}")
        self.assertEqual(status, 200)
        self.assertEqual(self.engine.refreshed, 1)
        self.req("POST", "/api/notify", {"X-Etfpulse": "1", "Content-Type": "application/json"}, b'{"on": false}')
        self.assertIs(self.engine.notify, False)

    def test_public_host_is_readonly(self):
        # macOS 默认只有 127.0.0.1 这一个回环地址，所以改名单来模拟“对外监听”，不真的对外开端口
        with mock.patch.object(server, "LOCAL", ()):
            httpd = serve(self.engine, 0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
        self.addCleanup(c.close)
        c.request("GET", "/api/state", headers={"Host": "etf.lan"})
        r = c.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["readonly"]), (200, True))
        for path in ("/api/notify", "/api/refresh", "/api/test-notify"):
            c.request("POST", path, body=b"{}", headers={"X-Etfpulse": "1"})
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 403)

    def test_input_validation(self):
        self.assertEqual(json.loads(self.req("GET", "/api/bars?code=../x")[1]), [])
        self.assertEqual(json.loads(self.req("GET", "/api/bars?code=000300")[1]), [["000300"]])
        self.assertEqual(json.loads(self.req("GET", "/api/events?date=bad")[1]), [])


if __name__ == "__main__":
    unittest.main()

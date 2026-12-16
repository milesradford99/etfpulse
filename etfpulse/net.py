"""唯一的联网出口：只允许 https 访问白名单里的行情域名。"""
from __future__ import annotations

import gzip
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request

HOSTS = {
    "hq.sinajs.cn", "quotes.sina.cn", "qt.gtimg.cn", "web.ifzq.gtimg.cn",
    "stock.gtimg.cn", "www.csindex.com.cn",
}
SINA_REF = "https://finance.sina.com.cn/"
QQ_REF = "https://gu.qq.com/"
CSI_REF = "https://www.csindex.com.cn/"
MAX_BYTES = 4 * 1024 * 1024
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

_limit = threading.BoundedSemaphore(8)
_context = None


class FetchError(IOError):
    pass


def _ssl_context() -> ssl.SSLContext:
    global _context
    if _context is None:
        try:  # python.org 安装的 Python 在 macOS 上可能缺根证书；装了 certifi 就用它
            import certifi  # type: ignore
            _context = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            _context = ssl.create_default_context()
    return _context


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401
        return None


def _opener():
    return urllib.request.build_opener(
        urllib.request.ProxyHandler(),
        urllib.request.HTTPSHandler(context=_ssl_context()),
        _NoRedirect(),
    )


def get(url: str, referer: str = "", encoding: str = "utf-8", timeout: float = 6.0) -> str:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in HOSTS or parts.username or parts.port not in (None, 443):
        raise FetchError("不支持的数据地址: %s" % parts.hostname)
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Encoding": "gzip", "Cache-Control": "no-cache",
        **({"Referer": referer} if referer else {}),
    })
    with _limit:
        try:
            with _opener().open(req, timeout=timeout) as resp:
                if resp.status != 200:
                    raise FetchError("HTTP %d" % resp.status)
                body = resp.read(MAX_BYTES + 1)
                gz = (resp.headers.get("Content-Encoding") or "").lower() == "gzip"
        except ssl.SSLCertVerificationError as e:
            raise FetchError("HTTPS 证书校验失败，见 README 的“常见问题”: %s" % e) from e
        except (urllib.error.URLError, OSError) as e:
            raise FetchError(str(e)) from e
    if len(body) > MAX_BYTES:
        raise FetchError("响应过大")
    if gz:
        body = gzip.decompress(body)
    return body.decode(encoding, errors="replace")


def jsonp_body(text: str) -> str:
    """新浪 jsonp 接口：取出 =( ... ); 中间的 JSON。"""
    a, b = text.find("=("), text.rfind(");")
    if a < 0 or b <= a:
        raise FetchError("新浪数据格式异常")
    return text[a + 2:b]

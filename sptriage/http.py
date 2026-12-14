"""Small HTTP GET helper with gzip and an on-disk TTL cache."""

import base64
import gzip
import hashlib
import http.client
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config

UA = "sptriage (+https://github.com/zcorpan/standards-positions-triage)"


def request(url, data=None, headers=None, timeout=60, redirects=5):
    """(status, headers, body) for an https URL, following redirects; raises urllib.error.HTTPError/URLError.
    Not urllib: it always sends `Connection: close`, and Claude Code's sandbox proxy cuts off responses that
    end with the server closing the connection."""
    u = urllib.parse.urlsplit(url)
    if u.scheme != "https":
        raise urllib.error.URLError(f"not https: {url}")
    proxy = urllib.request.getproxies().get("https")
    try:
        if proxy and not urllib.request.proxy_bypass(u.hostname):
            p = urllib.parse.urlsplit(proxy)
            conn = http.client.HTTPSConnection(p.hostname, p.port or 8080, timeout=timeout)
            auth = {}
            if p.username:
                cred = f"{urllib.parse.unquote(p.username)}:{urllib.parse.unquote(p.password or '')}"
                auth["Proxy-Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
            conn.set_tunnel(u.hostname, u.port or 443, headers=auth)
        else:
            conn = http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout)
        try:
            conn.request("POST" if data is not None else "GET", (u.path or "/") + (f"?{u.query}" if u.query else ""),
                         body=data, headers={"User-Agent": UA, "Connection": "keep-alive", **(headers or {})})
            r = conn.getresponse()
            body = r.read()
        finally:
            conn.close()
    except (OSError, http.client.HTTPException) as e:
        raise urllib.error.URLError(e) from None
    if r.status in (301, 302, 303, 307, 308) and r.headers.get("Location") and redirects:
        return request(urllib.parse.urljoin(url, r.headers["Location"]), data if r.status in (307, 308) else None,
                       headers, timeout, redirects - 1)
    if r.status >= 400:
        raise urllib.error.HTTPError(url, r.status, r.reason, r.headers, io.BytesIO(body))
    if r.headers.get("Content-Encoding") == "gzip":
        body = gzip.decompress(body)
    return r.status, r.headers, body


def get(url, headers=None, timeout=60):
    return request(url, headers={"Accept-Encoding": "gzip", **(headers or {})}, timeout=timeout)[2]


_MEMO = {}


def cached(name, ttl, fetch):
    """Return JSON from `.cache/<name>.json` if younger than `ttl` seconds, else `fetch()` and store it.
    Memoized per process."""
    if name in _MEMO:
        return _MEMO[name]
    path = config.cache_dir() / f"{name}.json"
    if path.exists() and time.time() - path.stat().st_mtime < ttl:
        with open(path) as f:
            _MEMO[name] = json.load(f)
            return _MEMO[name]
    data = fetch()
    _MEMO[name] = data
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f)
    tmp.replace(path)
    return data


def get_json(url, ttl=None, xssi=False):
    def fetch():
        raw = get(url).decode("utf-8")
        if xssi and raw.startswith(")]}'"):
            raw = raw[raw.index("\n") + 1 :]
        return json.loads(raw)

    if ttl is None:
        return fetch()
    key = urllib.parse.urlsplit(url).netloc.split(".")[0] + "-" + hashlib.sha1(url.encode()).hexdigest()[:12]
    return cached(f"http/{key}", ttl, fetch) if _ensure_http_dir() else fetch()


def _ensure_http_dir():
    (config.cache_dir() / "http").mkdir(exist_ok=True)
    return True


def invalidate(name):
    _MEMO.pop(name, None)
    (config.cache_dir() / f"{name}.json").unlink(missing_ok=True)

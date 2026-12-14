"""GitHub access. With `GH_TOKEN` set, reads go straight to the API from Python (the `gh` binary can't verify
TLS inside some sandboxes); otherwise, and for every write, through the `gh` CLI and its login."""

import json
import os
import re
import subprocess
import urllib.error

API = "https://api.github.com/"


class GhError(RuntimeError):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


def run(args, input=None, check=True):
    p = subprocess.run(["gh", *args], input=input, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GhError(f"gh {' '.join(args[:3])}…: {p.stderr.strip() or p.stdout.strip()}")
    return p


def _token():
    return os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")


def _request(url, body=None):
    """(status, headers, parsed JSON or None) for a direct API call with GH_TOKEN; raises GhError on HTTP errors."""
    from . import http
    headers = {"Authorization": f"Bearer {_token()}", "Accept": "application/vnd.github+json",
               "Accept-Encoding": "gzip", "X-GitHub-Api-Version": "2022-11-28"}
    try:
        status, h, raw = http.request(url, None if body is None else json.dumps(body).encode(), headers)
        return status, h, json.loads(raw) if raw.strip() else None
    except urllib.error.HTTPError as e:
        msg = e.read().decode("utf-8", "replace")[:300]
        raise GhError(f"HTTP {e.code} for {url.removeprefix(API)}: {msg}", e.code) from None
    except urllib.error.URLError as e:
        raise GhError(f"{url.removeprefix(API) or 'api.github.com'}: {e.reason}") from None


def _direct_get(path, paginate):
    url, pages = API + path.lstrip("/"), []
    while url:
        _, headers, data = _request(url)
        pages.append(data)
        m = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link") or "") if paginate else None
        url = m.group(1) if m else None
    return pages if paginate else pages[0]


def api(path, method="GET", fields=None, paginate=False, check=True):
    """REST call. Returns parsed JSON (a list when paginating arrays), or None on empty body."""
    if _token() and method == "GET" and not fields:
        try:
            data = _direct_get(path, paginate)
        except GhError:
            if check:
                raise
            return None
        if paginate and data and isinstance(data[0], list):
            data = [x for page in data for x in page]
        return data
    args = ["api", path, "-X", method]
    if paginate:
        args += ["--paginate", "--slurp"]
    for k, v in (fields or {}).items():
        args += ["-f", f"{k}={v}"]
    p = run(args, check=check)
    if p.returncode != 0:
        return None
    out = p.stdout.strip()
    if not out:
        return None
    data = json.loads(out)
    if paginate and isinstance(data, list) and data and isinstance(data[0], list):
        data = [x for page in data for x in page]
    return data


def status_code(path):
    """HTTP status for a GET, e.g. 204/404 for membership checks."""
    if _token():
        try:
            return _request(API + path.lstrip("/"))[0]
        except GhError as e:
            return e.status
    p = run(["api", path, "-i", "--silent"], check=False)
    first = (p.stdout or "").split("\n", 1)[0]
    parts = first.split()
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None


def graphql(query, **variables):
    body = {"query": query, "variables": {k: v for k, v in variables.items() if v is not None}}
    if _token():
        data = _request(API + "graphql", body)[2]
    else:
        data = json.loads(run(["api", "graphql", "--input", "-"], input=json.dumps(body)).stdout)
    if data.get("errors"):
        raise GhError("; ".join(dict.fromkeys(e.get("message", json.dumps(e)) for e in data["errors"]))[:500])
    return data["data"]


def viewer():
    return graphql("{viewer{login}}")["viewer"]["login"]


def scopes():
    """OAuth scopes of the login; empty for fine-grained tokens."""
    if _token():
        h = _request(API)[1].get("X-OAuth-Scopes") or ""
        return {x.strip() for x in h.split(",")} - {""}
    p = run(["auth", "status", "-h", "github.com"], check=False)
    text = p.stdout + p.stderr
    for line in text.splitlines():
        if "Token scopes" in line:
            return {s.strip(" '\"") for s in line.split(":", 1)[1].split(",")} - {"", "none"}
    return set()

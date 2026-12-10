"""Shared helpers for the monitoring VM scripts (stdlib only)."""
import json
import os
import re
import urllib.parse
import urllib.request

IMDS = os.environ.get("IMDS_URL", "http://169.254.169.254").rstrip("/")


def _read(path):
    out = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.split(" #")[0].strip()
    return out


def _sub8(path):
    """First 8 characters of SUBSCRIPTION_ID in the platform.conf above path."""
    d = os.path.dirname(os.path.abspath(path))
    while True:
        p = os.path.join(d, "platform.conf")
        if os.path.exists(p):
            return _read(p).get("SUBSCRIPTION_ID", "")[:8]
        if os.path.dirname(d) == d:
            return ""
        d = os.path.dirname(d)


def conf(path):
    """KEY=value file -> dict (comments, blanks ignored; last one wins). {sub} in a value
    becomes the first 8 characters of the subscription ID (names unique across Azure)."""
    out = _read(path)
    if any("{sub}" in v for v in out.values()):
        sub = _sub8(path)
        out = {k: v.replace("{sub}", sub) for k, v in out.items()}
    return out


def table(path):
    """Whitespace-separated rows (comments, blanks ignored)."""
    rows = []
    with open(path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line:
                rows.append(line.split())
    return rows


def apps(repo):
    """{name: conf} for every apps/<name>.conf."""
    d = os.path.join(repo, "apps")
    out = {}
    for f in sorted(os.listdir(d)):
        if f.endswith(".conf") and re.fullmatch(r"[a-z][a-z0-9-]{0,31}\.conf", f):
            out[f[:-5]] = conf(os.path.join(d, f))
    return out





def http(method, url, body=None, headers=None, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    h = dict(headers or {})
    if data is not None:
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def msi_token(resource):
    q = urllib.parse.urlencode({"api-version": "2018-02-01", "resource": resource})
    return http("GET", f"{IMDS}/metadata/identity/oauth2/token?{q}", headers={"Metadata": "true"})["access_token"]


def instance():
    return http("GET", f"{IMDS}/metadata/instance?api-version=2021-02-01", headers={"Metadata": "true"})


def write(path, text, mode=0o644):
    """Write atomically; returns True if the content changed."""
    try:
        with open(path) as f:
            if f.read() == text:
                os.chmod(path, mode)
                return False
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return True

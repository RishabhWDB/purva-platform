"""Azure costs, and whether each AI provider key still works.

Costs, every few hours: ask the Cost Management API for the daily cost of every resource
group and service since the start of last month, and replace those days in
/data/costs.csv (Azure keeps revising recent days). Postgres reads that file as
the `costs` table (file_fdw; set up by vm/sync.sh), so this needs no packages. Signs in with the VM's managed
identity (needs Cost Management Reader on the subscription); nothing is stored.

Serves on :9100/metrics:
  azure_cost_month_to_date{currency}          this month so far
  azure_cost_yesterday{currency}              yesterday (UTC), all groups
  azure_cost_yesterday_by_group{resource_group,currency}
  azure_cost_last_success_timestamp_seconds   when the last fetch worked
  ai_key_up{key,provider,app}                 1 = the key works, 0 = it doesn't
  ai_key_http_status{key,provider,app}        what the provider answered (0 = no answer)

AI keys, every 5 minutes: one free "list models" (or "about this key") call per
key, read from /run/secrets/ai-keys.json ({"ai-key-groq-spark": "..."}). Nothing
is sent to the model.

AI spend, where the provider reports it (OpenRouter: per key; DeepInfra: per
account, needs a key with billing:read): each key's spend so far this month, in
USD, kept per day in /data/api-costs.csv with that day's USD->INR rate. Postgres
turns it into a daily cost (api_costs_daily). Groq and Gemini have no spend API
and are counted as free. Azure AI Foundry is billed through Azure, so its cost is
already in the Azure cost data (the dashboards count it as AI APIs).
"""
import csv
import datetime as dt
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SUB = os.environ["SUBSCRIPTION_ID"]
MGMT = os.environ.get("AZURE_MGMT_URL", "https://management.azure.com").rstrip("/")
IMDS = os.environ.get("IMDS_URL", "http://169.254.169.254").rstrip("/")
EVERY = float(os.environ.get("COST_EVERY_HOURS", "6")) * 3600
KEY_EVERY = float(os.environ.get("KEY_EVERY_MINUTES", "5")) * 60
KEYS_FILE = os.environ.get("AI_KEYS_FILE", "/run/secrets/ai-keys.json")
APPS = set(filter(None, os.environ.get("APPS", "").split(",")))
API = "2023-11-01"
COSTS_CSV = os.environ.get("COSTS_CSV", "/data/costs.csv")
COLUMNS = ["day", "resource_group", "service", "cost", "currency"]
API_CSV = os.environ.get("API_COSTS_CSV", "/data/api-costs.csv")
API_COLUMNS = ["day", "app", "provider", "key", "month_usd", "usd_inr"]
SPEND_EVERY = float(os.environ.get("SPEND_EVERY_MINUTES", "30")) * 60
USD_INR = float(os.environ.get("USD_TO_INR", "88"))  # used only if the daily rate can't be fetched
FX_URL = os.environ.get("FX_URL", "https://api.frankfurter.app/latest?from=USD&to=INR")

# provider -> (url, how the key is sent)
PROVIDERS = {
    "groq": ("https://api.groq.com/openai/v1/models", "bearer"),
    "openrouter": ("https://openrouter.ai/api/v1/key", "bearer"),
    "deepinfra": ("https://api.deepinfra.com/v1/openai/models", "bearer"),
    "openai": ("https://api.openai.com/v1/models", "bearer"),
    "mistral": ("https://api.mistral.ai/v1/models", "bearer"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1", "x-goog-api-key"),
    "anthropic": ("https://api.anthropic.com/v1/models?limit=1", "x-api-key"),
    # Azure AI Foundry / Azure OpenAI: the address comes from ai-endpoint-azure[-<app>].
    "azure": ("/openai/models?api-version=2024-10-21", "api-key"),
}

METRICS = {"text": "", "ok": 0.0, "keys": ""}
LOCK = threading.Lock()


def log(msg):
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg, flush=True)


def http(method, url, body=None, headers=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def token():
    q = urllib.parse.urlencode({"api-version": "2018-02-01", "resource": "https://management.azure.com/"})
    return http("GET", f"{IMDS}/metadata/identity/oauth2/token?{q}", headers={"Metadata": "true"})["access_token"]


def query(start, end):
    """[(day, resource_group, service, cost, currency)] for start..end (dates, inclusive)."""
    tok = token()
    url = f"{MGMT}/subscriptions/{SUB}/providers/Microsoft.CostManagement/query?api-version={API}"
    body = {
        "type": "ActualCost",
        "timeframe": "Custom",
        "timePeriod": {"from": f"{start}T00:00:00Z", "to": f"{end}T23:59:59Z"},
        "dataset": {
            "granularity": "Daily",
            "aggregation": {"totalCost": {"name": "Cost", "function": "Sum"}},
            "grouping": [{"type": "Dimension", "name": "ResourceGroupName"},
                         {"type": "Dimension", "name": "ServiceName"}],
        },
    }
    rows, next_url = [], url
    while next_url:
        for attempt in range(5):
            try:
                res = http("POST", next_url, body, {"Authorization": f"Bearer {tok}"})
                break
            except urllib.error.HTTPError as e:
                if e.code == 400 and body["dataset"]["aggregation"]["totalCost"]["name"] == "Cost":
                    # Older (pay-as-you-go / EA) accounts call the column PreTaxCost.
                    body["dataset"]["aggregation"]["totalCost"]["name"] = "PreTaxCost"
                    continue
                if e.code in (429, 503) and attempt < 4:
                    wait = 60
                    for k, v in e.headers.items():
                        if "retry-after" in k.lower():
                            try:
                                wait = max(wait, int(float(v)))
                            except ValueError:
                                pass
                    log(f"cost API busy ({e.code}), waiting {wait}s")
                    time.sleep(min(wait, 600))
                    continue
                raise
        else:
            raise RuntimeError("cost API kept refusing")
        props = res.get("properties", {})
        cols = [c["name"] for c in props.get("columns", [])]
        idx = {n.lower(): i for i, n in enumerate(cols)}
        ci = next(idx[k] for k in ("totalcost", "cost", "pretaxcost") if k in idx)
        for r in props.get("rows", []):
            d = str(int(r[idx["usagedate"]]))
            rows.append((dt.date(int(d[:4]), int(d[4:6]), int(d[6:])),
                         (r[idx["resourcegroupname"]] or "(none)").lower(),
                         r[idx["servicename"]] or "(none)",
                         float(r[ci] or 0),
                         r[idx["currency"]] if "currency" in idx else ""))
        next_url = props.get("nextLink")
    return rows


def load():
    """Rows already in the CSV, as (day, resource_group, service, cost, currency)."""
    try:
        with open(COSTS_CSV, newline="") as f:
            return [(dt.date.fromisoformat(r["day"]), r["resource_group"], r["service"],
                     float(r["cost"]), r["currency"]) for r in csv.DictReader(f)]
    except FileNotFoundError:
        return []


def save(rows, start, end):
    """Replace start..end in the CSV with rows (summed per day/group/service); keep the rest."""
    merged = {}
    for d, g, s, c, cu in load():
        if not start <= d <= end:
            merged[(d, g, s)] = (c, cu)
    for d, g, s, c, cu in rows:
        k = (d, g, s)
        prev = merged.get(k, (0.0, cu))[0] if start <= d <= end else 0.0
        merged[k] = (prev + c, cu)
    tmp = COSTS_CSV + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for (d, g, s), (c, cu) in sorted(merged.items()):
            w.writerow([d.isoformat(), g, s, repr(c), cu])
    os.chmod(tmp, 0o644)
    os.replace(tmp, COSTS_CSV)


def numbers(rows, today):
    yday = today - dt.timedelta(days=1)
    month0 = today.replace(day=1)
    cur = next((r[4] for r in rows if r[4]), "")
    mtd = sum(r[3] for r in rows if r[0] >= month0)
    yd = sum(r[3] for r in rows if r[0] == yday)
    by_group = {}
    for r in rows:
        if r[0] == yday:
            by_group[r[1]] = by_group.get(r[1], 0.0) + r[3]
    out = ["# TYPE azure_cost_month_to_date gauge", f'azure_cost_month_to_date{{currency="{esc(cur)}"}} {mtd}',
           "# TYPE azure_cost_yesterday gauge", f'azure_cost_yesterday{{currency="{esc(cur)}"}} {yd}',
           "# TYPE azure_cost_yesterday_by_group gauge"]
    out += [f'azure_cost_yesterday_by_group{{resource_group="{esc(g)}",currency="{esc(cur)}"}} {v}'
            for g, v in sorted(by_group.items())]
    return "\n".join(out) + "\n"


def run_once():
    today = dt.datetime.now(dt.timezone.utc).date()
    start = (today.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
    rows = query(start, today)
    save(rows, start, today)
    with LOCK:
        METRICS["text"] = numbers(rows, today)
        METRICS["ok"] = time.time()
    log(f"saved {len(rows)} rows for {start}..{today}")


def esc(v):
    return v.replace("\\", "\\\\").replace('"', '\\"')


def key_labels(name):
    """ai-key-groq-spark -> ("groq", "spark"); ai-key-groq -> ("groq", "")"""
    rest = name[len("ai-key-"):]
    for p in sorted(PROVIDERS, key=len, reverse=True):
        if rest == p or rest.startswith(p + "-"):
            app = rest[len(p) + 1:]
            return p, (app if app in APPS else "")
    return rest.split("-", 1)[0], ""


def headers(provider, key):
    how = PROVIDERS[provider][1]
    h = {"User-Agent": "key-check"}
    if how == "bearer":
        h["Authorization"] = f"Bearer {key}"
    else:
        h[how] = key
    if provider == "anthropic":
        h["anthropic-version"] = "2023-06-01"
    return h


def get(url, h):
    """(HTTP status, body bytes); status 0 = no answer."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=20) as r:
            return r.status, r.read(1 << 20)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:
        return 0, b""


def check_key(provider, key, endpoint=""):
    """(HTTP status the provider gives this key, body)."""
    url = PROVIDERS[provider][0]
    if provider == "azure":
        host = urllib.parse.urlsplit(endpoint.strip()).netloc
        if not host:
            return 0, b""
        url = f"https://{host}{url}"
    return get(url, headers(provider, key))


# ---- AI spend --------------------------------------------------------------------------

FX = {"day": None, "rate": USD_INR}
SPEND_LAST = [0.0]
SPEND_NOTE = {}  # key -> last problem logged, so each is logged once


def usd_inr(today):
    if FX["day"] != today:
        code, body = get(FX_URL, {"User-Agent": "cost-check"})
        try:
            FX["rate"] = float(json.loads(body)["rates"]["INR"])
            FX["day"] = today
        except Exception:
            log(f"USD->INR rate unavailable ({code or 'no answer'}); using {FX['rate']}")
            FX["day"] = today  # try again tomorrow
    return FX["rate"]


def month_usd(provider, key, body=None):
    """Spend so far this UTC month in USD, or None if the provider doesn't say."""
    if provider == "openrouter":
        if body is None:
            code, body = check_key(provider, key)
            if code != 200:
                return None
        data = json.loads(body).get("data", {})
        v = data.get("usage_monthly")
        return float(v) + float(data.get("byok_usage_monthly") or 0) if v is not None else None
    if provider == "deepinfra":
        code, body = get("https://api.deepinfra.com/payment/usage?from=current", headers(provider, key))
        if code != 200:
            note = f"can't read DeepInfra spend ({code or 'no answer'}; the key needs billing:read)"
            if SPEND_NOTE.get(key) != note:
                SPEND_NOTE[key] = note
                log(note)
            return None
        months = json.loads(body).get("months") or []
        return sum(m.get("total_cost", 0) for m in months) / 100.0
    return None


def save_spend(found, today, rate):
    """found: {key: (app, provider, usd)}; replace today's rows for those keys."""
    rows = []
    try:
        with open(API_CSV, newline="") as f:
            rows = [r for r in csv.DictReader(f)
                    if not (r["day"] == today.isoformat() and r["key"] in found)]
    except FileNotFoundError:
        pass
    for key, (app, provider, usd) in found.items():
        rows.append({"day": today.isoformat(), "app": app, "provider": provider, "key": key,
                     "month_usd": repr(usd), "usd_inr": repr(rate)})
    rows.sort(key=lambda r: (r["day"], r["key"]))
    tmp = API_CSV + ".tmp"
    with open(tmp, "w", newline="") as f:
        w = csv.DictWriter(f, API_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    os.chmod(tmp, 0o644)
    os.replace(tmp, API_CSV)


def check_keys():
    try:
        with open(KEYS_FILE) as f:
            keys = json.load(f)
    except (FileNotFoundError, ValueError):
        keys = {}
    out = ["# TYPE ai_key_up gauge", "# TYPE ai_key_http_status gauge"]
    up_lines, code_lines, spend = [], [], {}
    want_spend = time.time() - SPEND_LAST[0] >= SPEND_EVERY
    for name, key in sorted(keys.items()):
        if not name.startswith("ai-key-") or not key.strip():
            continue
        provider, app = key_labels(name)
        if provider not in PROVIDERS:
            log(f"{name}: don't know how to check provider {provider!r}")
            continue
        endpoint = keys.get("ai-endpoint-" + name[len("ai-key-"):], "")
        if provider == "azure" and not endpoint:
            log(f"{name}: add the secret ai-endpoint-{name[len('ai-key-'):]} (the resource's endpoint)")
        code, body = check_key(provider, key.strip(), endpoint)
        if code != 200:
            code, body = check_key(provider, key.strip(), endpoint)  # one retry before calling it down
        # 429 = rate limited: the key itself works.
        up = 1 if code in (200, 429) else 0
        lab = f'key="{esc(name)}",provider="{esc(provider)}",app="{esc(app)}"'
        up_lines.append(f"ai_key_up{{{lab}}} {up}")
        code_lines.append(f"ai_key_http_status{{{lab}}} {code}")
        if not up:
            log(f"{name}: {provider} answered {code or 'nothing'}")
        if want_spend and provider in ("openrouter", "deepinfra"):
            try:
                usd = month_usd(provider, key.strip(), body if code == 200 else None)
            except Exception as e:
                usd = None
                log(f"{name}: spend unreadable: {type(e).__name__}")
            if usd is not None:
                spend[name] = (app, provider, usd)
    if want_spend:
        SPEND_LAST[0] = time.time()
        if spend:
            today = dt.datetime.now(dt.timezone.utc).date()
            save_spend(spend, today, usd_inr(today))
    with LOCK:
        METRICS["keys"] = "\n".join([out[0]] + up_lines + [out[1]] + code_lines) + "\n"


def key_loop():
    while True:
        try:
            check_keys()
        except Exception as e:
            log(f"key check failed: {type(e).__name__}: {e}")
        time.sleep(KEY_EVERY)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/metrics":
            self.send_error(404)
            return
        with LOCK:
            body = METRICS["text"] + METRICS["keys"] + ("# TYPE azure_cost_last_success_timestamp_seconds gauge\n"
                                      f"azure_cost_last_success_timestamp_seconds {METRICS['ok']}\n")
        b = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


def main():
    if not os.path.exists(COSTS_CSV):
        save([], dt.date.min, dt.date.min)  # an empty table until the first fetch
    if not os.path.exists(API_CSV):
        save_spend({}, dt.date.min, USD_INR)
    # Serve the last saved numbers straight away: a fresh fetch can take a while
    # (Azure rate-limits the cost API), and a restart shouldn't blank the boxes.
    rows = load()
    if rows:
        METRICS["text"] = numbers(rows, dt.datetime.now(dt.timezone.utc).date())
        METRICS["ok"] = os.path.getmtime(COSTS_CSV)
    threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", 9100), Handler).serve_forever, daemon=True).start()
    threading.Thread(target=key_loop, daemon=True).start()
    while True:
        try:
            run_once()
            pause = EVERY
        except Exception as e:  # keep serving the last good numbers; retry sooner
            log(f"cost fetch failed: {type(e).__name__}: {str(e)[:300]}")
            pause = min(EVERY, 1800)
        time.sleep(pause)


if __name__ == "__main__":
    main()

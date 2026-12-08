"""Turn the repo's settings into the config files the containers read.

  python3 render.py --repo DIR --secrets DIR --out DIR [--site :80] [--public-url http://localhost]

Reads platform.conf, apps/*.conf, monitoring/monitoring.conf and the SMTP login.
Writes under --out: compose.env, grafana.env, grafana/..., prometheus/..., blackbox/...
(Alert rules, people and folder access live in Grafana; vm/seed.py only sets them up the first time.)
compose.env carries one hash per service, so only changed services restart.
"""
import argparse
import hashlib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dashboards  # noqa: E402
from common import apps, conf, write  # noqa: E402


def read_secret(d, name):
    try:
        with open(os.path.join(d, name)) as f:
            return f.read()
    except FileNotFoundError:
        return ""


def jdump(o):
    return json.dumps(o, indent=1, ensure_ascii=False) + "\n"


# ---- Prometheus ----------------------------------------------------------------------

def blackbox(ctx):
    base = {"prober": "http", "timeout": "15s",
            "http": {"preferred_ip_protocol": "ip4", "follow_redirects": True, "fail_if_not_ssl": True,
                     "headers": {"User-Agent": "uptime-check"}}}
    mods = {"http_2xx": base}
    for a in ctx.always_on():
        body = ctx.apps[a].get("HEALTH_BODY", "")
        if body:
            m = json.loads(json.dumps(base))
            m["http"]["fail_if_body_not_matches_regexp"] = [r"^\s*" + re.escape(body) + r"\s*$"]
            mods[f"app_{a}"] = m
    return {"modules": mods}


def prometheus(ctx, domain, bb):
    targets = []
    for a in ctx.always_on():
        c = ctx.apps[a]
        module = f"app_{a}" if f"app_{a}" in bb["modules"] else "http_2xx"
        targets.append({"targets": [f"https://{a}.{domain}{c['HEALTH_PATH']}"],
                        "labels": {"app": a, "module": module}})
    return {
        "global": {"scrape_interval": "30s", "evaluation_interval": "30s"},
        "scrape_configs": [
            {"job_name": "apps", "metrics_path": "/probe", "scrape_interval": "60s", "scrape_timeout": "20s",
             "static_configs": targets,
             "relabel_configs": [
                 {"source_labels": ["__address__"], "target_label": "__param_target"},
                 {"source_labels": ["module"], "target_label": "__param_module"},
                 {"source_labels": ["__param_target"], "target_label": "instance"},
                 {"target_label": "__address__", "replacement": "blackbox:9115"},
                 {"action": "labeldrop", "regex": "module"}]},
            {"job_name": "collector", "scrape_interval": "60s", "static_configs": [{"targets": ["collector:9100"]}]},
            {"job_name": "vm", "static_configs": [{"targets": ["node-exporter:9100"]}]},
            {"job_name": "monitoring", "static_configs": [
                {"targets": ["localhost:9090"], "labels": {"service": "prometheus"}},
                {"targets": ["blackbox:9115"], "labels": {"service": "blackbox"}}]},
        ],
    }



# ---- Grafana -------------------------------------------------------------------------

def grafana_env(public_url, host, sec, mon):
    user = read_secret(sec, "smtp-user").strip()
    sender = read_secret(sec, "smtp-from").strip() or user
    smtp_on = bool(user and read_secret(sec, "smtp-password").strip())
    lines = {
        "GF_SERVER_ROOT_URL": public_url.rstrip("/") + "/",
        "GF_SERVER_DOMAIN": host,
        "GF_SECURITY_COOKIE_SECURE": str(public_url.startswith("https://")).lower(),
        "GF_SMTP_ENABLED": str(smtp_on).lower(),
        "GF_SMTP_HOST": mon.get("SMTP_HOST", "smtp.gmail.com:587"),
        "GF_SMTP_USER": user,
        "GF_SMTP_FROM_ADDRESS": sender,
        "GF_SMTP_FROM_NAME": "Monitoring",
        "GF_SMTP_STARTTLS_POLICY": "MandatoryStartTLS",
    }
    return "".join(f"{k}={v}\n" for k, v in lines.items()), smtp_on


def grafana_provisioning(ctx, cost_db):
    ds = {"apiVersion": 1, "prune": True, "datasources": [
        {"name": "Prometheus", "uid": "prometheus", "type": "prometheus", "access": "proxy",
         "url": "http://prometheus:9090", "isDefault": True, "editable": False,
         "jsonData": {"timeInterval": "30s", "httpMethod": "POST"}},
        {"name": "Azure", "uid": "azure", "type": "grafana-azure-monitor-datasource", "access": "proxy",
         "editable": False,
         "jsonData": {"azureAuthType": "msi", "subscriptionId": ctx.sub, "cloudName": "azuremonitor"}},
        {"name": "Costs", "uid": "costs", "type": "grafana-postgresql-datasource", "access": "proxy",
         "url": "postgres:5432", "user": "grafana_reader", "database": cost_db, "editable": False,
         "jsonData": {"database": cost_db, "sslmode": "disable", "postgresVersion": 1500, "timescaledb": False,
                      "maxOpenConns": 5},
         "secureJsonData": {"password": "$__file{/run/secrets/postgres-reader-password}"}},
    ]}
    dash = {"apiVersion": 1, "providers": [
        {"name": "monitoring", "type": "file", "disableDeletion": False, "allowUiUpdates": False,
         "updateIntervalSeconds": 60,
         "options": {"path": "/etc/grafana/dashboards", "foldersFromFilesStructure": True}}]}
    return ds, dash


# ---- main ----------------------------------------------------------------------------

def tree_hash(*paths):
    h = hashlib.sha256()
    for p in paths:
        if os.path.isdir(p):
            for root, dirs, files in os.walk(p):
                dirs.sort()
                for f in sorted(files):
                    fp = os.path.join(root, f)
                    h.update(fp.encode())
                    with open(fp, "rb") as fh:
                        h.update(fh.read())
        elif os.path.exists(p):
            h.update(p.encode())
            with open(p, "rb") as fh:
                h.update(fh.read())
    return h.hexdigest()[:16]


def prune(out, dirs, keep):
    """Delete files (and then empty folders) under out/<dirs> that aren't in keep,
    e.g. the dashboard of a removed app. The folders in dirs themselves stay."""
    for d in dirs:
        top = os.path.join(out, d)
        for root, subdirs, names in os.walk(top, topdown=False):
            for n in names:
                rel = os.path.relpath(os.path.join(root, n), out)
                if rel not in keep:
                    os.remove(os.path.join(root, n))
            if root != top and not os.listdir(root) and not root.endswith(("alerting", "plugins")):
                os.rmdir(root)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--secrets", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--site", help="Caddy site address (default: the VM's https name)")
    ap.add_argument("--public-url")
    a = ap.parse_args()
    repo, sec, out = (os.path.abspath(p) for p in (a.repo, a.secrets, a.out))
    mdir = os.path.join(repo, "monitoring")

    plat = conf(os.path.join(repo, "platform.conf"))
    mon = conf(os.path.join(mdir, "monitoring.conf"))
    app_confs = apps(repo)

    region = plat["LOCATION"]
    host = f"{mon['DNS_LABEL']}.{region}.cloudapp.azure.com"
    site = a.site or host
    public_url = a.public_url or f"https://{host}"
    ws = (f"/subscriptions/{plat['SUBSCRIPTION_ID']}/resourceGroups/{mon['LOG_WORKSPACE_GROUP']}"
          f"/providers/Microsoft.OperationalInsights/workspaces/{mon['LOG_WORKSPACE']}")
    try:
        with open(f"{sec}/ai-keys.json") as f:
            ai_keys = {k: v for k, v in json.load(f).items() if k.startswith("ai-key-")}
    except (FileNotFoundError, ValueError):
        ai_keys = {}
    key_apps = [x for x in app_confs if any(k.endswith("-" + x) for k in ai_keys)]
    ctx = dashboards.Ctx(plat["SUBSCRIPTION_ID"], region, ws, app_confs,
                         mon.get("COST_CURRENCY_UNIT", "prefix:₹"), key_apps)

    # Files are updated in place, never by replacing a folder: a running container keeps
    # seeing the folder it started with, so a replaced folder would never reach it.
    files = {}
    bb = blackbox(ctx)
    files["blackbox/blackbox.json"] = jdump(bb)
    files["prometheus/prometheus.json"] = jdump(prometheus(ctx, mon["APPS_DOMAIN"], bb))
    ds, dprov = grafana_provisioning(ctx, "costs")
    files["grafana/provisioning/datasources/datasources.yaml"] = jdump(ds)
    files["grafana/provisioning/dashboards/dashboards.yaml"] = jdump(dprov)
    for folder, boards in dashboards.build(ctx).items():
        for name, dash in boards.items():
            files[f"grafana/dashboards/{folder}/{name}"] = jdump(dash)
    files["grafana/home/home.json"] = jdump(dashboards.home(ctx))
    for rel, body in files.items():
        write(f"{out}/{rel}", body)
    for d in ("alerting", "plugins"):
        os.makedirs(f"{out}/grafana/provisioning/{d}", exist_ok=True)
    prune(out, ("blackbox", "prometheus", "grafana/provisioning", "grafana/dashboards", "grafana/home"), files)
    genv, smtp_on = grafana_env(public_url, host, sec, mon)
    write(f"{out}/grafana.env", genv)

    hashes = {
        "CADDY": tree_hash(f"{mdir}/caddy"),
        "GRAFANA": tree_hash(f"{mdir}/grafana", f"{out}/grafana.env", f"{out}/grafana/provisioning",
                             f"{out}/grafana/dashboards", f"{out}/grafana/home", f"{sec}/grafana-admin-password", f"{sec}/smtp-password"),
        "PROMETHEUS": tree_hash(f"{out}/prometheus"),
        "BLACKBOX": tree_hash(f"{out}/blackbox"),
        "COLLECTOR": tree_hash(f"{mdir}/collector", f"{sec}/ai-keys.json"),
    }
    env = {"RENDERED": out, "SECRETS": sec, "SITE_ADDRESS": site, "PUBLIC_URL": public_url,
           "SUBSCRIPTION_ID": plat["SUBSCRIPTION_ID"], "APPS": ",".join(app_confs), **{f"HASH_{k}": v for k, v in hashes.items()}}
    for k in ("AZURE_MGMT_URL", "IMDS_URL"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    write(f"{out}/compose.env", "".join(f"{k}={v}\n" for k, v in env.items()))

    # A short report for the sync log.
    print(f"rendered: {len(app_confs)} apps, {len(ctx.always_on())} pinged ({', '.join(ctx.always_on())}); "
          f"AI keys checked: {len(ai_keys)}; alert email: {'on' if smtp_on else 'off (no SMTP secrets)'}")


if __name__ == "__main__":
    main()

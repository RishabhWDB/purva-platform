"""Turn the repo's settings into the config files the containers read.

  python3 render.py --repo DIR --secrets DIR --out DIR [--site :80] [--public-url http://localhost]

Reads platform.conf, apps/*.conf, monitoring/*.conf and a few secrets (alert
emails, SMTP login, whether GitHub sign-in is set up). Writes under --out:
  compose.env, grafana.env, grafana/..., prometheus/..., alertmanager/..., blackbox/...
compose.env carries one hash per service, so only changed services restart.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dashboards  # noqa: E402
from common import apps, conf, users, write  # noqa: E402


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
        "rule_files": ["/etc/prometheus/alerts.json"],
        "alerting": {"alertmanagers": [{"static_configs": [{"targets": ["alertmanager:9093"]}]}]},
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
                {"targets": ["alertmanager:9093"], "labels": {"service": "alertmanager"}},
                {"targets": ["blackbox:9115"], "labels": {"service": "blackbox"}}]},
        ],
    }


def alerts(mon):
    az_day = float(mon.get("ALERT_AZURE_DAILY_COST", "400"))
    az_month = float(mon.get("ALERT_AZURE_MONTH_COST", "8000"))
    every = {"audience": "all"}

    def rule(name, expr, for_, summary, labels, desc=""):
        r = {"alert": name, "expr": expr, "labels": {"severity": "warning", **labels},
             "annotations": {"summary": summary}}
        if for_:
            r["for"] = for_
        if desc:
            r["annotations"]["description"] = desc
        return r

    return {"groups": [
        {"name": "apps", "rules": [
            rule("AppDown", 'probe_success{job="apps"} == 0', "3m", "{{ $labels.app }} is down",
                 {**every, "severity": "critical"},
                 "{{ $labels.instance }} has not answered correctly for 3 minutes."),
            rule("AppSlow", 'avg_over_time(probe_duration_seconds{job="apps"}[10m]) > 5', "10m",
                 "{{ $labels.app }} is slow ({{ $value | humanizeDuration }} per check)", {}),
            rule("AppCertificateExpiring", '(probe_ssl_earliest_cert_expiry{job="apps"} - time()) / 86400 < 14',
                 "1h", "{{ $labels.app }}: HTTPS certificate expires in {{ $value | printf \"%.0f\" }} days", {}),
        ]},
        {"name": "ai-keys", "rules": [
            rule("AIKeyDown", "ai_key_up == 0", "15m",
                 "AI key {{ $labels.key }} isn't working ({{ $labels.provider }})",
                 {**every, "severity": "critical"},
                 "The provider refused the key or didn't answer for 15 minutes; any app using it can't "
                 "use AI. See ai_key_http_status on the Platform dashboard (401/403 = key revoked or "
                 "wrong, 402 = out of credit, 0 = provider unreachable)."),
        ]},
        {"name": "costs", "rules": [
            rule("AzureDayCostHigh", f"azure_cost_yesterday > {az_day}", "",
                 "Azure cost yesterday: {{ $value | printf \"%.0f\" }} {{ $labels.currency }}",
                 {**every, "app": "platform"},
                 f"Alert level: {az_day:.0f} (ALERT_AZURE_DAILY_COST in monitoring/monitoring.conf)."),
            rule("AzureMonthCostHigh", f"azure_cost_month_to_date > {az_month}", "",
                 "Azure cost this month: {{ $value | printf \"%.0f\" }} {{ $labels.currency }}",
                 {**every, "app": "platform"},
                 f"Alert level: {az_month:.0f} (ALERT_AZURE_MONTH_COST in monitoring/monitoring.conf)."),
            rule("CostDataStale", "time() - azure_cost_last_success_timestamp_seconds > 26 * 3600", "30m",
                 "Azure cost numbers haven't updated for over a day", {}),
        ]},
        {"name": "monitoring", "rules": [
            rule("ScrapeFailing", 'up{job!="apps"} == 0', "10m", "{{ $labels.job }} ({{ $labels.instance }}) "
                 "can't be read", {}),
            rule("DiskFilling", 'node_filesystem_avail_bytes{mountpoint="/"} / '
                 'node_filesystem_size_bytes{mountpoint="/"} < 0.15', "30m",
                 "Monitoring VM disk is {{ $value | humanizePercentage }} free", {}),
            rule("MemoryLow", "node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes < 0.08", "15m",
                 "Monitoring VM memory is {{ $value | humanizePercentage }} free", {}),
        ]},
    ]}


# ---- Alertmanager --------------------------------------------------------------------

def parse_emails(text):
    """alert-emails secret: one 'login=email' (or 'login email') per line."""
    out = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = re.split(r"[=\s]+", line, maxsplit=1)
        if len(parts) == 2 and "@" in parts[1]:
            out.setdefault(parts[0].lower(), []).extend(e for e in re.split(r"[,\s]+", parts[1]) if e)
    return out


def alertmanager(mon, ppl, app_names, sec):
    emails = parse_emails(read_secret(sec, "alert-emails"))
    user = read_secret(sec, "smtp-user").strip()
    sender = read_secret(sec, "smtp-from").strip() or user
    have_smtp = bool(user and sender and read_secret(sec, "smtp-password").strip())

    def addrs(logins):
        out = []
        for l in logins:
            for e in emails.get(l.lower(), []):
                if e not in out:
                    out.append(e)
        return out

    def receiver(name, logins):
        to = addrs(logins)
        r = {"name": name}
        if have_smtp and to:
            r["email_configs"] = [{"to": ", ".join(to), "send_resolved": True}]
        return r

    admins, managers = ppl["admin"], ppl["manager"]
    receivers = [receiver("admin", admins), receiver("everyone", admins + managers)]
    routes = []
    for a in app_names:
        team = [l for l, apps_ in ppl["team"].items() if a in apps_]
        receivers.append(receiver(f"app-{a}", admins + managers + team))
        routes.append({"receiver": f"app-{a}", "matchers": ['audience="all"', f'app="{a}"']})
    routes.append({"receiver": "everyone", "matchers": ['audience="all"']})

    g = {"resolve_timeout": "5m"}
    if have_smtp:
        g.update({"smtp_smarthost": mon.get("SMTP_HOST", "smtp.gmail.com:587"), "smtp_from": sender,
                  "smtp_auth_username": user, "smtp_auth_password_file": "/run/secrets/smtp-password",
                  "smtp_require_tls": True})
    return {
        "global": g,
        "route": {"receiver": "admin", "group_by": ["alertname", "app"], "group_wait": "30s",
                  "group_interval": "5m", "repeat_interval": "12h", "routes": routes},
        "inhibit_rules": [{"source_matchers": ['alertname="AppDown"'], "target_matchers": ['alertname="AppSlow"'],
                           "equal": ["app"]}],
        "receivers": receivers,
    }, have_smtp, emails




# ---- Grafana -------------------------------------------------------------------------

def jmes_list(xs):
    return "`" + json.dumps(xs) + "`"


def grafana_env(ppl, public_url, host, github_on):
    viewers = ppl["manager"] + [l for l in ppl["team"] if l not in ppl["admin"]]
    role = (f"contains({jmes_list(ppl['admin'])}, login) && 'Admin' || "
            f"contains({jmes_list(viewers)}, login) && 'Viewer' || ''")
    secure = public_url.startswith("https://")
    lines = {
        "GF_SERVER_ROOT_URL": public_url.rstrip("/") + "/",
        "GF_SERVER_DOMAIN": host,
        "GF_SECURITY_COOKIE_SECURE": str(secure).lower(),
        "GF_AUTH_GITHUB_ENABLED": str(github_on).lower(),
        "GF_AUTH_DISABLE_LOGIN_FORM": str(github_on).lower(),
        "GF_AUTH_GITHUB_ROLE_ATTRIBUTE_PATH": role,
    }
    return "".join(f"{k}={v}\n" for k, v in lines.items())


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
    ppl = users(os.path.join(mdir, "users.conf"))
    for login, names in ppl["team"].items():
        for n in names:
            if n not in app_confs:
                sys.exit(f"users.conf: {login}: no app called {n!r} (apps/{n}.conf)")
    if not ppl["admin"]:
        sys.exit("users.conf: needs at least one admin")

    region = plat["LOCATION"]
    host = f"{mon['DNS_LABEL']}.{region}.cloudapp.azure.com"
    site = a.site or host
    public_url = a.public_url or f"https://{host}"
    ws = (f"/subscriptions/{plat['SUBSCRIPTION_ID']}/resourceGroups/{mon['LOG_WORKSPACE_GROUP']}"
          f"/providers/Microsoft.OperationalInsights/workspaces/{mon['LOG_WORKSPACE']}")
    try:
        with open(f"{sec}/ai-keys.json") as f:
            ai_keys = json.load(f)
    except (FileNotFoundError, ValueError):
        ai_keys = {}
    key_apps = [x for x in app_confs if any(k.endswith("-" + x) for k in ai_keys)]
    ctx = dashboards.Ctx(plat["SUBSCRIPTION_ID"], region, ws, app_confs,
                         mon.get("COST_CURRENCY_UNIT", "currencyINR"), key_apps)

    # Rebuild the generated folders from scratch so removed apps disappear.
    for d in ("grafana", "prometheus", "alertmanager", "blackbox"):
        shutil.rmtree(os.path.join(out, d), ignore_errors=True)
    os.makedirs(out, exist_ok=True)

    bb = blackbox(ctx)
    write(f"{out}/blackbox/blackbox.json", jdump(bb))
    write(f"{out}/prometheus/prometheus.json", jdump(prometheus(ctx, mon["APPS_DOMAIN"], bb)))
    write(f"{out}/prometheus/alerts.json", jdump(alerts(mon)))
    am, have_smtp, emails = alertmanager(mon, ppl, list(app_confs), sec)
    write(f"{out}/alertmanager/alertmanager.json", jdump(am))

    github_on = bool(read_secret(sec, "github-client-id").strip() and read_secret(sec, "github-client-secret").strip())
    write(f"{out}/grafana.env", grafana_env(ppl, public_url, host, github_on))
    ds, dprov = grafana_provisioning(ctx, "costs")
    write(f"{out}/grafana/provisioning/datasources/datasources.yaml", jdump(ds))
    write(f"{out}/grafana/provisioning/dashboards/dashboards.yaml", jdump(dprov))
    for d in ("alerting", "plugins"):
        os.makedirs(f"{out}/grafana/provisioning/{d}", exist_ok=True)
    for folder, files in dashboards.build(ctx).items():
        for name, dash in files.items():
            write(f"{out}/grafana/dashboards/{folder}/{name}", jdump(dash))

    hashes = {
        "CADDY": tree_hash(f"{mdir}/caddy"),
        "GRAFANA": tree_hash(f"{mdir}/grafana", f"{out}/grafana.env", f"{out}/grafana/provisioning",
                             f"{sec}/grafana-admin-password", f"{sec}/github-client-id", f"{sec}/github-client-secret"),
        "PROMETHEUS": tree_hash(f"{out}/prometheus"),
        "ALERTMANAGER": tree_hash(f"{out}/alertmanager", f"{sec}/smtp-password"),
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
    no_email = [l for l in ppl["admin"] + ppl["manager"] + list(ppl["team"]) if l.lower() not in emails]
    print(f"rendered: {len(app_confs)} apps, {len(ctx.always_on())} pinged ({', '.join(ctx.always_on())}); "
          f"AI keys checked: {len(ai_keys)}; GitHub sign-in: {'on' if github_on else 'off'}; "
          f"alert email: {'on' if have_smtp else 'off (no SMTP secrets)'}"
          + (f"; no email address for: {', '.join(no_email)}" if no_email and have_smtp else ""))


if __name__ == "__main__":
    main()

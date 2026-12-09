"""Give Grafana sensible starting access and alert rules, once. Grafana owns them after.

  python3 seed.py --repo DIR --secrets DIR --state FILE [--url http://127.0.0.1:3000]

Who sees what and who gets which alert is managed in Grafana's own screens:
  Administration > Users and access > Users / Teams    people, teams
  Dashboards > a folder > Folder actions > Manage permissions   who sees that folder
  Alerting > Alert rules / Contact points / Notification policies

This script only fills in the starting point the first time something appears,
and remembers that in --state, so it never undoes a change made in Grafana:
  - a team "team-<app>" per app that may view folder "<app>"
  - a team "managers" that may view folder "Overview"
  - folders "Platform" and "Alerts": admins only
  - home pages: each team "team-<app>" opens on its app's home (its AI keys),
    "managers" on the Overview home, everyone else on the Platform home (admins;
    someone who can't open that gets the plain home). Change in Administration >
    Default preferences, or a team's Settings tab.
  - the alert rules below (levels from monitoring.conf), editable in Grafana
  - the default email contact point gets the admin-email secret (the address
    scripts/monitoring-setup.sh asked for), so alerts reach you from day one
A new app (apps/<app>.conf) gets its team and folder the same way. Something
deleted in Grafana is not made again.
"""
import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import apps, conf, write  # noqa: E402

VIEW = 1
ALERTS_FOLDER = "alerts"


class Grafana:
    def __init__(self, url, password):
        self.url = url.rstrip("/")
        self.auth = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={
            "Authorization": self.auth, "Content-Type": "application/json", "Accept": "application/json",
            # Rules made here stay editable in Grafana's screens.
            "X-Disable-Provenance": "true"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{method} {path}: HTTP {e.code} {e.read()[:300]!r}") from None

    def wait(self, seconds=180):
        end = time.time() + seconds
        while True:
            try:
                if self.call("GET", "/api/health").get("database") == "ok":
                    return
            except Exception:
                pass
            if time.time() > end:
                sys.exit("Grafana didn't come up")
            time.sleep(3)


def rules(mon):
    """The starting alert rules. Labels: app (which app), notify (who should hear:
    everyone = admins, managers and the app's team; admin = admins only)."""
    day = float(mon.get("ALERT_AZURE_DAILY_COST", "400"))
    month = float(mon.get("ALERT_AZURE_MONTH_COST", "8000"))

    def r(uid, group, title, expr, op, value, for_, summary, notify, desc=""):
        return {"uid": uid, "title": title, "ruleGroup": group, "folderUID": ALERTS_FOLDER, "orgID": 1,
                "condition": "C", "for": for_, "noDataState": "OK", "execErrState": "Error",
                "labels": {"notify": notify}, "annotations": {"summary": summary, "description": desc},
                "data": [
                    {"refId": "A", "relativeTimeRange": {"from": 600, "to": 0}, "datasourceUid": "prometheus",
                     "model": {"refId": "A", "expr": expr, "instant": True, "range": False}},
                    {"refId": "C", "relativeTimeRange": {"from": 0, "to": 0}, "datasourceUid": "__expr__",
                     "model": {"refId": "C", "type": "threshold", "expression": "A",
                               "conditions": [{"evaluator": {"type": op, "params": [value]}}]}}]}

    v = '{{ printf "%.0f" $values.A.Value }}'
    return [
        r("app-down", "Apps", "App down", 'probe_success{job="apps"}', "lt", 1, "3m",
          "{{ $labels.app }} is down", "everyone", "{{ $labels.instance }} hasn't answered correctly for 3 minutes."),
        r("app-slow", "Apps", "App slow", 'avg_over_time(probe_duration_seconds{job="apps"}[10m])', "gt", 5, "10m",
          "{{ $labels.app }} takes over 5 seconds to answer", "admin"),
        r("app-cert", "Apps", "App HTTPS certificate expiring",
          '(probe_ssl_earliest_cert_expiry{job="apps"} - time()) / 86400', "lt", 14, "1h",
          "{{ $labels.app }}: HTTPS certificate expires in " + v + " days", "admin"),
        r("ai-key-down", "AI keys", "AI key failing", "ai_key_up", "lt", 1, "15m",
          "AI key {{ $labels.key }} isn't working ({{ $labels.provider }})", "everyone",
          "The provider refused it or didn't answer for 15 minutes. Platform dashboard > AI key checks "
          "shows why (401/403 = wrong or revoked, 402 = out of credit, 0 = no answer)."),
        r("azure-day", "Costs", "Azure cost yesterday high", "azure_cost_yesterday", "gt", day, "0s",
          "Azure cost yesterday: " + v + " {{ $labels.currency }}", "everyone"),
        r("azure-month", "Costs", "Azure cost this month high", "azure_cost_month_to_date", "gt", month, "0s",
          "Azure cost this month: " + v + " {{ $labels.currency }}", "everyone"),
        r("cost-stale", "Costs", "Cost numbers not updating",
          "time() - azure_cost_last_success_timestamp_seconds", "gt", 26 * 3600, "30m",
          "Azure cost numbers haven't updated for over a day", "admin"),
        r("scrape-failing", "Monitoring VM", "Monitoring part not answering", 'up{job!="apps"}', "lt", 1, "10m",
          "{{ $labels.job }} ({{ $labels.instance }}) can't be read", "admin"),
        r("disk", "Monitoring VM", "Monitoring VM disk filling",
          'node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"}', "lt", 0.15,
          "30m", "Monitoring VM disk is under 15% free", "admin"),
        r("memory", "Monitoring VM", "Monitoring VM memory low",
          "node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes", "lt", 0.08, "15m",
          "Monitoring VM memory is under 8% free", "admin"),
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--secrets", required=True)
    ap.add_argument("--state", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:3000")
    a = ap.parse_args()

    mon = conf(os.path.join(a.repo, "monitoring", "monitoring.conf"))
    app_names = list(apps(a.repo))
    with open(os.path.join(a.secrets, "grafana-admin-password")) as f:
        g = Grafana(a.url, f.read().strip())
    g.wait()
    try:
        with open(a.state) as f:
            state = json.load(f)
    except (FileNotFoundError, ValueError):
        state = {}
    done = {k: set(state.get(k, [])) for k in ("teams", "folders", "rules", "contacts", "homes")}
    did = []

    def save():
        write(a.state, json.dumps({k: sorted(v) for k, v in done.items()}, indent=1) + "\n", 0o600)

    # Teams (made once; members are added in Grafana).
    teams = {t["name"]: t["id"] for t in g.call("GET", "/api/teams/search?perpage=1000").get("teams", [])}
    for name in ["managers"] + [f"team-{x}" for x in app_names]:
        if name in done["teams"]:
            continue
        if name not in teams:
            teams[name] = g.call("POST", "/api/teams", {"name": name})["teamId"]
            # Grafana makes whoever creates a team its member; that's the local admin here.
            for m in g.call("GET", f"/api/teams/{teams[name]}/members"):
                g.call("DELETE", f"/api/teams/{teams[name]}/members/{m['userId']}")
            did.append(f"team {name}")
        done["teams"].add(name)
    save()

    # The alerts folder.
    folders = {f["title"]: f["uid"] for f in g.call("GET", "/api/folders?limit=1000")}
    if "Alerts" not in folders and "folder:Alerts" not in done["folders"]:
        g.call("POST", "/api/folders", {"uid": ALERTS_FOLDER, "title": "Alerts"})
        folders["Alerts"] = ALERTS_FOLDER

    # Folder access, the first time each folder is seen.
    start = {"Overview": ["managers"], "Platform": [], "Alerts": []}
    start.update({x: [f"team-{x}"] for x in app_names})
    for title, uid in folders.items():
        key = f"folder:{title}"
        if title not in start or key in done["folders"]:
            continue
        items = [{"teamId": teams[t], "permission": VIEW} for t in start[title] if t in teams]
        g.call("POST", f"/api/folders/{uid}/permissions", {"items": items})
        done["folders"].add(key)
        did.append(f"folder {title}: {', '.join(start[title]) or 'admins only'}")
    save()

    # Home pages, once each (dashboards.py home()).
    homes = {"org": ("/api/org/preferences", "home-admin"),
             "managers": (f"/api/teams/{teams.get('managers')}/preferences", "home-overview")}
    homes.update({f"team-{x}": (f"/api/teams/{teams.get(f'team-{x}')}/preferences", f"home-{x}")
                  for x in app_names})
    for who, (path, uid) in homes.items():
        if who in done["homes"] or (who != "org" and who not in teams):
            continue
        try:
            g.call("GET", f"/api/dashboards/uid/{uid}")
        except RuntimeError:
            continue  # not provisioned yet; next sync
        prefs = g.call("GET", path) or {}  # teams only take PUT, which replaces everything
        prefs = {k: prefs.get(k, "") for k in ("theme", "timezone", "weekStart")}
        g.call("PUT", path, {**prefs, "homeDashboardUID": uid})
        done["homes"].add(who)
        did.append(f"home page {who}: {uid}")
    save()

    # Alert rules.
    if "Alerts" in folders:
        have = {x["uid"] for x in g.call("GET", "/api/v1/provisioning/alert-rules")}
        groups = set()
        for rule in rules(mon):
            if rule["uid"] in done["rules"]:
                continue
            if rule["uid"] not in have:
                g.call("POST", "/api/v1/provisioning/alert-rules", rule)
                groups.add(rule["ruleGroup"])
                did.append(f"alert rule {rule['title']}")
            done["rules"].add(rule["uid"])
        for grp in groups:  # check every minute
            path = f"/api/v1/provisioning/folder/{ALERTS_FOLDER}/rule-groups/{urllib.parse.quote(grp)}"
            body = g.call("GET", path)
            if body.get("interval") != 60:
                body["interval"] = 60
                g.call("PUT", path, body)
        save()

    # Alerts go to the admin's address (contact point "Admin email", the default
    # route), instead of Grafana's placeholder. Add people and routes in Grafana.
    try:
        with open(os.path.join(a.secrets, "admin-email")) as f:
            email = f.read().strip()
    except FileNotFoundError:
        email = ""
    if email and "default" not in done["contacts"]:
        cps = {c["name"]: c for c in g.call("GET", "/api/v1/provisioning/contact-points")}
        if "Admin email" not in cps:
            g.call("POST", "/api/v1/provisioning/contact-points",
                   {"name": "Admin email", "type": "email", "settings": {"addresses": email}})
        policy = g.call("GET", "/api/v1/provisioning/policies")
        policy["receiver"] = "Admin email"
        policy.setdefault("group_by", ["grafana_folder", "alertname"])
        g.call("PUT", "/api/v1/provisioning/policies", policy)
        did.append("alerts go to the admin email")
        done["contacts"].add("default")
        save()

    if did:
        print("first-time setup in Grafana: " + "; ".join(did))


if __name__ == "__main__":
    main()

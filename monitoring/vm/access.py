"""Make Grafana's teams and folder permissions match users.conf.

  python3 access.py --repo DIR --secrets DIR [--url http://127.0.0.1:3000]

People appear in Grafana the first time they sign in with GitHub (users.conf
decides Admin or Viewer then). After that, within one sync (5 minutes):
  - team people join team "team-<app>" for each of their apps
  - manager people join team "managers"
  - folder "<app>": team-<app> can view (and managers, if MANAGERS_SEE_APPS=yes)
  - folder "Overview": managers can view
  - folder "Platform": admins only
  - anyone signed in but no longer in users.conf, or whose Admin/Viewer role
    changed, is removed (they sign in again to get the new role)
Admins see everything anyway.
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
from common import apps, conf, users  # noqa: E402

VIEW = 1


class Grafana:
    def __init__(self, url, password):
        self.url = url.rstrip("/")
        self.auth = "Basic " + base64.b64encode(f"admin:{password}".encode()).decode()

    def call(self, method, path, body=None, ok404=False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Authorization": self.auth, "Content-Type": "application/json",
                                              "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if ok404 and e.code == 404:
                return None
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--secrets", required=True)
    ap.add_argument("--url", default="http://127.0.0.1:3000")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    mon = conf(os.path.join(a.repo, "monitoring", "monitoring.conf"))
    ppl = users(os.path.join(a.repo, "monitoring", "users.conf"))
    app_names = list(apps(a.repo))
    managers_see_apps = mon.get("MANAGERS_SEE_APPS", "no").lower() in ("yes", "true", "1")
    with open(os.path.join(a.secrets, "grafana-admin-password")) as f:
        g = Grafana(a.url, f.read().strip())
    g.wait()
    changes = []

    def do(method, path, body=None, what=""):
        changes.append(what or f"{method} {path}")
        if not a.dry_run:
            return g.call(method, path, body)

    # Who should be here, as what.
    want_role = {l.lower(): "Admin" for l in ppl["admin"]}
    for l in ppl["manager"] + list(ppl["team"]):
        want_role.setdefault(l.lower(), "Viewer")

    # Signed-in people (the local "admin" account is left alone).
    org_users = g.call("GET", "/api/org/users")
    by_login = {}
    for u in org_users:
        login = u["login"].lower()
        if login == "admin":
            continue
        role = want_role.get(login)
        if role is None or u["role"] != role:
            why = "not in users.conf" if role is None else f"role {u['role']} -> {role}"
            do("DELETE", f"/api/admin/users/{u['userId']}", what=f"removed {u['login']} ({why})")
            continue
        by_login[login] = u["userId"]

    # Teams.
    def team(name):
        res = g.call("GET", "/api/teams/search?" + urllib.parse.urlencode({"name": name, "perpage": 10}))
        for t in res.get("teams", []):
            if t["name"] == name:
                return t["id"]
        if a.dry_run:
            changes.append(f"made team {name}")
            return None
        return do("POST", "/api/teams", {"name": name}, f"made team {name}")["teamId"]

    def members(tid, logins):
        want = {by_login[l.lower()] for l in logins if l.lower() in by_login}
        have = {m["userId"]: m["login"] for m in g.call("GET", f"/api/teams/{tid}/members")} if tid else {}
        for uid in want - set(have):
            do("POST", f"/api/teams/{tid}/members", {"userId": uid}, f"team {tid}: added user {uid}")
        for uid in set(have) - want:
            do("DELETE", f"/api/teams/{tid}/members/{uid}", what=f"team {tid}: removed {have[uid]}")

    managers_tid = team("managers")
    members(managers_tid, ppl["manager"])
    app_tid = {}
    for app in app_names:
        app_tid[app] = team(f"team-{app}")
        members(app_tid[app], [l for l, xs in ppl["team"].items() if app in xs])
    known = {"managers"} | {f"team-{x}" for x in app_names}
    for t in g.call("GET", "/api/teams/search?perpage=1000").get("teams", []):
        if t["name"] not in known and (t["name"] == "managers" or t["name"].startswith("team-")):
            do("DELETE", f"/api/teams/{t['id']}", what=f"removed team {t['name']}")

    # Folder permissions (replaces the folder's list; Admins always see everything).
    folders = {f["title"]: f["uid"] for f in g.call("GET", "/api/folders?limit=1000")}

    def allow(folder, team_ids):
        uid = folders.get(folder)
        if not uid:
            print(f"no folder {folder!r} yet (dashboards still loading?)")
            return
        want = sorted({t for t in team_ids if t})
        have = g.call("GET", f"/api/folders/{uid}/permissions")
        have_teams = sorted({p["teamId"] for p in have if p.get("teamId")})
        others = [p for p in have if not p.get("teamId") and not (p.get("role") == "Admin")]
        if have_teams == want and not others and all(p.get("permission") == VIEW for p in have if p.get("teamId")):
            return
        do("POST", f"/api/folders/{uid}/permissions",
           {"items": [{"teamId": t, "permission": VIEW} for t in want]},
           f"folder {folder}: viewers = {', '.join(map(str, want)) or 'admins only'}")

    allow("Overview", [managers_tid])
    allow("Platform", [])
    for app in app_names:
        allow(app, [app_tid[app]] + ([managers_tid] if managers_see_apps else []))

    # Nothing outside folders.
    for d in g.call("GET", "/api/search?type=dash-db&limit=5000"):
        if not d.get("folderUid"):
            print(f"note: dashboard {d['title']!r} is outside any folder (every viewer can see it)")

    if changes:
        print(("would: " if a.dry_run else "access: ") + "; ".join(changes))


if __name__ == "__main__":
    main()

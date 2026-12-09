"""Grafana dashboards, built from apps/*.conf by render.py.

Folders (who sees which starts as below, set once by vm/seed.py; change it in Grafana):
  Overview/   Status, Azure costs, Costs by project   team "managers" and admins
  <app>/      one dashboard per app             team "team-<app>" and admins
  Platform/   the VM, scrapes, all logs         admins only
"""

PROM = {"type": "prometheus", "uid": "prometheus"}
AZ = {"type": "grafana-azure-monitor-datasource", "uid": "azure"}
PG = {"type": "grafana-postgresql-datasource", "uid": "costs"}


class Ctx:
    """What the builders need to know about the platform."""
    def __init__(self, sub, region, workspace_id, apps, cost_unit, key_apps=()):
        self.sub, self.region, self.ws, self.apps, self.cost_unit = sub, region, workspace_id, apps, cost_unit
        self.key_apps = set(key_apps)  # apps with their own ai-key-<provider>-<app> secret

    def always_on(self):
        return [a for a, c in self.apps.items() if c.get("MIN_REPLICAS", "0") not in ("", "0")
                and c.get("HEALTH_PATH", "-") != "-"]

    def sleeping(self):
        return [a for a in self.apps if a not in self.always_on()]


# ---- queries -------------------------------------------------------------------------

def prom(expr, legend="", instant=False, fmt="time_series"):
    t = {"datasource": PROM, "expr": expr, "legendFormat": legend, "range": not instant,
         "instant": instant, "format": fmt}
    return t


def pg(sql, fmt="time_series"):
    return {"datasource": PG, "rawQuery": True, "editorMode": "code", "format": fmt, "rawSql": sql}



def az_logs(ctx, kql, fmt="logs"):
    return {"datasource": AZ, "queryType": "Azure Log Analytics", "subscription": ctx.sub,
            "azureLogAnalytics": {"query": kql, "resources": [ctx.ws], "resultFormat": fmt,
                                  "dashboardTime": True, "timeColumn": "TimeGenerated"}}


def kq(s):
    """A KQL string literal."""
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


# ---- panels --------------------------------------------------------------------------

def _thr(*steps):
    out = [{"color": steps[0], "value": None}]
    for i in range(1, len(steps), 2):
        out.append({"color": steps[i + 1], "value": steps[i]})
    return {"mode": "absolute", "steps": out}


def panel(kind, title, targets, w=12, h=8, unit=None, desc="", ds=None, options=None, defaults=None,
          interval=None, transformations=None, overrides=None):
    d = dict(defaults or {})
    if unit:
        d["unit"] = unit
    p = {"type": kind, "title": title, "description": desc, "targets": targets,
         "fieldConfig": {"defaults": d, "overrides": overrides or []},
         "options": options or {}, "_w": w, "_h": h}
    ds = ds or (targets[0]["datasource"] if targets else None)
    if ds:
        p["datasource"] = ds
    if interval:
        p["interval"] = interval
    if transformations:
        p["transformations"] = transformations
    return p


def stat(title, targets, unit=None, w=6, h=4, thresholds=None, mappings=None, color="value",
         text_mode="auto", decimals=None, desc="", reduce="lastNotNull", no_value=None):
    d = {"thresholds": thresholds or _thr("blue"), "mappings": mappings or [],
         "color": {"mode": "thresholds"}}
    if decimals is not None:
        d["decimals"] = decimals
    if no_value is not None:
        d["noValue"] = no_value
    return panel("stat", title, targets, w, h, unit, desc, defaults=d,
                 options={"reduceOptions": {"calcs": [reduce], "fields": "", "values": False},
                          "colorMode": color, "graphMode": "none", "textMode": text_mode,
                          "justifyMode": "auto", "orientation": "auto"})


def series(title, targets, unit=None, w=12, h=8, bars=False, stack=False, desc="", interval=None,
           min0=True):
    custom = {"drawStyle": "bars" if bars else "line", "lineWidth": 1 if bars else 2,
              "fillOpacity": 80 if bars else 10, "showPoints": "never", "spanNulls": False,
              "stacking": {"mode": "normal" if stack else "none", "group": "A"}}
    d = {"custom": custom, "color": {"mode": "palette-classic"}}
    if min0:
        d["min"] = 0
    return panel("timeseries", title, targets, w, h, unit, desc, defaults=d, interval=interval,
                 options={"legend": {"displayMode": "table" if stack or len(targets) > 1 else "list",
                                     "placement": "right" if stack else "bottom",
                                     "calcs": ["sum"] if bars else ["mean", "max"]},
                          "tooltip": {"mode": "multi", "sort": "desc"}})


def table(title, targets, w=12, h=8, unit=None, desc="", transformations=None, overrides=None):
    return panel("table", title, targets, w, h, unit, desc, transformations=transformations,
                 overrides=overrides, options={"showHeader": True, "cellHeight": "sm"})


def logs(title, targets, w=24, h=12, desc=""):
    return panel("logs", title, targets, w, h, desc=desc,
                 options={"showTime": True, "wrapLogMessage": True, "sortOrder": "Descending",
                          "enableLogDetails": True, "dedupStrategy": "none"})


def text(title, md, w=24, h=3):
    return panel("text", title, [], w, h, options={"mode": "markdown", "content": md})


def bars(title, targets, unit=None, w=12, h=8, desc=""):
    return panel("bargauge", title, targets, w, h, unit, desc,
                 defaults={"color": {"mode": "palette-classic"}, "min": 0},
                 options={"orientation": "horizontal", "displayMode": "basic", "showUnfilled": True,
                          "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}})


def alert_list(title, w=24, h=8):
    """Grafana's own alert rules (they live in Grafana, not Prometheus) that are firing or pending."""
    return panel("alertlist", title, [], w, h, options={
        "viewMode": "list", "groupMode": "default", "maxItems": 30, "sortOrder": 1,
        "dashboardAlerts": False, "alertName": "", "alertInstanceLabelFilter": "",
        "stateFilter": {"firing": True, "pending": True, "noData": True, "normal": False, "error": True},
        "showInactiveAlerts": False, "grouping": []})


def pinned(p, last, show=True):
    """Always show the last <last> (e.g. "30d"), whatever the dashboard's time picker says,
    so zooming a chart or picking an old range never blanks a 'right now' panel."""
    p["timeFrom"] = last
    p["hideTimeOverride"] = not show
    return p


def row(title):
    return {"type": "row", "title": title, "collapsed": False, "panels": [], "_w": 24, "_h": 1}


UPDOWN = [{"type": "value", "options": {"1": {"text": "UP", "color": "green"},
                                        "0": {"text": "DOWN", "color": "red"}}}]


def board(uid, title, items, tags=(), time="now-24h", refresh="1m", variables=None, desc="", tz="browser"):
    """Lay panels out left to right, wrapping at 24 columns."""
    panels, x, y, line_h = [], 0, 0, 0
    for i, p in enumerate([p for p in items if p is not None], 1):
        w, h = p.pop("_w"), p.pop("_h")
        if p["type"] == "row" or x + w > 24:
            x, y, line_h = 0, y + line_h, 0
        p["id"] = i
        p["gridPos"] = {"x": x, "y": y, "w": w, "h": h}
        for j, t in enumerate(p.get("targets", [])):
            t.setdefault("refId", chr(65 + j))
        panels.append(p)
        x += w
        line_h = max(line_h, h)
        if p["type"] == "row":
            x, y, line_h = 0, y + 1, 0
    return {"uid": uid, "title": title, "description": desc, "tags": list(tags), "timezone": tz,
            "schemaVersion": 41, "version": 1, "editable": False, "graphTooltip": 1,
            "time": {"from": time, "to": "now"}, "refresh": refresh, "panels": panels,
            "templating": {"list": variables or []}, "annotations": {"list": []}, "links": []}


# ---- dashboards ----------------------------------------------------------------------

KEYS_UPDOWN = [{"type": "value", "options": {"1": {"text": "WORKS", "color": "green"},
                                             "0": {"text": "FAILING", "color": "red"}}}]


def ai_keys_panel(sel="", w=24, h=4):
    return pinned(stat("AI provider keys (checked every 5 minutes)",
                [prom(f"ai_key_up{{{sel}}}", "{{key}}", instant=True)], w=w, h=h, mappings=KEYS_UPDOWN,
                thresholds=_thr("red", 1, "green"), color="background", text_mode="value_and_name",
                no_value="no keys saved yet",
                desc="A free 'list models' call with each ai-key-* secret. Always the latest result."), "10m", False)


def status(ctx):
    sleepers = ctx.sleeping()
    items = [
        row("Apps"),
        pinned(stat("Up now (always-on apps, checked every minute)",
                    [prom('probe_success{job="apps"}', "{{app}}", instant=True)],
                    w=24, h=4, mappings=UPDOWN, thresholds=_thr("red", 1, "green"), color="background",
                    text_mode="value_and_name", no_value="no data yet"), "10m", False),
        pinned(stat("Uptime, last 7 days", [prom('avg_over_time(probe_success{job="apps"}[7d])', "{{app}}",
                                                 instant=True)],
                    unit="percentunit", decimals=2, w=12, h=4, text_mode="value_and_name",
                    thresholds=_thr("red", 0.99, "orange", 0.999, "green")), "10m", False),
        series("Response time", [prom('probe_duration_seconds{job="apps"}', "{{app}}")], unit="s", w=12, h=8),
        text("Sleeping apps", "Not pinged: they sleep when nobody uses them, and a ping would wake them "
             "(and cost money).\n\n" + ", ".join(f"`{a}`" for a in sleepers), w=12, h=4),
        ai_keys_panel(),
        row("Alerts"),
        alert_list("Firing now"),
    ]
    return board("overview-status", "Status", items, tags=["overview", "summary"], time="now-24h")


def costs(ctx):
    u = ctx.cost_unit
    items = [
        stat("This month so far", [pg("SELECT coalesce(sum(cost),0) AS value FROM costs "
                                      "WHERE day >= date_trunc('month', current_date)", "table")], unit=u, decimals=2),
        stat("Last month", [pg("SELECT coalesce(sum(cost),0) AS value FROM costs WHERE day >= "
                               "date_trunc('month', current_date) - interval '1 month' AND day < "
                               "date_trunc('month', current_date)", "table")], unit=u, decimals=2),
        stat("Yesterday", [pg("SELECT coalesce(sum(cost),0) AS value FROM costs WHERE day = current_date - 1",
                              "table")], unit=u, decimals=2),
        stat("Month at this pace",
             [pg("SELECT coalesce(sum(cost),0) / greatest(extract(day FROM current_date) - 1, 1) * "
                 "extract(day FROM date_trunc('month', current_date) + interval '1 month - 1 day') AS value "
                 "FROM costs WHERE day >= date_trunc('month', current_date) AND day < current_date", "table")],
             unit=u, decimals=2, desc="Full days so far this month, averaged, times the days in the month."),
        series("Per day, by resource group",
               [pg("SELECT day::timestamptz AS time, resource_group AS metric, sum(cost) AS value FROM costs "
                   "WHERE day BETWEEN $__timeFrom()::date AND $__timeTo()::date GROUP BY 1,2 ORDER BY 1")],
               unit=u, w=24, h=10, bars=True, stack=True),
        series("Per day, by service",
               [pg("SELECT day::timestamptz AS time, service AS metric, sum(cost) AS value FROM costs "
                   "WHERE day BETWEEN $__timeFrom()::date AND $__timeTo()::date GROUP BY 1,2 ORDER BY 1")],
               unit=u, w=24, h=10, bars=True, stack=True),
        table("This month: group and service",
              [pg("SELECT resource_group AS \"Resource group\", service AS \"Service\", round(sum(cost)::numeric, 2) "
                  "AS \"Cost\" FROM costs WHERE day >= date_trunc('month', current_date) GROUP BY 1,2 "
                  "ORDER BY 3 DESC", "table")], w=24, h=12),
        text("About these numbers", "From Azure Cost Management, refreshed every 6 hours; days are UTC days, "
             "as Azure counts them. This is the whole Azure bill, including Azure AI services (on Costs by "
             "project those count as AI APIs). Azure takes up to a "
             "day to report usage, so today and yesterday fill in late. Amounts are before tax, in the "
             "subscription's billing currency.", h=3),
    ]
    return board("overview-costs", "Azure costs", items, tags=["overview", "costs", "summary"], time="now-30d", refresh="", tz="utc")




SHARED = "shared (platform)"
# Azure cost lines that are AI model use (billed through Azure, not a separate provider).
AZURE_AI_SERVICES = ("(service ILIKE '%openai%' OR service ILIKE '%foundry%' OR service ILIKE '%cognitive%' "
                     "OR service ILIKE '%ai services%')")


def coloured(p, overrides):
    p["fieldConfig"]["overrides"] = overrides
    return p


def by_project(ctx):
    """Azure + AI API costs per app; everything else (registry, monitoring...) is shared."""
    u = ctx.cost_unit
    names = ", ".join("'" + a.replace("'", "''") + "'" for a in sorted(ctx.apps)) or "''"
    rng = "day BETWEEN $__timeFrom()::date AND $__timeTo()::date"
    proj = lambda col: f"CASE WHEN {col} IN ({names}) THEN {col} ELSE '{SHARED}' END"
    # Azure-billed AI (AI Foundry, Azure OpenAI) is in the Azure cost data; count it as AI APIs.
    ai = AZURE_AI_SERVICES
    combined = (f"SELECT {proj('resource_group')} AS project, day, CASE WHEN {ai} THEN 0 ELSE cost END AS azure, "
                f"CASE WHEN {ai} THEN cost ELSE 0 END AS api FROM costs WHERE {rng} "
                f"UNION ALL SELECT {proj('app')}, day, 0, cost FROM api_costs_daily WHERE {rng}")
    projects = (" UNION ".join(f"SELECT '{a}' AS project" for a in sorted(ctx.apps))
                + f" UNION SELECT '{SHARED}'")
    total_sql = (f"WITH c AS ({combined}), p AS ({projects}) "
                 "SELECT p.project AS \"Project\", coalesce(sum(c.azure), 0) AS \"Azure\", "
                 "coalesce(sum(c.api), 0) AS \"AI APIs\", coalesce(sum(c.azure + c.api), 0) AS \"Total\" "
                 "FROM p LEFT JOIN c USING (project) GROUP BY 1 ORDER BY 4 DESC, 1")
    money = {"unit": u, "decimals": 2}
    bar_sql = (f"SELECT \"Project\", nullif(\"Azure\", 0) AS \"Azure\", nullif(\"AI APIs\", 0) AS \"AI APIs\" "
               f"FROM ({total_sql}) t")
    pie_sql = f"SELECT \"Project\", \"Total\" FROM ({total_sql}) t WHERE \"Total\" > 0"
    # One colour per project on every chart.
    colours = ["green", "yellow", "blue", "orange", "red", "purple", "dark-green", "super-light-blue",
               "dark-yellow", "light-purple", "brown"]
    names_all = sorted(ctx.apps) + [SHARED]
    per_project = [{"matcher": {"id": "byName", "options": n},
                    "properties": [{"id": "color", "value": {"mode": "fixed",
                                                             "fixedColor": colours[i % len(colours)]}}]}
                   for i, n in enumerate(names_all)]
    split = panel("barchart", "Per project: Azure + AI APIs (selected time range)", [pg(bar_sql, "table")],
                  w=14, h=12, desc="Largest first. Azure: the project's resource group. AI APIs: Azure AI Foundry / "
                  "Azure OpenAI (from the Azure bill), plus OpenRouter and DeepInfra spend at that day's USD to INR "
                  "rate; Groq and Gemini are free tiers (0). "
                  f"'{SHARED}': resource groups and keys that belong to no single app.",
                  defaults={**money, "color": {"mode": "palette-classic"}, "min": 0,
                            "custom": {"fillOpacity": 85, "lineWidth": 0, "axisPlacement": "auto"}},
                  overrides=[{"matcher": {"id": "byName", "options": "Azure"},
                              "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": "blue"}}]},
                             {"matcher": {"id": "byName", "options": "AI APIs"},
                              "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": "orange"}}]}],
                  options={"orientation": "horizontal", "stacking": "normal", "showValue": "auto",
                           "xField": "Project", "barWidth": 0.7, "groupWidth": 0.7, "fullHighlight": False,
                           "xTickLabelRotation": 0, "xTickLabelSpacing": 0,
                           "legend": {"showLegend": True, "displayMode": "list", "placement": "bottom",
                                      "calcs": []},
                           "tooltip": {"mode": "multi", "sort": "desc"}})
    share = panel("piechart", "Share of the total", [pg(pie_sql, "table")], w=10, h=12,
                  defaults={**money, "color": {"mode": "palette-classic"}}, overrides=per_project,
                  options={"pieType": "donut", "displayLabels": [],
                           "reduceOptions": {"values": True, "calcs": ["lastNotNull"], "fields": "/^Total$/"},
                           "legend": {"showLegend": True, "displayMode": "table", "placement": "bottom",
                                      "values": ["value", "percent"]},
                           "tooltip": {"mode": "single", "sort": "none"}})
    tot = lambda col: pg(f"SELECT coalesce(sum({col}), 0) AS value FROM ({combined}) c", "table")
    items = [
        stat("Azure", [tot("azure")], unit=u, w=8, decimals=2),
        stat("AI APIs", [tot("api")], unit=u, w=8, decimals=2),
        stat("Combined", [tot("azure + api")], unit=u, w=8, decimals=2),
        split,
        share,
        coloured(series("Per day, by project (Azure + AI APIs)",
               [pg(f"SELECT day::timestamptz AS time, project AS metric, sum(azure + api) AS value "
                   f"FROM ({combined}) c GROUP BY 1, 2 ORDER BY 1")],
               unit=u, w=24, h=10, bars=True, stack=True), per_project),
        series("AI APIs per day, by project",
               [pg(f"SELECT day::timestamptz AS time, metric, sum(cost) AS value FROM ("
                   f"SELECT day, {proj('app')} || ' (' || provider || ')' AS metric, cost FROM api_costs_daily "
                   f"WHERE {rng} UNION ALL SELECT day, {proj('resource_group')} || ' (azure ai)', cost "
                   f"FROM costs WHERE {rng} AND {ai}) x GROUP BY 1, 2 ORDER BY 1")],
               unit=u, w=24, h=8, bars=True, stack=True),
        text("About these numbers",
             "Azure AI Foundry and Azure OpenAI are billed through Azure, so they come from the Azure bill "
             "and count as AI APIs, under the resource group that holds the AI resource. "
             "Days are UTC days, as Azure counts them (this board's clock is UTC). "
             "Azure costs come from Azure Cost Management (refreshed every 6 hours; a day can take up to a "
             "day to fill in). AI API costs are read every 30 minutes from OpenRouter (per key) and DeepInfra "
             "(per account; the key needs billing:read), in USD, converted to INR at that day's rate. "
             "Groq and Gemini report no spend and are on free tiers, so they count as 0.", h=3),
    ]
    return board("overview-by-project", "Costs by project", items, tags=["overview", "costs", "summary"],
                 time="now/M", refresh="", tz="utc")


def app_board(ctx, app):
    conf = ctx.apps[app]
    on = app in ctx.always_on()
    a = kq(app)
    items = [row("Health")]
    if on:
        sel = f'job="apps", app="{app}"'
        items += [
            pinned(stat("Up now", [prom(f"probe_success{{{sel}}}", instant=True)], mappings=UPDOWN,
                        thresholds=_thr("red", 1, "green"), color="background", no_value="no data yet"), "10m", False),
            pinned(stat("Uptime, last 30 days", [prom(f"avg_over_time(probe_success{{{sel}}}[30d])", instant=True)],
                        unit="percentunit", decimals=2, thresholds=_thr("red", 0.99, "orange", 0.999, "green")),
                   "10m", False),
            series("Response time", [prom(f"probe_duration_seconds{{{sel}}}", "response time")], unit="s", w=12, h=4),
        ]
    else:
        items.append(text("Not pinged", f"`{app}` sleeps when nobody uses it (MIN_REPLICAS=0 in "
                          f"apps/{app}.conf), so it isn't pinged: a ping would keep it awake. "
                          "Its logs are below.", h=3))
    items += [
        ai_keys_panel(f'app="{app}"', h=3) if app in ctx.key_apps else None,
        row("Azure cost"),
        pinned(series("Per day", [pg(f"SELECT day::timestamptz AS time, service AS metric, sum(cost) AS value "
                                     f"FROM costs WHERE resource_group = '{app}' AND day BETWEEN "
                                     f"$__timeFrom()::date AND $__timeTo()::date GROUP BY 1,2 ORDER BY 1")],
                      unit=ctx.cost_unit, bars=True, stack=True, w=18), "30d"),
        stat("This month so far", [pg(f"SELECT coalesce(sum(cost),0) AS value FROM costs WHERE resource_group = "
                                      f"'{app}' AND day >= date_trunc('month', current_date)", "table")],
             unit=ctx.cost_unit, decimals=2, h=8),
        row("Logs (kept 30 days)"),
        series("Lines that look like errors, per hour",
               [az_logs(ctx, f"ContainerAppConsoleLogs_CL | where ContainerAppName_s == {a} "
                        "| where Log_s has_any ('error', 'exception', 'traceback', 'panic', 'fatal') "
                        "| summarize errors = count() by bin(TimeGenerated, 1h) | order by TimeGenerated asc",
                        "time_series")], w=24, h=6, bars=True),
        logs("App output", [az_logs(ctx, f"ContainerAppConsoleLogs_CL | where ContainerAppName_s == {a} "
                                    "| project TimeGenerated, Log_s, RevisionName_s, ContainerName_s "
                                    "| order by TimeGenerated desc | take 2000")], h=14),
        logs("Azure events (starts, stops, crashes, scaling)",
             [az_logs(ctx, f"ContainerAppSystemLogs_CL | where ContainerAppName_s == {a} "
                      "| project TimeGenerated, Log_s, Reason_s, Type_s, RevisionName_s "
                      "| order by TimeGenerated desc | take 1000")], h=10),
    ]
    return board(f"app-{app}", app, items, tags=["app"], time="now-24h")


def platform(ctx):
    app_var = {"type": "custom", "name": "app", "label": "App", "query": ",".join(["ALL"] + list(ctx.apps)),
               "current": {"text": "ALL", "value": "ALL"}, "hide": 0}
    search = {"type": "textbox", "name": "search", "label": "Contains", "query": "",
              "current": {"text": "", "value": ""}, "hide": 0}
    filt = '| where "$app" == "ALL" or ContainerAppName_s == "$app" | where "$search" == "" or Log_s contains "$search" '
    n = 'instance=~".*"'
    items = [
        row("All app logs"),
        logs("App output", [az_logs(ctx, "ContainerAppConsoleLogs_CL " + filt +
                                    "| project TimeGenerated, ContainerAppName_s, Log_s, RevisionName_s "
                                    "| order by TimeGenerated desc | take 3000")], h=14),
        logs("Azure events", [az_logs(ctx, "ContainerAppSystemLogs_CL " + filt +
                                      "| project TimeGenerated, ContainerAppName_s, Log_s, Reason_s "
                                      "| order by TimeGenerated desc | take 2000")], h=10),
        row("Monitoring VM"),
        stat("CPU busy", [prom(f'1 - avg(rate(node_cpu_seconds_total{{mode="idle",{n}}}[5m]))', instant=True)],
             unit="percentunit", thresholds=_thr("green", 0.7, "orange", 0.9, "red")),
        stat("Memory used", [prom("1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes", instant=True)],
             unit="percentunit", thresholds=_thr("green", 0.8, "orange", 0.9, "red")),
        stat("Disk used", [prom('1 - node_filesystem_avail_bytes{mountpoint="/"} / '
                                'node_filesystem_size_bytes{mountpoint="/"}', instant=True)],
             unit="percentunit", thresholds=_thr("green", 0.75, "orange", 0.85, "red")),
        stat("Up since", [prom("node_boot_time_seconds * 1000", instant=True)], unit="dateTimeFromNow"),
        series("CPU and memory", [prom(f'1 - avg(rate(node_cpu_seconds_total{{mode="idle"}}[$__rate_interval]))', "CPU"),
                                  prom("1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes", "memory")],
               unit="percentunit"),
        table("What Prometheus reads", [prom("up", instant=True, fmt="table")],
              transformations=[{"id": "organize", "options": {"excludeByName": {"Time": True, "__name__": True}}}],
              overrides=[{"matcher": {"id": "byName", "options": "Value"},
                          "properties": [{"id": "displayName", "value": "Up"},
                                         {"id": "mappings", "value": UPDOWN},
                                         {"id": "custom.cellOptions", "value": {"type": "color-background"}},
                                         {"id": "thresholds", "value": _thr("red", 1, "green")}]}]),
        stat("Cost data fetched", [prom("azure_cost_last_success_timestamp_seconds * 1000 > 0", instant=True)],
             unit="dateTimeFromNow", no_value="never"),
        table("AI key checks: last answer", [prom("ai_key_http_status", instant=True, fmt="table")], w=18,
              transformations=[{"id": "organize", "options": {
                  "excludeByName": {"Time": True, "__name__": True, "job": True, "instance": True},
                  "renameByName": {"Value": "HTTP status (200 = fine, 401/403 = bad key, 402 = no credit, "
                                            "429 = busy but fine, 0 = no answer)"}}}]),
    ]
    return board("platform", "Platform (admin)", items, tags=["admin", "summary"], variables=[app_var, search])


def dash_list(title, w=12, h=8, tag=None, starred=False, recent=False, desc=""):
    """Grafana's own dashboard list: shows only what the person viewing it may open."""
    p = panel("dashlist", title, [], w, h, desc=desc, options={
        "showSearch": tag is not None, "showStarred": starred, "showRecentlyViewed": recent,
        "showHeadings": starred and recent, "showFolderNames": False, "maxItems": 50, "query": "",
        "tags": [tag] if tag else [], "includeVars": False, "keepTime": False})
    return p


def home(ctx, uid="home", title="Home", keys=None):
    """A home page. Every list on it shows only what the viewer may open.
    keys: None = no AI key panel, "" = every key, 'app="x"' = that app's keys.
      home           grafana.ini default_home_dashboard_path, for anyone without one below
      home-admin     Platform folder, org default (seed.py), every key
      home-overview  Overview folder, team "managers" (seed.py), every key
      home-<app>     <app> folder, team "team-<app>" (seed.py), that app's keys"""
    intro = text("", "### Is anything wrong?  Then pick a dashboard\n"
                 "Problems show in the first box. Each list below only shows dashboards you are allowed "
                 "to open; ask an admin if one you need is missing.", h=3)
    intro["transparent"] = True
    d = board(uid, title, [
        intro,
        alert_list("Needs attention now (nothing listed = all fine)", h=4),
        ai_keys_panel(keys, h=4) if keys is not None else None,
        dash_list("Company-wide (managers)", w=8, h=10, tag="summary",
                  desc="Status: which apps are up, AI keys working. Costs by project: Azure plus AI APIs per app. "
                       "Azure costs: every Azure charge. Platform: the monitoring VM and all logs (admins)."),
        dash_list("Apps: health, cost and logs", w=8, h=10, tag="app",
                  desc="One dashboard per app, open to that app's team."),
        dash_list("Your starred and recent", w=8, h=10, starred=True, recent=True,
                  desc="Click the star at the top of any dashboard to pin it here."),
    ], time="now-24h", refresh="1m")
    d["timepicker"] = {"hidden": True}  # nothing on this page depends on the time range
    return d


def build(ctx):
    """{folder: {file_name: dashboard}}"""
    out = {"Overview": {"status.json": status(ctx), "costs.json": costs(ctx),
                        "by-project.json": by_project(ctx)},
           "Platform": {"platform.json": platform(ctx)}}
    for a in ctx.apps:
        out[a] = {f"{a}.json": app_board(ctx, a),
                  "home.json": home(ctx, f"home-{a}", f"Home ({a})",
                                    f'app="{a}"' if a in ctx.key_apps else None)}
    out["Overview"]["home.json"] = home(ctx, "home-overview", "Home (managers)", "")
    out["Platform"]["home.json"] = home(ctx, "home-admin", "Home (admin)", "")
    return out

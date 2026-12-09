# Monitoring

One small VM that shows whether everything is up, what Azure costs, and every app's
logs, and emails when something is down or costs too much.

| What | How |
|---|---|
| Is each always-on app up? | Pinged every minute (`HEALTH_PATH` in `apps/<app>.conf`). Sleeping apps (`MIN_REPLICAS=0`) are never pinged: it would wake them. |
| Do the AI keys still work? | Every 5 minutes, one free "list models" call per key. |
| Azure costs | The whole subscription, per day, per resource group and service, from Cost Management (every 6 hours). |
| AI API costs | Every 30 minutes, the month's spend from OpenRouter (per key) and DeepInfra (per account; the key needs `billing:read`), in USD, converted at that day's USD to INR rate. Groq and Gemini have no spend API and are on free tiers, so they count as 0. |
| Costs by project | Overview → **Costs by project**: Azure (the app's resource group) + AI APIs per app, and combined; other groups show as "shared (platform)". |
| Logs | Every app's output and Azure events (starts, crashes), straight from the Log Analytics workspace (kept 30 days). |

Address: `https://monitoring-82aaf9d4.centralindia.cloudapp.azure.com`

## Setting up (once, in Azure Cloud Shell as Owner)

```bash
git clone https://github.com/RishabhWDB/purva-platform && cd purva-platform
bash scripts/monitoring-setup.sh setup
```

It asks for your email (alerts go there) and takes about 5 minutes. About 10 minutes
later, get the admin password and sign in at the address above as `admin`:

```bash
bash scripts/monitoring-setup.sh password
```

That's it. Optional, any time:

- **Alert emails need a mail account to send from.** For Gmail (needs 2-step
  verification), make an app password, then:
  `bash scripts/monitoring-setup.sh secret smtp-user` (the address),
  `secret smtp-password` (the app password), `secret smtp-from` (the address again).
- **AI keys to check:** `secret ai-key-<provider>` or `secret ai-key-<provider>-<app>`, e.g.
  `secret ai-key-groq-spark`. Providers: groq, openrouter, deepinfra, openai, gemini,
  anthropic, mistral, azure (Azure AI Foundry / Azure OpenAI: also save the resource's
  endpoint as `ai-endpoint-azure-<app>`). An empty value deletes it.

`bash scripts/monitoring-setup.sh status` shows what's there; `sync` makes the VM apply
changes now; `logs` shows its last syncs.

## Who sees what: all in Grafana

Everything about people is done in Grafana's own screens, signed in as `admin`:

| To | Go to |
|---|---|
| Add a person | Administration → Users and access → Users → **New user** (give them the password) |
| Make someone an admin | the user → Organization role **Admin** (everyone else: **Viewer**) |
| Put someone in a team | Administration → Users and access → Teams → the team → **Add member** |
| Change who sees a folder | Dashboards → the folder → **Folder actions → Manage permissions** |
| Change who gets which alert | Alerting → **Contact points** (email addresses) and **Notification policies** (which alerts go where) |
| Change an alert's level or turn it off | Alerting → **Alert rules** |

What's there at the start (made once; after that the VM never changes it):

| Folder | Starts visible to |
|---|---|
| Overview (Status, Azure costs, Costs by project) | team **managers** |
| One per app (up/down, its Azure cost, its logs) | team **team-&lt;app&gt;** |
| Platform (the VM itself, every app's logs together) | admins only |
| Alerts (the alert rules) | admins only |

So adding your manager is: New user → add to team **managers**. A developer: New user →
add to **team-sima**. A new app in `apps/` gets its folder and team by itself.

Home pages (Grafana's **Home**): admins open on Platform → Home (admin) with every AI key,
**managers** on Overview → Home (managers), each **team-&lt;app&gt;** on its folder's Home with only
that app's AI keys. Anyone in no team gets a plain home with just the lists they may open.
Change them in Administration → Default preferences, or a team's Settings tab.

Alerts start going to your email (contact point "Admin email"). Every alert has a label
`notify`: `everyone` for app down, AI key failing and high Azure cost; `admin` for the
VM's own problems. App alerts also carry `app=<name>`. To email your manager or a team,
add a contact point with their address and a notification policy matching those labels,
e.g. `app = sima` → "Sima team", or `notify = everyone` → "Manager".

Limit: Grafana can't stop a viewer who writes raw API calls from querying another app's
logs; folders stop anyone from browsing them.

## What runs on the VM

All in Docker (`compose.yaml`), about 400 MB of the VM's 1 GB plus 2 GB swap:

| Service | Job |
|---|---|
| caddy | HTTPS (Let's Encrypt, renews itself); only Grafana is reachable |
| grafana | dashboards, users, alerts and alert emails |
| prometheus | stores the up/down, key and cost numbers (400 days) |
| blackbox | pings the apps |
| collector | Azure and AI API costs into CSV files; AI key checks (`collector/collector.py`, plain Python, nothing installed) |
| postgres | reads that CSV as the `costs` table for the cost charts (`postgres/costs.sql`) |
| node-exporter | the VM's own CPU, memory and disk |

The VM has no SSH port. Its passwords come from its Key Vault. Its own identity can
only **read** costs and the apps' logs, manage its own vault, and snapshot its own disk.

## How it updates itself

Every 5 minutes `vm/sync.sh` pulls `main` of this repo, reads the Key Vault
(`vm/keyvault.py`), rebuilds the config files from `apps/*.conf` and `monitoring.conf`
(`vm/render.py`, dashboards in `vm/dashboards.py`), restarts only what changed, and
sets up anything new in Grafana the first time it appears (`vm/seed.py`). Software
versions are the image tags in `compose.yaml`.

Ubuntu security updates install by themselves daily; if one needs a reboot it happens at
03:00 IST. The disk is snapshotted every night at 02:00 IST (7 kept). Azure emails you
if the VM itself stops.

## Cost (Central India, pay-as-you-go)

| | per month |
|---|---|
| VM, 2 vCPU and 1 GB: B2pts v2 Arm (≈ ₹390), or if Azure has no room, B2ats v2 AMD (≈ ₹430) or B2ts v2 Intel (≈ ₹780) | ≈ ₹390–780 |
| 32 GB Standard SSD | ≈ ₹250 |
| Static public IP | ≈ ₹350 |
| Nightly snapshots (incremental) | ≈ ₹50–100 |
| Key Vault, VM-down alert, cost and log reads | ≈ ₹20 |
| **Total** | **≈ ₹1,050–1,450** |

To remove it all: `az group delete -n monitoring` (then, if you like, the VM's two
read-only role assignments on the subscription and the log workspace, in IAM).

## Testing changes on a laptop

```bash
python3 monitoring/vm/keyvault.py --repo . --out /tmp/mon/secrets --local
python3 monitoring/vm/render.py --repo . --secrets /tmp/mon/secrets --out /tmp/mon/rendered --site :80 --public-url http://localhost
docker compose -f monitoring/compose.yaml --env-file /tmp/mon/rendered/compose.env up -d
docker compose -f monitoring/compose.yaml --env-file /tmp/mon/rendered/compose.env exec -T postgres psql -U postgres -d costs < monitoring/postgres/costs.sql
python3 monitoring/vm/seed.py --repo . --secrets /tmp/mon/secrets --state /tmp/mon/seeded.json
```

Azure costs and logs need the VM's identity, so they stay empty on a laptop. On a Mac, the
node-exporter's host mount may need removing.

# Monitoring

One small VM that shows whether everything is up, what Azure costs, and every app's
logs, and emails people when something is down or costs too much.

| What | How |
|---|---|
| Is each always-on app up? | Pinged every minute (`HEALTH_PATH` in `apps/<app>.conf`). Sleeping apps (`MIN_REPLICAS=0`) are never pinged: it would wake them. |
| Do the AI keys still work? | Every 5 minutes, one free "list models" call per key. No usage or spend is tracked. |
| Azure costs | The whole subscription, per day, per resource group and service, from Cost Management (every 6 hours). |
| Logs | Every app's output and Azure events (starts, crashes), straight from the Log Analytics workspace (kept 30 days). |

Address: `https://monitoring-82aaf9d4.centralindia.cloudapp.azure.com`, with sign-in by GitHub.

## Who sees what (`users.conf`)

| Role | Sees | Gets emailed when |
|---|---|---|
| `admin` | everything, including the Platform folder (the VM itself, all logs in one place) | anything goes wrong |
| `manager` | Overview: Status (up/down, AI keys, costs) and Azure costs | any app is down, an AI key fails, Azure costs pass the alert levels |
| `team <app>…` | their apps' folders: up/down, the app's Azure cost, its logs | their app is down, or their app's AI key fails |

Add a line, push, and it applies within 5 minutes. The person signs in with GitHub once;
their folders appear at the next sync. Removing a line removes the person. Email
addresses aren't in this repo (it's public): `bash scripts/monitoring-setup.sh emails`.

Limit: Grafana can't stop a viewer who writes raw API calls from querying another app's
logs. The folders stop anyone from browsing them.

## What runs on the VM

All in Docker (`compose.yaml`), about 450 MB of the VM's 1 GB plus 2 GB swap:

| Service | Job |
|---|---|
| caddy | HTTPS (Let's Encrypt, renews itself); only Grafana is reachable |
| grafana | dashboards and GitHub sign-in |
| prometheus | stores the up/down, key and cost numbers (400 days), runs the alert rules |
| alertmanager | sends the alert emails |
| blackbox | pings the apps |
| collector | Azure costs into postgres; AI key checks (`collector/collector.py`) |
| postgres | daily costs, for the cost charts |
| node-exporter | the VM's own CPU, memory and disk |

The VM has no SSH port and no passwords on disk except what it reads from its Key Vault.
Its own identity can only **read** costs and the apps' logs, manage its own vault, and
snapshot its own disk.

## How it updates itself

Every 5 minutes `vm/sync.sh` pulls `main` of this repo, reads the Key Vault
(`vm/keyvault.py`), rebuilds the config files from `apps/*.conf`, `monitoring.conf` and
`users.conf` (`vm/render.py`, dashboards in `vm/dashboards.py`), restarts only what
changed, and fixes Grafana's teams and folders (`vm/access.py`). So:

- **New app or changed health check:** nothing to do; it follows `apps/*.conf`.
- **New person:** edit `users.conf` and push.
- **Alert levels, VM settings:** `monitoring.conf`.
- **Software versions:** the image tags in `compose.yaml`.

Ubuntu security updates install by themselves daily; if one needs a reboot it happens at
03:00 IST. The disk is snapshotted every night at 02:00 IST (7 kept). Azure emails you
if the VM itself stops.

## Setting up (once, in Azure Cloud Shell as Owner)

```bash
git clone https://github.com/RishabhWDB/purva-platform && cd purva-platform
DRY_RUN=1 bash scripts/monitoring-setup.sh setup
bash scripts/monitoring-setup.sh setup      # asks for an email for "VM down" alerts
```

Then, each once (values are typed hidden and go straight into the Key Vault):

1. **GitHub sign-in.** github.com → Settings → Developer settings → OAuth Apps → New:
   homepage `https://monitoring-82aaf9d4.centralindia.cloudapp.azure.com`, callback
   `https://monitoring-82aaf9d4.centralindia.cloudapp.azure.com/login/github`. Then
   `secret github-client-id` and `secret github-client-secret`.
   Until this is done, the login page takes user `admin` and the password in the vault
   secret `grafana-admin-password`.
2. **Alert emails.** `secret smtp-user`, `secret smtp-password` (for Gmail: an app
   password), `secret smtp-from`, then `emails`. The SMTP server is `SMTP_HOST` in
   `monitoring.conf`.
3. **AI keys to check.** `secret ai-key-<provider>` or `secret ai-key-<provider>-<app>`,
   e.g. `secret ai-key-groq-spark` (that app's team is then emailed if it fails). Providers:
   groq, openrouter, deepinfra, openai, gemini, anthropic, mistral. An empty value deletes it.

Any time: `bash scripts/monitoring-setup.sh status`, `sync` (sync now and show the log),
`logs`.

## Cost (Central India, pay-as-you-go)

| | per month |
|---|---|
| VM B2ats v2 (2 AMD vCPU, 1 GB) | ≈ ₹430 |
| 32 GB Standard SSD | ≈ ₹250 |
| Static public IP | ≈ ₹350 |
| Nightly snapshots (incremental) | ≈ ₹50–100 |
| Key Vault, VM-down alert, cost and log reads | ≈ ₹20 |
| **Total** | **≈ ₹1,100** |

## Testing changes on a laptop

```bash
python3 monitoring/vm/keyvault.py --repo . --out /tmp/mon/secrets --local
python3 monitoring/vm/render.py --repo . --secrets /tmp/mon/secrets --out /tmp/mon/rendered --site :80 --public-url http://localhost
docker compose -f monitoring/compose.yaml --env-file /tmp/mon/rendered/compose.env up -d --build
```

Azure costs and logs need the VM's identity, so they stay empty on a laptop. On a Mac, the
node-exporter's host mount may need removing.

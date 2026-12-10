# Moving to another Azure account

Everything tied to one Azure account is in `platform.conf`. Names that must be unique
across all of Azure (registry, Key Vault, monitoring address) contain `{sub}`, which
becomes the first 8 characters of the subscription ID, so they change by themselves.

## First: do you need to move at all?

| Goal | Do this | Scripts needed |
|---|---|---|
| Someone else pays, or owns it | Upgrade to Pay-As-You-Go, then add them as **Owner** or transfer billing ownership (Cost Management + Billing) | None. Nothing changes. |
| It must be in the company's own Microsoft directory | Move the subscription to that directory (Subscriptions → Change directory) | Some (below) |
| A completely new subscription | Build it all again and move the settings | All (below) |

### Moving the subscription to another directory

The apps, registry and data stay. Azure **deletes every role assignment** and breaks every
managed identity. Afterwards, in Cloud Shell signed in to the new directory:

1. Put the new `TENANT_ID` in `platform.conf`.
2. In the portal, for each container app and the monitoring VM: Identity → turn **System
   assigned** off and on again. Delete the identities `<app>-github` (in each app's group) and
   `DEPLOYER_IDENTITY` (in `PLATFORM_GROUP`).
3. Then run steps 4, 5, 6 and 8 below. `create` recreates the identities and the
   permissions.
4. Re-add people: Azure access (IAM), and their Grafana logins.

## A new subscription, step by step

All in Azure Cloud Shell (Bash), from a clone of this repo, as **Owner** of the
subscription each step names. Every script is safe to rerun, and `DRY_RUN=1` in front shows
what it would do.

**1. Old account: save the settings.**

```bash
git clone https://github.com/RishabhWDB/purva-platform && cd purva-platform
bash scripts/account.sh export            # to ~/platform-export (holds every secret; only you can read it)
bash scripts/deploy-timer.sh pause
```

**2. Point the repo at the new account.** Edit `platform.conf` in this clone (don't push yet):
- `SUBSCRIPTION_ID`, `TENANT_ID` and, if you like, `LOCATION`;
- `DEPLOYER_CLIENT_ID=` (empty; step 5 fills it in);
- optional: new group or environment names. If the new subscription is in the **same**
  directory as the old one, also change `ENV_ROLE_NAME` and `SWA_ROLE_NAME` (custom role
  names are unique per directory).

**3. Sign in to the new account.**

```bash
az login --tenant <new tenant ID>          # only if it's another directory
az account set --subscription <new subscription ID>
```

**4. Build everything, then put the settings in.**

```bash
DRY_RUN=1 bash scripts/account.sh create
bash scripts/account.sh create             # registry, environment, apps, team identities, websites
bash scripts/account.sh import             # each app's settings and secrets
bash scripts/account.sh images             # copy the running images (same directory only)
```

`create` writes the new `APPS_DOMAIN` into `platform.conf`. If `images` can't copy them
(another directory), each team's next build uploads them (step 7).

**5. The deployer, and the teams' limited rights.**

```bash
bash scripts/azure-setup.sh setup          # writes DEPLOYER_CLIENT_ID into platform.conf
bash scripts/azure-setup.sh lock           # website upload tokens for the teams that have one
```

**6. Monitoring.**

```bash
bash scripts/monitoring-setup.sh setup     # new VM, Key Vault, address https://monitoring-<new 8>.<region>.cloudapp.azure.com
bash scripts/account.sh import             # again: now the AI keys and mail login go into the Key Vault
```

Grafana starts empty: the teams, folders and alert rules come back by themselves, but
people have to be added again (Administration → Users and access). Cost history starts
from the new subscription's first day.

**7. Switch the deploys over.**

```bash
git commit -am "Move to the new Azure account" && git push
bash scripts/deploy-timer.sh setup         # asks for a GitHub token, as the first time
bash scripts/account.sh teams              # the 4 lines each team changes in deploy/azure-deploy.conf
```

Send each team its lines. Their next push uploads to the new registry, and this repo
deploys it within minutes.

**8. Check, then tell people the new addresses.**

```bash
bash scripts/account.sh status             # every app, its image and its new address
```

Every app's address changes (`https://<app>.<new APPS_DOMAIN>`), and the websites' too.
Update what points at them:
- the website settings that hold a backend address, and each app's allowed origins (CORS);
- the WhatsApp webhook (spark), sign-in redirect URLs (Supabase, Google), QR codes and links
  in emails.

Your own domains (e.g. `app.example.com`) on the apps avoid this next time.

**9. When everything works on the new account,** delete the old resources (their groups),
and the export: `rm -rf ~/platform-export`.

## What isn't moved

- Data on a container's own disk (it's lost on every deploy anyway). Databases outside Azure
  (Supabase) stay where they are. An Azure database would need a dump and restore.
- Secrets that point at a Key Vault (`export` warns about them): set them by hand.
- Grafana users, stars and edits made in Grafana's screens.

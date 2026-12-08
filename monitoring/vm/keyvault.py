"""Key Vault -> secret files for the containers.

  python3 keyvault.py --repo DIR --out DIR --vault NAME   (on the VM, managed identity)
  python3 keyvault.py --repo DIR --out DIR --local        (testing: no Azure)

Makes the passwords the stack invents itself if the vault doesn't have them yet
and saves them there, so a rebuilt VM gets the same ones. Secrets people set
(SMTP login for alert emails, ai-key-* provider keys to check) are read if
present and left empty if not. Writes one file per secret (mode 444 in a 700
folder: containers run as other users), plus ai-keys.json with every ai-key-* (and
ai-endpoint-*, the address some providers need, e.g. Azure AI Foundry).
"""
import argparse
import json
import os
import secrets as rnd
import sys
import urllib.error

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import http, msi_token, write  # noqa: E402

KV_API = "api-version=7.4"
GENERATED = ["grafana-admin-password", "postgres-password", "postgres-reader-password"]
PEOPLE_SET = ["smtp-user", "smtp-password", "smtp-from", "admin-email"]


class Vault:
    def __init__(self, name):
        self.base = f"https://{name}.vault.azure.net"
        self.tok = msi_token("https://vault.azure.net")

    def _h(self):
        return {"Authorization": f"Bearer {self.tok}"}

    def names(self):
        out, url = [], f"{self.base}/secrets?{KV_API}"
        while url:
            res = http("GET", url, headers=self._h())
            out += [s["id"].rsplit("/", 1)[1] for s in res.get("value", [])
                    if s.get("attributes", {}).get("enabled", True)]
            url = res.get("nextLink")
        return out

    def get(self, name):
        return http("GET", f"{self.base}/secrets/{name}?{KV_API}", headers=self._h())["value"]

    def set(self, name, value):
        http("PUT", f"{self.base}/secrets/{name}?{KV_API}", {"value": value}, headers=self._h())


class Local:
    """Testing stand-in: the out folder itself is the vault."""
    def __init__(self, out):
        self.out = out

    def names(self):
        return [f for f in os.listdir(self.out) if not f.endswith((".json", ".tmp"))] if os.path.isdir(self.out) else []

    def get(self, name):
        with open(os.path.join(self.out, name)) as f:
            return f.read()

    def set(self, name, value):
        pass


AI_PREFIXES = ("ai-key-", "ai-endpoint-")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--out", required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--vault")
    g.add_argument("--local", action="store_true")
    a = ap.parse_args()

    os.makedirs(a.out, exist_ok=True)
    os.chmod(a.out, 0o700)
    vault = Local(a.out) if a.local else Vault(a.vault)
    have = set(vault.names())

    generated = GENERATED
    wanted = generated + PEOPLE_SET + sorted(n for n in have if n.startswith(AI_PREFIXES))

    values, changed = {}, []
    for name in wanted:
        if name in have:
            try:
                values[name] = vault.get(name)
                continue
            except urllib.error.HTTPError as e:
                print(f"can't read secret {name}: HTTP {e.code}", file=sys.stderr)
        if name in generated:
            v = rnd.token_urlsafe(32)
            vault.set(name, v)
            values[name] = v
            print(f"made new secret {name}")
        else:
            values[name] = ""

    for name, v in values.items():
        if write(os.path.join(a.out, name), v.strip(), 0o444):
            changed.append(name)

    # Secrets removed from the vault disappear here too.
    for f in os.listdir(a.out):
        if f.startswith(AI_PREFIXES) and f not in values:
            os.remove(os.path.join(a.out, f))
            changed.append(f"{f} (removed)")
    keys = {n: v.strip() for n, v in values.items() if n.startswith(AI_PREFIXES) and v.strip()}
    if write(os.path.join(a.out, "ai-keys.json"), json.dumps(keys, sort_keys=True), 0o444):
        changed.append("ai-keys.json")
    if changed:
        print("secrets changed: " + ", ".join(changed))


if __name__ == "__main__":
    main()

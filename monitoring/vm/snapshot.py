"""Nightly snapshot of the VM's disk (Grafana, Prometheus, costs).

Runs from monitoring-snapshot.timer. Uses the VM's managed identity (Contributor
on the monitoring resource group only). Incremental snapshots: Azure bills only
the blocks that changed. Keeps SNAPSHOT_KEEP_DAYS days.

To restore: Azure portal > the snapshot > Create disk, then swap the VM's OS disk
(VM > Disks > Swap OS disk).
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import conf, http, instance, msi_token  # noqa: E402

API = "api-version=2023-10-02"
MGMT = "https://management.azure.com"
TAG = "monitoring-snapshot"


def main():
    repo = sys.argv[1] if len(sys.argv) > 1 else "/opt/monitoring"
    keep = int(conf(os.path.join(repo, "monitoring", "monitoring.conf")).get("SNAPSHOT_KEEP_DAYS", "7"))
    c = instance()["compute"]
    sub, group, loc, vm = c["subscriptionId"], c["resourceGroupName"], c["location"], c["name"]
    disk = c["storageProfile"]["osDisk"]["name"]
    base = f"{MGMT}/subscriptions/{sub}/resourceGroups/{group}/providers/Microsoft.Compute"
    h = {"Authorization": "Bearer " + msi_token(MGMT + "/")}

    now = dt.datetime.now(dt.timezone.utc)
    name = f"{vm}-{now:%Y%m%d}"
    http("PUT", f"{base}/snapshots/{name}?{API}", {
        "location": loc, "sku": {"name": "Standard_LRS"}, "tags": {"made-by": TAG},
        "properties": {"incremental": True,
                       "creationData": {"createOption": "Copy", "sourceResourceId": f"{base}/disks/{disk}"}}},
        headers=h, timeout=120)
    print(f"snapshot {name} requested")

    url = f"{base}/snapshots?{API}"
    while url:
        res = http("GET", url, headers=h)
        for s in res.get("value", []):
            if (s.get("tags") or {}).get("made-by") != TAG:
                continue
            # Python 3.11+ reads Azure's 7-digit fractions and offsets.
            made = dt.datetime.fromisoformat(s["properties"]["timeCreated"].replace("Z", "+00:00"))
            if now - made > dt.timedelta(days=keep, hours=12):
                http("DELETE", f"{MGMT}{s['id']}?{API}", headers=h)
                print(f"deleted old snapshot {s['name']}")
        url = res.get("nextLink")


if __name__ == "__main__":
    main()

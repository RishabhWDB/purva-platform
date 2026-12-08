#!/usr/bin/env bash
# Runs on the monitoring VM every 5 minutes (monitoring-sync.timer), as root:
#   1. pull main of the platform repo (the only way anything on the VM changes)
#   2. install this folder's systemd units if they changed
#   3. Key Vault -> secret files (keyvault.py), settings -> config files (render.py)
#   4. docker compose up: restarts only the services whose settings changed
#   5. first-time Grafana teams, folder access and alert rules (seed.py; after
#      that, people and access are managed in Grafana itself)
# Log: journalctl -u monitoring-sync
set -euo pipefail

main() {
  local repo=/opt/monitoring state=/var/lib/monitoring
  local m="$repo/monitoring" old new out reload=0 u vault

  exec 9>/run/monitoring-sync.lock
  flock -n 9 || { echo "another sync is running"; return 0; }

  old="$(git -C "$repo" rev-parse HEAD)"
  git -C "$repo" fetch -q origin main
  git -C "$repo" reset -q --hard origin/main
  new="$(git -C "$repo" rev-parse HEAD)"
  [ "$old" = "$new" ] || echo "repo: ${old:0:7} -> ${new:0:7}"

  for u in "$m"/vm/systemd/*; do
    if ! cmp -s "$u" "/etc/systemd/system/$(basename "$u")"; then
      install -m 644 "$u" /etc/systemd/system/
      reload=1
    fi
  done
  if [ "$reload" = 1 ]; then
    systemctl daemon-reload
    systemctl enable -q monitoring-sync.timer monitoring-snapshot.timer
    echo "systemd units updated"
  fi

  vault="$(python3 -c "import sys; sys.path.insert(0, '$m/vm'); from common import conf; print(conf('$m/monitoring.conf')['KEY_VAULT'])")"
  install -d -m 700 "$state" "$state/secrets"
  python3 "$m/vm/keyvault.py" --repo "$repo" --out "$state/secrets" --vault "$vault"
  python3 "$m/vm/render.py" --repo "$repo" --secrets "$state/secrets" --out "$state/rendered"

  local dc=(docker compose -f "$m/compose.yaml" --env-file "$state/rendered/compose.env")
  local services=() failed=0
  # Build first: if a build fails (say a download times out), start everything else
  # anyway and try the build again next sync.
  if ! out="$("${dc[@]}" build --quiet 2>&1)"; then
    printf '%s\n' "$out" | tail -n 15
    echo "build failed; starting the rest, retrying in 5 minutes"
    failed=1
    mapfile -t services < <("${dc[@]}" config --services | grep -vx collector)
  fi
  if ! out="$("${dc[@]}" up -d --no-build --remove-orphans --quiet-pull "${services[@]}" 2>&1)"; then
    printf '%s\n' "$out"
    echo "docker compose up failed"
    return 1
  fi
  printf '%s\n' "$out" | grep -E "Recreate|Creat|Start|Pull|Built|Remov" | grep -v "Running" || true

  python3 "$m/vm/seed.py" --repo "$repo" --secrets "$state/secrets" --state "$state/seeded.json"
  docker image prune -f >/dev/null 2>&1 || true
  return "$failed"
}

main "$@"

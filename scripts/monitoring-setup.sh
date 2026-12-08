#!/usr/bin/env bash
# Azure side of the monitoring VM (monitoring/README.md). Run in Azure Cloud Shell
# (Bash) as the subscription Owner, from a clone of this repo. Safe to rerun;
# DRY_RUN=1 changes nothing.
#
#   bash scripts/monitoring-setup.sh status        what exists, the web address, last sync
#   bash scripts/monitoring-setup.sh setup         create or fix everything (asks once for an
#                                                  email for "the VM itself is down" alerts)
#   bash scripts/monitoring-setup.sh secret NAME   set a Key Vault secret (typed hidden), e.g.
#                                                  github-client-id, github-client-secret,
#                                                  smtp-user, smtp-password, smtp-from,
#                                                  ai-key-groq, ai-key-groq-spark
#   bash scripts/monitoring-setup.sh emails        alert email address for each users.conf login
#   bash scripts/monitoring-setup.sh sync          make the VM sync now and show its log
#   bash scripts/monitoring-setup.sh logs          the VM's last sync log
#
# Creates only things in the monitoring group, plus read-only role assignments for
# the VM: Cost Management Reader (subscription), Log Analytics Reader (the apps'
# log workspace). Never changes an app, the shared environment or the registry.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
. scripts/lib.sh

ACTION="${1:-status}"
DRY_RUN="${DRY_RUN:-0}"
case "$ACTION" in status|setup|secret|emails|sync|logs) ;; *)
  die "usage: bash scripts/monitoring-setup.sh status|setup|secret NAME|emails|sync|logs" ;; esac

run() {
  if [ "$DRY_RUN" = 1 ]; then info "  would run: az $*"; return 0; fi
  az "$@"
}

load_platform
M=monitoring/monitoring.conf
[ -f "$M" ] || die "$M not found"
GROUP="$(conf_get $M GROUP)"; VM="$(conf_get $M VM_NAME)"; SIZE="$(conf_get $M VM_SIZE)"
IMAGE="$(conf_get $M VM_IMAGE)"; DISK="$(conf_get $M DISK_GB)"; LABEL="$(conf_get $M DNS_LABEL)"
KV="$(conf_get $M KEY_VAULT)"; WS_GROUP="$(conf_get $M LOG_WORKSPACE_GROUP)"; WS="$(conf_get $M LOG_WORKSPACE)"
HOST="$LABEL.$P_LOCATION.cloudapp.azure.com"
for v in "$GROUP" "$VM" "$KV" "$LABEL" "$WS_GROUP" "$WS"; do
  printf '%s' "$v" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$' || die "bad name '$v' in $M"
done

command -v jq >/dev/null || die "jq not found"
sub="$(az account show --query id -o tsv 2>/dev/null)" || die "not signed in (az login)"
[ "$sub" = "$P_SUB" ] || die "signed in to subscription $sub, expected $P_SUB (az account set --subscription $P_SUB)"
SUBID="/subscriptions/$P_SUB"

vm_cmd() {  # run a shell command on the VM (no SSH needed) and print its output
  az vm run-command invoke -g "$GROUP" -n "$VM" --command-id RunShellScript --scripts "$1" -o json \
    | jq -r '.value[] | .message' | sed -e '/^\[stdout\]$/d' -e '/^\[stderr\]$/d' -e '/^Enable succeeded:/d'
}

# grant PRINCIPAL ROLE SCOPE LABEL
grant() {
  local p="$1" role="$2" scope="$3" label="$4" err
  if [ "$(az role assignment list --assignee "$p" --role "$role" --scope "$scope" --query 'length(@)' -o tsv 2>/dev/null)" -gt 0 ] 2>/dev/null; then
    info "  $label: already there"; return 0
  fi
  for _ in 1 2 3 4 5 6; do
    if err="$(run role assignment create --assignee-object-id "$p" --assignee-principal-type ServicePrincipal \
        --role "$role" --scope "$scope" -o none 2>&1)"; then info "  $label: done"; return 0; fi
    case "$err" in *already*exists*|*RoleAssignmentExists*) info "  $label: already there"; return 0 ;; esac
    sleep 10   # a new identity takes a moment to appear
  done
  warn "$label: $err"; return 1
}

status() {
  info "Monitoring: group $GROUP, VM $VM ($SIZE), Key Vault $KV"
  if ! az group show -n "$GROUP" -o none 2>/dev/null; then info "  not set up yet: bash scripts/monitoring-setup.sh setup"; return 0; fi
  local power
  power="$(az vm get-instance-view -g "$GROUP" -n "$VM" --query "instanceView.statuses[?starts_with(code,'PowerState/')].displayStatus | [0]" -o tsv 2>/dev/null)"
  info "  VM: ${power:-not found}"
  info "  web: https://$HOST"
  info "  secrets in the vault:"
  az keyvault secret list --vault-name "$KV" --query "[].name" -o tsv 2>/dev/null | sort | sed 's/^/    /' \
    || info "    (can't list: you need Key Vault Secrets Officer, which setup gives you)"
  [ "${power:-}" = "VM running" ] && { info "  last sync:"; vm_cmd "journalctl -u monitoring-sync -n 12 --no-pager -o cat" | sed 's/^/    /'; }
}

setup() {
  local me vm_id pid ws_id kv_id tmp email
  me="$(az ad signed-in-user show --query id -o tsv)" || die "can't read your user"

  info "1. Resource group $GROUP"
  az group show -n "$GROUP" -o none 2>/dev/null && info "  already there" \
    || run group create -n "$GROUP" -l "$P_LOCATION" --tags purpose=monitoring -o none || die "group"

  info "2. Key Vault $KV (secrets; only you and the VM can read them)"
  if az keyvault show -n "$KV" -o none 2>/dev/null; then info "  already there"
  else run keyvault create -n "$KV" -g "$GROUP" -l "$P_LOCATION" --enable-rbac-authorization true \
         --retention-days 7 -o none || die "key vault (if the name is taken, change KEY_VAULT in $M)"; fi
  kv_id="$(az keyvault show -n "$KV" --query id -o tsv 2>/dev/null)"
  if [ -n "$kv_id" ]; then
    if [ "$(az role assignment list --assignee "$me" --role "Key Vault Secrets Officer" --scope "$kv_id" --query 'length(@)' -o tsv)" = 0 ]; then
      run role assignment create --assignee-object-id "$me" --assignee-principal-type User \
        --role "Key Vault Secrets Officer" --scope "$kv_id" -o none && info "  you: Key Vault Secrets Officer"
    fi
  fi

  info "3. VM $VM ($SIZE, ports 80 and 443 only, no SSH)"
  if az vm show -g "$GROUP" -n "$VM" -o none 2>/dev/null; then info "  already there"
  else
    tmp="$(mktemp)"
    sed "s#__REPO__#$P_REPO#" monitoring/vm/cloud-init.yaml > "$tmp"
    run vm create -g "$GROUP" -n "$VM" -l "$P_LOCATION" --image "$IMAGE" --size "$SIZE" \
      --os-disk-size-gb "$DISK" --storage-sku StandardSSD_LRS --os-disk-delete-option Delete \
      --assign-identity '[system]' --public-ip-address "$VM-ip" --public-ip-sku Standard \
      --public-ip-address-dns-name "$LABEL" --nsg "$VM-nsg" --nsg-rule NONE \
      --admin-username azureuser --generate-ssh-keys --custom-data "$tmp" --tags purpose=monitoring -o none \
      || { rm -f "$tmp"; die "VM create failed"; }
    rm -f "$tmp"
  fi
  for rule in "web-http 100 80" "web-https 110 443"; do
    # shellcheck disable=SC2086 # split "name priority port"
    set -- $rule
    az network nsg rule show -g "$GROUP" --nsg-name "$VM-nsg" -n "$1" -o none 2>/dev/null && continue
    run network nsg rule create -g "$GROUP" --nsg-name "$VM-nsg" -n "$1" --priority "$2" --access Allow \
      --direction Inbound --protocol Tcp --source-address-prefixes Internet --destination-port-ranges "$3" -o none \
      && info "  firewall: port $3 open"
  done

  info "4. What the VM may read (its own identity, no stored password)"
  [ "$DRY_RUN" = 1 ] && { info "  (dry run: skipped)"; return 0; }
  vm_id="$(az vm show -g "$GROUP" -n "$VM" --query id -o tsv)" || die "VM not found"
  pid="$(az vm show -g "$GROUP" -n "$VM" --query identity.principalId -o tsv)"
  [ -n "$pid" ] || die "the VM has no identity"
  ws_id="$(az monitor log-analytics workspace show -g "$WS_GROUP" -n "$WS" --query id -o tsv)" || die "workspace $WS not found"
  grant "$pid" "Cost Management Reader" "$SUBID" "Azure costs (subscription, read only)"
  grant "$pid" "Log Analytics Reader" "$ws_id" "app logs ($WS, read only)"
  grant "$pid" "Key Vault Secrets Officer" "$kv_id" "its Key Vault (makes its own passwords)"
  grant "$pid" "Contributor" "$SUBID/resourceGroups/$GROUP" "nightly disk snapshots (monitoring group only)"

  info "5. Alert if the VM itself stops (Azure watches it; ~₹10/month)"
  if az monitor metrics alert show -g "$GROUP" -n "$VM-down" -o none 2>/dev/null; then info "  already there"
  else
    email="${ALERT_EMAIL:-}"
    [ -n "$email" ] || read -r -p "  Email for 'monitoring VM is down' alerts: " email
    printf '%s' "$email" | grep -Eq '^[^@ ]+@[^@ ]+\.[^@ ]+$' || die "not an email address"
    az monitor action-group show -g "$GROUP" -n vm-down -o none 2>/dev/null \
      || run monitor action-group create -g "$GROUP" -n vm-down --short-name vmdown --action email admin "$email" -o none
    run monitor metrics alert create -g "$GROUP" -n "$VM-down" --scopes "$vm_id" \
      --condition "avg VmAvailabilityMetric < 0.5" --window-size 15m --evaluation-frequency 5m \
      --severity 1 --action vm-down --description "The monitoring VM has been down for over 7 minutes" -o none \
      && info "  done"
  fi

  info ""
  info "Done. The VM installs itself (5-10 minutes), then syncs from main every 5 minutes."
  info "Web address: https://$HOST"
  info ""
  info "Next (each once):"
  info "  1. GitHub sign-in: github.com > Settings > Developer settings > OAuth Apps > New"
  info "       Homepage URL:           https://$HOST"
  info "       Authorization callback: https://$HOST/login/github"
  info "     then: bash scripts/monitoring-setup.sh secret github-client-id"
  info "           bash scripts/monitoring-setup.sh secret github-client-secret"
  info "  2. Alert emails: secret smtp-user, smtp-password (e.g. a Gmail app password), smtp-from,"
  info "     then: bash scripts/monitoring-setup.sh emails"
  info "  3. AI keys to check: secret ai-key-<provider>[-<app>], e.g. ai-key-groq-spark"
  info "  Changes reach the VM within 5 minutes (or: bash scripts/monitoring-setup.sh sync)."
}

secret() {
  local name="${1:-}" v tmp
  printf '%s' "$name" | grep -Eq '^[a-z0-9][a-z0-9-]{0,99}$' || die "usage: secret NAME (lowercase letters, digits, -)"
  read -r -s -p "Value for $name (hidden; empty = delete it): " v; echo
  if [ -z "$v" ]; then
    run keyvault secret delete --vault-name "$KV" -n "$name" -o none && info "deleted $name"
    return
  fi
  tmp="$(mktemp)"; chmod 600 "$tmp"; printf '%s' "$v" > "$tmp"
  run keyvault secret set --vault-name "$KV" -n "$name" --file "$tmp" --encoding utf-8 -o none && info "saved $name"
  rm -f "$tmp"
}

emails() {
  local logins login e v out="" tmp cur
  logins="$(awk '!/^[ \t]*#/ && NF >= 2 { print $1 }' monitoring/users.conf)"
  cur="$(az keyvault secret show --vault-name "$KV" -n alert-emails --query value -o tsv 2>/dev/null || true)"
  info "Alert email for each person in monitoring/users.conf (Enter keeps the current one, - removes it):"
  for login in $logins; do
    e="$(printf '%s\n' "$cur" | awk -F= -v l="$login" 'tolower($1) == tolower(l) { print $2 }')"
    read -r -p "  $login [${e:-none}]: " v
    case "${v:-}" in "") ;; -) e="" ;; *) e="$v" ;; esac
    [ -z "$e" ] || out="$out$login=$e"$'\n'
  done
  tmp="$(mktemp)"; chmod 600 "$tmp"; printf '%s' "$out" > "$tmp"
  run keyvault secret set --vault-name "$KV" -n alert-emails --file "$tmp" --encoding utf-8 -o none && info "saved"
  rm -f "$tmp"
}

case "$ACTION" in
  status) status ;;
  setup) setup ;;
  secret) secret "${2:-}" ;;
  emails) emails ;;
  sync) vm_cmd "systemctl start monitoring-sync.service; journalctl -u monitoring-sync -n 30 --no-pager -o cat" ;;
  logs) vm_cmd "journalctl -u monitoring-sync -n 60 --no-pager -o cat" ;;
esac

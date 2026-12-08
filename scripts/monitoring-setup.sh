#!/usr/bin/env bash
# Azure side of the monitoring VM (monitoring/README.md). Run in Azure Cloud Shell
# (Bash) as the subscription Owner, from a clone of this repo. Safe to rerun;
# DRY_RUN=1 changes nothing.
#
#   bash scripts/monitoring-setup.sh status        what exists, the web address, last sync
#   bash scripts/monitoring-setup.sh setup         create or fix everything (asks once for your
#                                                  email: alerts go there until you change it)
#   bash scripts/monitoring-setup.sh password      the Grafana "admin" password
#   bash scripts/monitoring-setup.sh secret NAME   set a Key Vault secret (typed hidden), e.g.
#                                                  smtp-user, smtp-password, smtp-from,
#                                                  ai-key-groq, ai-key-groq-spark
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
case "$ACTION" in status|setup|password|secret|sync|logs) ;; *)
  die "usage: bash scripts/monitoring-setup.sh status|setup|password|secret NAME|sync|logs" ;; esac

run() {
  if [ "$DRY_RUN" = 1 ]; then info "  would run: az $*"; return 0; fi
  az "$@"
}

load_platform
M=monitoring/monitoring.conf
[ -f "$M" ] || die "$M not found"
GROUP="$(conf_get $M GROUP)"; VM="$(conf_get $M VM_NAME)"; SIZES="$(conf_get $M VM_SIZES)"
IMAGE="$(conf_get $M VM_IMAGE)"; IMAGE_ARM="$(conf_get $M VM_IMAGE_ARM64)"; DISK="$(conf_get $M DISK_GB)"; LABEL="$(conf_get $M DNS_LABEL)"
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
  info "Monitoring: group $GROUP, VM $VM, Key Vault $KV"
  if ! az group show -n "$GROUP" -o none 2>/dev/null; then info "  not set up yet: bash scripts/monitoring-setup.sh setup"; return 0; fi
  local power
  power="$(az vm get-instance-view -g "$GROUP" -n "$VM" --query "instanceView.statuses[?starts_with(code,'PowerState/')].displayStatus | [0]" -o tsv 2>/dev/null)"
  info "  VM: ${power:-not found} ($(az vm show -g "$GROUP" -n "$VM" --query hardwareProfile.vmSize -o tsv 2>/dev/null))"
  info "  web: https://$HOST"
  info "  secrets in the vault:"
  az keyvault secret list --vault-name "$KV" --query "[].name" -o tsv 2>/dev/null | sort | sed 's/^/    /' \
    || info "    (can't list: you need Key Vault Secrets Officer, which setup gives you)"
  [ "${power:-}" = "VM running" ] && { info "  last sync:"; vm_cmd "journalctl -u monitoring-sync -n 12 --no-pager -o cat" | sed 's/^/    /'; }
}

setup() {
  local me vm_id pid ws_id kv_id tmp email
  me="$(az ad signed-in-user show --query id -o tsv)" || die "can't read your user"
  email="${ALERT_EMAIL:-}"
  [ -n "$email" ] || read -r -p "Your email (alerts go here; you can add people in Grafana later): " email
  printf '%s' "$email" | grep -Eq '^[^@ ]+@[^@ ]+\.[^@ ]+$' || die "not an email address"

  info "0. Azure services this needs (a free, one-time switch per subscription)"
  local ns state waited
  for ns in Microsoft.KeyVault Microsoft.Compute Microsoft.Network Microsoft.Insights Microsoft.CostManagement; do
    state="$(az provider show -n "$ns" --query registrationState -o tsv 2>/dev/null)"
    [ "$state" = Registered ] && continue
    info "  turning on $ns"
    run provider register -n "$ns" -o none || die "can't register $ns"
  done
  [ "$DRY_RUN" = 1 ] || for ns in Microsoft.KeyVault Microsoft.Compute Microsoft.Network Microsoft.Insights Microsoft.CostManagement; do
    waited=0
    until [ "$(az provider show -n "$ns" --query registrationState -o tsv 2>/dev/null)" = Registered ]; do
      [ "$waited" -ge 600 ] && die "$ns is still registering; wait a few minutes and run setup again"
      [ "$waited" = 0 ] && info "  waiting for $ns (usually 1-3 minutes)"
      sleep 15; waited=$((waited + 15))
    done
  done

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
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12; do   # the new role takes a minute to work
      run keyvault secret set --vault-name "$KV" -n admin-email --value "$email" -o none 2>/dev/null \
        && { info "  saved your email"; break; }
      sleep 10
    done
  fi

  info "3. VM $VM (ports 80 and 443 only, no SSH)"
  local vstate size image out made=""
  vstate="$(az vm show -g "$GROUP" -n "$VM" --query provisioningState -o tsv 2>/dev/null)"
  if [ "$vstate" = Failed ]; then
    info "  removing the VM left by a failed attempt (it never started; nothing on it)"
    run vm delete -g "$GROUP" -n "$VM" --yes -o none || die "can't remove the failed VM"
    vstate=""
  fi
  if [ -n "$vstate" ]; then
    info "  already there ($(az vm show -g "$GROUP" -n "$VM" --query hardwareProfile.vmSize -o tsv))"
  else
    tmp="$(mktemp)"
    sed "s#__REPO__#$P_REPO#" monitoring/vm/cloud-init.yaml > "$tmp"
    for size in $SIZES; do
      if printf '%s' "$size" | grep -Eq '^Standard_[A-Z][0-9]+[a-z]*p'; then image="$IMAGE_ARM"; else image="$IMAGE"; fi
      info "  trying $size"
      if out="$(run vm create -g "$GROUP" -n "$VM" -l "$P_LOCATION" --image "$image" --size "$size" \
          --os-disk-size-gb "$DISK" --storage-sku StandardSSD_LRS --os-disk-delete-option Delete \
          --assign-identity '[system]' --public-ip-address "$VM-ip" --public-ip-sku Standard \
          --public-ip-address-dns-name "$LABEL" --nsg "$VM-nsg" --nsg-rule NONE \
          --admin-username azureuser --generate-ssh-keys --custom-data "$tmp" --tags purpose=monitoring \
          -o none 2>&1)"; then
        made="$size"; info "  created: $size"; break
      fi
      case "$out" in
        *AllocationFailed*|*SkuNotAvailable*|*OverconstrainedAllocationRequest*|*QuotaExceeded*|*OperationNotAllowed*)
          info "  Azure has no room for $size right now; trying the next size"
          az vm show -g "$GROUP" -n "$VM" -o none 2>/dev/null && run vm delete -g "$GROUP" -n "$VM" --yes -o none ;;
        *) rm -f "$tmp"; printf '%s\n' "$out" >&2; die "VM create failed" ;;
      esac
    done
    rm -f "$tmp"
    [ -n "$made" ] || die "none of these sizes has room in $P_LOCATION right now: $SIZES. Try again later, or add another size to VM_SIZES in $M"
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
  info "In about 10 minutes, sign in as admin with: bash scripts/monitoring-setup.sh password"
  info "Add people, teams and who sees what in Grafana: Administration > Users and access."
  info ""
  info "Optional:"
  info "  - Alert emails: secret smtp-user, smtp-password (e.g. a Gmail app password), smtp-from"
  info "  - AI keys to check: secret ai-key-<provider>[-<app>], e.g. ai-key-groq-spark"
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

password() {
  az keyvault secret show --vault-name "$KV" -n grafana-admin-password --query value -o tsv 2>/dev/null \
    || die "not there yet: the VM makes it on its first sync (about 10 minutes after setup)"
}


case "$ACTION" in
  status) status ;;
  setup) setup ;;
  secret) secret "${2:-}" ;;
  password) password ;;
  sync) vm_cmd "systemctl start monitoring-sync.service; journalctl -u monitoring-sync -n 30 --no-pager -o cat" ;;
  logs) vm_cmd "journalctl -u monitoring-sync -n 60 --no-pager -o cat" ;;
esac

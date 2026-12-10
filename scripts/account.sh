#!/usr/bin/env bash
# Build the whole platform in an Azure account, and move app settings between accounts.
# Run in Azure Cloud Shell (Bash) as the subscription Owner, from a clone of this repo.
# Safe to rerun: it checks what exists first. DRY_RUN=1 changes nothing. MOVING.md has
# the full order of steps.
#
#   bash scripts/account.sh status          what exists in the account platform.conf names
#   bash scripts/account.sh export [DIR]    OLD account: save every app's settings and
#                                           secrets, and the monitoring Key Vault's secrets,
#                                           to DIR (default ~/platform-export, only you can read it)
#   bash scripts/account.sh create          NEW account: create whatever is missing: the
#                                           registry, the environment and its log workspace,
#                                           every app in apps/ (on a placeholder image), each
#                                           team's upload identity, the websites
#   bash scripts/account.sh import [DIR]    NEW account: put the saved settings and secrets
#                                           into the apps (and the Key Vault, once it exists)
#   bash scripts/account.sh images [DIR]    NEW account: copy each app's running image from the
#                                           old registry (works only within one directory)
#   bash scripts/account.sh teams           what each team puts in deploy/azure-deploy.conf
#
# "create" is also how a new app gets made: add apps/<app>.conf and run it.
# It never changes or deletes an existing app, environment or registry, except
# connecting an app it just created to the registry.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
. scripts/lib.sh

ACTION="${1:-status}"
DIR="${2:-$HOME/platform-export}"
DRY_RUN="${DRY_RUN:-0}"
RETRY_SECONDS="${RETRY_SECONDS:-20}"
PLACEHOLDER_IMAGE=mcr.microsoft.com/k8se/quickstart:latest
SWA_LOCATION="${SWA_LOCATION:-eastasia}"   # Static Web Apps run in only a few regions
READER_ROLE="Container Registry Repository Reader"
WRITER_ROLE="Container Registry Repository Writer"
KV_KEEP='^(ai-key-|ai-endpoint-|smtp-|admin-email$)'   # monitoring secrets worth moving
case "$ACTION" in status|export|create|import|images|teams) ;; *)
  die "usage: bash scripts/account.sh status|export [DIR]|create|import [DIR]|images [DIR]|teams" ;; esac

run() {
  if [ "$DRY_RUN" = 1 ]; then info "  would run: az $*"; return 0; fi
  az "$@"
}

load_platform
command -v jq >/dev/null || die "jq not found"
M=monitoring/monitoring.conf
KV="$(with_sub "$(conf_get $M KEY_VAULT)")"
APPS="$(app_list)"
[ -n "$APPS" ] || die "no apps/*.conf"
for a in $APPS; do load_app "$a" || die "fix apps/$a.conf first"; done

signed_in() {
  local sub
  sub="$(az account show --query id -o tsv 2>/dev/null)" || die "not signed in (az login)"
  [ "$sub" = "$P_SUB" ] || die "signed in to subscription $sub, but platform.conf says $P_SUB.
  To use that one: az account set --subscription $P_SUB
  (For export, platform.conf must still describe the OLD account: run it before editing.)"
}

# settle CMD...: run CMD up to 3 times (Azure's InternalServerError is often passing).
settle() { local i; for i in 1 2 3; do "$@" && return 0; [ "$i" = 3 ] || sleep "$RETRY_SECONDS"; done; return 1; }

# create_retry CHECK -- CREATE...: run CREATE until CHECK finds the thing, at most 3 times. Azure
# sometimes answers InternalServerError although it made it, and sometimes really fails.
create_retry() {
  local check=() i
  while [ "$1" != -- ]; do check+=("$1"); shift; done; shift
  for i in 1 2 3; do
    "$@" && return 0
    sleep "$RETRY_SECONDS"
    "${check[@]}" >/dev/null 2>&1 && return 0
    warn "create failed (attempt $i), trying again"
  done
  return 1
}

group_ensure() {  # NAME TAG
  if [ "$(az group exists --name "$1" 2>/dev/null)" = true ]; then info "  group $1: exists"; return 0; fi
  run group create --name "$1" --location "$P_LOCATION" --tags "purpose=$2" -o none \
    || [ "$(az group exists --name "$1" 2>/dev/null)" = true ] || die "could not create group $1"
  info "  group $1: created"
}

# grant PRINCIPAL ROLE SCOPE LABEL [CONDITION]: retries while a new identity appears
grant() {
  local p="$1" role="$2" scope="$3" label="$4" cond="${5:-}" n err i
  n="$(az role assignment list --assignee-object-id "$p" --role "$role" --scope "$scope" -o json 2>/dev/null \
      | jq --arg c "$cond" 'if $c == "" then length else [.[] | select((.condition // "") == $c)] | length end' 2>/dev/null || echo 0)"
  if [ "${n:-0}" -gt 0 ]; then info "  $label: already there"; return 0; fi
  if [ "$DRY_RUN" = 1 ]; then info "  $label: would grant $role"; return 0; fi
  err="$(mktemp "${TMPDIR:-/tmp}/grant.XXXXXX")"
  for i in 1 2 3 4 5 6; do
    if [ -n "$cond" ]; then
      az role assignment create --assignee-object-id "$p" --assignee-principal-type ServicePrincipal \
        --role "$role" --scope "$scope" --condition "$cond" --condition-version 2.0 -o none 2>"$err" \
        && { info "  $label: granted"; rm -f "$err"; return 0; }
    else
      az role assignment create --assignee-object-id "$p" --assignee-principal-type ServicePrincipal \
        --role "$role" --scope "$scope" -o none 2>"$err" && { info "  $label: granted"; rm -f "$err"; return 0; }
    fi
    grep -q RoleAssignmentExists "$err" && { info "  $label: already there"; rm -f "$err"; return 0; }
    warn "$label: not yet (attempt $i): $(head -c 300 "$err")"
    sleep "$RETRY_SECONDS"
  done
  rm -f "$err"; die "$label: could not grant $role. Wait a minute and rerun."
}

# repo_condition ROLE REPOSITORY: limit ROLE to one registry repository (ABAC). Built from
# the role's own data actions: an action left out would apply to every repository.
repo_condition() {
  local acts a lhs="" q
  acts="$(az role definition list --name "$1" -o json 2>/dev/null | jq -r '[.[0].permissions[]?.dataActions[]?] | unique | .[]')"
  [ -n "$acts" ] || die "can't read the data actions of role '$1'"
  for a in $acts; do
    case "$a" in
      *\**) die "role '$1' has a wildcard data action ($a); refusing" ;;
      Microsoft.ContainerRegistry/registries/repositories/*) ;;
      *) die "role '$1' has a data action that isn't per repository ($a); refusing" ;;
    esac
    q="!(ActionMatches{'$a'})"
    if [ -z "$lhs" ]; then lhs="$q"; else lhs="$lhs AND $q"; fi
  done
  printf "((%s) OR (@Request[Microsoft.ContainerRegistry/registries/repositories:name] StringEqualsIgnoreCase '%s'))" "$lhs" "$2"
}

# custom_role NAME SCOPE DESCRIPTION ACTIONS_JSON: create it if missing. Names are unique
# per directory, so one made for another subscription is a conflict, not a match.
custom_role() {
  local scopes f i
  scopes="$(az role definition list --name "$1" --custom-role-only true --query '[].assignableScopes[]' -o tsv 2>/dev/null)"
  if [ -n "$scopes" ]; then
    printf '%s\n' "$scopes" | grep -qixF "$2" \
      || die "a custom role named '$1' already exists for something else in this directory. Change its name in platform.conf and rerun."
    info "  role '$1': exists"; return 0
  fi
  f="$(mktemp "${TMPDIR:-/tmp}/role.XXXXXX")"
  jq -n --arg n "$1" --arg s "$2" --arg d "$3" --argjson a "$4" \
    '{Name: $n, IsCustom: true, Description: $d, Actions: $a, NotActions: [], DataActions: [], NotDataActions: [], AssignableScopes: [$s]}' > "$f"
  run role definition create --role-definition "@$f" -o none || { rm -f "$f"; die "could not create role '$1'"; }
  rm -f "$f"
  [ "$DRY_RUN" = 1 ] || for i in 1 2 3 4 5 6; do   # a new role takes a moment to show up
    [ -n "$(az role definition list --name "$1" --custom-role-only true --query '[].id' -o tsv 2>/dev/null)" ] && break
    sleep 10
  done
  info "  role '$1': created"
}

# github_subjects OWNER/REPO: the OIDC subjects GitHub may send for its main branch
# (name form, and the ID form when the IDs can be found).
github_subjects() {
  local ids=""
  printf 'repo:%s:ref:refs/heads/main\n' "$1"
  if command -v gh >/dev/null 2>&1; then ids="$(gh api "repos/$1" --jq '"\(.owner.id) \(.id)"' 2>/dev/null || true)"; fi
  [ -n "$ids" ] || ids="$(curl -s --max-time 20 "https://api.github.com/repos/$1" | jq -r 'select(.id) | "\(.owner.id) \(.id)"' 2>/dev/null || true)"
  if [ -n "$ids" ]; then
    printf 'repo:%s@%s/%s@%s:ref:refs/heads/main\n' "${1%%/*}" "${ids%% *}" "${1#*/}" "${ids#* }"
  else
    warn "can't look up the IDs of $1 (private repo? run 'gh auth login' and rerun): only the name form is trusted, which may not be what GitHub sends"
  fi
}

ACR_ID=""; ENV_ID=""
acr_lookup() { ACR_ID="$(az acr show --name "$P_ACR" --resource-group "$P_ACR_GROUP" --query id -o tsv 2>/dev/null)"; [ -n "$ACR_ID" ]; }
env_lookup() { ENV_ID="$(az containerapp env show --name "$P_ENV" --resource-group "$P_ENV_GROUP" --query id -o tsv 2>/dev/null)"; [ -n "$ENV_ID" ]; }
app_json() { az containerapp show --name "$1" --resource-group "$1" -o json 2>/dev/null; }

# ---------------------------------------------------------------------------
status() {
  info "Account: subscription $P_SUB, tenant $P_TENANT, $P_LOCATION"
  if acr_lookup; then info "  registry $P_ACR: exists"; else info "  registry $P_ACR: missing"; fi
  if env_lookup; then
    info "  environment $P_ENV: exists ($(az containerapp env show --name "$P_ENV" --resource-group "$P_ENV_GROUP" --query properties.defaultDomain -o tsv 2>/dev/null))"
  else info "  environment $P_ENV: missing"; fi
  local a j
  for a in $APPS; do
    load_app "$a"
    if j="$(app_json "$a")" && [ -n "$j" ]; then
      info "  app $a: $(printf '%s' "$j" | jq -r '.properties.template.containers[0].image | split("/") | last'), https://$(printf '%s' "$j" | jq -r '.properties.configuration.ingress.fqdn // "-"')"
    else info "  app $a: missing"; fi
    az identity show --resource-group "$a" --name "$A_IDENTITY" -o none 2>/dev/null \
      && info "    upload identity $A_IDENTITY: exists" || info "    upload identity $A_IDENTITY: missing"
  done
  az keyvault show --name "$KV" -o none 2>/dev/null && info "  monitoring Key Vault $KV: exists" \
    || info "  monitoring Key Vault $KV: missing (bash scripts/monitoring-setup.sh setup)"
}

# ---------------------------------------------------------------------------
export_() {
  local a j secrets swa names n v tmp
  umask 077
  mkdir -p "$DIR/apps" || die "can't create $DIR"
  chmod 700 "$DIR"
  acr_lookup || warn "registry $P_ACR not found; images can't be copied later"
  jq -n --arg sub "$P_SUB" --arg tenant "$P_TENANT" --arg acr "$P_ACR" --arg acrid "$ACR_ID" \
    --arg when "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '{subscription: $sub, tenant: $tenant, registry: $acr, registry_id: $acrid, exported: $when}' > "$DIR/account.json"
  for a in $APPS; do
    load_app "$a"
    j="$(app_json "$a")" || { warn "$a: not found, skipped"; continue; }
    secrets="$(az containerapp secret list --name "$a" --resource-group "$a" --show-values -o json 2>/dev/null)" \
      || die "$a: can't read its secrets (you need Owner or Contributor on group $a)"
    printf '%s' "$secrets" | jq -e '[.[] | select(.keyVaultUrl)] | length == 0' >/dev/null \
      || warn "$a: some secrets point at a Key Vault; those aren't copied (set them by hand)"
    swa='{}'
    if [ -n "$A_SWA" ]; then
      swa="$(az staticwebapp appsettings list --name "$A_SWA" --resource-group "$a" -o json 2>/dev/null | jq '.properties // {}' 2>/dev/null || echo '{}')"
    fi
    printf '%s' "$j" | jq --argjson s "$secrets" --argjson w "$swa" '{
        image: .properties.template.containers[0].image,
        fqdn: (.properties.configuration.ingress.fqdn // ""),
        port: (.properties.configuration.ingress.targetPort // 8080),
        external: (.properties.configuration.ingress.external // true),
        env: (.properties.template.containers[0].env // []),
        secrets: [$s[] | select(.keyVaultUrl | not) | {name, value}],
        website_settings: $w}' > "$DIR/apps/$a.json" || die "$a: couldn't save"
    info "  $a: $(jq '.env | length' "$DIR/apps/$a.json") settings, $(jq '.secrets | length' "$DIR/apps/$a.json") secrets"
  done
  if az keyvault show --name "$KV" -o none 2>/dev/null; then
    names="$(az keyvault secret list --vault-name "$KV" --query '[].name' -o tsv 2>/dev/null | grep -E "$KV_KEEP" || true)"
    tmp="$DIR/keyvault.json"; printf '{}' > "$tmp"; n=0
    for s in $names; do
      v="$(az keyvault secret show --vault-name "$KV" --name "$s" --query value -o tsv 2>/dev/null)" || { warn "can't read $s"; continue; }
      jq --arg k "$s" --arg v "$v" '. + {($k): $v}' "$tmp" > "$tmp.new" && mv "$tmp.new" "$tmp"; n=$((n + 1))
    done
    info "  monitoring: $n Key Vault secrets (AI keys, mail login, alert email)"
  else
    warn "monitoring Key Vault $KV not found; its secrets weren't saved"
  fi
  info ""
  info "Saved to $DIR (only you can read it; it holds every secret)."
  info "Next: point platform.conf at the new account (MOVING.md, step 2), then create and import."
  info "Delete $DIR once the new account works: rm -rf $DIR"
}

# ---------------------------------------------------------------------------
create() {
  local ns state a j p cred subject have ws_cust ws_key dom port created avail
  info "== Azure services (one-time switch per subscription)"
  for ns in Microsoft.App Microsoft.OperationalInsights Microsoft.ContainerRegistry Microsoft.ManagedIdentity Microsoft.Web; do
    state="$(az provider show --namespace "$ns" --query registrationState -o tsv 2>/dev/null)"
    [ "$state" = Registered ] && continue
    run provider register --namespace "$ns" --wait -o none || die "could not register $ns"
    info "  $ns: turned on"
  done

  info "== Registry $P_ACR (group $P_ACR_GROUP)"
  group_ensure "$P_ACR_GROUP" container-registry
  if acr_lookup; then info "  registry: exists"
  else
    avail="$(az acr check-name --name "$P_ACR" --query nameAvailable -o tsv 2>/dev/null)"
    [ "$avail" != false ] || die "registry name $P_ACR is taken somewhere in Azure. Change ACR_NAME in platform.conf."
    create_retry acr_lookup -- run acr create --name "$P_ACR" --resource-group "$P_ACR_GROUP" --location "$P_LOCATION" --sku Basic \
      --admin-enabled false --role-assignment-mode rbac-abac -o none || die "could not create the registry"
    info "  registry: created (each app's identities reach only its own repository)"
  fi
  [ "$DRY_RUN" = 1 ] || acr_lookup || die "registry $P_ACR doesn't show up yet; rerun in a minute"

  info "== Environment $P_ENV and log workspace $P_WS (group $P_ENV_GROUP)"
  if env_lookup; then
    info "  environment: exists (never changed here)"
  else
    group_ensure "$P_ENV_GROUP" container-apps-environment
    if az monitor log-analytics workspace show --resource-group "$P_ENV_GROUP" --workspace-name "$P_WS" -o none 2>/dev/null; then
      info "  workspace: exists"
    else
      run monitor log-analytics workspace create --resource-group "$P_ENV_GROUP" --workspace-name "$P_WS" \
        --location "$P_LOCATION" --retention-time 30 -o none \
        || az monitor log-analytics workspace show --resource-group "$P_ENV_GROUP" --workspace-name "$P_WS" -o none 2>/dev/null \
        || die "could not create workspace $P_WS"
      info "  workspace: created (logs kept 30 days)"
    fi
    if [ "$DRY_RUN" = 1 ]; then info "  would create environment $P_ENV"
    else
      ws_cust="$(az monitor log-analytics workspace show --resource-group "$P_ENV_GROUP" --workspace-name "$P_WS" --query customerId -o tsv)"
      ws_key="$(az monitor log-analytics workspace get-shared-keys --resource-group "$P_ENV_GROUP" --workspace-name "$P_WS" --query primarySharedKey -o tsv)"
      [ -n "$ws_cust" ] && [ -n "$ws_key" ] || die "can't read workspace $P_WS"
      create_retry env_lookup -- az containerapp env create --name "$P_ENV" --resource-group "$P_ENV_GROUP" --location "$P_LOCATION" \
        --logs-destination log-analytics --logs-workspace-id "$ws_cust" --logs-workspace-key "$ws_key" -o none \
        || die "could not create environment $P_ENV"
      unset ws_key
      info "  environment: created"
    fi
  fi
  if [ "$DRY_RUN" != 1 ]; then
    env_lookup || die "environment $P_ENV doesn't show up yet; rerun in a minute"
    dom="$(az containerapp env show --name "$P_ENV" --resource-group "$P_ENV_GROUP" --query properties.defaultDomain -o tsv)"
    if [ -n "$dom" ] && [ "$dom" != "$P_DOMAIN" ]; then
      conf_set platform.conf APPS_DOMAIN "$dom"; info "  wrote APPS_DOMAIN=$dom into platform.conf"
    fi
    custom_role "$P_ENV_ROLE" "$ENV_ID" "Read the shared Container Apps environment and put apps in it. Nothing else." \
      '["Microsoft.App/managedEnvironments/read", "Microsoft.App/managedEnvironments/join/action"]'
  fi

  for a in $APPS; do
    load_app "$a"
    info "== $a (team repo $A_SOURCE)"
    group_ensure "$a" "app=$a"
    port="$(conf_get "apps/$a.conf" TARGET_PORT)"; port="${port:-8080}"
    created=0
    if j="$(app_json "$a")" && [ -n "$j" ]; then info "  app: exists (not changed)"
    elif [ "$DRY_RUN" = 1 ]; then info "  would create app $a (placeholder image, port $port)"
    else
      create_retry app_json "$a" -- az containerapp create --name "$a" --resource-group "$a" --environment "$ENV_ID" \
        --image "$PLACEHOLDER_IMAGE" --ingress external --target-port "$port" \
        --cpu "$A_CPU" --memory "$A_MEM" --min-replicas "$A_MIN" --max-replicas "$A_MAX" \
        --system-assigned --env-vars "PORT=$port" -o none || die "could not create app $a"
      created=1; info "  app: created on a placeholder image (the first deploy replaces it)"
    fi
    if [ "$DRY_RUN" != 1 ]; then
      j="$(app_json "$a")" || die "app $a doesn't show up yet; rerun in a minute"
      p="$(printf '%s' "$j" | jq -r '.identity.principalId // empty')"
      if [ -z "$p" ]; then
        run containerapp identity assign --name "$a" --resource-group "$a" --system-assigned -o none || die "$a: identity"
        p="$(app_json "$a" | jq -r '.identity.principalId // empty')"
      fi
      grant "$p" "$READER_ROLE" "$ACR_ID" "app pulls from repository $a only" "$(repo_condition "$READER_ROLE" "$a")"
      if printf '%s' "$j" | jq -e --arg s "$P_SERVER" '[.properties.configuration.registries // [] | .[] | select(.server == $s and .identity == "system")] | length > 0' >/dev/null; then
        info "  registry: connected"
      elif [ "$created" = 1 ] || [ "${FORCE:-0}" = 1 ]; then
        settle az containerapp registry set --name "$a" --resource-group "$a" --server "$P_SERVER" --identity system -o none \
          || die "$a: could not connect the registry (the pull permission can take a minute; rerun)"
        info "  registry: connected"
      else
        warn "$a: existed already and doesn't pull from $P_SERVER; FORCE=1 connects it"
      fi
    fi

    if az identity show --resource-group "$a" --name "$A_IDENTITY" -o none 2>/dev/null; then info "  upload identity $A_IDENTITY: exists"
    else create_retry az identity show --resource-group "$a" --name "$A_IDENTITY" -o none \
           -- run identity create --resource-group "$a" --name "$A_IDENTITY" --location "$P_LOCATION" -o none || die "$a: identity"
         info "  upload identity $A_IDENTITY: created"; fi
    if [ "$DRY_RUN" != 1 ]; then
      p="$(az identity show --resource-group "$a" --name "$A_IDENTITY" --query principalId -o tsv)"
      have="$(az identity federated-credential list --resource-group "$a" --identity-name "$A_IDENTITY" --query '[].subject' -o tsv 2>/dev/null)"
      cred=0
      while IFS= read -r subject; do
        [ -n "$subject" ] || continue
        cred=$((cred + 1))
        if printf '%s\n' "$have" | grep -qxF "$subject"; then info "  GitHub sign-in ($subject): exists"; continue; fi
        run identity federated-credential create --resource-group "$a" --identity-name "$A_IDENTITY" \
          --name "github-main-$cred" --issuer https://token.actions.githubusercontent.com --subject "$subject" \
          --audiences api://AzureADTokenExchange -o none || die "$a: could not add GitHub sign-in"
        info "  GitHub sign-in ($subject): added"
      done <<EOF
$(github_subjects "$A_SOURCE")
EOF
      grant "$p" "$WRITER_ROLE" "$ACR_ID" "team uploads to repository $a only" "$(repo_condition "$WRITER_ROLE" "$a")"
      grant "$p" Reader "$ACR_ID" "team can find the registry (no image access)"
    fi

    if [ -n "$A_SWA" ]; then
      if az staticwebapp show --name "$A_SWA" --resource-group "$a" -o none 2>/dev/null; then info "  website $A_SWA: exists"
      else create_retry az staticwebapp show --name "$A_SWA" --resource-group "$a" -o none \
             -- run staticwebapp create --name "$A_SWA" --resource-group "$a" --location "$SWA_LOCATION" --sku Free -o none \
             || die "$a: website $A_SWA"
           info "  website $A_SWA: created (Free)"; fi
    fi
  done

  info ""
  [ "$DRY_RUN" = 1 ] && { info "Dry run: nothing was changed."; return 0; }
  info "Done. Next (MOVING.md): import, then azure-setup.sh setup and lock, then push platform.conf."
}

# ---------------------------------------------------------------------------
import_() {
  local a f env_args secrets has n s v tmp
  [ -f "$DIR/account.json" ] || die "nothing exported in $DIR (run export in the old account first)"
  [ "$(jq -r .subscription "$DIR/account.json")" != "$P_SUB" ] \
    || warn "this export came from this same subscription; putting the settings back as they were"
  for a in $APPS; do
    f="$DIR/apps/$a.json"
    [ -f "$f" ] || { warn "$a: not in the export, skipped"; continue; }
    info "== $a"
    app_json "$a" >/dev/null || { warn "$a: app doesn't exist (run create first)"; continue; }
    has="$(app_json "$a" | jq '[.properties.template.containers[0].env // [] | .[] | select(.name != "PORT")] | length')"
    if [ "$has" -gt 0 ] && [ "${FORCE:-0}" != 1 ]; then
      info "  already has $has settings: skipped (FORCE=1 replaces them with the exported ones)"; continue
    fi
    secrets=(); while IFS= read -r -d '' s; do secrets+=("$s"); done < <(jq -j '.secrets[] | "\(.name)=\(.value)\u0000"' "$f")
    env_args=(); while IFS= read -r -d '' s; do env_args+=("$s"); done < <(jq -j \
      '.env[] | if .secretRef then "\(.name)=secretref:\(.secretRef)\u0000" else "\(.name)=\(.value // "")\u0000" end' "$f")
    if [ "${#secrets[@]}" -gt 0 ]; then
      if [ "$DRY_RUN" = 1 ]; then info "  would set ${#secrets[@]} secrets"
      else az containerapp secret set --name "$a" --resource-group "$a" --secrets "${secrets[@]}" -o none \
             || die "$a: could not set its secrets"; info "  ${#secrets[@]} secrets set"; fi
    fi
    if [ "${#env_args[@]}" -gt 0 ]; then
      if [ "$DRY_RUN" = 1 ]; then info "  would set ${#env_args[@]} settings"
      else az containerapp update --name "$a" --resource-group "$a" --replace-env-vars "${env_args[@]}" \
             --revision-suffix "import$(date -u +%y%m%d%H%M%S)" -o none || die "$a: could not set its settings"
           info "  ${#env_args[@]} settings set"; fi
    fi
    unset secrets
    load_app "$a"
    if [ -n "$A_SWA" ] && [ "$(jq '.website_settings | length' "$f")" -gt 0 ]; then
      env_args=(); while IFS= read -r -d '' s; do env_args+=("$s"); done < <(jq -j '.website_settings | to_entries[] | "\(.key)=\(.value)\u0000"' "$f")
      if [ "$DRY_RUN" = 1 ]; then info "  would set ${#env_args[@]} website settings"
      else az staticwebapp appsettings set --name "$A_SWA" --resource-group "$a" --setting-names "${env_args[@]}" -o none \
             && info "  ${#env_args[@]} website settings set" || warn "$a: website settings failed"; fi
    fi
  done

  info "== Monitoring Key Vault $KV"
  if [ ! -f "$DIR/keyvault.json" ]; then info "  nothing exported"
  elif ! az keyvault show --name "$KV" -o none 2>/dev/null; then
    info "  not there yet: run bash scripts/monitoring-setup.sh setup, then this import again (apps are skipped)"
  else
    n=0; umask 077; tmp="$(mktemp "${TMPDIR:-/tmp}/kv.XXXXXX")"
    for s in $(jq -r 'keys[]' "$DIR/keyvault.json"); do
      printf '%s' "$s" | grep -Eq "$KV_KEEP" || continue
      jq -j --arg k "$s" '.[$k]' "$DIR/keyvault.json" > "$tmp"
      run keyvault secret set --vault-name "$KV" --name "$s" --file "$tmp" --encoding utf-8 -o none \
        && n=$((n + 1)) || warn "couldn't set $s"
    done
    rm -f "$tmp"; info "  $n secrets set"
  fi
  info ""
  info "Done. The apps restart with their settings once the deploy puts their real images on."
}

# ---------------------------------------------------------------------------
images() {
  local old a img tag
  [ -f "$DIR/account.json" ] || die "nothing exported in $DIR"
  old="$(jq -r .registry_id "$DIR/account.json")"
  [ -n "$old" ] || die "the export has no registry"
  acr_lookup || die "registry $P_ACR doesn't exist (run create first)"
  for a in $APPS; do
    img="$(jq -r '.image // ""' "$DIR/apps/$a.json" 2>/dev/null)"
    case "$img" in "$(jq -r .registry "$DIR/account.json").azurecr.io/$a:"*) ;; *) info "  $a: no image of its own to copy"; continue ;; esac
    tag="${img##*:}"
    if az acr repository show --name "$P_ACR" --image "$a:$tag" -o none 2>/dev/null; then info "  $a:$tag: already there"; continue; fi
    run acr import --name "$P_ACR" --source "$a:$tag" --registry "$old" --image "$a:$tag" -o none \
      && info "  $a:$tag: copied" \
      || warn "$a: couldn't copy (the old registry is in another directory?). The team's next build uploads it: ask them to run their 'Deploy to Azure' workflow."
  done
  info "The deploy workflow puts each copied image live within 5 minutes."
}

# ---------------------------------------------------------------------------
teams() {
  local a client
  info "Each team's repo: deploy/azure-deploy.conf (only these lines change). Their next push uploads there."
  for a in $APPS; do
    load_app "$a"
    client="$(az identity show --resource-group "$a" --name "$A_IDENTITY" --query clientId -o tsv 2>/dev/null)"
    info ""
    info "# $A_SOURCE ($a)"
    info "AZURE_SUBSCRIPTION_ID=$P_SUB"
    info "AZURE_TENANT_ID=$P_TENANT"
    info "AZURE_CLIENT_ID=${client:-<missing: run create first>}"
    info "ACR_NAME=$P_ACR"
    [ -z "$A_SWA" ] || info "# website: Static Web App $A_SWA in group $a (same name as before)"
  done
}

case "$ACTION" in
  status) signed_in; status ;;
  export) signed_in; export_ ;;
  create) signed_in; create ;;
  import) signed_in; import_ ;;
  images) signed_in; images ;;
  teams) signed_in; teams ;;
esac

#!/usr/bin/env bash
# The Undebit public sandbox on one small Azure VM (Docker Compose + Caddy). Needs the Azure CLI, signed in.
#   infra/azure/deploy.sh create [ref]       resource group, network, VM; its first boot builds and starts it all
#   infra/azure/deploy.sh update [ref]       move the VM to a git ref (default main), rebuild, restart
#   infra/azure/deploy.sh seed <database>    copy a local database (e.g. undebit_eval_final) in as the reset point
#   infra/azure/deploy.sh status | logs | reset | destroy
# The VM has no SSH port open; `seed` opens port 22 to this computer's address only, and closes it again.
set -euo pipefail

RG=${UNDEBIT_AZ_RG:-undebit-rg}
LOCATION=${UNDEBIT_AZ_LOCATION:-indiasouthcentral}
VM=${UNDEBIT_AZ_VM:-undebit-vm}
SIZE=${UNDEBIT_AZ_SIZE:-Standard_B1s}
LABEL=${UNDEBIT_AZ_DNS_LABEL:-undebit}
KEY=${UNDEBIT_AZ_SSH_KEY:-$HOME/.ssh/undebit_azure_ed25519}
MODELS=${UNDEBIT_MODEL_DIR:-$HOME/.cache/undebit/models}
SITE="$LABEL.$LOCATION.cloudapp.azure.com"
HERE=$(cd "$(dirname "$0")" && pwd)
export PYTHONWARNINGS=ignore
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

on_vm() { # run a script on the VM as root and print what it printed
  az vm run-command invoke -g "$RG" -n "$VM" --command-id RunShellScript --scripts "$1" \
    --query 'value[0].message' -o tsv
}

create() {
  local ref=${1:-main}
  for p in Microsoft.Compute Microsoft.Network; do az provider register -n "$p" --wait; done
  [[ -f $KEY ]] || ssh-keygen -q -t ed25519 -N "" -C undebit-azure -f "$KEY"
  az group create -n "$RG" -l "$LOCATION" -o none
  az network nsg create -g "$RG" -n "$VM-nsg" -o none
  az network nsg rule create -g "$RG" --nsg-name "$VM-nsg" -n web --priority 100 --direction Inbound \
    --access Allow --protocol Tcp --destination-port-ranges 80 443 -o none
  az network public-ip create -g "$RG" -n "$VM-ip" --sku Standard --allocation-method Static \
    --dns-name "$LABEL" -o none
  sed -e "s|__SITE__|$SITE|g" -e "s|__REF__|$ref|g" "$HERE/cloud-init.yaml" >"$tmp/cloud-init.yaml"
  az vm create -g "$RG" -n "$VM" --image Canonical:ubuntu-24_04-lts:server:latest --size "$SIZE" \
    --admin-username undebit --ssh-key-values "$KEY.pub" --public-ip-address "$VM-ip" --nsg "$VM-nsg" \
    --os-disk-size-gb 64 --storage-sku Premium_LRS --custom-data "$tmp/cloud-init.yaml" -o none
  echo "Created. The first boot builds and starts everything (10-15 minutes); then https://$SITE"
}

update() {
  local ref=${1:-main}
  on_vm "set -e; cd /opt/undebit; git fetch -q origin '$ref'; git checkout -q --detach FETCH_HEAD
         git log -1 --format='now at %h %s'; cd infra/azure; docker compose up -d --build 2>&1 | tail -5
         docker image prune -f >/dev/null"
}

seed() {
  local db=${1:?give the name of a local database, e.g. undebit_eval_final}
  local copy=undebit_sandbox_seed risk
  dropdb --if-exists "$copy"
  createdb -T "$db" "$copy"
  # Start the sandbox's simulated clock just after the seed's last event.
  psql -q -d "$copy" -c "INSERT INTO sim_state (id, now) SELECT 1, max(updated_at) + interval '5 minutes'
                          FROM cases ON CONFLICT (id) DO UPDATE SET now = excluded.now"
  pg_dump -Fc --no-owner --no-privileges -d "$copy" -f "$tmp/seed.dump"
  dropdb "$copy"
  risk=$(ls -t "$MODELS"/risk-*.joblib | head -1)
  az network nsg rule create -g "$RG" --nsg-name "$VM-nsg" -n ssh-seed --priority 110 --direction Inbound \
    --access Allow --protocol Tcp --destination-port-ranges 22 \
    --source-address-prefixes "$(curl -fsS https://api.ipify.org)/32" -o none
  trap 'az network nsg rule delete -g "$RG" --nsg-name "$VM-nsg" -n ssh-seed -o none; rm -rf "$tmp"' EXIT
  local ssh=(-i "$KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20)
  scp "${ssh[@]}" "$tmp/seed.dump" "$risk" "${risk%.joblib}.json" "undebit@$SITE:/tmp/"
  # shellcheck disable=SC2029  # the file names are meant to expand here
  ssh "${ssh[@]}" "undebit@$SITE" "set -e; cd /opt/undebit/infra/azure
    sudo install -m 600 /tmp/seed.dump /opt/undebit-seed/seed.dump
    sudo docker compose cp /tmp/$(basename "$risk") api:/app/models/
    sudo docker compose cp /tmp/$(basename "${risk%.joblib}.json") api:/app/models/
    rm -f /tmp/seed.dump /tmp/risk-*
    sudo ./reset.sh"
}

case ${1:-} in
create) create "${2:-}" ;;
update) update "${2:-}" ;;
seed) seed "${2:-}" ;;
status)
  az vm get-instance-view -g "$RG" -n "$VM" --query 'instanceView.statuses[1].displayStatus' -o tsv
  curl -fsS "https://$SITE/health" && echo
  ;;
logs) on_vm "cd /opt/undebit/infra/azure && docker compose ps && docker compose logs --tail 60" ;;
reset) on_vm "/opt/undebit/infra/azure/reset.sh" ;;
destroy)
  read -r -p "Delete resource group $RG and everything in it? Type its name: " answer
  [[ $answer == "$RG" ]] && az group delete -n "$RG" --yes
  ;;
*) sed -n '2,7p' "$0" && exit 2 ;;
esac

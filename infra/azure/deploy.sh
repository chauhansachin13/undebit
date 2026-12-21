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
  # One image at a time: the VM has 1 GB of memory.
  on_vm "set -e; cd /opt/undebit; git fetch -q origin
         if git rev-parse -q --verify 'origin/$ref' >/dev/null; then t='origin/$ref'; else t='$ref'; fi
         git checkout -q --detach \"\$t\"; git log -1 --format='now at %h %s'; cd infra/azure
         docker compose build -q api && docker compose build -q caddy && docker compose up -d 2>&1 | tail -4
         docker image prune -f >/dev/null"
}

seed() {
  local db=${1:?give the name of a local database, e.g. undebit_eval_final}
  local copy=undebit_sandbox_seed models
  # The trained intent model and the newest risk model (the VM cannot train the intent model: 1 GB memory).
  models=$("$HERE/../../.venv/bin/python" -m undebit.cli model-files)
  dropdb --if-exists "$copy"
  createdb -T "$db" "$copy"
  # Start the sandbox's simulated clock just after the seed's last event.
  psql -q -d "$copy" -c "INSERT INTO sim_state (id, now) SELECT 1, max(updated_at) + interval '5 minutes'
                          FROM cases ON CONFLICT (id) DO UPDATE SET now = excluded.now"
  pg_dump -Fc --no-owner --no-privileges -d "$copy" -f "$tmp/seed.dump"
  dropdb "$copy"
  az network nsg rule create -g "$RG" --nsg-name "$VM-nsg" -n ssh-seed --priority 110 --direction Inbound \
    --access Allow --protocol Tcp --destination-port-ranges 22 \
    --source-address-prefixes "$(curl -fsS https://api.ipify.org)/32" -o none
  trap 'az network nsg rule delete -g "$RG" --nsg-name "$VM-nsg" -n ssh-seed -o none; rm -rf "$tmp"' EXIT
  local ssh=(-i "$KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20)
  ssh "${ssh[@]}" "undebit@$SITE" "rm -rf /tmp/undebit-upload && mkdir -m 700 /tmp/undebit-upload"
  # shellcheck disable=SC2086  # one path per line, no spaces in the model directory names used here
  scp "${ssh[@]}" "$tmp/seed.dump" $models "undebit@$SITE:/tmp/undebit-upload/"
  ssh "${ssh[@]}" "undebit@$SITE" "set -e; cd /tmp/undebit-upload
    sudo install -m 600 seed.dump /opt/undebit-seed/seed.dump
    sudo rm -f /opt/undebit-models/*
    sudo install -m 644 intent-* risk-* /opt/undebit-models/
    cd /; rm -rf /tmp/undebit-upload
    sudo /opt/undebit/infra/azure/reset.sh"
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

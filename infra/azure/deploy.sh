#!/usr/bin/env bash
# The Undebit public sandbox on one small Azure VM (Docker Compose + Caddy). Needs the Azure CLI, signed in.
#   infra/azure/deploy.sh create [ref]       resource group, network, VM; its first boot builds the images
#   infra/azure/deploy.sh seed <database>    copy the models and a local database (e.g. undebit_eval_final) in
#                                            as the reset point; needed after create, as the API cannot start
#                                            without the models
#   infra/azure/deploy.sh seed <https URL>   the VM downloads a database dump (pg_dump -Fc) itself and makes it
#                                            the reset point; the models on the VM stay as they are
#   infra/azure/deploy.sh update [ref]      move the VM to a git ref (default main), rebuild, restart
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
# Values that are pasted into commands run on Azure or the VM: git refs (branch, tag, commit), model file
# names, this computer's address and the address of a dump.
REF_OK='^[A-Za-z0-9._/-]+$'
FILE_OK='^[A-Za-z0-9._-]+$'
IP_OK='^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'
URL_OK='^https://[A-Za-z0-9._~:/?&=%+-]+$'
export PYTHONWARNINGS=ignore
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

on_vm() { # run a script on the VM as root and print what it printed
  # With a second argument, fail unless the output has that line: run-command succeeds whatever the script
  # returned. The script goes as base64 to bash, as run-command may start it with sh (no pipefail there).
  local b64 out
  b64=$(printf '%s\n' "$1" | base64 | tr -d '\n')
  out=$(az vm run-command invoke -g "$RG" -n "$VM" --command-id RunShellScript \
    --scripts "bash -c \"\$(echo $b64 | base64 -d)\"" --query 'value[0].message' -o tsv)
  printf '%s\n' "$out"
  if [[ -n ${2:-} ]] && ! grep -qxF "$2" <<<"$out"; then
    echo "FAILED: the script on the VM did not print '$2'; see its output above" >&2
    return 1
  fi
}

create() {
  local ref=${1:-main}
  [[ $ref =~ $REF_OK ]] || { echo "not a branch, tag or commit name: $ref" >&2; exit 2; }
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
  echo "Created. The first boot installs Docker and builds the images (10-15 minutes)."
  echo "Next run: $0 seed <database>. The API cannot start until seed has copied its model files in;"
  echo "then the sandbox is at https://$SITE"
}

update() {
  local ref=${1:-main} script
  [[ $ref =~ $REF_OK ]] || { echo "not a branch, tag or commit name: $ref" >&2; exit 2; }
  # Runs on the VM. Every step is checked; on a failure the previous commit and images are put back (and the
  # containers, if they had been replaced), and the last line says UPDATE FAILED instead of UPDATE OK.
  IFS= read -r -d '' script <<'EOF' || true
set -eo pipefail
cd /opt/undebit
prev=$(git rev-parse HEAD)
api_image=$(docker image inspect -f '{{.Id}}' undebit-backend:live 2>/dev/null || true)
console_image=$(docker image inspect -f '{{.Id}}' undebit-console:live 2>/dev/null || true)
replaced=0
fail() {
  git -C /opt/undebit checkout -q --detach "$prev" || echo "could not check out $prev again"
  if [ -n "$api_image" ]; then docker tag "$api_image" undebit-backend:live || true; fi
  if [ -n "$console_image" ]; then docker tag "$console_image" undebit-console:live || true; fi
  if [ "$replaced" = 1 ]; then
    (cd /opt/undebit/infra/azure && docker compose up -d) || echo "could not start the previous containers"
    echo "back at $(git -C /opt/undebit log -1 --format='%h %s'), with the previous containers started again"
  else
    echo "back at $(git -C /opt/undebit log -1 --format='%h %s'); the running containers were not touched"
  fi
  echo "UPDATE FAILED: $1"
  exit 1
}
trap 'fail "unexpected error on line $LINENO"' ERR
git fetch -q origin || fail "git fetch"
if git rev-parse -q --verify "origin/$ref" >/dev/null; then t="origin/$ref"; else t="$ref"; fi
git checkout -q --detach "$t" || fail "no branch, tag or commit $ref"
git log -1 --format='building %h %s'
cd infra/azure || fail "$ref has no infra/azure"
# Fresh base images (Postgres, Python, Node, Caddy). One build at a time: the VM has 1 GB of memory.
docker compose pull -q postgres || fail "pulling the Postgres image"
docker compose build -q --pull api || fail "building the API image"
docker compose build -q --pull caddy || fail "building the console image"
if ! out=$(docker run --rm -e UNDEBIT_SITE=sandbox.example.com undebit-console:live \
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile 2>&1); then
  echo "$out" | tail -n 5
  fail "the new Caddyfile is not valid"
fi
# The VM cannot train the intent model, and its file name changes with the model version, the training data
# and the scikit-learn version. Ask the new image which file it will load (this does not train it).
probe='from undebit.config import get_settings
from undebit.ml.intent import model_path
s = get_settings()
print(model_path(s.data_dir / "banking77", s.model_dir).name)'
need=$(docker compose run --rm --no-deps -T --entrypoint python api -c "$probe" | tail -n 1) ||
  fail "asking the new image which intent model it needs"
if [ -z "$need" ] || [ ! -f "/opt/undebit-models/$need" ]; then
  echo "The new code needs the intent model '$need', which is not in /opt/undebit-models."
  echo "From a checkout of the new code run: infra/azure/deploy.sh seed <database>"
  echo "(it copies the models in and resets the sandbox), then update again."
  fail "intent model missing"
fi
replaced=1
# A newer Postgres image means compose recreates the database container, and the running API would lose its
# database mid-run. Stop the API first: up -d starts it again only once Postgres is healthy (depends_on).
pg_running=$(docker inspect -f '{{.Image}}' "$(docker compose ps -q postgres)" 2>/dev/null || true)
pg_pulled=$(docker image inspect -f '{{.Id}}' postgres:16-alpine 2>/dev/null || true)
if [ -n "$pg_running" ] && [ "$pg_running" != "$pg_pulled" ]; then
  echo "new Postgres image: stopping the API while the database restarts"
  docker compose stop api || fail "stopping the API before the database restarts"
fi
docker compose up -d || fail "docker compose up"
# Up means answering /health: the API loads its models first, which is slow when the VM is out of CPU credits.
health="import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5)"
tries=60
until docker compose exec -T api python -c "$health" 2>/dev/null; do
  tries=$((tries - 1))
  [ "$tries" -gt 0 ] || fail "the new API did not answer /health within 5 minutes"
  sleep 5
done
trap - ERR
docker image prune -f >/dev/null || true
docker builder prune -f --filter until=168h >/dev/null || true
git -C /opt/undebit log -1 --format='now at %h %s' || true
echo "UPDATE OK"
EOF
  on_vm "ref='$ref'
$script" "UPDATE OK"
}

seed() {
  local db=${1:?give the name of a local database, e.g. undebit_eval_final}
  local out f ip script
  local files=() names=()
  # The trained intent model and the newest risk model (the VM cannot train the intent model: 1 GB memory).
  out=$("$HERE/../../.venv/bin/python" -m undebit.cli model-files)
  while IFS= read -r f; do
    [[ -n $f ]] || continue
    [[ -f $f && $(basename "$f") =~ $FILE_OK ]] || { echo "unexpected model file: $f" >&2; exit 1; }
    files+=("$f")
    names+=("$(basename "$f")")
  done <<<"$out"
  [[ ${#files[@]} -gt 0 ]] || { echo "model-files listed no files" >&2; exit 1; }
  pg_dump -Fc --no-owner --no-privileges -d "$db" -f "$tmp/seed.dump"
  ip=$(curl -fsS https://api.ipify.org)
  [[ $ip =~ $IP_OK ]] || { echo "could not find this computer's public IPv4 address" >&2; exit 1; }
  # The clean-up goes in before the rule exists: an interrupted create can still leave the rule behind, and
  # deleting a rule that is not there is harmless. A failed delete says so and still removes the temp folder.
  trap 'az network nsg rule delete -g "$RG" --nsg-name "$VM-nsg" -n ssh-seed -o none ||
    echo "WARNING: could not delete the NSG rule ssh-seed (SSH to the VM), so delete it by hand:" \
      "az network nsg rule delete -g $RG --nsg-name $VM-nsg -n ssh-seed" >&2
    rm -rf "$tmp"' EXIT
  az network nsg rule create -g "$RG" --nsg-name "$VM-nsg" -n ssh-seed --priority 110 --direction Inbound \
    --access Allow --protocol Tcp --destination-port-ranges 22 --source-address-prefixes "$ip/32" -o none
  local ssh=(-i "$KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20)
  ssh "${ssh[@]}" "undebit@$SITE" "rm -rf /tmp/undebit-upload && mkdir -m 700 /tmp/undebit-upload"
  scp "${ssh[@]}" "$tmp/seed.dump" "${files[@]}" "undebit@$SITE:/tmp/undebit-upload/"
  # Runs on the VM. The exact files copied go to a new folder first, so a missing one fails before anything has
  # changed. Then they replace the old ones by name, and risk models that were not copied go (the API loads
  # the newest). Other intent models stay: the code running now needs its own until the next update. The
  # models folder itself stays too, as the running API has it mounted.
  IFS= read -r -d '' script <<'EOF' || true
set -e
cd /tmp/undebit-upload
new=/opt/undebit-models.new
sudo rm -rf "$new"
sudo install -d -m 755 "$new"
sudo install -m 644 $names "$new/"
sudo install -m 600 seed.dump /opt/undebit-seed/seed.dump.new
for f in $names; do sudo mv -f "$new/$f" /opt/undebit-models/; done
sudo rmdir "$new"
for old in /opt/undebit-models/risk-*; do
  [ -e "$old" ] || continue
  case " $names " in *" ${old##*/} "*) ;; *) sudo rm -f "$old" ;; esac
done
sudo mv -f /opt/undebit-seed/seed.dump.new /opt/undebit-seed/seed.dump
cd /
rm -rf /tmp/undebit-upload
sudo /opt/undebit/infra/azure/reset.sh
EOF
  # shellcheck disable=SC2029  # the file names are filled in here, on purpose
  ssh "${ssh[@]}" "undebit@$SITE" "names='${names[*]}'
$script"
}

seed_url() { # e.g. a blob in Azure Storage with a read-only SAS token that ends within the hour
  local url=$1 script
  [[ $url =~ $URL_OK ]] || { echo "not an https address this script can pass on" >&2; exit 2; }
  # Runs on the VM. The old reset point stays unless a PostgreSQL dump has arrived.
  IFS= read -r -d '' script <<'EOF' || true
set -eo pipefail
new=/opt/undebit-seed/seed.dump.new
if ! curl -fsS --proto '=https' --retry 3 -m 900 -o "$new" "$url"; then
  echo "the download failed; the reset point was not changed"
  exit 1
fi
if [ "$(head -c 5 "$new" | tr -d '\0')" != PGDMP ]; then
  echo "that file is not a pg_dump -Fc dump; the reset point was not changed"
  exit 1
fi
chmod 600 "$new"
mv -f "$new" /opt/undebit-seed/seed.dump
/opt/undebit/infra/azure/reset.sh
echo "SEED OK"
EOF
  on_vm "url='$url'
$script" "SEED OK"
}

case ${1:-} in
create) create "${2:-}" ;;
update) update "${2:-}" ;;
seed) if [[ ${2:-} == https://* ]]; then seed_url "$2"; else seed "${2:-}"; fi ;;
status)
  az vm get-instance-view -g "$RG" -n "$VM" --query 'instanceView.statuses[1].displayStatus' -o tsv
  # seed removes this rule when it ends; if it is still there, port 22 is open to one address.
  rule=$(az network nsg rule list -g "$RG" --nsg-name "$VM-nsg" --query "[?name=='ssh-seed'].name" -o tsv || true)
  if [[ -n $rule ]]; then
    echo "WARNING: the NSG rule ssh-seed still lets one address reach SSH. Delete it:" \
      "az network nsg rule delete -g $RG --nsg-name $VM-nsg -n ssh-seed" >&2
  fi
  curl -fsS "https://$SITE/health" && echo
  ;;
logs) on_vm "cd /opt/undebit/infra/azure && docker compose ps && docker compose logs --tail 60" ;;
reset) on_vm "/opt/undebit/infra/azure/reset.sh && echo 'RESET OK'" "RESET OK" ;;
destroy)
  echo "The top-level README and the GitHub repository's homepage link to https://$SITE. Once the public IP"
  echo "is deleted, anyone can create one with the DNS name '$LABEL' in $LOCATION and serve their own page at"
  echo "that address, so change or remove those links first."
  read -r -p "Delete resource group $RG and everything in it? Type its name: " answer
  if [[ $answer == "$RG" ]]; then az group delete -n "$RG" --yes; else echo "Nothing deleted." && exit 1; fi
  ;;
*) sed -n '2,11p' "$0" && exit 2 ;;
esac

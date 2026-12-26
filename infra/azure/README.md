# Public sandbox on Azure

The live demo runs on one small Azure virtual machine with Docker Compose. It is a **sandbox**: customers,
payments and the clock are simulated, the model is the scripted stand-in (for 3% of cases it draws a planted
mistake, which takes effect only when its kind fits the case, so the checks have something to catch), anyone
can use it, and it resets every night at 03:30 IST.
For a production layout (managed PostgreSQL, Redis, several API tasks behind a load balancer, secrets in a
vault) see the AWS Terraform in `infra/terraform/aws`.

```
Internet ── 443 ──▶ Caddy (HTTPS certificate, console files) ──▶ API + sweeper ──▶ PostgreSQL
                     one Ubuntu 24.04 VM (B1s: 1 vCPU, 1 GB memory + 2 GB swap), Docker Compose
```

| Piece | What runs | Notes |
|---|---|---|
| `caddy` | Caddy 2 with the built console | Gets and renews the certificate; API paths go to the API (below); security headers and a strict CSP on the console; memory limit 128 MB |
| `api` | `undebit serve` | Sandbox mode (below), scripted model, the sweeper inside the same process every 5 minutes (visitors can run it at once from the Simulator), no Redis (one process); memory limit 600 MB, and 45 s to finish its work when stopped |
| `postgres` | PostgreSQL 16 | Not reachable from outside the VM; password generated on first boot, kept only in `.env` on the VM (root only); no memory limit, and a low OOM score, so if the VM runs out of memory the kernel stops other processes first |

`compose.yaml` explains the memory limits. A sweep re-checks every waiting case and unsettled payment, so it
runs every 5 minutes rather than every minute: that leaves the burstable vCPU idle enough to earn back its
CPU credits.

**Caddy:** every path that looks like the API's (`/v1...`, `/health...`, `/docs...`, `/openapi...`,
`/redoc...`) goes to the API, so a wrong one (`/healthz`, `/health/`) gets the API's 404, never the console
with a 200. An uptime check should ask for exactly `/health` and look for `"ok":true`, written without a
space, as the API sends it. Request bodies over 64 KB are refused with 413 before they reach the API. API
responses are compressed, except the live event stream (`/v1/stream`). Console files under `/assets/` have a
content hash in their names: they are cached for a year, and a missing one is a 404, not the console page.
`index.html` is sent with `Cache-Control: no-cache`, so a browser picks up a new console at once. HTTP/3 is
off, because only TCP 443 is open.

**Sandbox mode** (`UNDEBIT_SANDBOX=true`; the numbers are settings in `backend/src/undebit/config.py`): the
customer endpoint needs no channel token, and every visitor (by client address, as Caddy reports it) gets a
fair share of the one shared sandbox, counted over a rolling hour:

- 120 state-changing actions an hour (complaints, decisions, audits, seeding, the clock, the sweeper);
- at most 300 new customers an hour, at most 50 a call, and 20,000 from all visitors until the nightly reset;
- one call moves the shared clock at most 72 hours, and one visitor at most 240 hours an hour;
- the sweeper can be run 20 times an hour (each run re-checks every waiting case, seconds of CPU here);
- 10 live event streams open at once (the console uses one per tab);
- 20 complaints an hour for one customer, counted per visitor, and 120 lookups an hour on `GET /v1/track`;
- request bodies up to 64 KB (Caddy and the API both answer 413 above that);
- `/docs` and `/redoc` are off, as they load their scripts from a CDN; the schema stays at `/openapi.json`;
- what customers wrote is shown with phone numbers, e-mail addresses, UPI IDs, card, Aadhaar and PAN numbers
  masked.

Everywhere, not only in the sandbox: a complaint needs at least 3 visible characters, and text-direction
control characters (which phones and right-to-left editors add) are removed before it is stored, so the
console shows the words as typed.

Other reads are not limited. The console shows a notice that this is a public sandbox and that everything typed
there is visible to everyone.

**Network:** only TCP ports 80 and 443 are open. There is no SSH port; the VM is managed with
`az vm run-command`. `deploy.sh seed` opens port 22 to the deploying computer's address only, for the copy,
and deletes that rule again when it ends, even when it fails or is interrupted. If the delete itself fails it
prints a warning, and `deploy.sh status` warns while the rule (`ssh-seed`) is still there.

## Commands

```bash
infra/azure/deploy.sh create
infra/azure/deploy.sh seed undebit_eval_final
infra/azure/deploy.sh seed "https://..."
infra/azure/deploy.sh status
infra/azure/deploy.sh update
infra/azure/deploy.sh logs
infra/azure/deploy.sh reset
infra/azure/deploy.sh destroy
```

Run them one at a time, from the top folder of the repository:

- `create` makes the resource group, the network and the VM. The first boot builds the images.
- `seed` with the name of a local database is required next: it copies the models and the reset point in.
- `seed` with an `https://` address makes the VM download a dump as the reset point instead.
- `status` shows the VM state and `/health`, and warns if the SSH rule that `seed` opened is still there.
- `update` moves the VM to main: fresh base images, rebuild, check, restart.
- `logs` lists the containers and the last lines of their logs.
- `reset` resets the sandbox now (it also resets every night).
- `destroy` deletes the resource group. Read "Taking it down" first.

Settings can be changed with environment variables: `UNDEBIT_AZ_RG` (default `undebit-rg`),
`UNDEBIT_AZ_LOCATION` (`indiasouthcentral`), `UNDEBIT_AZ_VM` (`undebit-vm`), `UNDEBIT_AZ_SIZE`
(`Standard_B1s`), `UNDEBIT_AZ_DNS_LABEL` (`undebit`), `UNDEBIT_AZ_SSH_KEY`
(`~/.ssh/undebit_azure_ed25519`, made by `create` if missing).

**Seed (required after `create`):** the API cannot start without its intent model, and the VM cannot train it
(training needs about 2.5 GB of memory), so until `seed` has run the API stops at start and Docker keeps
restarting it. `seed` copies the trained intent model and the newest risk model from this computer to
`/opt/undebit-models` on the VM: the exact files listed by `undebit model-files`, into a new folder first, and
then in place of the old ones (risk models that were not copied are removed; an older intent model stays, as
the code still running may need it until the next update). It also copies a local database (for the demo: the
6,000-case evaluation run behind the README numbers) as the reset point, and resets the sandbox. `seed` with an
`https://` address instead makes the VM download the dump itself (for example from Azure Storage, with a
read-only token that ends within the hour), so a run made in the cloud never passes through this computer; the
models on the VM stay as they are. A certificate belongs to one agent version, so the seed must come from a run
of the version that is deployed; otherwise the console's Autonomy page says that this version holds no
certificate. A reset puts the simulated clock just after the seed's last event. Each night the sandbox goes back
to that database and gets 12 fresh simulated customers: those with a complaint file it, and the others only have
a failed payment for the sweeper to find, so a visitor finds work in progress. A reset waits for PostgreSQL (the
nightly timer catches up at boot after a night with the VM off), runs one at a time, and always starts the API
again, even when it fails.

**Update:** `update` checks every step and ends with `UPDATE OK` or `UPDATE FAILED` (and then exits with an
error). On a failure it puts the previous commit and images back, and the previous containers too if they had
already been replaced, so the sandbox keeps running the old version. Each update pulls fresh base images
(PostgreSQL, Python, Node, Caddy) and clears build cache older than a week. The intent model's file name
comes from the model version, the training data and the scikit-learn version, so a change to any of them needs
a new model file: `update` asks the new image which file it needs and, if that file is not on the VM, stops
before restarting anything. Then run `seed` from a checkout of the new code (it copies the new model in and
resets the sandbox) and `update` again.

**Taking it down:** the top-level README and the GitHub repository's homepage link to
`https://undebit.indiasouthcentral.cloudapp.azure.com`. That name belongs to the public IP address: once
`destroy` has deleted it, anyone can create a public IP with the DNS label `undebit` in the same region and
serve their own page at that address. Change or remove those links before running `destroy` (it reminds you).

**Cost:** a B1s VM and two 64 GB P6 disks are in Azure's 12-month free services for new and student accounts;
the static public IPv4 address is the main charge (a few US dollars a month). Check Cost Management after a
day.

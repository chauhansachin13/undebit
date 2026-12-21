# Public sandbox on Azure

The live demo runs on one small Azure virtual machine with Docker Compose. It is a **sandbox**: customers,
payments and the clock are simulated, the model is the scripted stand-in (it plants mistakes in 3% of
proposals so the checks have something to catch), anyone can use it, and it resets every night at 03:30 IST.
For a production layout (managed PostgreSQL, Redis, several API tasks behind a load balancer, secrets in a
vault) see the AWS Terraform in `infra/terraform/aws`.

```
Internet ── 443 ──▶ Caddy (HTTPS certificate, console files) ──▶ API + sweeper ──▶ PostgreSQL
                     one Ubuntu 24.04 VM (B1s: 1 vCPU, 1 GB memory + 2 GB swap), Docker Compose
```

| Piece | What runs | Notes |
|---|---|---|
| `caddy` | Caddy 2 with the built console | Gets and renews the certificate; `/v1`, `/health`, `/docs` go to the API; security headers and a strict CSP on the console |
| `api` | `undebit serve` | Sandbox mode (below), scripted model, the sweeper inside the same process every 60 s, no Redis (one process) |
| `postgres` | PostgreSQL 16 | Not reachable from outside the VM; password generated on first boot, kept only in `.env` on the VM (root only) |

**Sandbox mode** (`UNDEBIT_SANDBOX=true`): the customer endpoint needs no channel token, every visitor (by
client address, as Caddy reports it) has 120 state-changing actions an hour, seeding is capped at 50
customers a call and 20,000 in total, and the console shows a notice. Reading is not limited.

**Network:** only ports 80 and 443 are open. There is no SSH port; the VM is managed with `az vm run-command`.
`deploy.sh seed` opens port 22 to the deploying computer's address only, for the copy, and closes it again.

## Commands

```bash
infra/azure/deploy.sh create          # resource group, network, VM; the first boot builds and starts everything
infra/azure/deploy.sh status          # VM state and /health
infra/azure/deploy.sh seed undebit_eval_final   # a local database becomes the nightly reset point
infra/azure/deploy.sh update          # pull main on the VM, rebuild, restart
infra/azure/deploy.sh logs
infra/azure/deploy.sh destroy         # deletes the resource group
```

Settings can be changed with environment variables: `UNDEBIT_AZ_RG` (default `undebit-rg`),
`UNDEBIT_AZ_LOCATION` (`indiasouthcentral`), `UNDEBIT_AZ_SIZE` (`Standard_B1s`), `UNDEBIT_AZ_DNS_LABEL`
(`undebit`), `UNDEBIT_AZ_SSH_KEY`.

**Seed data:** `seed` copies a local database (for the demo: the 6,000-case evaluation run behind the README
numbers), starts the simulated clock just after its last event, and copies the newest risk model into the
API's model volume. Each night the sandbox goes back to that database and gets 12 fresh customers with their
complaints, so a visitor finds cases waiting for a person.

**Cost:** a B1s VM and two 64 GB P6 disks are in Azure's 12-month free services for new and student accounts;
the static public IPv4 address is the main charge (a few US dollars a month). Check Cost Management after a
day.

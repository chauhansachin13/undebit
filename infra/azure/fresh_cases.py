"""Add a few fresh simulated customers and complaints to the sandbox, so a visitor finds work in progress.

reset.sh runs it inside the API container after each reset (standard library only).
"""

import json
import urllib.request

BASE = "http://127.0.0.1:8000"


def post(path: str, body: dict) -> dict:
    req = urllib.request.Request(
        BASE + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return json.load(resp)


samples = post("/v1/sim/seed", {"scenarios": 12, "seed": 2026})["samples"]
filed = 0
for sample in samples:
    if sample["message"]:  # the others are payments only the sweeper will find
        post("/v1/cases", {"customer_id": sample["customer_id"], "message": sample["message"]})
        filed += 1
print(f"added {len(samples)} customers and {filed} complaints")

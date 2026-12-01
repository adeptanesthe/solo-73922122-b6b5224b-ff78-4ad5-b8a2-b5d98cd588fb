"""Scripted demo for the joint-donation (pledge + settlement) workflow.

Runs against a fresh, isolated ledger instance over real HTTP and asserts
every step, so it doubles as an end-to-end check inside Docker Compose.

It demonstrates the two headline behaviours requested by the specification:

1. **Same-batch pledges mutually filling the headcount** -- three pledgers,
   each requiring two *other* donors, with no ordinary donations at all.
2. **The first publication winning the race** -- once v1 is out, new pledges
   and new settlement orders are refused wholesale, while an already
   completed order can still be replayed to retrieve its original roster.

Usage:  python -m app.demo_pledges [--base URL]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request


class PledgeDemo:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.failures: list[str] = []

    def call(self, method: str, path: str, body: dict | None = None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.load(resp)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def show(self, label: str, status: int, body) -> None:
        print(f"\n$ {label}  ->  HTTP {status}")
        print(json.dumps(body, indent=2, ensure_ascii=False))

    def expect(self, label: str, actual, expected) -> None:
        if actual != expected:
            self.failures.append(f"{label}: expected {expected!r}, got {actual!r}")

    def run(self) -> int:
        status, body = self.call("GET", "/health")
        self.show("GET /health", status, body)
        self.expect("health", status, 200)

        donors = {}
        for name in ("a", "b", "c", "d"):
            status, body = self.call("POST", "/donors", {"name": name})
            self.show(f"POST /donors {name}", status, body)
            donors[name] = body["id"]

        status, body = self.call("POST", "/projects", {"name": "joint"})
        self.show("POST /projects joint", status, body)
        joint = body["id"]

        # --- Scenario 1: same-batch mutual headcount ---------------------- #
        # Every pledger requires two OTHER donors. Nobody has donated. The
        # three pledges only become feasible together, counting each other.
        for name in ("a", "b", "c"):
            status, body = self.call(
                "POST",
                f"/projects/{joint}/pledges",
                {"donor_id": donors[name], "amount": 100, "min_others": 2},
            )
            self.show(f"POST pledge {name} (100, needs 2 others)", status, body)
            self.expect(f"pledge {name} status", status, 201)

        # d wants four others but the pool currently holds only three other
        # people: unsatisfiable, so the first settlement must leave it pending.
        status, body = self.call(
            "POST",
            f"/projects/{joint}/pledges",
            {"donor_id": donors["d"], "amount": 50, "min_others": 4},
        )
        self.show("POST pledge d (50, needs 4 others)", status, body)
        self.expect("pledge d status", status, 201)

        status, batch1 = self.call(
            "POST", f"/projects/{joint}/settlements", {"settlement_id": "BATCH-1"}
        )
        self.show("POST settlements BATCH-1", status, batch1)
        self.expect("BATCH-1 status", status, 201)
        self.expect("BATCH-1 pool size", batch1["pool_size"], 4)
        self.expect(
            "BATCH-1 fulfilled donors",
            sorted(item["donor_id"] for item in batch1["fulfilled"]),
            sorted(donors[n] for n in ("a", "b", "c")),
        )
        self.expect(
            "BATCH-1 pending donors",
            [item["donor_id"] for item in batch1["pending"]],
            [donors["d"]],
        )
        self.expect(
            "BATCH-1 each pledge created a donation",
            len({item["donation_id"] for item in batch1["fulfilled"]}),
            3,
        )

        # Re-sending the same completed order retrieves the original roster.
        status, replay = self.call(
            "POST", f"/projects/{joint}/settlements", {"settlement_id": "BATCH-1"}
        )
        self.show("POST settlements BATCH-1 (replay)", status, replay)
        self.expect("replay http status", status, 200)
        self.expect("replay flag", replay["replayed"], True)
        self.expect("replay same roster", replay["fulfilled"], batch1["fulfilled"])

        # d's pledge stayed open; an empty settlement order is recorded too and
        # the pledge survives for a later attempt.
        status, empty = self.call(
            "POST", f"/projects/{joint}/settlements", {"settlement_id": "BATCH-EMPTY"}
        )
        self.show("POST settlements BATCH-EMPTY (nobody else qualifies)", status, empty)
        self.expect("empty order status", status, 201)
        self.expect("empty order kind", empty["status"], "empty")
        self.expect("empty order fulfilled", empty["fulfilled"], [])
        self.expect(
            "empty order keeps d pending",
            [item["donor_id"] for item in empty["pending"]],
            [donors["d"]],
        )

        # A fourth donor joins with an ordinary donation, giving d the four
        # others required. The next order now honours the waiting pledge.
        status, body = self.call("POST", "/donors", {"name": "e"})
        self.show("POST /donors e", status, body)
        donors["e"] = body["id"]
        status, donation = self.call(
            "POST",
            "/donations",
            {"donor_id": donors["e"], "project_id": joint, "amount": 25},
        )
        self.show("POST /donations e->joint 25", status, donation)
        self.expect("donation status", status, 201)

        status, batch2 = self.call(
            "POST", f"/projects/{joint}/settlements", {"settlement_id": "BATCH-2"}
        )
        self.show("POST settlements BATCH-2 (d now qualifies)", status, batch2)
        self.expect("BATCH-2 status", status, 201)
        self.expect(
            "BATCH-2 fulfilled donors",
            [item["donor_id"] for item in batch2["fulfilled"]],
            [donors["d"]],
        )
        self.expect("BATCH-2 no pending", batch2["pending"], [])

        # The pledge-generated donations are ordinary active donations.
        status, pledges = self.call("GET", f"/projects/{joint}/pledges")
        self.show("GET pledges for joint", status, pledges)
        self.expect("all pledges fulfilled", {p["status"] for p in pledges}, {"fulfilled"})

        # --- Scenario 2: the first publication wins the race --------------- #
        # Another project where a pledge is registered but never settled.
        status, body = self.call("POST", "/projects", {"name": "late"})
        late = body["id"]
        self.show("POST /projects late", status, body)
        status, body = self.call(
            "POST",
            f"/projects/{late}/pledges",
            {"donor_id": donors["a"], "amount": 10, "min_others": 0},
        )
        self.show("POST pledge on late project", status, body)
        self.expect("late pledge accepted pre-publication", status, 201)

        status, body = self.call("POST", "/budget", {"amount": 1000})
        self.show("POST /budget", status, body)
        status, pub = self.call("POST", "/publications")
        self.show("POST /publications (first version is now out)", status, pub)
        self.expect("publication status", status, 201)
        # The joint project has five distinct active donors (a,b,c,d,e), so the
        # donations produced from pledges give it a positive v1 weight.
        joint_alloc = next(a for a in pub["allocations"] if a["project_id"] == joint)
        self.expect("joint project weighted in v1", joint_alloc["weight"] > 0, True)
        self.expect("joint project funded in v1", joint_alloc["amount"] > 0, True)

        status, locked_pledge = self.call(
            "POST",
            f"/projects/{late}/pledges",
            {"donor_id": donors["b"], "amount": 10, "min_others": 0},
        )
        self.show("POST pledge after v1 (refused)", status, locked_pledge)
        self.expect("post-v1 pledge http status", status, 409)
        self.expect("post-v1 pledge error", locked_pledge["error"], "first_publication_locked")

        status, locked_order = self.call(
            "POST", f"/projects/{late}/settlements", {"settlement_id": "TOO-LATE"}
        )
        self.show("POST settlement after v1 (whole order refused)", status, locked_order)
        self.expect("post-v1 settlement http status", status, 409)
        self.expect(
            "post-v1 settlement error", locked_order["error"], "first_publication_locked"
        )

        # Already-completed orders remain retrievable after v1, untouched.
        status, replay_after = self.call(
            "POST", f"/projects/{joint}/settlements", {"settlement_id": "BATCH-1"}
        )
        self.show("POST settlements BATCH-1 after v1 (still replayable)", status, replay_after)
        self.expect("replay after v1 status", status, 200)
        self.expect(
            "replay after v1 roster",
            replay_after["fulfilled"],
            batch1["fulfilled"],
        )

        if self.failures:
            print("\nPLEDGE DEMO ASSERTIONS FAILED:")
            for failure in self.failures:
                print(f"  - {failure}")
            return 1
        print("\nPLEDGE DEMO OK: all assertions passed.")
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--base", default=os.environ.get("DEMO_BASE", "http://127.0.0.1:8000")
    )
    args = parser.parse_args()
    sys.exit(PledgeDemo(args.base).run())

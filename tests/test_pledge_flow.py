"""End-to-end HTTP tests for pledge registration and settlement batches."""

from __future__ import annotations

import os
import tempfile

import pytest
from fastapi.testclient import TestClient

import app.main as main_module
from app.main import app


@pytest.fixture()
def client():
    fd, path = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)
    os.unlink(path)
    main_module.DB_PATH = path
    with TestClient(app) as c:
        yield c
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(path + suffix)
        except FileNotFoundError:
            pass


def _donor(client, name: str) -> int:
    return client.post("/donors", json={"name": name}).json()["id"]


def _project(client, name: str) -> int:
    return client.post("/projects", json={"name": name}).json()["id"]


def _pledge(client, project_id: int, donor_id: int, amount: int, min_others: int):
    return client.post(
        f"/projects/{project_id}/pledges",
        json={"donor_id": donor_id, "amount": amount, "min_others": min_others},
    )


def test_register_and_list_pledges(client):
    d1, d2 = _donor(client, "d1"), _donor(client, "d2")
    p = _project(client, "joint")
    r1 = _pledge(client, p, d1, 100, 1)
    assert r1.status_code == 201, r1.text
    assert r1.json()["status"] == "open"
    assert _pledge(client, p, d2, 50, 0).status_code == 201

    listed = client.get(f"/projects/{p}/pledges").json()
    assert [row["donor_id"] for row in listed] == [d1, d2]
    assert listed[0]["amount"] == 100 and listed[0]["min_others"] == 1

    # One open pledge per donor per project.
    dup = _pledge(client, p, d1, 7, 0)
    assert dup.status_code == 409
    assert dup.json()["error"] == "pledge_already_open"

    # Validation: positive amount, non-negative headcount.
    for bad in (
        {"donor_id": d1, "amount": 0, "min_others": 1},
        {"donor_id": d1, "amount": 5, "min_others": -1},
        {"donor_id": d1, "amount": 1.5, "min_others": 1},
    ):
        assert client.post(f"/projects/{p}/pledges", json=bad).status_code == 422

    missing = client.post(
        f"/projects/{p}/pledges",
        json={"donor_id": 9999, "amount": 5, "min_others": 0},
    )
    assert missing.status_code == 404
    assert missing.json()["error"] == "donor_not_found"


def test_same_batch_mutually_meet_thresholds(client):
    d1, d2, d3 = (_donor(client, n) for n in ("d1", "d2", "d3"))
    p = _project(client, "joint")
    for d in (d1, d2, d3):
        assert _pledge(client, p, d, 100, 2).status_code == 201

    resp = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "BATCH-1"}
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["replayed"] is False
    assert body["status"] == "settled"
    assert body["pool_size"] == 3
    assert {item["donor_id"] for item in body["fulfilled"]} == {d1, d2, d3}
    assert body["pending"] == []
    # Each fulfilled pledge produced a real donation row.
    donation_ids = {item["donation_id"] for item in body["fulfilled"]}
    assert len(donation_ids) == 3

    # The open pledges are now marked fulfilled and no longer block new ones.
    statuses = {row["status"] for row in client.get(f"/projects/{p}/pledges").json()}
    assert statuses == {"fulfilled"}
    assert _pledge(client, p, d1, 5, 0).status_code == 201


def test_empty_roster_keeps_pledges_open_for_next_time(client):
    d1 = _donor(client, "d1")
    p = _project(client, "joint")
    assert _pledge(client, p, d1, 100, 2).status_code == 201  # needs 2 others, has 0

    resp = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "BATCH-EMPTY"}
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "empty"
    assert body["fulfilled"] == []
    assert [item["pledge_id"] for item in body["pending"]] == [1]

    # The pledge is still open; a later settlement with more people honours it.
    d2, d3 = _donor(client, "d2"), _donor(client, "d3")
    assert _pledge(client, p, d2, 100, 2).status_code == 201
    assert _pledge(client, p, d3, 100, 2).status_code == 201
    again = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "BATCH-2"}
    )
    assert again.status_code == 201
    assert {item["donor_id"] for item in again.json()["fulfilled"]} == {d1, d2, d3}
    assert again.json()["pending"] == []


def test_peeling_mixed_pool(client):
    # d1..d3 need one other and mutually satisfy; d4 needs four others in a
    # four-person pool and cannot be satisfied, so it is peeled and stays open.
    donors = [_donor(client, f"d{i}") for i in range(1, 5)]
    p = _project(client, "joint")
    for d in donors[:3]:
        _pledge(client, p, d, 10, 1)
    _pledge(client, p, donors[3], 10, 4)

    body = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "BATCH-X"}
    ).json()
    assert {item["donor_id"] for item in body["fulfilled"]} == set(donors[:3])
    assert [item["donor_id"] for item in body["pending"]] == [donors[3]]


def test_active_donations_count_towards_headcount(client):
    d1, d2, d3 = (_donor(client, n) for n in ("d1", "d2", "d3"))
    p = _project(client, "joint")
    # d2 and d3 donate outright; d1 pledges needing two *other* donors.
    client.post("/donations", json={"donor_id": d2, "project_id": p, "amount": 40})
    client.post("/donations", json={"donor_id": d3, "project_id": p, "amount": 60})
    _pledge(client, p, d1, 100, 2)

    body = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "BATCH-D"}
    ).json()
    assert body["pool_size"] == 3
    assert [item["donor_id"] for item in body["fulfilled"]] == [d1]
    assert body["pending"] == []


def test_settlement_idempotent_replay_returns_same_roster(client):
    d1, d2, d3 = (_donor(client, n) for n in ("d1", "d2", "d3"))
    p = _project(client, "joint")
    for d in (d1, d2, d3):
        _pledge(client, p, d, 100, 2)
    first = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "BATCH-1"}
    ).json()

    # A new pledge appears after the first settlement.
    d4 = _donor(client, "d4")
    _pledge(client, p, d4, 100, 0)

    replay = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "BATCH-1"}
    )
    assert replay.status_code == 200
    rbody = replay.json()
    assert rbody["replayed"] is True
    assert rbody["fulfilled"] == first["fulfilled"]
    # The roster is the original one: the later pledge is not part of it.
    assert {item["donation_id"] for item in rbody["fulfilled"]} == {
        item["donation_id"] for item in first["fulfilled"]
    }
    assert all(item["donor_id"] != d4 for item in rbody["fulfilled"])

    # The same settlement id on another project is a conflict, never a replay.
    other = _project(client, "other")
    conflict = client.post(
        f"/projects/{other}/settlements", json={"settlement_id": "BATCH-1"}
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"] == "settlement_id_in_use"

    listed = client.get(f"/projects/{p}/settlements").json()
    assert [row["settlement_id"] for row in listed] == ["BATCH-1"]


def test_first_publication_blocks_pledges_and_new_settlements(client):
    d1 = _donor(client, "d1")
    p = _project(client, "joint")
    client.post("/donations", json={"donor_id": d1, "project_id": p, "amount": 10})
    client.post("/budget", json={"amount": 1000})
    client.post("/publications")  # first publication is now out

    locked_pledge = client.post(
        f"/projects/{p}/pledges",
        json={"donor_id": d1, "amount": 5, "min_others": 0},
    )
    assert locked_pledge.status_code == 409
    assert locked_pledge.json()["error"] == "first_publication_locked"

    locked_settle = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "LATE"}
    )
    assert locked_settle.status_code == 409
    assert locked_settle.json()["error"] == "first_publication_locked"


def test_replay_still_works_after_first_publication(client):
    d1, d2 = _donor(client, "d1"), _donor(client, "d2")
    p = _project(client, "joint")
    _pledge(client, p, d1, 100, 1)
    _pledge(client, p, d2, 100, 1)
    first = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "EARLY"}
    ).json()

    client.post("/budget", json={"amount": 1000})
    client.post("/publications")

    replay = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "EARLY"}
    )
    assert replay.status_code == 200
    assert replay.json()["fulfilled"] == first["fulfilled"]
    assert replay.json()["replayed"] is True


def test_fulfilled_donations_feed_first_publication_weights(client):
    # Two donors honour pledges for a project that previously had no donations;
    # the pledge-generated donations must make its weight positive in v1.
    d1, d2 = _donor(client, "d1"), _donor(client, "d2")
    joint = _project(client, "joint")
    _pledge(client, joint, d1, 120, 1)
    _pledge(client, joint, d2, 50, 1)
    client.post(
        f"/projects/{joint}/settlements", json={"settlement_id": "BATCH-J"}
    )

    client.post("/budget", json={"amount": 1_000_000})
    pub = client.post("/publications").json()
    allocation = next(a for a in pub["allocations"] if a["project_id"] == joint)
    assert allocation["weight"] > 0
    assert allocation["amount"] > 0


def test_settlement_unknown_project_and_blank_id(client):
    missing = client.post(
        "/projects/9999/pledges",
        json={"donor_id": 1, "amount": 5, "min_others": 0},
    )
    assert missing.status_code == 404
    blank = client.post(
        "/projects/1/settlements", json={"settlement_id": "   "}
    )
    assert blank.status_code == 422


def test_revoked_donation_drops_donor_from_pool_at_settlement_time(client):
    d1, d2, d3 = (_donor(client, n) for n in ("d1", "d2", "d3"))
    p = _project(client, "joint")
    donation = client.post(
        "/donations", json={"donor_id": d3, "project_id": p, "amount": 99}
    ).json()
    # d1 and d2 pledge needing two others; d3's donation is the third person.
    _pledge(client, p, d1, 10, 2)
    _pledge(client, p, d2, 10, 2)

    # Finance revokes d3's donation before the settlement: the pool shrinks to
    # two pledgers who each see only one other, so nothing can be honoured.
    client.post(f"/donations/{donation['id']}/revoke")
    body = client.post(
        f"/projects/{p}/settlements", json={"settlement_id": "BATCH-R"}
    ).json()
    assert body["status"] == "empty"
    assert body["pool_size"] == 2
    assert body["fulfilled"] == []

"""Joint-donation ("pledge") selection arithmetic.

A donor may pledge a positive token amount to a project together with a
threshold: at least ``min_others`` *other* donors must be present for the
pledge to be honoured. Finance settles the project in batches ("settlements").

The candidate pool for one settlement is the union, de-duplicated by donor
identity, of:

* donors who currently hold at least one active (non-revoked) donation for
  the project, and
* donors who hold an as-yet unfulfilled pledge for the project.

Pledges in the same batch may count each other towards the headcount, but a
donor never counts themself: the headcount seen by pledger ``c`` is
``|(active_donors ∪ selected_pledgers) \\ {c}|``.

The unique maximal feasible set is found by iterative peeling (this is a
threshold/closure problem): repeatedly drop every pledge whose threshold
exceeds the number of *other* people currently in the pool until no more
drops are possible.
"""

from __future__ import annotations

from typing import Iterable, Mapping, Sequence


def select_pledges(
    pledges: Sequence[Mapping[str, object]],
    active_donor_ids: Iterable[int],
) -> list[int]:
    """Return the pledge ids of the maximal mutually-satisfiable pledge set.

    ``pledges`` are mappings with keys ``id``, ``donor_id`` and ``min_others``.
    ``active_donor_ids`` are the donor identities that currently hold at least
    one active donation for the project.

    The result is deterministic: ties during a peeling round are broken by
    ascending pledge id, and the returned list is sorted by pledge id.
    """
    live = {int(p["id"]): p for p in pledges}
    # A donor with several open pledges cannot happen through the API (there is
    # a partial unique index), but de-duplicate defensively anyway.
    active = {int(d) for d in active_donor_ids}
    pool = set(active)
    pool.update(int(p["donor_id"]) for p in live.values())

    while True:
        # Others seen by pledger c: everyone in the pool except c themself.
        dropped: list[int] = []
        for pid in sorted(live):
            pledge = live[pid]
            donor_id = int(pledge["donor_id"])
            others = len(pool) - (1 if donor_id in pool else 0)
            if int(pledge["min_others"]) > others:
                dropped.append(pid)
        if not dropped:
            return sorted(live)
        for pid in dropped:
            donor_id = int(live.pop(pid)["donor_id"])
            # The donor leaves the pool only if they neither survive with
            # another pledge nor hold an active donation.
            if donor_id not in pool:
                continue
            still_pledged = any(
                int(p["donor_id"]) == donor_id for p in live.values()
            )
            if not still_pledged and donor_id not in active:
                pool.discard(donor_id)

"""Unit tests for the joint-donation pledge selection (iterative peeling)."""

from __future__ import annotations

from app import pledges


def _p(pid: int, donor: int, min_others: int) -> dict[str, object]:
    return {"id": pid, "donor_id": donor, "min_others": min_others}


def test_empty_when_no_pledges():
    assert pledges.select_pledges([], {1, 2}) == []


def test_same_batch_pledges_count_each_other_not_self():
    # Three pledgers, each needs two others. No active donations at all:
    # the three pledges mutually fill each other's headcount.
    pool = [_p(1, 10, 2), _p(2, 20, 2), _p(3, 30, 2)]
    assert pledges.select_pledges(pool, set()) == [1, 2, 3]


def test_whole_batch_collapses_when_one_threshold_too_high():
    # Everybody needs two others but only three people exist; the threshold-3
    # pledge is impossible and its removal starves the rest (cascade).
    pool = [_p(1, 10, 3), _p(2, 20, 2), _p(3, 30, 2)]
    assert pledges.select_pledges(pool, set()) == []


def test_active_donors_join_the_pool_without_pledging():
    # One pledger needs two others; two active (non-pledging) donors suffice.
    pool = [_p(1, 10, 2)]
    assert pledges.select_pledges(pool, {20, 30}) == [1]


def test_identities_are_deduplicated():
    # The same donor appears as an active donor and as a pledger: still one
    # identity, so a pledge requiring one *other* person cannot pass alone.
    pool = [_p(1, 10, 1)]
    assert pledges.select_pledges(pool, {10}) == []
    # Add a genuinely different donor and it passes.
    assert pledges.select_pledges(pool, {10, 20}) == [1]


def test_maximal_set_is_found_by_peeling_unsatisfiable_tail():
    # d1..d3 need only one other -> mutually fine. d4 needs four others but
    # only three exist, so d4 is peeled; the remaining three stay feasible.
    pool = [
        _p(1, 1, 1),
        _p(2, 2, 1),
        _p(3, 3, 1),
        _p(4, 4, 4),
    ]
    assert pledges.select_pledges(pool, set()) == [1, 2, 3]


def test_peeled_pledger_with_active_donation_keeps_pool_seat():
    # d2 holds an active donation as well as an impossible pledge. After the
    # pledge is peeled, d2 remains in the pool and still counts for d1.
    pool = [_p(1, 1, 1), _p(2, 2, 5)]
    assert pledges.select_pledges(pool, active_donor_ids={2}) == [1]


def test_zero_threshold_always_survives_alone():
    assert pledges.select_pledges([_p(1, 1, 0)], set()) == [1]


def test_result_sorted_and_deterministic():
    pool = [_p(9, 9, 0), _p(2, 2, 0), _p(5, 5, 0)]
    assert pledges.select_pledges(pool, set()) == [2, 5, 9]


def test_mixed_active_donors_and_pledgers_headcount():
    # Active donors a, b; pledgers c (needs 3 others) and d (needs 3 others).
    # Pool = {a, b, c, d}: each pledger sees three others -> both pass.
    pool = [_p(1, 3, 3), _p(2, 4, 3)]
    assert pledges.select_pledges(pool, {1, 2}) == [1, 2]
    # If one active donor vanishes, c and d see only two others -> both peel.
    assert pledges.select_pledges(pool, {1}) == []

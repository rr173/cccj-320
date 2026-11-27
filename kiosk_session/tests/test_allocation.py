"""Exhaustive/property checks for the pure allocation function.

The HTTP tests cover the observable behaviour; these pin down the exact
objective from the brief on randomly generated instances, comparing against
a brute-force enumeration of every valid assignment:

1. maximise the number of covered readers;
2. among maximum-cardinality assignments, prefer covering the
   server-receipt-earliest readers (coverage vector lexicographic by queue
   order);
3. then, by the same queue order, minimise each reader's preference index
   lexicographically.
"""
import random
from collections import Counter

from app.engine import _match_reservations


class _R:
    def __init__(self, rid):
        self._d = {"reservation_id": rid}

    def __getitem__(self, k):
        return self._d[k]


def _objective(assign, rids, prefs):
    coverage = tuple(1 if r in assign else 0 for r in rids)
    pref_vec = tuple(prefs[r].index(assign[r]) if r in assign else 0
                     for r in rids)
    return (sum(coverage), coverage, tuple(-x for x in pref_vec))


def _brute(readers, prefs, stock):
    branches = sorted(stock)
    slots = [(b, i) for b in branches for i in range(stock[b])]
    rids = [r["reservation_id"] for r in readers]
    best = {"key": None, "assign": None}

    def walk(i, used, assign):
        if i == len(rids):
            key = _objective(assign, rids, prefs)
            if best["key"] is None or key > best["key"]:
                best["key"], best["assign"] = key, dict(assign)
            return
        walk(i + 1, used, assign)
        rid = rids[i]
        for slot in slots:
            if slot in used or slot[0] not in prefs.get(rid, []):
                continue
            used.add(slot)
            assign[rid] = slot[0]
            walk(i + 1, used, assign)
            del assign[rid]
            used.discard(slot)

    walk(0, set(), {})
    return best["assign"]


def test_matcher_matches_bruteforce_objective():
    random.seed(3)
    branches = ["e", "w", "n"]
    for _ in range(3000):
        stock = {b: random.randint(0, 2) for b in branches}
        readers, prefs = [], {}
        for i in range(random.randint(1, 4)):
            rid = f"r{i}"
            readers.append(_R(rid))
            prefs[rid] = random.sample(branches, random.randint(0, 3))
        got = _match_reservations(readers, prefs, stock)
        assert got == _brute(readers, prefs, stock), (stock, prefs, got)


def test_matcher_never_overbooks_or_uses_unlisted_branch():
    random.seed(9)
    branches = ["e", "w", "n"]
    for _ in range(2000):
        stock = {b: random.randint(0, 2) for b in branches}
        readers, prefs = [], {}
        for i in range(random.randint(1, 6)):
            rid = f"r{i}"
            readers.append(_R(rid))
            prefs[rid] = random.sample(branches, random.randint(0, 3))
        got = _match_reservations(readers, prefs, stock)
        for branch, n in Counter(got.values()).items():
            assert n <= stock[branch]
        for rid, branch in got.items():
            assert branch in prefs[rid]

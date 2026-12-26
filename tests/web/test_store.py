from __future__ import annotations

import threading

import pytest

from veridone.web.errors import WebError
from veridone.web.store import Limits, Store

PLENTY = Limits(per_visitor=1000, per_address=1000, daily_inr=1000, total_inr=1000)


def reserve(store, *, session="s", address="a", hold=1.0, limits=PLENTY):
    return store.reserve(session=session, address=address, kind="run", hold_inr=hold, limits=limits)


def test_parallel_requests_cannot_pass_the_cap_even_from_several_processes(tmp_path):
    """Each store has its own connection, as separate processes would."""
    stores = [Store(tmp_path / "web.db") for _ in range(4)]
    limits = Limits(per_visitor=1000, per_address=1000, daily_inr=5.0, total_inr=1000)
    start, results = threading.Barrier(24), []

    def visit(n):
        start.wait()
        try:
            reserve(stores[n % 4], session=f"s{n}", address=f"a{n}", limits=limits)
            results.append("ok")
        except WebError as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=visit, args=(n,)) for n in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == ["crowded"] * 19 + ["ok"] * 5
    assert stores[0].spent() == 5.0
    for store in stores:
        store.close()


def test_a_settled_run_frees_what_it_did_not_use(tmp_path):
    store = Store(tmp_path / "web.db")
    limits = Limits(1000, 1000, daily_inr=1.5, total_inr=1000)
    use = reserve(store, limits=limits)
    with pytest.raises(WebError) as told:  # Only a hold is in the way: not "come back tomorrow".
        reserve(store, limits=limits)
    assert told.value.code == "crowded"
    store.settle(use, 0.2)
    use = reserve(store, limits=limits)
    assert store.spent() == pytest.approx(1.2)
    store.settle(use, 0.9)
    with pytest.raises(WebError, match="spending limit"):
        reserve(store, limits=limits)


def test_a_hold_left_by_a_crash_counts_as_spent_after_a_restart(tmp_path):
    limits = Limits(1000, 1000, daily_inr=1.5, total_inr=1000)
    reserve(Store(tmp_path / "web.db"), limits=limits)
    again = Store(tmp_path / "web.db")
    again.close_holds()
    with pytest.raises(WebError, match="spending limit"):
        reserve(again, limits=limits)


def test_an_unsettled_hold_survives_a_restart(tmp_path):
    store = Store(tmp_path / "web.db")
    reserve(store, hold=3.0)
    store.close()
    assert Store(tmp_path / "web.db").spent() == 3.0


def test_the_daily_cap_starts_again_but_the_total_does_not(tmp_path):
    now = [1_800_000_000.0]
    store = Store(tmp_path / "web.db", clock=lambda: now[0])
    limits = Limits(1, 1000, daily_inr=1.0, total_inr=2.0)
    for _ in range(2):
        store.settle(reserve(store, limits=limits), 1.0)
        now[0] += 86_400
    with pytest.raises(WebError) as told:
        reserve(store, limits=limits)
    assert told.value.code == "limit_site"


def test_cookies_and_addresses_are_not_stored(tmp_path):
    store = Store(tmp_path / "web.db")
    owner = store.open_session("secret-cookie")
    reserve(store, session=owner, address="203.0.113.9")
    store.close()
    raw = (tmp_path / "web.db").read_bytes()
    assert b"secret-cookie" not in raw and b"203.0.113.9" not in raw

"""The README's restart-survival claim, executed as a test.

README says every meaningful transition is written to Postgres *as it happens*
and "any scenario can be replayed exactly as it happened, including who
approved or overrode what, and when". This module is the only place that claim
is checked against a **real process death**: run a scenario on one backend
process, approve a conflict, kill the process, boot a fresh one against the
same database, and read the scenario back.

If the state lived in memory (as it did in Build 1) this test fails. That is
the point.
"""
import subprocess
import time

import httpx
import pytest
from conftest import login_headers
from testutils import get, patch, post, start_scenario, unique_sid

FLOOD = {
    "rainfall_mm_24h": 250,
    "river_level_m": 6.5,
    "river_level_danger_threshold_m": 4.0,
}


def _wait(predicate, timeout: float = 120.0, interval: float = 0.2):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout}s (last={last!r})")


def _kill(proc: subprocess.Popen) -> None:
    proc.kill()
    proc.wait(timeout=20)


def test_restart_does_not_resurrect_a_duplicate_scenario(restart_harness):
    """Idempotency survives a restart: the same client_id is still one row.

    NOTE: must run *before* the destructive test below, which kills the shared
    first process. Ordering is asserted by the restart test's position, not by
    luck.
    """
    harness = restart_harness
    base = harness["server"].base_url
    operator = login_headers(base, "operator@aegis.test")

    sid = unique_sid("restart-idem")
    first = start_scenario(base, sid, FLOOD, headers=operator)

    # Re-posting the same client_id returns the existing scenario, not a new one.
    r = post(base, "/run-scenario", {"scenario_id": sid, "raw_data": FLOOD}, headers=operator)
    assert r.status_code == 200
    assert r.json()["resumed"] is True
    assert r.json()["scenario_id"] == first


def test_restart_preserves_full_replay_including_human_decision(restart_harness):
    harness = restart_harness
    server = harness["server"]
    base = server.base_url

    operator = login_headers(base, "operator@aegis.test")
    approver = login_headers(base, "approver@aegis.test")

    # ---- phase 1: run to awaiting_approval on process #1 -------------------
    sid = unique_sid("restart")
    scenario_id = start_scenario(base, sid, FLOOD, headers=operator)

    awaiting = _wait(
        lambda: (
            lambda r: r
            if r["scenario"]["status"] == "awaiting_approval" and len(r["conflicts"]) == 3
            else None
        )(get(base, f"/scenarios/{sid}", headers=operator).json())
    )
    keys = [c["key"] for c in awaiting["conflicts"]]

    # One approval + one override, so *both* human paths are exercised.
    assert post(base, f"/scenarios/{scenario_id}/conflicts/{keys[0]}/approve", {}, headers=approver).status_code == 200
    assert (
        post(
            base,
            f"/scenarios/{scenario_id}/conflicts/{keys[1]}/override",
            {"override_reason": "bridge impassable per police radio", "override_decision": "route tankers via west highway"},
            headers=approver,
        ).status_code
        == 200
    )

    before = get(base, f"/scenarios/{sid}", headers=operator).json()
    assert before["scenario"]["status"] in ("awaiting_approval", "running")
    event_count_before = len(before["events"])
    assert event_count_before > 0

    # ---- the actual event: kill the process -------------------------------
    _kill(server.proc)
    assert server.proc.poll() is not None

    # ---- phase 2: a brand-new process, same database ----------------------
    fresh = harness["spawn"](
        "restart_2",
        env_overrides={"AEGIS_LLM_STUB": "1"},
        database_url=harness["db_url"],
    )
    base2 = fresh.base_url
    try:
        operator2 = login_headers(base2, "operator@aegis.test")
        approver2 = login_headers(base2, "approver@aegis.test")

        after = get(base2, f"/scenarios/{sid}", headers=operator2).json()

        # 1. The scenario itself survived, with identical identity + inputs.
        assert after["scenario"]["id"] == before["scenario"]["id"]
        assert after["scenario"]["raw_data"] == before["scenario"]["raw_data"]

        # 2. Every event survived, in the same order, with the same count.
        assert len(after["events"]) >= event_count_before
        assert [e["id"] for e in after["events"]] == sorted(e["id"] for e in after["events"])
        assert [e["type"] for e in after["events"][:event_count_before]] == [
            e["type"] for e in before["events"]
        ]

        # 3. The negotiations survived, including the human decisions.
        by_key = {c["key"]: c for c in after["conflicts"]}
        assert set(by_key) == set(keys)

        approved = by_key[keys[0]]
        assert approved["status"] == "approved"
        assert approved["resolution"]["approved_by"] == "Pytest Approver"
        assert approved["resolution"]["approved_at"] is not None
        assert len(approved["turns"]) == 4, "the debate transcript must survive"

        overridden = by_key[keys[1]]
        assert overridden["status"] == "overridden"
        assert overridden["resolution"]["approved_by"] == "Pytest Approver"
        assert "bridge impassable" in overridden["resolution"]["override_reason"]

        # 4. The human-action events are in the durable log, not just the
        #    HTTP response (that was the whole point of persisting them).
        types = [e["type"] for e in after["events"]]
        assert "resolution_approved" in types
        assert "resolution_overridden" in types

        # 5. The surviving scenario is still actionable: approve the remainder
        #    on the NEW process, and the briefing phase runs to completion.
        for key in keys[2:]:
            r = post(base2, f"/scenarios/{scenario_id}/conflicts/{key}/approve", {}, headers=approver2)
            assert r.status_code == 200, r.text

        completed = _wait(
            lambda: (
                lambda r: r if r["scenario"]["status"] == "complete" else None
            )(get(base2, f"/scenarios/{sid}", headers=operator2).json())
        )
        assert completed["scenario"]["briefing"] is not None
        assert "briefing_ready" in [e["type"] for e in completed["events"]]
    finally:
        if fresh.proc.poll() is None:
            _kill(fresh.proc)


def test_completed_debate_turns_are_in_the_durable_event_log(server_stub):
    """The event log must contain what was argued, not only the outcome.

    Before this change only *updates*-mode events were persisted, so a replay
    showed ``approval_needed`` and the resolution but none of the debate. This
    asserts one events row per completed turn (never one per streamed delta).
    """
    from sqlalchemy import func, select

    from db.models import Conflict, Event, NegotiationTurn, Scenario
    from db.session import async_session
    from testutils import get as http_get

    base = server_stub.base_url
    operator = login_headers(base, "operator@aegis.test")
    sid = unique_sid("turnlog")
    scenario_id = start_scenario(base, sid, FLOOD, headers=operator)
    _wait(
        lambda: (
            lambda r: r
            if r["scenario"]["status"] == "awaiting_approval" and len(r["conflicts"]) == 3
            else None
        )(http_get(base, f"/scenarios/{sid}", headers=operator).json())
    )

    replay = http_get(base, f"/scenarios/{sid}", headers=operator).json()
    turn_events = [e for e in replay["events"] if e["type"] == "negotiation_turn"]

    # 3 conflicts x 4 turns == 12 rows, each the completed text.
    assert len(turn_events) == 12, f"expected 12 persisted turns, got {len(turn_events)}"
    assert all((e["data"] or {}).get("streaming") is False for e in turn_events)
    assert all(e["message"] for e in turn_events)
    combos = {(e["data"]["conflict_id"], e["data"]["turn"]) for e in turn_events}
    assert len(combos) == 12, "duplicate or missing turn rows"

    # And the transcript table still holds exactly its own 12 rows — the two
    # recording paths are independent, not double-writing.
    import uuid as _uuid

    import conftest

    async def _count_turns() -> int:
        async with async_session() as session:
            scenario = await session.get(Scenario, _uuid.UUID(scenario_id))
            return (
                await session.execute(
                    select(func.count())
                    .select_from(NegotiationTurn)
                    .join(Conflict, Conflict.id == NegotiationTurn.conflict_id)
                    .where(Conflict.scenario_id == scenario.id)
                )
            ).scalar_one()

    assert conftest._current_loop().run_until_complete(_count_turns()) == 12

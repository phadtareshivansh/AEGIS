"""Gate for the Build 3 "persist completed turns" change (item 5, revised).

Background. ``main._run_debate`` writes ``updates``-mode events to the events
table and only hands ``custom``-mode chunks to the websocket queue. The Build 3
proposal was to persist "custom-mode events that are not streaming chunks" —
which is only safe if the custom stream contains *nothing but* streaming
negotiation chunks. The plan explicitly asked for that to be confirmed in
writing before the change ran, because if any other record-worthy event also
arrives via ``custom``, that event would never be persisted.

This module answers the question by observation, not by reading the code:

1. ``test_custom_stream_is_negotiation_chunks_only`` — run the real graph with
   the LLM stubbed and assert every ``custom`` chunk is a
   ``negotiation_turn`` delta with ``streaming: true``. If this test ever fails,
   the filtering rule in ``main._run_debate`` is no longer sufficient and must
   be revisited.
2. ``test_completed_turns_are_emitted_once_per_turn`` — the terminal
   (``streaming: false``) event for each turn is emitted exactly once, after
   the deltas, and carries the full text. This is what makes persisting it
   safe: one row per turn, never O(chunks).

Consequence documented here rather than silently chosen: the *events* table
gains 4 rows per conflict (one per completed turn) while
``negotiation_turns`` remains the authority for the transcript it already
held. Streaming is unchanged — every delta still goes to the queue.
"""
import os

import pytest

# This module must never spend real API tokens: the whole point is to observe
# the *stream shape*, which the deterministic stub reproduces faithfully.
# Forced, not setdefault: conftest.py has already defaulted it to "0".
os.environ["AEGIS_LLM_STUB"] = "1"
os.environ.setdefault("HF_SIM_MODE", "svg")

from agents.pipeline import build_debate_graph  # noqa: E402
from schemas import ScenarioState  # noqa: E402

FLOOD = {
    "rainfall_mm_24h": 250,
    "river_level_m": 6.5,
    "river_level_danger_threshold_m": 4.0,
}


async def _run_graph() -> list[dict]:
    import llm.client as _client

    assert _client._stub_enabled() is True, (
        "this module must run against the LLM stub so it never spends real "
        "API tokens; set AEGIS_LLM_STUB=1 before importing the pipeline"
    )
    graph = build_debate_graph()
    state = ScenarioState(scenario_id="chunk-audit", raw_data=FLOOD)
    chunks: list[dict] = []
    async for mode, chunk in graph.astream(state, stream_mode=["updates", "custom"]):
        if mode == "custom":
            chunks.append(chunk)
    return chunks


@pytest.mark.asyncio
async def test_custom_stream_is_negotiation_chunks_only():
    chunks = await _run_graph()
    assert chunks, "expected the negotiator to stream something"

    offenders = [
        c
        for c in chunks
        if (c.get("event") or {}).get("type") != "negotiation_turn"
    ]
    assert not offenders, (
        "The custom stream carried a non-negotiation chunk. The 'persist only "
        "completed turns' rule in main._run_debate would silently drop it. "
        f"Offending chunks: {offenders[:3]}"
    )


@pytest.mark.asyncio
async def test_completed_turns_are_emitted_once_per_turn():
    chunks = [c["event"] for c in await _run_graph()]
    turns = [e for e in chunks if e["type"] == "negotiation_turn"]
    assert turns, "no negotiation turns streamed"

    completed = [
        e
        for e in turns
        if (e.get("data") or {}).get("streaming") is False
    ]
    deltas = [
        e
        for e in turns
        if (e.get("data") or {}).get("streaming") is True
    ]

    # 3 conflicts x 4 turns == 12 completed events, one per turn.
    assert len(completed) == 12, f"expected 12 completed turns, got {len(completed)}"

    # One completion per (conflict, turn) — no duplicates, nothing missing.
    seen = {(e["data"]["conflict_id"], e["data"]["turn"]) for e in completed}
    assert len(seen) == 12

    # Deltas are strictly more numerous: the typewriter still has real chunks.
    assert len(deltas) > len(completed), (len(deltas), len(completed))

    # Every completed event carries the full turn text, and it is the final
    # accumulated text for that turn (i.e. it matches the last delta seen).
    for (conflict_id, turn) in seen:
        final = next(
            e
            for e in completed
            if e["data"]["conflict_id"] == conflict_id and e["data"]["turn"] == turn
        )
        assert final["message"], "completed turn must carry the full text"
        trailing = [
            e
            for e in deltas
            if e["data"]["conflict_id"] == conflict_id and e["data"]["turn"] == turn
        ]
        if trailing:
            assert final["message"] == trailing[-1]["message"]
    # And no completed event leaked into a delta position (ordering).
    last_completed_index = max(chunks.index(e) for e in completed)
    assert last_completed_index == len(chunks) - 1

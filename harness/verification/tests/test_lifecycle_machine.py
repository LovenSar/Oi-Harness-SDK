"""Guard the run lifecycle state machine in ``oi_core.contracts``.

The tests pin five properties of ``LifecycleState`` and ``_LIFECYCLE_EDGES``:
transition-table completeness, reachability from ``QUEUED``, transition
determinism, termination, and absence of deadlocks.  They also check that the
graph contains a cycle without terminal states, that ``Lifecycle.arrive``
follows legal paths, and that every ``RunStatus`` maps to a canonical
subtask outcome.
"""
from __future__ import annotations

from collections.abc import Iterator

import pytest

from oi_core.contracts import (
    Lifecycle,
    LifecycleState,
    ProtocolError,
    RunStatus,
    _LIFECYCLE_EDGES,
)
from oi_core.tasks.protocol import CANONICAL_OUTCOMES, outcome_for_run_status


_TERMINALS = frozenset({
    LifecycleState.COMPLETED,
    LifecycleState.FAILED,
    LifecycleState.CANCELLED,
})


def _reachable_from(start: LifecycleState) -> set[LifecycleState]:
    seen = {start}
    stack = [start]
    while stack:
        for nxt in _LIFECYCLE_EDGES[stack.pop()]:
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return seen


def _shortest_path(
    start: LifecycleState, target: LifecycleState
) -> list[LifecycleState] | None:
    if start == target:
        return [start]
    parent: dict[LifecycleState, LifecycleState | None] = {start: None}
    queue = [start]
    while queue:
        current = queue.pop(0)
        for nxt in _LIFECYCLE_EDGES[current]:
            if nxt in parent:
                continue
            parent[nxt] = current
            if nxt == target:
                path = [nxt]
                cursor: LifecycleState | None = current
                while cursor is not None:
                    path.append(cursor)
                    cursor = parent[cursor]
                return list(reversed(path))
            queue.append(nxt)
    return None


def _lifecycle_at(state: LifecycleState) -> Lifecycle:
    """Build a fresh ``Lifecycle`` in ``state`` by walking a shortest path."""
    path = _shortest_path(LifecycleState.QUEUED, state)
    assert path is not None, f"no path from Queued to {state}"
    life = Lifecycle()
    for step in path[1:]:
        life.transition(step)
    assert life.state is state
    return life


def _dfs_postorder() -> list[LifecycleState]:
    visited: set[LifecycleState] = set()
    order: list[LifecycleState] = []
    for root in LifecycleState:
        if root in visited:
            continue
        visited.add(root)
        stack: list[tuple[LifecycleState, Iterator[LifecycleState]]] = [
            (root, iter(_LIFECYCLE_EDGES[root]))
        ]
        while stack:
            node, children = stack[-1]
            for nxt in children:
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append((nxt, iter(_LIFECYCLE_EDGES[nxt])))
                    break
            else:
                order.append(node)
                stack.pop()
    return order


def _strongly_connected_components() -> list[frozenset[LifecycleState]]:
    order = _dfs_postorder()
    reverse: dict[LifecycleState, set[LifecycleState]] = {
        state: set() for state in LifecycleState
    }
    for state in LifecycleState:
        for nxt in _LIFECYCLE_EDGES[state]:
            reverse[nxt].add(state)
    assigned: set[LifecycleState] = set()
    components: list[frozenset[LifecycleState]] = []
    for root in reversed(order):
        if root in assigned:
            continue
        assigned.add(root)
        component = {root}
        stack = [root]
        while stack:
            for predecessor in reverse[stack.pop()]:
                if predecessor not in assigned:
                    assigned.add(predecessor)
                    component.add(predecessor)
                    stack.append(predecessor)
        components.append(frozenset(component))
    return components


# (a) Completeness: every state has a table entry and every target is a state.
def test_transition_table_covers_every_state() -> None:
    assert len(LifecycleState) == 15
    assert set(_LIFECYCLE_EDGES) == set(LifecycleState)
    for state, targets in _LIFECYCLE_EDGES.items():
        assert targets <= set(LifecycleState), state


# (b) Reachability: BFS from Queued reaches all 15 states.
def test_every_state_is_reachable_from_queued() -> None:
    assert _reachable_from(LifecycleState.QUEUED) == set(LifecycleState)


# (c) Determinism: illegal targets raise and leave the state untouched.
def test_transition_rejects_every_illegal_target() -> None:
    all_states = set(LifecycleState)
    for state in LifecycleState:
        for target in all_states - _LIFECYCLE_EDGES[state]:
            life = _lifecycle_at(state)
            with pytest.raises(ProtocolError):
                life.transition(target)
            assert life.state is state


def test_transition_rejects_non_state_target() -> None:
    life = Lifecycle()
    with pytest.raises(ProtocolError):
        life.transition(LifecycleState.PREPARING.value)  # type: ignore[arg-type]
    assert life.state is LifecycleState.QUEUED


def test_transition_accepts_every_legal_edge_on_fresh_instance() -> None:
    for state in LifecycleState:
        for target in _LIFECYCLE_EDGES[state]:
            life = _lifecycle_at(state)
            life.transition(target)
            assert life.state is target


# (d) Termination: terminal states are exactly the sinks, and every other
# state can reach one.
def test_terminal_states_have_no_outgoing_edges() -> None:
    sinks = {state for state in LifecycleState if not _LIFECYCLE_EDGES[state]}
    assert sinks == set(_TERMINALS)


def test_every_non_terminal_state_reaches_a_terminal_state() -> None:
    for state in set(LifecycleState) - _TERMINALS:
        assert _reachable_from(state) & _TERMINALS, state


# (e) Deadlock: every non-terminal state has at least one outgoing edge.
def test_every_non_terminal_state_has_outgoing_edge() -> None:
    for state in set(LifecycleState) - _TERMINALS:
        assert _LIFECYCLE_EDGES[state], state


# (f) A cycle exists and no terminal state belongs to one.  The exact
# membership of the known 10-state component is deliberately not asserted.
def test_graph_contains_a_cycle_without_terminal_states() -> None:
    cyclic = [
        component
        for component in _strongly_connected_components()
        if len(component) > 1
    ]
    assert cyclic, "expected at least one nontrivial strongly connected component"
    for component in cyclic:
        assert not (component & _TERMINALS), (
            f"terminal state inside a cycle: {sorted(component & _TERMINALS)}"
        )


# (g) Arrive: every state is reachable from Queued, terminal paths advance
# through legal transitions, and unreachable targets raise.
def test_arrive_reaches_every_state_from_queued() -> None:
    for target in LifecycleState:
        life = Lifecycle()
        life.arrive(target)
        assert life.state is target


def test_arrive_terminal_path_advances_through_legal_transitions() -> None:
    for target in _TERMINALS:
        path = _shortest_path(LifecycleState.QUEUED, target)
        assert path is not None, target
        life = Lifecycle()
        for step in path[1:]:
            life.transition(step)
            assert life.state is step
        assert life.state is target


def test_arrive_rejects_unreachable_target_from_terminal_state() -> None:
    for terminal in _TERMINALS:
        life = _lifecycle_at(terminal)
        with pytest.raises(ProtocolError):
            life.arrive(LifecycleState.MODEL_PENDING)
        assert life.state is terminal


# (h) Every RunStatus maps to a canonical outcome.
@pytest.mark.parametrize("status", list(RunStatus), ids=lambda s: s.name)
def test_run_status_maps_to_canonical_outcome(status: RunStatus) -> None:
    outcome = outcome_for_run_status(status)
    assert isinstance(outcome, str)
    assert outcome in CANONICAL_OUTCOMES
    assert outcome_for_run_status(status.value) == outcome


def test_run_status_has_seventeen_distinct_values() -> None:
    assert len(RunStatus) == 17
    assert len(set(RunStatus)) == 17
    assert RunStatus.ABORTED_STREAMING.value == "aborted_streaming"
    assert RunStatus.ABORTED_TOOLS.value == "aborted_tools"

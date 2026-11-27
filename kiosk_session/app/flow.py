"""Staff-facing flow definition: validation and persistence.

A flow is a *directed* step graph.  Every edge is guarded by the confirmed
choice value of the step it leaves, so an edge value must be one of the
declared answer choices of that step.

Each step has exactly one visibility level:

* ``parallel``  – renderable by every medium at once;
* ``private``   – only the medium holding the session's private credential
                  (the unique write focus, which must be private-capable)
                  may see its prompt, choices, progress detail or receipts.
"""
from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .database import db_conn
from .security import now_iso

Visibility = Literal["parallel", "private"]


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str = Field(min_length=1, max_length=200)
    label: str = Field(min_length=1, max_length=200)


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")
    step_id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=2000)
    visibility: Visibility
    # ``choices`` empty marks a terminal step: only the end action is allowed.
    choices: list[Choice] = Field(default_factory=list)
    terminal: bool = False


class Edge(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    # ``from`` is a Python keyword, hence the alias.
    source: str = Field(alias="from", min_length=1)
    on_value: str = Field(min_length=1, max_length=200)
    target: str = Field(min_length=1, max_length=80)


class FlowDef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    flow_id: str = Field(min_length=1, max_length=80)
    start_step_id: str = Field(min_length=1)
    steps: list[Step]
    edges: list[Edge]

    def validate_graph(self) -> None:
        steps = {s.step_id: s for s in self.steps}
        if len(steps) != len(self.steps):
            raise ValueError("duplicate step_id")
        if self.start_step_id not in steps:
            raise ValueError("start_step_id is not a declared step")

        for step in self.steps:
            if step.terminal and step.choices:
                raise ValueError(f"terminal step {step.step_id} cannot have choices")
            if not step.terminal and not step.choices:
                raise ValueError(
                    f"non-terminal step {step.step_id} must declare choices")

        # edge: endpoints exist, guard value matches a declared choice,
        # no two edges share the same guard on one step.
        seen_guards: dict[tuple[str, str], bool] = {}
        for edge in self.edges:
            if edge.source not in steps:
                raise ValueError(f"edge source {edge.source} unknown")
            if edge.target not in steps:
                raise ValueError(f"edge target {edge.target} unknown")
            src = steps[edge.source]
            allowed = {c.value for c in src.choices}
            if edge.on_value not in allowed:
                raise ValueError(
                    f"edge from {edge.source} on {edge.on_value!r} does not "
                    "match a declared choice value")
            if (edge.source, edge.on_value) in seen_guards:
                raise ValueError(
                    f"duplicate edge guard {edge.source}->{edge.on_value}")
            seen_guards[(edge.source, edge.on_value)] = True

        # every choice value must be resolvable (confirmed value drives an edge)
        for step in self.steps:
            for choice in step.choices:
                if (step.step_id, choice.value) not in seen_guards:
                    raise ValueError(
                        f"choice {choice.value!r} on {step.step_id} has no edge")

        # every step must be reachable from the start
        adjacency: dict[str, list[str]] = {sid: [] for sid in steps}
        for edge in self.edges:
            adjacency[edge.source].append(edge.target)
        seen: set[str] = set()
        stack = [self.start_step_id]
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(adjacency[cur])
        unreachable = set(steps) - seen
        if unreachable:
            raise ValueError(f"unreachable steps: {sorted(unreachable)}")

        # terminal steps have no outgoing edges; at least one must exist
        for step in self.steps:
            if step.terminal and adjacency[step.step_id]:
                raise ValueError(f"terminal step {step.step_id} has outgoing edges")
        if not any(s.terminal for s in self.steps):
            raise ValueError("flow has no terminal step")

    def step(self, step_id: str) -> Step:
        return next(s for s in self.steps if s.step_id == step_id)

    def next_step_id(self, step_id: str, value: str) -> str:
        for edge in self.edges:
            if edge.source == step_id and edge.on_value == value:
                return edge.target
        raise KeyError(value)


def save_flow(flow: FlowDef) -> None:
    flow.validate_graph()
    with db_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT OR REPLACE INTO flow(flow_id, definition, created_at) "
            "VALUES (?, ?, ?)",
            (flow.flow_id, flow.model_dump_json(), now_iso()))
        conn.commit()


def load_flow(flow_id: str) -> FlowDef | None:
    with db_conn() as conn:
        row = conn.execute(
            "SELECT definition FROM flow WHERE flow_id = ?", (flow_id,)
        ).fetchone()
    if row is None:
        return None
    return FlowDef.model_validate(json.loads(row["definition"]))

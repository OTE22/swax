"""Workflow DAG definitions, cycle detection, and deterministic topological ordering."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field


class CycleError(ValueError):
    """Raised when the workflow graph contains a cycle."""


@dataclass
class Node:
    id: str
    deps: list[str] = field(default_factory=list)
    retries: int = 0
    timeout: float = 2.0


def topo_order(nodes: dict[str, Node]) -> list[str]:
    """Return a valid deterministic topological order of node IDs; raise ValueError on missing deps or CycleError on cycles."""
    for nid, node in nodes.items():
        for dep in node.deps:
            if dep not in nodes:
                raise ValueError(f"Node {nid!r} depends on unknown node {dep!r}")
            if dep == nid:
                raise CycleError(f"Self-dependency cycle on node {nid!r}")

    indeg: dict[str, int] = {nid: 0 for nid in nodes}
    children: dict[str, list[str]] = {nid: [] for nid in nodes}
    for nid, node in nodes.items():
        seen_deps: set[str] = set()
        for dep in node.deps:
            if dep in seen_deps:
                continue
            seen_deps.add(dep)
            indeg[nid] += 1
            children[dep].append(nid)

    q = deque(sorted(nid for nid, d in indeg.items() if d == 0))
    order: list[str] = []
    while q:
        cur = q.popleft()
        order.append(cur)
        for ch in sorted(children[cur]):
            indeg[ch] -= 1
            if indeg[ch] == 0:
                q.append(ch)

    if len(order) != len(nodes):
        stuck = sorted(nid for nid, d in indeg.items() if d > 0)
        raise CycleError(f"Workflow graph contains a cycle involving: {', '.join(stuck)}")
    return order

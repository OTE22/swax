"""Workflow DAG definitions and dependency ordering."""

from __future__ import annotations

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
    """Return a valid topological order of node IDs."""
    order: list[str] = []

    def visit(nid: str) -> None:
        for dep in nodes[nid].deps:
            visit(dep)
        order.append(nid)

    for nid in nodes:
        visit(nid)
    return order

"""QC-03 (EV5639, EV5640): $subsumes walks upward and a complete walk is
not reported as truncated."""

from __future__ import annotations

from medterm4ds.core.models import CodeRef, CodeRelation
from medterm4ds.services import hierarchy

S = "SNOMEDCT_US"


def _rel(parent: str, child: str) -> CodeRelation:
    return CodeRelation(source=CodeRef(S, parent), target=CodeRef(S, child), relationship="isa")


class _Tree:
    """parent -> children, answered through the one layer query both
    walks use (``get_code_relations``, direction and max_depth=1)."""

    def __init__(self, edges: dict[str, list[str]]):
        self.edges = edges
        self.down_queries = 0

    def relations(self, codes, *, engine, direction, max_depth, include_retired=False):
        assert max_depth == 1
        if direction == "children":
            self.down_queries += 1
            return [_rel(r.code, c) for r in codes for c in self.edges.get(r.code, [])]
        assert direction == "parents"
        # a relation's source is the code asked about, its target the
        # related code (the parent here)
        return [
            _rel(r.code, parent)
            for r in codes
            for parent, kids in self.edges.items() if r.code in kids
        ]


def _patch(monkeypatch, tree):
    monkeypatch.setattr(hierarchy, "get_code_relations", tree.relations)
    return tree


def test_a_walk_that_ends_on_leaves_is_complete(monkeypatch):
    # EV5639-3: two levels, max_depth 2; the leaves at the last level have
    # no children, so nothing lies beyond the cap.
    tree = _patch(monkeypatch, _Tree({"A": ["B"], "B": ["C"]}))
    relations, cap = hierarchy.get_descendants_bfs(CodeRef(S, "A"), engine=None, max_depth=2)
    assert [r.target.code for r in relations] == ["B", "C"]
    assert cap is False
    # one query per level, one to confirm the last level holds leaves
    assert tree.down_queries == 3


def test_a_walk_with_more_beyond_the_cap_still_reports_it(monkeypatch):
    _patch(monkeypatch, _Tree({"A": ["B"], "B": ["C"], "C": ["D"]}))
    _, cap = hierarchy.get_descendants_bfs(CodeRef(S, "A"), engine=None, max_depth=2)
    assert cap is True


def test_subsumes_of_a_top_level_code_does_not_walk_its_subtree(monkeypatch):
    # EV5640-1: 'is B under A' asks whether A is an ancestor of B. The
    # answer comes from walking up from B, however wide the subtree of A is.
    tree = _patch(monkeypatch, _Tree({"A": ["X", "B"], "X": ["X1", "X2"], "X1": ["X3"]}))
    a, b = CodeRef(S, "A"), CodeRef(S, "B")
    assert hierarchy.is_descendant(a, b, engine=None, max_depth=20) is True
    assert hierarchy.is_descendant(b, a, engine=None, max_depth=20) is False
    assert tree.down_queries == 0
    # the depth cap counts the levels between the two codes
    x1 = CodeRef(S, "X1")
    assert hierarchy.is_descendant(a, x1, engine=None, max_depth=1) is False
    assert hierarchy.is_descendant(a, x1, engine=None, max_depth=2) is True


def test_the_upward_answer_matches_the_downward_one(monkeypatch):
    _patch(monkeypatch, _Tree({"A": ["X", "B"], "X": ["X1"]}))
    for above, below in (("A", "X1"), ("A", "B"), ("X", "X1"), ("B", "X1"), ("X1", "A")):
        seed, target = CodeRef(S, above), CodeRef(S, below)
        relations, _ = hierarchy.get_descendants_bfs(seed, engine=None, max_depth=5, stop_at=below)
        assert hierarchy.is_descendant(seed, target, engine=None) is any(
            r.target.code == below for r in relations
        )

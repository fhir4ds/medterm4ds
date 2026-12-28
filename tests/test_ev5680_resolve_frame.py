"""EV5680 (QC-05 resolve, EXPLORER) regression test.

EV5680-1: ``resolve_df([])`` returned an 18-column frame from a hand-kept
column list while ``CodeResolution.to_dict`` writes 19 (``candidates_truncated``
joined the record with EV5647-2). An empty batch and a populated one no
longer shared a schema: pandas concat invented the column, polars raised.
"""

from __future__ import annotations

import pytest

import medterm4ds as mt
from medterm4ds.core.models import CodeRef, CodeResolution


class _OneRowEngine:
    def resolve_codes(self, codes):
        return [
            CodeResolution(
                input=CodeRef("RXNORM", "128793"),
                resolved=CodeRef("RXNORM", "128793"),
                status="historical",
                match_type="historical_exact",
                candidates=(CodeRef("RXNORM", "1"),),
                candidates_truncated=True,
            )
            for code in codes
        ]


def test_the_empty_frame_has_the_record_schema_on_every_backend():
    terms = mt.Terminology(_OneRowEngine())
    record_keys = list(terms.resolve([("RXNORM", "128793")])[0].to_dict())
    assert "candidates_truncated" in record_keys
    for backend in ("pandas", "polars"):
        pytest.importorskip(backend)
        empty = terms.resolve_df([], backend=backend)
        full = terms.resolve_df([("RXNORM", "128793")], backend=backend)
        assert list(empty.columns) == record_keys, backend
        assert list(full.columns) == record_keys, backend


def test_an_empty_and_a_populated_frame_stack():
    pd = pytest.importorskip("pandas")
    terms = mt.Terminology(_OneRowEngine())
    stacked = pd.concat([terms.resolve_df([]), terms.resolve_df([("RXNORM", "128793")])], ignore_index=True)
    assert list(stacked.columns) == list(terms.resolve_df([("RXNORM", "128793")]).columns)
    assert stacked["candidates_truncated"].tolist() == [True]

"""Platform columns that keep the program administrator, the program year, a measure version's start or a line's comments under their
own names link the field they store (dictionary/platform.py SAME_AS)."""

import json
from pathlib import Path

import pytest

from cedars.services.dictionary import service

CATALOG = next((Path(__file__).parent.parent / "data" / "dictionary").glob("recet-*.json"))  # the pinned engine's catalog


@pytest.fixture
def catalog(db):
    return service.load_catalog(None, json.loads(CATALOG.read_text(encoding="utf-8")), platform=True)


def test_look_alike_columns_link_the_field_they_store(catalog):
    same = {f.name: f.same_as for f in catalog.fields.filter(kind="record")}
    for table in ("budgets.FundShiftLine", "refdata.EtrmPermutation", "documents.ResponseRequest"):
        assert same[f"{table}.pa"] == ["PA"]
    assert same["registry.GoalCountingRule.pa"] == ["CreditedPA"]
    for table in ("budgets.FundShiftLine", "claims.ClaimYear", "monthly.YearSetup", "registry.AllocationEntry"):
        assert same[f"{table}.year"] == ["PrgYear"]
    assert same["refdata.EtrmPermutation.start_date"] == ["StartDate"]
    assert same["monthly.ReportLine.comments"] == ["Comments"]
    assert same["snapshots.Snapshot.year"] == []  # a claim or report year, not one field

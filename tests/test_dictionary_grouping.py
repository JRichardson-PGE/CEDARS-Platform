"""The dictionary list folds output families and bookkeeping columns into one row each, and a field's page has a Used in table that
opens with the base definition."""

import json
import re
from pathlib import Path

import pytest

from cedars.services.dictionary import places, service
from cedars.services.dictionary.models import Field

CATALOG = sorted((Path(__file__).parent.parent / "data" / "dictionary").glob("recet-*.json"))[-1]


@pytest.fixture
def catalog(db):
    return service.load_catalog(None, json.loads(CATALOG.read_text(encoding="utf-8")), platform=True)


def test_outputs_with_one_definition_are_one_family_row(client, catalog):
    page = client.get("/dictionary/", {"kind": "output"}).content.decode()
    outputs = catalog.fields.filter(kind=Field.Kind.OUTPUT, state=Field.State.ACTIVE).count()
    shown, rows = map(int, re.search(r"<p>(\d+) fields, in (\d+) rows", page).groups())
    assert shown == outputs and rows < outputs
    # a family's row names its first member and opens to every member, each linked to its own page
    family = re.search(r"<summary>(\w+) and (\d+) more<span class=\"sr-only\">: a family", page)
    assert family
    members = Field.objects.filter(version=catalog, name=family.group(1)).get()
    same = catalog.fields.filter(kind=Field.Kind.OUTPUT, group=members.group, definition=members.definition)
    assert same.count() == int(family.group(2)) + 1
    for f in same:
        assert f'href="/dictionary/fields/{f.name}/"' in page


def test_bookkeeping_columns_are_one_row_each(client, catalog, signed_in, cpuc_admin):
    signed_in(cpuc_admin)
    page = client.get("/dictionary/", {"view": "columns"}).content.decode()
    shown, rows = map(int, re.search(r"<p>(\d+) columns, in (\d+) rows", page).groups())
    assert shown == catalog.fields.filter(kind=Field.Kind.RECORD, state=Field.State.ACTIVE).count() and rows < shown
    page = client.get("/dictionary/", {"view": "columns", "q": "created_at"}).content.decode()
    assert "<summary><code>created_at</code>" in page and places.BOOKKEEPING["created_at"] in page
    created = catalog.fields.filter(kind=Field.Kind.RECORD, name__endswith=".created_at", same_as=[])
    assert f"Common to {created.count()} tables" in page
    # one table chosen: its own columns, each with its own wording
    table = created.first().group
    one = client.get("/dictionary/", {"view": "columns", "group": table}).content.decode()
    assert f'href="/dictionary/fields/{created.first().name}/"' in one and "<summary><code>created_at</code>" not in one


def test_the_used_in_table_opens_with_the_base_definition(client, catalog):
    f = catalog.fields.get(name="PrgID")
    rows = places.used_in(catalog, f)
    assert rows[0].base and rows[0].definition == f.definition
    assert rows[1].place == "Calculation run, Measure" and rows[1].definition == ""  # the base definition applies as it is
    claims = [r for r in rows if r.place.startswith("Quarterly claims")]
    assert claims and all("Worded differently" in r.notes for r in claims if r.definition)
    page = client.get("/dictionary/fields/PrgID/").content.decode()
    table = page[page.index('id="used-in"') :]
    assert table.index("Base definition (this dictionary)") < table.index("Calculation run, Measure")
    assert "Same as the base definition" in table and "Worded differently" in table


def test_a_type_that_differs_is_said_in_words(catalog):
    rows = places.used_in(catalog, catalog.fields.get(name="ClaimYearQuarter"))
    text = [r for r in rows if r.data_type == "text"]
    assert text and all(any(n.startswith("Type differs: text here") for n in r.notes) for r in text)

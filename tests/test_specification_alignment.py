"""specification_align_dictionary: a draft of each filing specification that takes the data dictionary's definitions and one type for
the period fields (specifications/alignment.py)."""

import json
from pathlib import Path

import pytest
from django.core.management import call_command

from cedars.services.dictionary import service as dictionary
from cedars.services.specifications import alignment, editor
from cedars.services.specifications import service as specifications
from cedars.services.specifications.models import SpecificationVersion

pytestmark = pytest.mark.django_db
CATALOG = next((Path(__file__).parent.parent / "data" / "dictionary").glob("recet-*.json"))


@pytest.fixture
def catalog(db):
    return dictionary.load_catalog(None, json.loads(CATALOG.read_text(encoding="utf-8")))


def field(v, table, name):
    return v.tables.get(name=table).fields.get(name=name)


def test_a_draft_takes_the_dictionarys_definitions_and_one_period_type(catalog, cpuc_admin):
    published = specifications.current(specifications.get("claims"))
    before = field(published, "Measure", "EUL_Yrs").definition
    draft, plan = alignment.align(cpuc_admin, "claims", "Dictionary alignment", "One definition per field")
    assert draft.status == SpecificationVersion.Status.DRAFT and plan.changes
    eul = field(draft, "Measure", "EUL_Yrs")
    assert eul.definition == " ".join(dictionary.resolve("EUL_Yrs").definition.split()) != before
    assert field(draft, "Measure", "ClaimYearQuarter").type == "year_quarter"  # a locked period field may take its period's type
    pc = field(draft, "ProgramCost", "PrgYear")
    assert pc.type == "integer" and "ClaimYearQuarter" not in pc.guidance and "primary key is PrgID and PrgYear" in pc.guidance
    assert "primary key" in field(draft, "Participant", "PrgID").guidance  # the role in its table stays, as guidance
    assert field(draft, "PII_Contact", "ContactName").definition == "The contact's full name."
    total = field(draft, "Claim", "TotalFirstYearGrosskWh")
    assert total.unit == "kWh" and "FirstYearGrossKWh" in total.guidance
    assert field(published, "Measure", "EUL_Yrs").definition == before  # the published version never changes
    with pytest.raises(editor.EditError, match="already has"):
        alignment.align(cpuc_admin, "claims", "Again", "Twice")


def test_other_locked_fields_still_keep_their_type(catalog, cpuc_admin):
    v = editor.start_draft(cpuc_admin, specifications.current(specifications.get("claims")), "Claims 2029", "Locks")
    with pytest.raises(editor.EditError, match="its type stays"):
        editor.change_field(cpuc_admin, field(v, "Measure", "ClaimYearQuarter"), type="date")


def test_the_command_lists_or_opens_drafts(catalog, cpuc_admin, capsys):
    call_command("specification_align_dictionary", "--dry-run", "budget_filing")
    out = capsys.readouterr().out
    assert "ProgramCost.PrgYear: definition, guidance, type" in out or "ProgramCost.PrgYear:" in out
    assert not SpecificationVersion.objects.filter(status="draft").exists()
    call_command("specification_align_dictionary", "--actor", cpuc_admin.email, "budget_filing")
    assert "draft Data dictionary alignment opened" in capsys.readouterr().out
    assert specifications.get("budget_filing").versions.filter(status="draft").exists()

"""Bring a filing specification in line with the data dictionary, as a new draft for the CPUC to review and publish.

The data dictionary holds one definition per field. Specification versions made earlier copied wording from older CEDARS documents, so
the same field can read differently from one table or specification to the next, and the period fields had different types (PrgYear
text in one specification and a whole number in another; ClaimYearQuarter checked as a year and quarter in one, plain text in another).
`align` opens a draft of a specification's current version (through the editor, so every change is audited and its rules follow it)
and, in it:

- gives every field the engine defines the dictionary's definition; a sentence of the old wording that says the field's role in its
  table (its key, what it must match) is kept as guidance, or replaced by the table note in dictionary_alignment.yaml;
- gives PrgYear and ClaimYearQuarter the same type everywhere (`types`);
- sets the definitions, units and guidance dictionary_alignment.yaml gives for filed fields (the PII fields' definitions, the units of
  the amounts a PA reports, and which calculated field each reported total corresponds to).

Nothing is published: the draft waits on the specification's pages for a CPUC administrator to review it and publish it with the date
it takes effect. A specification that already has a draft is left alone."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import yaml

from . import editor, service
from .models import SpecificationVersion

DATA = Path(__file__).parent / "dictionary_alignment.yaml"
ROLE = re.compile(r"primary key|must match|joins? to|part of the .* key", re.I)


@cache
def settings() -> dict:
    return yaml.safe_load(DATA.read_text(encoding="utf-8"))


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text or "") if s.strip()]


@dataclass
class Plan:
    """The changes `align` makes in one specification: (table, field, {attribute: (before, after)})."""

    code: str
    changes: list[tuple[str, str, dict]] = field(default_factory=list)


def _dictionary():
    from cedars.services.dictionary import service as dictionary
    from cedars.services.dictionary.models import Field

    v = dictionary.current()
    if v is None:
        return {}
    return {f.name.lower(): f for f in Field.objects.filter(version=v, kind__in=[Field.Kind.INPUT, Field.Kind.OUTPUT])}


def plan(version: SpecificationVersion) -> Plan:
    """What aligning the version would change, field by field."""
    conf = settings()
    engine = _dictionary()
    out = Plan(version.specification.code)
    for table in version.tables.prefetch_related("fields").order_by("position"):
        notes = (conf.get("table_notes") or {}).get(table.name, {})
        given = (conf.get("fields") or {}).get(table.name, {})
        for f in table.fields.all():
            want: dict = {}
            entry = engine.get(f.name.lower())
            if entry is not None and entry.definition:
                definition = " ".join(entry.definition.split())
                note = notes.get(f.name)
                if note is None:
                    role = [s for s in _sentences(f.definition) if ROLE.search(s) and s not in definition]
                    note = " ".join(role)
                guidance = f.guidance
                if note and note not in (guidance or ""):
                    guidance = f"{note} {guidance}".strip()
                want.update(definition=definition, guidance=guidance)
            kind = (conf.get("types") or {}).get(f.name)
            if kind:
                want["type"] = kind
            want.update(given.get(f.name) or {})
            diff = {k: (getattr(f, k), v) for k, v in want.items() if (getattr(f, k) or "") != (v or "")}
            if diff:
                out.changes.append((table.name, f.name, diff))
    return out


def align(actor, code: str, name: str, reason: str) -> tuple[SpecificationVersion | None, Plan]:
    """A new draft of the specification's current version with the changes `plan` lists, or (None, the plan) when it would change
    nothing. Raises editor.EditError when the specification already has a draft."""
    spec = service.get(code)
    if spec is None:
        raise editor.EditError(f"There is no specification {code}.")
    current = service.current(spec)
    if current is None:
        raise editor.EditError(f"{spec.name} has no published version to start from.")
    wanted = plan(current)
    if not wanted.changes:
        return None, wanted
    draft = editor.start_draft(actor, current, name, reason)
    fields = {(t.name, f.name): f for t in draft.tables.prefetch_related("fields") for f in t.fields.all()}
    for table, fname, diff in wanted.changes:
        editor.change_field(actor, fields[(table, fname)], reason=reason, **{k: after for k, (_, after) in diff.items()})
    return draft, wanted

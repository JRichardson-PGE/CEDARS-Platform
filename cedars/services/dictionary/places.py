"""Where each field is used, and who sees the platform's own columns.

The data dictionary lists a field once, with every place it is used: the calculation tables that take it (its upload usages), the
calculation results for an output, and each filing specification table that has it (in the specification's current version, under its
name or one of its other accepted names). The platform's own columns (kind "record") are a second list, shown only to CPUC staff and
system administrators: people who file or read data need the fields, not the database's columns."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from cedars.services.accounts import service as access

from .models import Alias, Field, Usage

RESULTS = "Calculation run, results"
REQUIREMENT = {"required": "Required", "optional": "Optional", "system": "Filled in by the platform"}


def sees_columns(user) -> bool:
    """Whether the person sees the platform's own columns (the Platform columns tab, their field pages, their rows in the catalog
    download and in site search): CPUC staff and CPUC system administrators."""
    return access.is_cpuc_staff(user)


def calculation_place(module: str, table: str) -> str:
    return f"Calculation run, {table}" if module == "calculations" else f"{module.capitalize()}, {table}"


def _spec_hits(version):
    """Each specification table field that is a dictionary field: (the field's name, the place, the specification's field, the name it
    has there when that is one of the field's other names)."""
    from . import filed

    names: dict[str, str] = {}
    for name in Field.objects.filter(version=version).exclude(kind=Field.Kind.RECORD).values_list("name", flat=True):
        names[name.lower()] = name
    for alias, name in (
        Alias.objects.filter(field__version=version).exclude(field__kind=Field.Kind.RECORD).values_list("name", "field__name")
    ):
        names.setdefault(alias.lower(), name)
    for doc in filed.documents():
        spec = doc.get("specification", {})
        spec_name = spec.get("name") or spec.get("code", "")
        for table in doc.get("tables", []):
            for f in table.get("fields", []):
                for candidate in [f["name"], *(f.get("other_names") or [])]:
                    name = names.get(candidate.lower())
                    if name:
                        yield name, f"{spec_name}, {table['name']}", f, (f["name"] if f["name"].lower() != name.lower() else "")
                        break


def places(version) -> dict[str, list[str]]:
    """Each field's places (by its name), in order: the calculation's tables and results, then the specification tables."""
    out: dict[str, list[str]] = defaultdict(list)
    for name, module, table in (
        Usage.objects.filter(field__version=version).order_by("module", "table").values_list("field__name", "module", "table")
    ):
        place = calculation_place(module, table)
        if place not in out[name]:
            out[name].append(place)
    for name in Field.objects.filter(version=version, kind=Field.Kind.OUTPUT).values_list("name", flat=True):
        out[name].append(RESULTS)
    for name, place, _f, _as in _spec_hits(version):
        if place not in out[name]:
            out[name].append(place)
    return dict(out)


@dataclass
class Place:
    """One row of a field page's Used in table: where, the type and definition there, and how they differ from the base definition."""

    place: str
    data_type: str
    unit: str = ""
    definition: str = ""  # blank: the base definition applies as it is
    base: bool = False
    notes: list[str] = field(default_factory=list)


def _words(text) -> str:
    from .platform import us

    return " ".join(us(" ".join(str(text or "").split())).lower().rstrip(".").split())


def used_in(version, f: Field) -> list[Place]:
    """A field's Used in table: its base definition (the dictionary's own) first, then each place it is used, with what differs there
    said in words (worded differently, a different type or unit, another name, no definition there)."""
    from .filed import TYPES

    rows = [Place("Base definition (this dictionary)", f.data_type, f.unit, f.definition, base=True)]
    for u in f.usages.all():
        place = calculation_place(u.module, u.table)
        if any(r.place == place for r in rows):
            continue
        rows.append(Place(place, f.data_type, f.unit, notes=["Required" if u.required else "Optional"]))
    if f.kind == Field.Kind.OUTPUT:
        rows.append(Place(RESULTS, f.data_type, f.unit, notes=["Calculated"]))
    base_words = _words(f.definition)
    for name, place, sf, named in _spec_hits(version):
        if name != f.name or any(r.place == place for r in rows):
            continue
        data_type = TYPES.get(sf.get("type") or "text", sf.get("type") or "text")
        notes = []
        if named:
            notes.append(f"Named {named} here")
        if sf.get("requirement"):
            notes.append(REQUIREMENT.get(sf["requirement"], str(sf["requirement"]).capitalize()))
        if data_type != f.data_type:
            if {data_type, f.data_type} == {"integer", "number"}:
                notes.append("Whole numbers here" if data_type == "integer" else "Any number here")
            else:
                notes.append(f"Type differs: {data_type} here, {f.data_type} in the base definition")
        unit = sf.get("unit") or ""
        if unit and f.unit and unit.lower() != f.unit.lower():
            notes.append(f"Unit differs: {unit} here")
        text = " ".join(str(sf.get("definition") or "").split())
        if not text:
            notes.append("No definition here: the base definition applies")
        elif base_words in (_words(text), _words(f"{text} {sf.get('guidance') or ''}")):
            text = ""
        else:
            notes.append("Worded differently")
        if sf.get("guidance"):
            notes.append("Guidance: " + " ".join(str(sf["guidance"]).split()))
        rows.append(Place(place, data_type, unit or f.unit, text, notes=notes))
    return rows


def all_places(by_field: dict[str, list[str]]) -> list[str]:
    """Every place, for the Used in filter: the calculation's first, then the specifications' tables, each by name."""
    seen = {p for ps in by_field.values() for p in ps}
    return sorted(seen, key=lambda p: (not p.startswith("Calculation run"), p.lower()))


# The bookkeeping columns many platform tables have, listed once each on the Platform columns tab with one shared definition (each
# table's own wording stays on that column's page). Only columns that store no field (no "Same as") are folded together.
BOOKKEEPING = {
    "id": "The record's permanent identifier.",
    "created_at": "When the record was created.",
    "created_by": "The person who created the record: a user account.",
    "updated_at": "When the record was last changed.",
    "updated_by": "The person who last changed the record: a user account.",
    "reason": "Why the record was made or changed, in the words of the person who did it.",
    "note": "A note from the person who made the record.",
    "notes": "Notes from the person who made the record.",
    "position": "Its place in the order its parent shows its parts in.",
    "sha256": "The SHA-256 hash of the file's bytes, which identifies its exact content.",
    "size": "The file's size, in bytes.",
    "published_at": "When it was published.",
    "published_by": "The person who published it: a user account.",
    "withdrawn_at": "When it was withdrawn (blank: not withdrawn).",
    "withdrawn_by": "The person who withdrew it: a user account.",
    "withdrawn_reason": "Why it was withdrawn.",
    "requested_at": "When it was requested.",
    "requested_by": "The person who asked for it: a user account.",
    "decided_at": "When it was decided.",
    "decided_by": "The person who decided it: a user account.",
    "version": "The version the record belongs to, or the record's own version number.",
    "number": "Its number, counted up within what it belongs to.",
    "status": "Where the record stands in its workflow (each table has its own values, listed on that column's page).",
    "label": "Its label, as shown on its pages.",
    "title": "Its title, as shown on its pages.",
    "key": "Its stable key, used in links and by the code.",
    "owner": "Who it belongs to.",
    "description": "What it is, in words.",
    "summary": "A short summary of it.",
    "organisation": "The organization it belongs to.",
    "author": "The person who wrote it: a user account.",
    "author_name": "The name of the person who wrote it, as shown at the time.",
}


@dataclass
class Grouped:
    """A row of the dictionary list that stands for several fields or columns: an output family (outputs with one definition) or a
    bookkeeping column many tables have. `members` are the Field rows, each with its own page."""

    name: str
    kind: str
    group: str
    definition: str
    data_type: str
    unit: str = ""
    members: list = field(default_factory=list)
    places: list = field(default_factory=list)
    former: list = field(default_factory=list)
    same_as: list = field(default_factory=list)
    state: str = Field.State.ACTIVE
    retired_from = None
    family: bool = False
    common: bool = False

    def get_kind_display(self):
        return Field.Kind(self.kind).label


def _in_use(f) -> bool:
    return f.state == Field.State.ACTIVE


def output_families(rows: list) -> list:
    """The list with each output family as one row: outputs in use, in one group, with one (non-blank) definition, two or more."""
    families: dict[tuple, list] = defaultdict(list)
    for f in rows:
        if f.kind == Field.Kind.OUTPUT and _in_use(f) and f.definition.strip():
            families[(f.group, " ".join(f.definition.split()))].append(f)
    out, done = [], set()
    for f in rows:
        key = (f.group, " ".join(f.definition.split()))
        members = families.get(key) if f.kind == Field.Kind.OUTPUT else None
        if not members or len(members) < 2 or f not in members:
            out.append(f)
            continue
        if key in done:
            continue
        done.add(key)
        members = sorted(members, key=lambda m: m.name.lower())
        places = []
        for m in members:
            places += [p for p in m.places if p not in places]
        units = {m.unit for m in members}
        out.append(
            Grouped(
                name=members[0].name,
                kind=Field.Kind.OUTPUT,
                group=f.group,
                definition=f.definition,
                data_type=members[0].data_type,
                unit=units.pop() if len(units) == 1 else "",
                members=members,
                places=places,
                former=[n for m in members for n in m.former],
                family=True,
            )
        )
    return out


def bookkeeping_columns(rows: list) -> list:
    """The Platform columns list with each bookkeeping column (BOOKKEEPING) that two or more tables have as one row, its tables listed
    under it. Columns that store a field (a "Same as") and retired ones stay rows of their own."""
    common: dict[str, list] = defaultdict(list)
    for f in rows:
        column = f.name.rsplit(".", 1)[-1]
        if column in BOOKKEEPING and not f.same_as and _in_use(f):
            common[column].append(f)
    out, done = [], set()
    for f in rows:
        column = f.name.rsplit(".", 1)[-1]
        members = common.get(column) if column in BOOKKEEPING else None
        if not members or len(members) < 2 or f not in members:
            out.append(f)
            continue
        if column in done:
            continue
        done.add(column)
        types = defaultdict(int)
        for m in members:
            types[m.data_type] += 1
        out.append(
            Grouped(
                name=column,
                kind=Field.Kind.RECORD,
                group=f"Common to {len(members)} tables",
                definition=BOOKKEEPING[column],
                data_type=max(types, key=types.get),
                members=sorted(members, key=lambda m: m.name.lower()),
                common=True,
            )
        )
    return out

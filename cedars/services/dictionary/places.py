"""Where each field is used, and who sees the platform's own columns.

The data dictionary lists a field once, with every place it is used: the calculation tables that take it (its upload usages), the
calculation results for an output, and each filing specification table that has it (in the specification's current version, under its
name or one of its other accepted names). The platform's own columns (kind "record") are a second list, shown only to CPUC staff and
system administrators: people who file or read data need the fields, not the database's columns."""

from __future__ import annotations

from collections import defaultdict

from cedars.services.accounts import service as access

from .models import Alias, Field, Usage

RESULTS = "Calculation run, results"


def sees_columns(user) -> bool:
    """Whether the person sees the platform's own columns (the Platform columns tab, their field pages, their rows in the catalog
    download and in site search): CPUC staff and CPUC system administrators."""
    return access.is_cpuc_staff(user)


def calculation_place(module: str, table: str) -> str:
    return f"Calculation run, {table}" if module == "calculations" else f"{module.capitalize()}, {table}"


def places(version) -> dict[str, list[str]]:
    """Each field's places (by its name), in order: the calculation's tables and results, then the specification tables."""
    from . import filed

    out: dict[str, list[str]] = defaultdict(list)
    names: dict[str, str] = {}
    for name, module, table in (
        Usage.objects.filter(field__version=version).order_by("module", "table").values_list("field__name", "module", "table")
    ):
        place = calculation_place(module, table)
        if place not in out[name]:
            out[name].append(place)
    for name, kind in Field.objects.filter(version=version).exclude(kind=Field.Kind.RECORD).values_list("name", "kind"):
        names[name.lower()] = name
        if kind == Field.Kind.OUTPUT:
            out[name].append(RESULTS)
    for alias, name in (
        Alias.objects.filter(field__version=version).exclude(field__kind=Field.Kind.RECORD).values_list("name", "field__name")
    ):
        names.setdefault(alias.lower(), name)
    for doc in filed.documents():
        spec = doc.get("specification", {})
        spec_name = spec.get("name") or spec.get("code", "")
        for table in doc.get("tables", []):
            for f in table.get("fields", []):
                name = None
                for candidate in [f["name"], *(f.get("other_names") or [])]:
                    name = names.get(candidate.lower())
                    if name:
                        break
                place = f"{spec_name}, {table['name']}"
                if name and place not in out[name]:
                    out[name].append(place)
    return dict(out)


def all_places(by_field: dict[str, list[str]]) -> list[str]:
    """Every place, for the Used in filter: the calculation's first, then the specifications' tables, each by name."""
    seen = {p for ps in by_field.values() for p in ps}
    return sorted(seen, key=lambda p: (not p.startswith("Calculation run"), p.lower()))

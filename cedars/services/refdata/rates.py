"""Retail rate sets: each utility that sells energy keeps one set of retail rates per ACC (PG&E 2026 ACC, SCE 2026 ACC ...), as versions.

A version holds the engine's four rate tables for its utility and ACC: electric rates ($/kWh) and gas rates ($/therm) by schedule and year,
and the mappings from a measure's target sector to its schedule. The utility's people with "Retail rates: manage" upload a version as a
draft; the upload is read by the engine's own reader (recet.overrides.load_rates) and checked here; someone with "Retail rates: publish"
publishes it, with an optional day it comes into force. A published version never changes (a database trigger refuses it); CPUC system
administrators can withdraw one, with a reason, and runs then use the version before it. Runs use the published version in force for each
utility and the run's ACC and record which one (`in_force`, `for_run`).

SCE sells no gas and SCG no electricity: the engine prices an SCG measure's electric bill on SCE's rates and an SCE measure's gas bill on
SCG's (Jake, 2026-12-13), so SCE's set holds no gas rates and SCG's no electric rates (`NOT_KEPT`); their mappings may still be given.

Version 1 of each set is the engine's own (CET's) rates for that ACC, loaded by `load_engine_rates` (the load_engine_rates command)."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
from datetime import date
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from cedars.services import audit
from cedars.services.accounts import permissions as perms
from cedars.services.accounts import service as access
from cedars.services.accounts.models import Organisation
from cedars.services.accounts.service import AccessDenied

from .models import RateSet, RateSetVersion

Status = RateSetVersion.Status
UTILITIES = perms.RATE_UTILITIES
# table -> (its sheet in the workbook a version downloads as, its columns after ACC and PA, words)
TABLES = {
    "electric_rates": ("ElectricRates", ["Schedule", "Year", "RateE"], "electric rates"),
    "gas_rates": ("GasRates", ["Schedule", "Year", "RateG"], "gas rates"),
    "electric_mapping": ("ElectricMapping", ["TargetSector", "Schedule"], "electric mapping"),
    "gas_mapping": ("GasMapping", ["GasSector", "Schedule"], "gas mapping"),
}
# the fuel a utility does not sell: its bills in that fuel are priced on the other utility's rates (the engine's stand-ins)
NOT_KEPT = {"SCE": ("gas_rates", "SCG"), "SCG": ("electric_rates", "SCE")}
LARGE_CHANGE = 0.20  # a rate that moves more than this from the version in force is a warning


class RateError(ValueError):
    """An upload that cannot become a version: the message says why; `checks` lists the checks when they ran."""

    def __init__(self, message: str, checks: list[dict] | None = None):
        super().__init__(message)
        self.checks = checks or []


# --- who may do what


def utilities():
    """The organizations that keep rate sets, in code order (an inactive one is left out)."""
    return Organisation.objects.filter(code__in=UTILITIES, active=True).order_by("code")


def acc_years() -> list[int]:
    """The ACCs a rate set can be for: the engine's built-in ACCs and any ACC a set already exists for, newest first."""
    years = set(RateSet.objects.values_list("acc_year", flat=True))
    try:
        from recet import versions

        years |= {int(v.acc) for v in versions.BUILTIN.values()}
    except ImportError:  # the engine is not installed: only the sets already kept
        pass
    return sorted(years, reverse=True)


def can_manage(actor, organisation) -> bool:
    return actor is None or bool(
        actor.is_authenticated and organisation.code in UTILITIES and access.has_permission(actor, organisation, perms.RATES_MANAGE)
    )


def can_publish(actor, organisation) -> bool:
    return actor is None or bool(
        actor.is_authenticated and organisation.code in UTILITIES and access.has_permission(actor, organisation, perms.RATES_PUBLISH)
    )


def can_withdraw(actor) -> bool:
    return actor is None or bool(actor.is_authenticated and access.is_system_admin(actor))


def sees_drafts(actor, organisation) -> bool:
    """A utility's drafts are its own people's (those who may manage or publish its rates)."""
    return can_manage(actor, organisation) or can_publish(actor, organisation)


# --- reading an upload


def _frames_from_engine(data: bytes, name: str):
    """The engine's reader (recet.overrides.load_rates) over the uploaded bytes: ({table: frame with ACC, PA ...}, notes)."""
    try:
        from recet import overrides
    except ImportError as e:  # pragma: no cover - the engine ships with the platform
        raise RateError("The calculation engine is not installed on this server, so rate files cannot be read.") from e
    suffix = Path(name or "rates.xlsx").suffix.lower() or ".xlsx"
    with tempfile.TemporaryDirectory() as d:
        f = Path(d) / f"rates{suffix}"
        f.write_bytes(data)
        try:
            return overrides.load_rates(f)
        except overrides.OverrideError as e:
            raise RateError(str(e)) from e
        except (ValueError, KeyError, OSError) as e:
            raise RateError(f"The file could not be read: {e}") from e


def _rows(df, columns: list[str]) -> list[list]:
    out = []
    for r in df[columns].itertuples(index=False):
        out.append([(int(v) if c == "Year" else float(v) if c in ("RateE", "RateG") else str(v)) for c, v in zip(columns, r, strict=True)])
    return sorted(out, key=lambda r: [str(x) if not isinstance(x, (int, float)) else f"{x:020.6f}" for x in r])


def tables_hash(tables: dict) -> str:
    return hashlib.sha256(json.dumps(tables, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def read_upload(rate_set: RateSet, data: bytes, name: str) -> tuple[dict, list[dict]]:
    """The upload as a version's tables ({table: {columns, rows}}), and the checks (each {result: passed|warning|stops, name, found}).
    Rows for other utilities or ACCs stop it; a table the file leaves out is kept from the version in force."""
    max_mb = settings.RETAIL_RATES_MAX_MB  # on the Limits page (/limits/)
    if len(data) > max_mb * 1024 * 1024:
        raise RateError(
            f"That file is over {max_mb} MB, the limit for a rates file; a utility's rates for one ACC are a few thousand rows."
        )
    frames, notes = _frames_from_engine(data, name)
    org, acc = rate_set.organization.code, rate_set.acc_year
    checks: list[dict] = []
    tables: dict = {}
    for key, df in frames.items():
        words = TABLES[key][2]
        df = df.copy()
        df["ACC"] = df["ACC"].fillna(acc).astype(int)
        others = sorted(set(df["PA"]) - {org})
        if others:
            checks.append(
                _check("stops", "Utility", f"The {words} have rows for {', '.join(others)}: a {org} set holds only {org}'s rates.")
            )
        wrong_acc = sorted(set(df["ACC"]) - {acc})
        if wrong_acc:
            checks.append(
                _check(
                    "stops", "ACC", f"The {words} have rows for the {', '.join(map(str, wrong_acc))} ACC: this set is for the {acc} ACC."
                )
            )
        if key in NOT_KEPT.get(org, ()):
            of = NOT_KEPT[org][1]
            checks.append(_check("stops", "Fuel", f"{org} keeps no {words}: its measures' bills in that fuel are priced on {of}'s rates."))
        tables[key] = {"columns": TABLES[key][1], "rows": _rows(df[(df["PA"] == org) & (df["ACC"] == acc)], TABLES[key][1])}
    current = in_force(rate_set.organization, acc, include_future=True)
    kept = []
    for key in TABLES:
        if key not in tables and key not in NOT_KEPT.get(org, ()) and current is not None and key in current.tables:
            tables[key] = current.tables[key]
            kept.append(TABLES[key][2])
    if kept:
        checks.append(_check("passed", "Tables kept", f"The file has no {', '.join(kept)}: kept from version {current.number}."))
    for n in notes:
        checks.append(_check("warning", "Reading the file", n))
    checks += _content_checks(org, tables, current)
    return {k: tables[k] for k in TABLES if k in tables}, checks


def _check(result: str, name: str, found: str) -> dict:
    return {"result": result, "name": name, "found": found}


def _series(tables: dict, key: str) -> dict[str, dict[int, float]]:
    """{schedule (upper case): {year: rate}} of a rates table."""
    out: dict[str, dict[int, float]] = {}
    for schedule, year, rate in tables.get(key, {}).get("rows", []):
        out.setdefault(str(schedule).upper(), {})[int(year)] = float(rate)
    return out


def _content_checks(org: str, tables: dict, current: RateSetVersion | None) -> list[dict]:
    checks = []
    for fuel, rates_key, map_key in (("electric", "electric_rates", "electric_mapping"), ("gas", "gas_rates", "gas_mapping")):
        if rates_key in NOT_KEPT.get(org, ()):
            continue
        series = _series(tables, rates_key)
        if not series:
            checks.append(_check("warning", f"Some {fuel} rates", f"No {fuel} rates: {org}'s {fuel} bill impacts will be blank."))
            continue
        gaps = [s for s, by_year in series.items() if sorted(by_year) != list(range(min(by_year), max(by_year) + 1))]
        if gaps:
            checks.append(
                _check("stops", f"Every year of the {fuel} rates", f"Years missing in the middle of {', '.join(sorted(gaps)[:5])}.")
            )
        else:
            first = min(min(y) for y in series.values())
            last = min(max(y) for y in series.values())
            checks.append(
                _check("passed", f"Every year of the {fuel} rates", f"{len(series)} schedules, every year from {first} to at least {last}.")
            )
        mapped = {str(r[1]).upper() for r in tables.get(map_key, {}).get("rows", [])}
        missing = sorted(mapped - set(series))
        if missing:
            checks.append(
                _check(
                    "stops",
                    f"Every mapped {fuel} schedule has rates",
                    f"The {fuel} mapping names {', '.join(missing[:5])}, which have no rates.",
                )
            )
        elif mapped:
            checks.append(_check("passed", f"Every mapped {fuel} schedule has rates", f"{len(mapped)} schedules mapped, each with rates."))
        if current is not None:
            old = _series(current.tables, rates_key)
            moves = []
            for s, by_year in series.items():
                for y, r in by_year.items():
                    o = old.get(s, {}).get(y)
                    if o and abs(r / o - 1) > LARGE_CHANGE:
                        moves.append((abs(r / o - 1), s, y, o, r))
            if moves:
                moves.sort(reverse=True)
                ex = "; ".join(f"{s.title()} {y}: {o:.4f} to {r:.4f} ({(r / o - 1):+.1%})" for _d, s, y, o, r in moves[:3])
                checks.append(
                    _check(
                        "warning",
                        f"Large change in the {fuel} rates",
                        f"{len(moves):,} rates move more than {LARGE_CHANGE:.0%} from version {current.number}, e.g. {ex}. "
                        "A warning only: publishing is still allowed.",
                    )
                )
    return checks


def summarize(tables: dict) -> dict:
    out = {}
    for key, t in tables.items():
        rows = t.get("rows", [])
        s = {"rows": len(rows)}
        if key.endswith("_rates") and rows:
            s |= {"schedules": len({str(r[0]).upper() for r in rows}), "first": min(r[1] for r in rows), "last": max(r[1] for r in rows)}
        out[key] = s
    return out


# --- versions


def set_for(organisation, acc_year: int) -> RateSet:
    if organisation.code not in UTILITIES:
        raise AccessDenied(f"Only the utilities that sell energy ({', '.join(UTILITIES)}) keep retail rates.")
    rate_set, _ = RateSet.objects.get_or_create(organization=organisation, acc_year=int(acc_year))
    return rate_set


@transaction.atomic
def upload(actor, organisation, acc_year: int, data: bytes, name: str, *, reason: str, in_force_from: date | None = None) -> RateSetVersion:
    """A new draft version from an uploaded file. Raises RateError (with the checks) when a check stops it."""
    if not can_manage(actor, organisation):
        raise AccessDenied(f"Uploading {organisation.code}'s retail rates needs {perms.label(perms.RATES_MANAGE)} in {organisation.code}.")
    if not (reason or "").strip():
        raise RateError("Say what this version changes (the reason).")
    rate_set = set_for(organisation, acc_year)
    RateSet.objects.select_for_update().filter(pk=rate_set.pk).first()
    tables, checks = read_upload(rate_set, data, name)
    if any(c["result"] == "stops" for c in checks):
        raise RateError("The file was not saved: a check stops it. Fix the file and upload it again.", checks)
    return _new_version(actor, rate_set, tables, checks, reason=reason, source_name=name, in_force_from=in_force_from)


def _new_version(actor, rate_set, tables, checks, *, reason, source_name, in_force_from=None, status=Status.DRAFT) -> RateSetVersion:
    number = (rate_set.versions.aggregate(n=Max("number"))["n"] or 0) + 1
    v = RateSetVersion.objects.create(
        rate_set=rate_set,
        number=number,
        status=Status.DRAFT,
        tables=tables,
        sha256=tables_hash(tables),
        summary=summarize(tables),
        checks=checks,
        reason=reason.strip()[:500],
        source_name=(source_name or "")[:200],
        in_force_from=in_force_from,
        created_by=actor,
    )
    audit.record(
        "rates.uploaded",
        obj=v,
        after={"sha256": v.sha256, "summary": v.summary, "in_force_from": str(in_force_from or "")},
        reason=v.reason,
        actor=actor,
        organisation=rate_set.organization,
    )
    if status == Status.PUBLISHED:
        v = _publish(actor, v)
    return v


@transaction.atomic
def publish(actor, version: RateSetVersion, *, in_force_from: date | None = None) -> RateSetVersion:
    version = RateSetVersion.objects.select_for_update().select_related("rate_set__organization").get(pk=version.pk)
    org = version.rate_set.organization
    if not can_publish(actor, org):
        raise AccessDenied(f"Publishing {org.code}'s retail rates needs {perms.label(perms.RATES_PUBLISH)} in {org.code}.")
    if version.status != Status.DRAFT:
        raise AccessDenied("Only a draft is published.")
    if in_force_from is not None:
        version.in_force_from = in_force_from
    return _publish(actor, version)


def _publish(actor, version: RateSetVersion) -> RateSetVersion:
    version.status, version.published_by, version.published_at = Status.PUBLISHED, actor, timezone.now()
    version.save()
    audit.record(
        "rates.published",
        obj=version,
        after={"sha256": version.sha256, "in_force_from": str(version.in_force_from or version.published_at.date())},
        actor=actor,
        organisation=version.rate_set.organization,
    )
    return version


@transaction.atomic
def discard(actor, version: RateSetVersion, reason: str) -> None:
    version = RateSetVersion.objects.select_for_update().select_related("rate_set__organization").get(pk=version.pk)
    if not can_manage(actor, version.rate_set.organization):
        raise AccessDenied("Discarding a draft needs the permission to manage the utility's retail rates.")
    if version.status != Status.DRAFT:
        raise AccessDenied("A published version is kept for good; a CPUC system administrator can withdraw it.")
    if not (reason or "").strip():
        raise AccessDenied("Give the reason for discarding the draft.")
    audit.record(
        "rates.discarded",
        obj=version,
        before={"number": version.number, "sha256": version.sha256},
        reason=reason,
        actor=actor,
        organisation=version.rate_set.organization,
    )
    version.delete()


@transaction.atomic
def withdraw(actor, version: RateSetVersion, reason: str) -> RateSetVersion:
    """No new run uses a withdrawn version (the one before it is in force again); runs that used it still name it."""
    version = RateSetVersion.objects.select_for_update().select_related("rate_set__organization").get(pk=version.pk)
    if not can_withdraw(actor):
        raise AccessDenied("Only a CPUC system administrator withdraws a published version.")
    if version.status != Status.PUBLISHED:
        raise AccessDenied("Only a published version is withdrawn (a draft is discarded).")
    if not (reason or "").strip():
        raise AccessDenied("Give the reason for withdrawing it.")
    version.status, version.withdrawn_by, version.withdrawn_at, version.withdrawn_reason = Status.WITHDRAWN, actor, timezone.now(), reason
    version.save()
    audit.record(
        "rates.withdrawn",
        obj=version,
        reason=reason,
        actor=actor,
        organisation=version.rate_set.organization,
        after={"status": "withdrawn"},
    )
    return version


# --- which version is in force


def in_force(organisation, acc_year: int, on: date | None = None, *, include_future: bool = False) -> RateSetVersion | None:
    """The published version of a utility's set for an ACC in force on a day (today): the newest whose in-force day (or publishing day)
    is on or before it. include_future: the newest published, even one not in force yet."""
    on = on or timezone.localdate()
    versions = RateSetVersion.objects.filter(
        rate_set__organization=organisation, rate_set__acc_year=int(acc_year), status=Status.PUBLISHED
    ).select_related("rate_set__organization")
    if not include_future:
        versions = versions.filter(Q(in_force_from__lte=on) | Q(in_force_from__isnull=True, published_at__date__lte=on))
    best = None
    for v in versions:
        start = v.in_force_from or v.published_at.date()
        if best is None or (start, v.number) > (best[0], best[1].number):
            best = (start, v)
    return best[1] if best else None


def starts(version: RateSetVersion) -> date | None:
    """The day a published version comes (or came) into force."""
    if version.status != Status.PUBLISHED:
        return None
    return version.in_force_from or version.published_at.date()


def grid(actor) -> list[dict]:
    """The Retail rates page's table: each utility's row, each ACC's cell (the version in force, a later one, the visitor's own drafts)."""
    years = acc_years()
    today = timezone.localdate()
    rows = []
    sets = {(s.organization_id, s.acc_year): s for s in RateSet.objects.all()}
    for org in utilities():
        own = sees_drafts(actor, org)
        cells = []
        for year in years:
            s = sets.get((org.pk, year))
            cell = {"acc": year, "set": s, "now": None, "later": None, "drafts": []}
            if s is not None:
                cell["now"] = in_force(org, year, today)
                later = in_force(org, year, include_future=True)
                cell["later"] = later if later is not None and later != cell["now"] else None
                if own:
                    cell["drafts"] = list(s.versions.filter(status=Status.DRAFT).order_by("number"))
            cells.append(cell)
        rows.append({"org": org, "cells": cells, "own": own})
    return rows


# --- downloads and comparisons


def workbook(version: RateSetVersion | None, organisation=None, acc_year: int | None = None) -> bytes:
    """The version as a workbook of the four sheets (ACC and PA on every row): what an upload reads back unchanged. Without a version, the
    sheets with their headers only (the template)."""
    import pandas as pd

    org = version.rate_set.organization.code if version else organisation.code
    acc = version.rate_set.acc_year if version else int(acc_year)
    buf = io.BytesIO()
    with pd.ExcelWriter(buf) as xw:
        for key, (sheet, columns, _words) in TABLES.items():
            if key in NOT_KEPT.get(org, ()):
                continue
            rows = (version.tables.get(key) or {}).get("rows", []) if version else []
            df = pd.DataFrame(rows, columns=columns)
            df.insert(0, "PA", org)
            df.insert(0, "ACC", acc)
            df.to_excel(xw, sheet_name=sheet, index=False)
    return buf.getvalue()


def compare(new: RateSetVersion, old: RateSetVersion | None, years: range | None = None) -> list[dict]:
    """Per schedule and fuel, the average change of the rate over the years both versions have (or `years`): [{fuel, schedule, change}]."""
    if old is None:
        return []
    out = []
    for fuel, key in (("Electric", "electric_rates"), ("Gas", "gas_rates")):
        a, b = _series(new.tables, key), _series(old.tables, key)
        for s in sorted(a):
            common = [y for y in a[s] if y in b.get(s, {}) and b[s][y] and (years is None or y in years)]
            if common:
                change = sum(a[s][y] / b[s][y] - 1 for y in common) / len(common)
                out.append({"fuel": fuel, "schedule": s.title(), "change": change, "years": f"{min(common)}-{max(common)}"})
    return out


def previous(version: RateSetVersion) -> RateSetVersion | None:
    """The published version before this one (for a draft: the newest published one)."""
    return (
        version.rate_set.versions.filter(status__in=[Status.PUBLISHED, Status.WITHDRAWN], number__lt=version.number)
        .order_by("-number")
        .first()
    )


# --- version 1 from the engine


@transaction.atomic
def load_engine_rates(acc_years_: list[int] | None = None) -> list[RateSetVersion]:
    """Version 1 of each utility's set for each of the engine's ACCs: the engine's own (CET's) rates for that ACC, published by the system
    (the 2026 ACC's are CET's Version 2028 rates, published with it). A set that already has a version is left alone."""
    from recet import templates, versions
    from recet.pipeline import rate_schedules

    made = []
    for acc in acc_years_ or sorted({int(v.acc) for v in versions.BUILTIN.values()}):
        book = templates.rates_template(str(acc))
        for org in utilities():
            rate_set = set_for(org, acc)
            if rate_set.versions.exists():
                continue
            tables = {}
            for key, (sheet, columns, _w) in TABLES.items():
                if key in NOT_KEPT.get(org.code, ()):
                    continue
                df = book[sheet]
                tables[key] = {"columns": columns, "rows": _rows(df[df["PA"] == org.code], columns)}
            checks = _content_checks(org.code, tables, None)
            cet = next((c for c, a in rate_schedules.RATE_CET_VERSION.items() if a == acc), None)
            note = f"CET's own rates for the {acc} ACC" + (f" (CET Version {cet})" if cet else "") + ", as the engine ships them"
            made.append(_new_version(None, rate_set, tables, checks, reason=note, source_name="engine", status=Status.PUBLISHED))
    return made


# --- what a run uses


def has_drafts(actor) -> bool:
    """Whether the person keeps the rates of a utility that has a draft now (New run then offers its draft rates)."""
    for org in utilities():
        if sees_drafts(actor, org) and RateSetVersion.objects.filter(rate_set__organization=org, status=Status.DRAFT).exists():
            return True
    return False


def for_run(acc_years_, *, organisation=None, drafts: bool = False, on: date | None = None) -> dict[tuple[int, str], RateSetVersion]:
    """{(ACC, utility code): version} for a run on these ACCs: each utility's version in force; with `drafts`, the newest draft of
    `organisation`'s own set instead of its version in force (analysis runs only)."""
    out = {}
    for acc in sorted({int(a) for a in acc_years_}):
        for org in utilities():
            v = None
            if drafts and organisation is not None and org.pk == organisation.pk:
                v = (
                    RateSetVersion.objects.filter(rate_set__organization=org, rate_set__acc_year=acc, status=Status.DRAFT)
                    .order_by("-number")
                    .first()
                )
            v = v or in_force(org, acc, on)
            if v is not None:
                out[(acc, org.code)] = v
    return out


def run_file(chosen: dict[tuple[int, str], RateSetVersion]) -> bytes:
    """One workbook of the chosen versions' tables (ACC and PA on every row), as the engine's `rates_file` reads it."""
    import pandas as pd

    buf = io.BytesIO()
    with pd.ExcelWriter(buf) as xw:
        for key, (sheet, columns, _w) in TABLES.items():
            frames = []
            for (acc, code), v in sorted(chosen.items()):
                rows = (v.tables.get(key) or {}).get("rows", [])
                if rows:
                    df = pd.DataFrame(rows, columns=columns)
                    df.insert(0, "PA", code)
                    df.insert(0, "ACC", acc)
                    frames.append(df)
            if frames:
                pd.concat(frames, ignore_index=True).to_excel(xw, sheet_name=sheet, index=False)
    return buf.getvalue()


def pin(chosen: dict[tuple[int, str], RateSetVersion]) -> list[dict]:
    """What a run records about the rates it used."""
    return [
        {"acc": acc, "utility": code, "version": v.number, "status": v.status, "sha256": v.sha256, "id": v.pk}
        for (acc, code), v in sorted(chosen.items())
    ]

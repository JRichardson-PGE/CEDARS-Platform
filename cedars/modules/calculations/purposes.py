"""Run purposes: the settings a standard run takes (2026 Claims, the 2028-2035 application ...), kept by CPUC system administrators
so a person starting a run picks the purpose and the job file and nothing else.

A purpose sets the settings in FIELDS. Its settings are versioned: a change is a new RunPurposeVersion with a reason (an audit event),
never an edit, and each run records the version it started from. A run that changes any of the purpose's settings is Custom: it records
which ones (`Run.purpose_changes`), and its page says "Custom (from 2026 Claims)". The First Year is not a setting a purpose chooses:
every purpose uses CET's rule, the earliest claim year in the job, so a run that names a First Year is Custom too."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from django.db import transaction
from django.utils import timezone

from cedars.services import audit
from cedars.services.accounts import service as access
from cedars.services.accounts.service import AccessDenied
from cedars.services.refdata.models import PackVersion
from cedars.services.registry.models import AllocationVersion

from .models import EngineRelease, RunPurpose, RunPurposeVersion


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    default: object


# What a purpose sets, with the value a purpose that does not name it takes. "release" "" is the default engine release; "cost_test_set"
# and "allocation_version" are ids (None: the set in force for the job's first program year; the most recent confirmed version).
FIELDS = (
    Field("release", "Engine release", ""),
    Field("calculation", "Calculation", "recet"),
    Field("acc_version", "ACC", "2024"),
    Field("market_effects", "Market effects", 0.0),
    Field("base_year", "First Year", None),
    Field("acc_purpose", "Priced for", ""),
    Field("filing_validation", "CEDARS filing checks", ""),
    Field("filing_year", "Filing year", None),
    Field("cost_test_set", "Cost-test set", None),
    Field("include_societal", "Societal cost test", True),
    Field("allocate_statewide", "Statewide programs", False),
    Field("allocation_version", "Allocation version", None),
)
KEYS = tuple(f.key for f in FIELDS)
LABELS = {f.key: f.label for f in FIELDS}
# Set on the page by the purpose's own form; the First Year and the calculation are fixed (every purpose prices with ReCET's own
# calculation, on the earliest claim year in the job)
FIXED = {"calculation": "recet", "base_year": None}


def can_manage(user) -> bool:
    return access.is_system_admin(user)


def offered(on: date | None = None):
    """The purposes New run offers today (inside their dates), in their order."""
    on = on or timezone.localdate()
    return [
        p
        for p in RunPurpose.objects.prefetch_related("versions").order_by("position", "name")
        if (p.offered_from is None or p.offered_from <= on) and (p.offered_until is None or on <= p.offered_until)
    ]


def full(settings: dict) -> dict:
    """A version's settings with every field (a field it does not name takes its default), the fixed ones as fixed."""
    out = {f.key: (settings or {}).get(f.key, f.default) for f in FIELDS}
    out.update(FIXED)
    return out


def _same(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return bool(a) == bool(b)
    if a in (None, "") and b in (None, ""):
        return True
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def changes(version: RunPurposeVersion, chosen: dict) -> list[str]:
    """The purpose's settings `chosen` gives other values for ({key: value}, only the settings a person or call actually chose): the
    keys, in FIELDS order. Any makes the run Custom."""
    have = full(version.settings)
    return [k for k in KEYS if k in chosen and not _same(chosen[k], have[k])]


def resolve(version: RunPurposeVersion, chosen: dict) -> tuple[dict, list[str]]:
    """Every purpose setting for a run from `version`: the chosen value where one was chosen, else the purpose's; and the keys
    changed (see changes). The engine release, cost-test set and allocation version come back as their objects (None: the default)."""
    have = full(version.settings)
    out = {k: chosen[k] if k in chosen else have[k] for k in KEYS}
    out["release"] = _release(out["release"])
    out["cost_test_set"] = _pack(out["cost_test_set"])
    out["allocation_version"] = _allocation(out["allocation_version"])
    return out, changes(version, chosen)


def _release(value):
    if isinstance(value, EngineRelease):
        return value
    if value in (None, ""):
        return EngineRelease.objects.filter(default=True, active=True).first()
    r = EngineRelease.objects.filter(release=str(value), active=True).first()
    if r is None:
        raise AccessDenied(f"ReCET {value} is not an active engine release.")
    return r


def _pack(value):
    if value in (None, "") or isinstance(value, PackVersion):
        return value or None
    return PackVersion.objects.filter(pk=value, kind=PackVersion.Kind.COST_TESTS).first()


def _allocation(value):
    if value in (None, "") or isinstance(value, AllocationVersion):
        return value or None
    return AllocationVersion.objects.filter(pk=value).first()


def value_words(key: str, value) -> str:
    """A purpose setting's value as words, for pages."""
    from . import service

    if key == "release":
        return f"ReCET {value}" if value else "The default engine release"
    if key == "calculation":
        return service.calculation_label(value)
    if key == "acc_version":
        return f"{value} ACC"
    if key == "market_effects":
        return f"{float(value or 0):.0%}"
    if key == "base_year":
        return str(value) if value else "The earliest claim year in the job"
    if key == "acc_purpose":
        return dict(service.acc_purposes()).get(value or "", value)
    if key == "filing_validation":
        return service.FILING_CHECKS.get(value or "", value)
    if key == "filing_year":
        return str(value) if value else "Each record's claim year"
    if key == "cost_test_set":
        p = _pack(value)
        return f"{p.label} {p.version}".strip() if p else "The set in force for the job's first program year"
    if key == "include_societal":
        return "On" if value else "Off"
    if key == "allocate_statewide":
        return "Allocated to the IOUs" if value else "Not allocated"
    if key == "allocation_version":
        a = _allocation(value)
        return str(a.label) if a else "The newest confirmed factors for the job's program year"
    return "" if value is None else str(value)


def described(version: RunPurposeVersion) -> list[tuple[str, str]]:
    """A version's settings as (label, words), the allocation version only when statewide programs are allocated."""
    have = full(version.settings)
    return [
        (LABELS[k], value_words(k, have[k]))
        for k in KEYS
        if k != "calculation" and not (k == "allocation_version" and not have["allocate_statewide"])
    ]


def check(kind: str, settings: dict) -> dict:
    """A purpose's settings checked: the values each field may take, and the rules a filing purpose keeps. Returns them complete."""
    from . import service

    st = full(settings)
    problems = []
    release = None
    try:
        release = _release(st["release"])
    except AccessDenied as e:
        problems.append(str(e))
    if release is not None and str(st["acc_version"]) not in service.accs_for(release, service.RECET):
        problems.append(f"{release} has no {st['acc_version']} ACC for ReCET's own calculation.")
    if float(st["market_effects"] or 0) not in service.MARKET_EFFECTS:
        problems.append("Market effects are 0% or 5%.")
    if (st["acc_purpose"] or "") not in dict(service.acc_purposes()):
        problems.append(f"{st['acc_purpose']} is not a filing the engine knows.")
    if (st["filing_validation"] or "") not in service.FILING_CHECKS:
        problems.append(f"{st['filing_validation']} are not filing checks.")
    if kind != RunPurpose.Kind.ANALYSIS and st["filing_validation"] not in ("", kind):
        problems.append(
            f"A {RunPurpose.Kind(kind).label.lower()} purpose takes {service.FILING_CHECKS[kind].lower()} or none, not "
            f"{service.FILING_CHECKS[st['filing_validation']].lower()}."
        )
    pack = _pack(st["cost_test_set"])
    if st["cost_test_set"] not in (None, "") and pack is None:
        problems.append("No such cost-test set.")
    if pack is not None and kind != RunPurpose.Kind.ANALYSIS and pack.status != PackVersion.Status.PUBLISHED:
        problems.append(f"{pack.label} {pack.version} is not published: a filing's purpose takes a published cost-test set.")
    alloc = _allocation(st["allocation_version"])
    if st["allocation_version"] not in (None, ""):
        if alloc is None or alloc.status != AllocationVersion.Status.CONFIRMED:
            problems.append("Choose a confirmed allocation version, or the most recent.")
        elif not st["allocate_statewide"]:
            problems.append("An allocation version applies only when statewide programs are allocated.")
    if problems:
        raise AccessDenied(" ".join(problems))
    st["acc_version"] = str(st["acc_version"])
    st["market_effects"] = float(st["market_effects"] or 0)
    st["cost_test_set"] = pack.pk if pack else None
    st["allocation_version"] = alloc.pk if alloc else None
    st["include_societal"] = bool(st["include_societal"])
    st["allocate_statewide"] = bool(st["allocate_statewide"])
    return st


ATTRS = ("name", "kind", "description", "position", "offered_from", "offered_until", "deadline")
LOCKED_ATTRS = ("description", "position", "offered_until")  # what may still change once a purpose is locked


def _pinned(st: dict, deadline) -> dict:
    """A purpose for a filing runs on one engine release: blank (the default release) is pinned to today's default, so a run made
    after the filing is priced as the filing was."""
    if deadline is not None and not st.get("release"):
        default = EngineRelease.objects.filter(default=True).first()
        if default is not None:
            st = {**st, "release": default.release}
    return st


@transaction.atomic
def add_purpose(
    actor,
    *,
    key: str,
    name: str,
    kind: str,
    settings: dict,
    description="",
    position=100,
    offered_from=None,
    offered_until=None,
    deadline=None,
    reason="",
) -> RunPurpose:
    if not can_manage(actor):
        raise AccessDenied("Only a CPUC system administrator adds run purposes.")
    if not (reason or "").strip():
        raise AccessDenied("Say why the purpose is added; it is kept in the audit trail.")
    if RunPurpose.objects.filter(key=key).exists():
        raise AccessDenied(f"A purpose's short name {key} is taken; choose another.")
    if RunPurpose.objects.filter(name__iexact=name.strip()).exists():
        raise AccessDenied(f"There is already a purpose named {name.strip()}.")
    _check_dates(offered_from, offered_until)
    st = _pinned(check(kind, settings), deadline)
    p = RunPurpose.objects.create(
        key=key,
        name=name.strip(),
        kind=kind,
        description=description,
        position=position,
        offered_from=offered_from,
        offered_until=offered_until,
        deadline=deadline,
        created_by=actor,
    )
    v = RunPurposeVersion.objects.create(purpose=p, number=1, settings=st, reason=reason, created_by=actor)
    after = {**audit.snapshot(p, ("key", *ATTRS)), "version": 1, "settings": v.settings}
    audit.record("run_purpose.added", obj=p, after=after, reason=reason, actor=actor)
    return p


@transaction.atomic
def change_purpose(actor, p: RunPurpose, *, settings: dict, reason: str, **attrs) -> RunPurposeVersion | None:
    """Change a purpose: its settings make a new version when they differ from the current one's (None returned when they do not);
    its name, description, order and dates change in place. Both are audited with the reason."""
    if not can_manage(actor):
        raise AccessDenied("Only a CPUC system administrator changes run purposes.")
    if not (reason or "").strip():
        raise AccessDenied("Say why the purpose is changed; it is kept in the audit trail.")
    unknown = set(attrs) - set(ATTRS)
    if unknown:
        raise AccessDenied(f"Not a purpose's details: {', '.join(sorted(unknown))}.")
    name = (attrs.get("name") or p.name).strip()
    if RunPurpose.objects.filter(name__iexact=name).exclude(pk=p.pk).exists():
        raise AccessDenied(f"There is already a purpose named {name}.")
    _check_dates(attrs.get("offered_from", p.offered_from), attrs.get("offered_until", p.offered_until))
    st = _pinned(check(attrs.get("kind", p.kind), settings), attrs.get("deadline", p.deadline))
    if p.locked:
        moved = [k for k, v in attrs.items() if k not in LOCKED_ATTRS and v != getattr(p, k)]
        current = p.current
        if moved or (current is not None and full(current.settings) != st):
            raise AccessDenied(
                f"{p.name} is locked to its filing: its settings, name, kind and filing never change, so a run that uses it again is "
                "priced as the filing was. Add a new purpose for a fix; only its description, order and last day offered change here."
            )
    before = audit.snapshot(p, ATTRS)
    for k, v in attrs.items():
        setattr(p, k, v.strip() if isinstance(v, str) and k == "name" else v)
    p.save()
    after = audit.snapshot(p, ATTRS)
    if after != before:
        audit.record("run_purpose.changed", obj=p, before=before, after=after, reason=reason, actor=actor)
    current = p.current
    if current is not None and full(current.settings) == st:
        return None
    v = RunPurposeVersion.objects.create(
        purpose=p, number=(current.number if current else 0) + 1, settings=st, reason=reason, created_by=actor
    )
    audit.record(
        "run_purpose.new_version",
        obj=p,
        before={"version": current.number, "settings": current.settings} if current else None,
        after={"version": v.number, "settings": v.settings},
        reason=reason,
        actor=actor,
    )
    return v


@transaction.atomic
def lock_purpose(actor, p: RunPurpose, *, reason: str) -> RunPurpose:
    """Lock a purpose before its filing is due (a CPUC system administrator, with a reason). Its release is pinned first when it
    named none (a new version), and its settings never change again."""
    if not can_manage(actor):
        raise AccessDenied("Only a CPUC system administrator locks a run purpose.")
    if not (reason or "").strip():
        raise AccessDenied("Say why the purpose is locked; it is kept in the audit trail.")
    if p.locked:
        raise AccessDenied(f"{p.name} is already locked.")
    current = p.current
    st = _pinned(full(current.settings), p.deadline or True)
    if st != full(current.settings):
        change_purpose(actor, p, settings=st, reason=f"Release pinned when locked: {reason}")
    p.locked_at, p.locked_by, p.locked_reason = timezone.now(), actor, reason.strip()[:500]
    p.save(update_fields=["locked_at", "locked_by", "locked_reason"])
    audit.record("run_purpose.locked", obj=p, after={"version": p.current.number}, reason=reason, actor=actor)
    return p


def lock_words(p: RunPurpose) -> str:
    """The purpose page's line on its lock."""
    when = p.locks_at
    filing = f" ({p.deadline.plain_name()})" if p.deadline_id else ""
    if p.locked:
        how = "by a CPUC system administrator" if p.locked_at else f"when its filing{filing} was due"
        return f"Locked since {timezone.localtime(when):%Y-%m-%d} {how}: its settings never change."
    if when is not None:
        return f"Locks when its filing{filing} is due, {timezone.localtime(when):%Y-%m-%d}; its settings never change after that."
    return "Not locked: it names no filing."


def _check_dates(start, end):
    if start and end and end < start:
        raise AccessDenied("The last day it is offered comes on or after the first.")


def record(version: RunPurposeVersion | None, changed: list[str]) -> dict | None:
    """What a run's job spec and audit event carry about its purpose."""
    if version is None:
        return None
    return {"key": version.purpose.key, "name": version.purpose.name, "version": version.number, "changed": list(changed)}


def words(run) -> str:
    """A run's purpose as its page says it: "2026 Claims (version 2)", "Custom (from 2026 Claims, version 2)", or ""."""
    v = run.purpose_version
    if v is None:
        return ""
    base = f"{v.purpose.name}, version {v.number}"
    return f"Custom (from {base})" if run.purpose_changes else f"{v.purpose.name} (version {v.number})"


def changed_words(run) -> str:
    return ", ".join(LABELS.get(k, k) for k in run.purpose_changes or ())

"""Run purposes: the standard runs CPUC system administrators keep on Reference data (versions, never edits), the starting list, and
a run (from the API for now) that names a purpose: the purpose fills in what the call leaves out, and a field the call changes makes the
run Custom, recorded on the run, its job spec, its audit event and its page."""

import pytest
from django.test import Client

from cedars.modules.calculations import purposes
from cedars.modules.calculations.models import Run, RunPurpose
from cedars.services.accounts.service import AccessDenied
from cedars.services.audit.models import AuditEvent

from .conftest import page_only, sign_in
from .test_calculations import analyst, job_zip, release, worker  # noqa: F401 - fixtures
from .test_calculations_api import bearer, key  # noqa: F401 - fixtures

pytestmark = pytest.mark.django_db

NO_SW = {"allocate_statewide": False}
CLAIMS_2026 = "2026-claims"
EVALUATOR = "evaluator-2026"


def add(admin, short="test-analysis", kind="analysis", deadline=None, **settings):
    return purposes.add_purpose(
        admin,
        key=short,
        name=short.replace("-", " ").title(),
        kind=kind,
        settings={"acc_version": "2024", **settings},
        deadline=deadline,
        reason="for the test",
    )


def test_the_starting_purposes_follow_the_engines_filing_table():
    got = {p.key: purposes.full(p.current.settings) for p in RunPurpose.objects.all()}
    assert list(got) == [
        "2025-claims",
        "2026-claims",
        "2027-claims",
        "2028-2035-application",
        "true-up-advice-letter-september-2027",
    ]
    assert [got[k]["acc_version"] for k in got] == ["2022", "2024", "2024", "2024", "2026"]
    assert got["2026-claims"]["market_effects"] == 0.05 and got["2026-claims"]["filing_validation"] == "claims"
    assert got["2028-2035-application"]["market_effects"] == 0.0
    assert got["2028-2035-application"]["filing_validation"] == "budget_filing"
    assert all(s["allocate_statewide"] and s["calculation"] == "recet" and s["base_year"] is None for s in got.values())


def test_only_a_system_administrator_adds_or_changes_a_purpose(cpuc_admin, analyst, release):  # noqa: F811
    with pytest.raises(AccessDenied):
        add(analyst)
    p = add(cpuc_admin)
    assert p.current.number == 1
    with pytest.raises(AccessDenied):
        purposes.change_purpose(analyst, p, settings={"acc_version": "2026"}, reason="newer ACC")


def test_a_change_to_the_settings_is_a_new_version_and_the_old_one_stays(cpuc_admin, release):  # noqa: F811
    p = add(cpuc_admin)
    with pytest.raises(AccessDenied, match="Say why"):
        purposes.change_purpose(cpuc_admin, p, settings={"acc_version": "2026"}, reason="")
    assert purposes.change_purpose(cpuc_admin, p, settings={"acc_version": "2024"}, reason="no change", position=5) is None
    p.refresh_from_db()
    assert p.position == 5 and p.versions.count() == 1
    v2 = purposes.change_purpose(cpuc_admin, p, settings={"acc_version": "2026"}, reason="the ACC fix")
    assert v2.number == 2 and p.current == v2 and p.versions.get(number=1).settings["acc_version"] == "2024"
    actions = list(AuditEvent.objects.filter(action__startswith="run_purpose.").values_list("action", flat=True).order_by("pk"))
    assert actions == ["run_purpose.added", "run_purpose.changed", "run_purpose.new_version"]


def test_a_purposes_settings_are_checked(cpuc_admin, release):  # noqa: F811
    with pytest.raises(AccessDenied, match="no 2030 ACC"):
        add(cpuc_admin, acc_version="2030")
    with pytest.raises(AccessDenied, match="claims rules or none"):
        add(cpuc_admin, short="bad-claims", kind="claims", filing_validation="budget_filing")
    with pytest.raises(AccessDenied, match="Market effects"):
        add(cpuc_admin, short="bad-me", market_effects=0.1)
    with pytest.raises(AccessDenied, match="taken"):
        add(cpuc_admin, short="2026-claims")


def test_changes_name_only_what_differs(cpuc_admin, release):  # noqa: F811
    v = add(cpuc_admin, market_effects=0.05).current
    assert purposes.changes(v, {"acc_version": "2024", "market_effects": "0.05", "include_societal": True}) == []
    assert purposes.changes(v, {"acc_version": "2026", "base_year": 2028}) == ["acc_version", "base_year"]
    values, changed = purposes.resolve(v, {"market_effects": 0.0})
    assert values["release"] == release and values["acc_version"] == "2024" and changed == ["market_effects"]


def start(key, tmp_path, **fields):  # noqa: F811
    with open(job_zip(tmp_path), "rb") as f:
        return Client().post("/api/v1/calculations/runs", {"job": f, "name": "purpose run", **fields}, **bearer(key))


def test_an_api_run_takes_its_purposes_settings(key, release, worker, tmp_path, cpuc_admin):  # noqa: F811
    p = RunPurpose.objects.get(key=CLAIMS_2026)
    purposes.change_purpose(cpuc_admin, p, settings={**purposes.full(p.current.settings), **NO_SW}, reason="no factors in the test")
    r = start(key, tmp_path, run_purpose="2026-claims")
    assert r.status_code == 201, r.content
    run = Run.objects.get()
    assert run.acc_version == "2024" and run.engine_release == "0.1.78"
    assert run.settings["market_effects"] == 0.05 and run.settings["filing_validation"] == "claims"
    assert run.settings["acc_purpose"] == "claims"
    assert run.purpose_version == p.current and run.purpose_changes == []
    want = {"key": "2026-claims", "name": "2026 Claims", "version": 2, "changed": []}
    assert run.spec["context"]["run_purpose"] == want and r.json()["run_purpose"] == want
    e = AuditEvent.objects.get(action="calculation_run.queued")
    assert e.after["run_purpose"] == want


def test_a_field_the_call_sends_wins_and_makes_the_run_custom(key, release, worker, tmp_path, cpuc_admin, analyst):  # noqa: F811
    add(cpuc_admin, short="analysis-2024", market_effects=0.05)
    r = start(key, tmp_path, run_purpose="analysis-2024", acc_version="2026", market_effects="0.05")
    assert r.status_code == 201, r.content
    run = Run.objects.get()
    assert run.acc_version == "2026" and run.settings["market_effects"] == 0.05
    assert run.purpose_changes == ["acc_version"]
    c = Client()
    sign_in(c, analyst)
    page = c.get(f"/calculations/runs/{run.pk}/").content.decode()
    assert "Custom (from Analysis 2024, version 1)" in page and "Changed: ACC" in page


def test_an_unknown_or_unoffered_purpose_is_refused(key, release, tmp_path, cpuc_admin):  # noqa: F811
    assert start(key, tmp_path, run_purpose="no-such").status_code == 400
    p = add(cpuc_admin, short="old-one")
    purposes.change_purpose(
        cpuc_admin, p, settings=p.current.settings, reason="retired", offered_until=p.created_at.date().replace(year=2020)
    )
    r = start(key, tmp_path, run_purpose="old-one")
    assert r.status_code == 400 and "offered" in r.content.decode()
    assert start(key, tmp_path).status_code == 400  # no ACC and no purpose


def test_the_pages(cpuc_admin, analyst, release):  # noqa: F811
    c = Client()
    sign_in(c, analyst)
    html = page_only(c.get("/calculations/purposes/").content.decode())
    assert "2026 Claims" in html and "Add a purpose" not in html
    assert c.get("/calculations/purposes/new/").status_code == 404
    html = c.get("/calculations/purposes/2026-claims/").content.decode()
    assert "Version 1 (current)" in html and "Claims rules" in html and "Allocated to the IOUs" in html

    a = Client()
    sign_in(a, cpuc_admin)
    assert "Add a purpose" in a.get("/calculations/purposes/").content.decode()
    r = a.post(
        "/calculations/purposes/2026-claims/change/",
        {
            "name": "2026 Claims",
            "kind": "claims",
            "position": "20",
            "release": "",
            "acc_version": "2026",
            "market_effects": "0.05",
            "acc_purpose": "claims",
            "filing_validation": "claims",
            "include_societal": "on",
            "allocate_statewide": "on",
            "reason": "the corrected ACC",
        },
    )
    assert r.status_code == 302, r.content.decode()[:3000]
    html = a.get("/calculations/purposes/2026-claims/").content.decode()
    assert "Version 2 (current)" in html and "the corrected ACC" in html and "2026 ACC" in html
    r = a.post(
        "/calculations/purposes/new/",
        {
            "key": EVALUATOR,
            "name": "Evaluator check",
            "kind": "analysis",
            "position": "90",
            "acc_version": "2026",
            "market_effects": "0",
            "reason": "for evaluators",
        },
    )
    assert r.status_code == 302 and RunPurpose.objects.get(key=EVALUATOR).current.settings["acc_version"] == "2026"


def _deadline(admin, due):
    from cedars.services.registry.models import FilingCycle
    from cedars.services.submissions import service as submissions

    cycle = FilingCycle.objects.create(first_year=2028, last_year=2031)
    return submissions.add_deadline(admin, module="budgets", kind="TUAL", cycle=cycle, due_at=due)


def test_a_purpose_for_a_filing_pins_its_release_and_locks_when_the_filing_is_due(cpuc_admin, release):  # noqa: F811
    """Jake, 2026-12-12: a purpose names its filing; it locks on the filing's due date (or earlier, by a CPUC system administrator)
    and its settings never change after that, so a run that uses it again is priced as the filing was."""
    from datetime import timedelta

    from django.utils import timezone

    due = _deadline(cpuc_admin, timezone.now() + timedelta(days=30))
    p = add(cpuc_admin, short="tual-2028", kind="budget_filing", deadline=due, **NO_SW)
    assert p.current.settings["release"] == "0.1.78" and not p.locked  # the default release, pinned
    assert "Locks when its filing" in purposes.lock_words(p)
    purposes.change_purpose(cpuc_admin, p, settings={"acc_version": "2026", **NO_SW}, reason="before the lock")
    due.due_at = timezone.now() - timedelta(minutes=1)
    due.save()
    p.refresh_from_db()
    assert p.locked and "Locked since" in purposes.lock_words(p)
    with pytest.raises(AccessDenied, match="locked to its filing"):
        purposes.change_purpose(cpuc_admin, p, settings={"acc_version": "2024", **NO_SW}, reason="too late")
    with pytest.raises(AccessDenied, match="locked to its filing"):
        purposes.change_purpose(cpuc_admin, p, settings=purposes.full(p.current.settings), reason="rename", name="Other")
    assert purposes.change_purpose(cpuc_admin, p, settings=purposes.full(p.current.settings), reason="tidy", position=5) is None


def test_a_system_administrator_locks_a_purpose_early(cpuc_admin, analyst, release):  # noqa: F811
    p = add(cpuc_admin, short="early", **NO_SW)
    assert p.current.settings["release"] == ""
    with pytest.raises(AccessDenied):
        purposes.lock_purpose(analyst, p, reason="no")
    c = Client()
    sign_in(c, cpuc_admin)
    assert "Lock it now" in c.get(f"/calculations/purposes/{p.key}/").content.decode()
    r = c.post(f"/calculations/purposes/{p.key}/lock/", {"reason": "the advice letter is filed"})
    assert r.status_code == 302
    p.refresh_from_db()
    assert p.locked and p.locked_by == cpuc_admin and p.current.number == 2 and p.current.settings["release"] == "0.1.78"
    page = page_only(c.get(f"/calculations/purposes/{p.key}/").content.decode())
    assert "Locked since" in page and "the advice letter is filed" in page and "Lock it now" not in page
    assert AuditEvent.objects.filter(action="run_purpose.locked").count() == 1
    with pytest.raises(AccessDenied, match="already locked"):
        purposes.lock_purpose(cpuc_admin, p, reason="again")

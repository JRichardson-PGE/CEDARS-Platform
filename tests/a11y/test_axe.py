"""WCAG 2.2 AA on every page, in both color schemes, at full width and at 320 px (reflow, 1.4.10).

Run with `pytest -m a11y` (CI does). axe finds what can be found automatically; keyboard and screen-reader checks are by hand
(docs/ACCESSIBILITY.md). Each page is checked with realistic content: SCENE builds organizations, members, an access request, a pending
PII grant and an open recertification, so the tables and forms are not empty."""

import io
import json
import re
import zipfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.sessions.backends.db import SessionStore
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from pytest_django.live_server_helper import LiveServer

from cedars.core import storage
from cedars.modules.calculations import drafts
from cedars.modules.calculations import service as calculations
from cedars.modules.calculations.models import InputDraft
from cedars.services.accounts import permissions as perms
from cedars.services.accounts import service, tokens
from cedars.services.dictionary import service as dictionary
from cedars.services.notifications import service as notifications
from cedars.services.refdata import builder, cost_tests
from cedars.services.refdata import service as refdata
from cedars.services.registry import service as registry
from cedars.services.registry.models import ProgramChangePolicy
from cedars.services.rules.models import Rule, RuleSet
from cedars.services.submissions import service as submissions
from cedars.services.submissions.models import SubmissionVersion

from ..conftest import create_cpuc_admin, create_pge, create_pge_admin, create_user
from ..fake_recet_worker import write_results
from ..test_cost_test_sets import set_file
from .pages import PAGES

pytestmark = pytest.mark.a11y

TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]


def _impact_profiles(cpuc_admin, pge, pge_admin, make_user):
    """The Impact profiles pages' content: a synced package, an accepted and a rejected upload, generated and custom profiles, a mapping
    and a library write."""
    import numpy as np
    from django.core.files.base import ContentFile

    from cedars.modules.impact_profiles import custom, etrm, generation, jobs, library, loadshapes
    from cedars.modules.impact_profiles.models import ImpactProfile, LoadShape, MeasurePackage

    from ..test_impact_profiles import FIXTURE, leds_series, load_shape_csv, profile_file

    dev = make_user("developer@pge.example.org", "Dee Veloper")
    service.grant(pge_admin, dev, pge, "impact_profiles.submit")
    etrm.sync(cpuc_admin, etrm.FileSource(FIXTURE))
    leds = MeasurePackage.objects.get(measure_version_id="SWLG999-01-draft")
    good = loadshapes.create_upload(dev, pge, leds, ContentFile(load_shape_csv(leds_series()), name="shapes.csv"))
    loadshapes.create_upload(dev, pge, leds, ContentFile(load_shape_csv([({"TechID": "Msr-X"}, np.full(8760, 1 / 8000))]), name="bad.csv"))
    jobs.run_pending()
    generation.generate(dev, leds, good)
    target = ImpactProfile.objects.get(profile_key="OfL*Ex*rDXGF*Msr-LED*Std-Fluor")
    custom.create_mapping(
        dev, pge, leds, alias_key="OfL*New*rDXGF*Msr-LED*Std-Fluor", target_sector="Com", target=target, reason="NC reuses Ex"
    )
    mine = custom.create_custom(
        dev, pge, profile_key="PGE Office NMEC", target_sector="Commercial", territory="PGE", data=profile_file(), file_name="p.csv"
    )
    custom.create_custom(  # identical to it: the page lists it as another name of the profile
        dev, pge, profile_key="SCE Office NMEC", target_sector="Commercial", territory="SCE", data=profile_file(), file_name="s.csv"
    )
    library.export(cpuc_admin)
    return {
        "developer": dev,
        "package": leds.measure_version_id,
        "upload": good.pk,
        "rejected": good.pk + 1,
        "profile": target.pk,
        "custom_profile": mine.pk,
        "load_shape": LoadShape.objects.first().pk,
    }


@pytest.fixture(scope="module")
def scene(django_db_setup, django_db_blocker, tmp_path_factory):
    """Built once for every check: the pages only read it, and rebuilding it per check (with a database flush after each) was nine
    tenths of the job's time. The live server thread and the session cookies need the database, so every check unblocks it too."""
    root = tmp_path_factory.mktemp("a11y")
    files = override_settings(
        CEDARS_STORAGE={"backend": "local", "root": str(root / "storage"), "buckets": {}},
        CALCULATIONS_RESULTS_CACHE=str(root / "results_cache"),
        MEDIA_ROOT=str(root / "media"),
        IMPACT_PROFILES_INLINE_JOBS=False,
        DATA_DOWNLOAD_MAX_ROWS=5,  # the forecast's 6 records are a background download, so its request form is checked
    )
    with django_db_blocker.unblock(), files:
        storage.reset()
        try:
            cpuc_admin = create_cpuc_admin()
            pge = create_pge(cpuc_admin)
            pge_admin = create_pge_admin(cpuc_admin, pge)
            yield _scene(cpuc_admin, service.cpuc(), pge, pge_admin, create_user)
        finally:
            for alias in ("default", "vault"):
                call_command("flush", database=alias, interactive=False, verbosity=0)
            storage.reset()


@pytest.fixture(scope="module")
def site(scene):
    """The site, served from a thread for the whole module. pytest-django's live_server fixture would flush the database after every
    check (it asks for transactional_db), taking the scene with it."""
    server = LiveServer("localhost")
    server._live_server_modified_settings.enable()
    yield server
    server._live_server_modified_settings.disable()
    server.stop()


@pytest.fixture(autouse=True)
def local_storage(django_db_blocker):
    """Replaces the per-test storage folder of tests/conftest.py: the scene's files stay where it wrote them."""
    with django_db_blocker.unblock():
        yield


def _role_filers():
    """A filer of each kind of program administrator, made as the demo site makes them (manage.py demo_account): PG&E's, one who files
    for every REN (two of them, so the header has the organization switcher) and one for a CCA. The tours are walked as each."""
    service.create_organisation(None, code="BAYREN", name="Bay Area Regional Energy Network", kind="pa", pa_type="REN")
    service.create_organisation(None, code="SOCALREN", name="Southern California Regional Energy Network", kind="pa", pa_type="REN")
    service.create_organisation(None, code="MCE", name="Marin Clean Energy", kind="pa", pa_type="CCA")
    from cedars.services.accounts.models import User

    made = {}
    for key, email, how in (
        ("iou_filer", "filer@pge.example.org", ["--org", "PGE"]),
        ("ren_filer", "filer@ren.example.org", ["--pa-type", "REN"]),
        ("cca_filer", "filer@cca.example.org", ["--pa-type", "CCA"]),
    ):
        call_command("demo_account", email, *how, "--password", "correct horse battery staple", stdout=io.StringIO())
        made[key] = User.objects.get(email=email)
    return made


def _scene(cpuc_admin, cpuc, pge, pge_admin, make_user):
    _specifications()
    _specification_draft(cpuc_admin)
    claims_package = _claims_package(cpuc_admin)
    impact_profiles = _impact_profiles(cpuc_admin, pge, pge_admin, make_user)
    service.create_organisation(cpuc_admin, code="SCE", name="Southern California Edison", kind="pa", pa_type="IOU")
    service.create_organisation(cpuc_admin, code="NEWPA", name="A PA with no type yet", kind="pa")  # PA type not set
    ava = service.create_organisation(cpuc_admin, code="EBCE", name="East Bay Community Energy", kind="pa")
    service.rename_organisation(cpuc_admin, ava, code="AVA", name="Ava Community Energy", effective=date(2024, 1, 1), reason="renamed")
    twice = service.create_organisation(cpuc_admin, code="AVA2", name="Ava, loaded twice", kind="pa")
    service.merge_organisation(cpuc_admin, twice, into=ava, effective=date(2025, 1, 1), reason="the same party")
    firm = service.create_organisation(cpuc_admin, code="OLDFIRM", name="An evaluator that closed", kind="other")
    service.retire_organisation(cpuc_admin, firm, "the firm closed")  # retired without a merge: its page offers Bring back
    role_filers = _role_filers()
    analyst = make_user("analyst@pge.example.org", "Ana Lyst")
    service.grant(pge_admin, analyst, pge, "claims.submit", expires_at=timezone.now() + timedelta(days=90))
    service.grant(pge_admin, analyst, pge, perms.PII, reason="files claims with contacts")
    community = make_user("community@example.com")
    service.request_access(community, pge, ["claims.read", "budgets.read"], "I work on PG&E's filings")
    service.open_recertification(pge_admin, pge, timezone.now() + timedelta(days=30))
    tokens.create_token(pge_admin, pge, name="Claims system", scopes=["calculations", "claims"], days=90)
    tokens.create_token(analyst, pge, name="Analyst laptop", scopes=["calculations"], days=30)
    small_items = _role_templates_and_feedback(cpuc_admin, pge, pge_admin, analyst, make_user)
    small_items.update(_testing(cpuc_admin, analyst, small_items["work_release_built"]))
    factors = (Path(__file__).parent.parent / "data" / "statewide_factors_20260918.csv").read_bytes()
    dictionary.load_catalog(
        None,
        json.loads((Path(__file__).parent.parent.parent / "data" / "dictionary" / "recet-0.1.116.json").read_text()),
        platform=True,
    )
    allocation = registry.import_allocation_csv(cpuc_admin, factors, label="2028 TUAL draft", purpose="filing")
    # with a problem to show: the upload refuses factors that do not add up, so one is changed as in a version loaded before that rule
    from cedars.services.registry.models import AllocationShare

    AllocationShare.objects.filter(entry__version=allocation, funding_pa="PGE").filter(
        pk=AllocationShare.objects.filter(entry__version=allocation, funding_pa="PGE").order_by("entry__year", "entry__program_id")[:1]
    ).update(electric=Decimal("0.4000"))
    from cedars.services.registry import goals

    goal_set = goals.import_goals(  # a draft with one problem to show
        cpuc_admin,
        b"Utility,Kind,FirstYear,LastYear,ProgramTSB,ProgramGWh,ProgramMW,ProgramMMTherms,CSGWh,CSMW,CSMMTherms\n"
        b"PGE,cycle,2028,2031,1000,500,90,10,300,50,5\nPGE,annual,2028,2028,250,120,22,-,80,12,1\nXYZ,annual,2028,2028,1,1,1,1,1,1,1\n",
        decision="D.00-00-000",
        adopted=date(2026, 1, 1),
        rules=b"PA,Territory,Share,AppliesTo,Source\nMCE,PGE,1,programs,example\n",
        source_name="goals.csv",
    )
    rules = RuleSet.objects.create(code="claims", label="Quarterly claims", effective_from=date(2026, 3, 12), source="test")
    Rule.objects.create(
        rule_set=rules,
        rule_id="S1a2b3c",
        severity="reject",
        table="Measure",
        field="NumUnits",
        message="NumUnits should be a number",
        fix="Enter a plain number in NumUnits.",
        kind="spec",
        definition={"check": "numeric"},
        modules=["claims"],
    )
    Rule.objects.create(
        rule_set=rules,
        rule_id="W4d5e6f",
        severity="warning",
        table="Measure",
        field="UnitMeaCost1stBaseline",
        kind="rule",
        message="When UnitIncentiveToOthers equals 0, UnitMeaCost1stBaseline should be different from 0",
        fix="Change it.",
        difference="Budget filings do not apply it.",
        modules=["claims"],
    )
    RuleSet.objects.filter(pk=rules.pk).update(status="published")  # rules are added while a set is a draft (migration 0002)
    rules_draft, value_list_draft = _admin_drafts(rules)
    # a filing past its due date with a reopen request waiting for a CPUC claims approver
    service.grant(pge_admin, analyst, pge, "claims.confirm")
    approver = make_user("approver@cpuc.example.org", "Avery Prover")
    service.grant(cpuc_admin, approver, cpuc, "claims.approve")
    deputy = make_user("deputy@cpuc.example.org", "Dee Puty")  # the approver's delegate for a week (Approver delegates page)
    service.grant(cpuc_admin, deputy, cpuc, "claims.read")
    submissions.delegate(
        approver,
        module="claims",
        delegate_to=deputy,
        starts=timezone.localdate(),
        ends=timezone.localdate() + timedelta(days=7),
        reason="leave",
    )
    quarter = [p for p in registry.ensure_periods(2028) if p.kind == "quarter" and p.number == 1][0]
    deadline = submissions.add_deadline(
        cpuc_admin, module="claims", kind="quarterly claim", period=quarter, due_at=timezone.now() + timedelta(days=10)
    )
    v = submissions.start(analyst, deadline, pge)
    submissions.attach_files(analyst, v, [{"name": "Measure.csv", "key": "s3://bucket/x", "sha256": "abc", "bytes": 10}])
    submissions.record_validation(analyst, v, None, {"records": 10, "rejected": 0, "warnings": 2})
    submissions.record_calculation(None, v, run="run-1", input_hash="h1")
    submissions.confirm(analyst, v, "h1")
    submissions.move_deadline(cpuc_admin, deadline, timezone.now() - timedelta(minutes=1), "close-out for the scene")
    submissions.request_reopen(analyst, v.submission, "Two measures were counted twice")
    # a deadline added by hand by mistake and retired, for its page's Restore form
    retired_deadline = submissions.add_deadline(
        cpuc_admin, module="monthly", kind="monthly report", period=quarter, due_at=timezone.now() + timedelta(days=20)
    )
    submissions.retire_deadline(cpuc_admin, retired_deadline, "Added for the wrong period")
    manifest = {
        "hourly/electric_2026.parquet": {"sha256": "ab" * 32, "bytes": 912_000_000},
        "README.md": {"sha256": "cd" * 32, "bytes": 2048},
    }
    pack = refdata.register_pack(
        cpuc_admin,
        kind="acc_electric",
        label="2026 ACC",
        version="v2 draft",
        acc_year=2026,
        manifest=manifest,
        storage_uri="s3://refdata/acc/v2/",
    )
    refdata.record_tie_out(cpuc_admin, pack, check="source_workbook", passed=False, precision=1e-9, largest_difference=0.02)
    published = refdata.register_pack(
        cpuc_admin,
        kind="acc_electric",
        label="2026 ACC",
        version="v1b",
        acc_year=2026,
        manifest=manifest,
        storage_uri="s3://refdata/acc/v1b/",
    )
    for check in ("source_workbook", "reference_measures"):
        refdata.record_tie_out(cpuc_admin, published, check=check, passed=True, precision=1e-9, largest_difference=0)
    refdata.publish_pack(cpuc_admin, published)
    cost_set = cost_tests.register_set(cpuc_admin, cost_tests.engine_copy("EE-2026", "2026-10-31") or set_file(), source="ReCET 0.1.85")
    refdata.record_tie_out(cpuc_admin, cost_set, check="engine_check", passed=True, engine_release="0.1.85")
    refdata.publish_pack(cpuc_admin, cost_set)
    notifications.subscribe(pge_admin, "pack.published")
    notifications.notify(pge_admin, "Your run finished: 2028 TUAL", "Portfolio TRC 1.21, PAC 1.64", "/reference-data/")
    notifications.notify(pge_admin, "Your run failed: scratch")
    notifications.mark_read(pge_admin, list(pge_admin.notifications.filter(title__contains="failed").values_list("pk", flat=True)))
    # Edit inputs: a draft with a cell that would stop the run (the engine's checks; without the engine the pages say so)
    if drafts.engine() is not None:
        draft = drafts.create_blank(analyst, None, "Lighting retrofit, 2028")
        drafts.set_row(analyst, draft, "Measure", 0, {"NumUnits": "ten"})
    else:
        draft = InputDraft.objects.create(owner=analyst, name="Lighting retrofit, 2028")
    # calculations: an engine release, a queued run and a finished one with its files
    service.grant(pge_admin, analyst, pge, "calculations.submit")
    release = calculations.add_release(
        cpuc_admin,
        release="0.1.78",
        calculations=["recet", "cet-25.1"],
        accs={"recet": ["2024", "2026"], "cet-25.1": ["2024"]},
    )
    job = Path(settings.CEDARS_STORAGE["root"]).parent / "job.zip"
    with zipfile.ZipFile(job, "w") as z:
        z.writestr("Measure.csv", "CEInputID|ClaimYearQuarter\nM1|2028Q1\nM2|2028Q2\n")
    cet_outputs = job.with_name("job_outputs.csv")  # a parallel run: compared with CET's outputs for the same job
    cet_outputs.write_text("CET_ID,TRCCost\nM1,1000\n")
    req = calculations.RunRequest(
        name="2028 claims, all programs", release=release, calculation="recet", acc_version="2024", cet_outputs=cet_outputs
    )
    finished = calculations.create_run(analyst, pge, req, job)
    calculations.mark_started(finished, worker="scene")
    out = finished.storage_prefix + "out/"
    storage.store("results").put_bytes(out + "measure_level_run.csv.zip", b"PK")
    storage.store("results").put_bytes(out + "receipt.json", b"{}")
    preflight = {  # the run page's Input check (every part of it: unpriced, the ACC check, stats and findings)
        "stats": {"Measures": "2"},
        "acc_check": {
            "label": "Claims",
            "measures": 2,
            "flagged": 1,
            "by_acc_and_year": [{"acc": "2024", "program_year": 2028, "measures": 1, "status": "flagged"}],
        },
        "issues": [
            {
                "severity": "warning",
                "code": "no_gas_profile",
                "message": "No gas profile",
                "count": 1,
                "examples": ["M2"],
                "impact": {"first-year net therms": -12},
            },
            {"severity": "info", "code": "note", "message": "A note", "count": 0},
        ],
    }
    storage.store("results").put_bytes(out + "preflight.json", json.dumps(preflight).encode())
    storage.store("results").put_bytes(out + "log.txt", b"10:00:01 recet worker 0.1.90: job x\n10:00:09 succeeded\n")
    storage.store("results").put_bytes(
        out + "cet_comparison_summary_run.csv", b"metric,POC,CET,POC/CET\nTRCCost,1200,1000,1.2\nGasBen,5,0,\n"
    )
    write_results(storage.store("results").path(out), 1.0)  # the Results tables (with the engine installed; a note without it)
    calculations.finish(
        finished,
        exit_code=0,
        receipt={
            "engine": {"release": "0.1.78", "commit": "91a88f5e43"},
            "packs": {"files": {"acc/2024/electric_hourly.parquet": {"sha256": "ab" * 32}}},
            "allocation": {"table": "statewide_factors_20260918", "sha256": "cd" * 32},
            "outputs": {"measure_level_run.csv.zip": {"sha256": "ef" * 32}},
            "totals": {"TRCRatio": 1.42, "PACRatio": 1.87},
            "seconds": 9,
            "cost_tests": ((finished.spec or {}).get("context") or {}).get("cost_tests") or {},  # priced on the set it was pinned to
        },
    )
    own = calculations.create_run(  # the analyst's own ("Only me") ended run: the run page offers Delete this run, which asks first
        analyst, None, calculations.RunRequest(name="Scratch run", release=release, calculation="recet", acc_version="2024"), job
    )
    calculations.mark_started(own, worker="scene")
    calculations.finish(own, exit_code=1, receipt={"error": "ValueError: Measure.csv has no CEInputID column"})
    if drafts.engine() is not None:  # Edit inputs: the engine's check of the draft, ended, with a finding on a cell and one on the job
        check = drafts.start_check(
            analyst, draft, calculations.RunRequest(name="x", release=release, calculation="recet", acc_version="2024")
        )
        calculations.mark_started(check, worker="scene")
        report = {
            "ok": False,
            "errors": 1,
            "stats": {},
            "issues": [
                {"severity": "error", "code": "not_numeric", "message": "NumUnits is not a number", "count": 1,
                 "cells": [["Measure", 0, "NumUnits"]]},
                {"severity": "warning", "code": "measures_without_program_costs", "message": "measures with no program costs", "count": 1,
                 "examples": ["PGE_X"], "cells": []},
            ],
        }  # fmt: skip
        storage.store("results").put_bytes(check.storage_prefix + "out/preflight.json", json.dumps(report).encode())
        calculations.finish(check, exit_code=0, receipt={})
    queued = calculations.create_run(
        analyst, pge, calculations.RunRequest(name="2029 budget", release=release, calculation="recet", acc_version="2026"), job
    )
    hvac = registry.create_program(
        pge_admin,
        prg_id="PGE_Res_HVAC",
        administrator=pge,
        valid_from=date(2024, 1, 1),
        name="Residential HVAC",
        status="active",
        segment="resource_acquisition",
        sectors={"Residential": 0.9, "Commercial": 0.1},
        start_year=2024,
        flags={"Resource_Flag": "True", "Deemed_Flag": "True"},
    )
    registry.change_program(pge_admin, hvac, effective=date(2026, 7, 1), reason="advice letter 4900-E", implementer="Third-Party Solicited")
    service.grant(cpuc_admin, approver, cpuc, "programs.approve")
    ProgramChangePolicy.objects.get_or_create(
        effective_from=date(2000, 1, 1), defaults={"locked_fields": ["segment"]}
    )  # flushed by earlier tests
    change_request = registry.request_change(
        pge_admin, hvac, effective=date.today() + timedelta(days=60), reason="moves to market support", segment="market_support"
    )
    sw_id = factors.split(b"\n")[1].split(b",")[1].decode()
    registry.create_program(
        cpuc_admin, prg_id=sw_id, administrator=None, statewide=True, valid_from=date(2024, 1, 1), name="A statewide program"
    )
    pii_filer = make_user("contacts@pge.example.org", "Con Tacts")
    for p in ("claims.submit", "claims.confirm"):
        service.grant(pge_admin, pii_filer, pge, p)
    service.approve_pii(cpuc_admin, service.grant(pge_admin, pii_filer, pge, perms.PII, reason="keeps the claims' contacts"))
    # PG&E holds PII grants, so a change to its members' sign-in waits for a data steward (stewardship page, PG&E's page)
    service.change_federation(cpuc_admin, pge, federated=True, provider="pge-directory", reason="PG&E's directory is ready")
    former = make_user("former@pge.example.org", "For Mer")
    service.grant(pge_admin, former, pge, "claims.read")
    service.deactivate_user(cpuc_admin, former, "left PG&E")  # the People page's deactivated account
    claims = _claims(cpuc_admin, pge, pge_admin, analyst, pii_filer)
    budgets = _budgets(cpuc_admin, pge, pge_admin, analyst, make_user)
    monthly = _monthly(cpuc_admin, pge, pge_admin, analyst)
    corrections = _corrections(cpuc_admin, pge, analyst, budgets, monthly)
    _follows(pge_admin, community, pge, hvac)
    documents = _documents(cpuc_admin, cpuc, pge, hvac, community, pge_admin, analyst)
    legacy_years = _legacy()
    downloads = _downloads(community)
    _specification_proposed(cpuc_admin, pge, pge_admin)  # last: a specification with a proposed version takes no other draft
    return {
        "next_month": f"{timezone.localdate() + timedelta(days=30):%Y-%m}",  # the calendar's month with the TUAL due in it
        "next_month_year": f"{timezone.localdate() + timedelta(days=30):%Y}",
        **downloads,
        **_saved_views(community, cpuc_admin, pge_admin, pge),
        **legacy_years,
        **claims,
        **budgets,
        **monthly,
        **corrections,
        **_releases(cpuc_admin),
        **_cost_test_builds(analyst, cpuc_admin),
        **_retail_rates(cpuc_admin, pge, pge_admin),
        **_mandates(cpuc_admin, rules),
        **documents,
        **_publication_hold(pge),
        **_accessibility_checks(cpuc_admin, documents["document"]),
        "pack": pack,
        "published_pack": published,
        "etrm_pack": _etrm(cpuc_admin),
        "cost_set": cost_set,
        "analyst": analyst,
        "pii_filer": pii_filer,
        "former_user": former,
        "queued_run": queued,
        "finished_run": finished,
        "own_run": own,
        "engine_release": release.pk,
        "result_view": _result_view(analyst),
        "run_purpose": _run_purpose(cpuc_admin),
        "draft": draft,
        "rules": rules,
        "rules_draft": rules_draft,
        "deadline": deadline.pk,
        "retired_deadline": retired_deadline.pk,
        "list_code": value_list_draft,
        "cpuc_admin": cpuc_admin,
        "approver": approver,
        "change_request": change_request.pk,
        "hvac_first": hvac.versions.order_by("valid_from").first().pk,
        "pge_admin": pge_admin,
        "community": community,
        **role_filers,
        "password": community,
        "pge": pge,
        "cpuc": cpuc,
        "allocation": allocation,
        "goal_set": goal_set,
        **small_items,
        **impact_profiles,
        "claims_package": claims_package,
        "sw": sw_id,
    }


def _specifications():
    """The filing specifications' starting versions (published by a migration, which the transactional tests flush, so published again),
    before any deadline is put on the calendar, so the deadlines are pinned to them."""
    import importlib

    from django.apps import apps

    importlib.import_module("cedars.services.specifications.migrations.0002_starting_versions").load_starting(apps, None)
    from cedars.services.specifications import historic

    historic.load()  # legacy CEDARS' download layouts (migration 0009)


def _specification_draft(cpuc_admin):
    """A draft of the monthly reports specification (Monthly reports 2029) with a new field with a new value list, a changed one and a
    renamed one, and an example that fails, for the editor's pages."""
    from cedars.services.specifications import editor
    from cedars.services.specifications import service as specifications
    from cedars.services.specifications.models import Specification

    v = editor.start_draft(cpuc_admin, specifications.current(Specification.objects.get(code="monthly")), "Monthly reports 2029", "2029")
    editor.add_field(cpuc_admin, v, "Commitments", "ReportingNote", type="text", max_length=500, definition="A note on the month")
    comments = v.tables.get(name="Commitments").fields.get(name="Comments")
    editor.change_field(cpuc_admin, comments, guidance="Say what changed this month.", reason="Clearer")
    pre = v.tables.get(name="Measure").fields.get(name="PreDesc")
    editor.rename_field(cpuc_admin, pre, "PreDescription", "The CPUC's name for it")
    note = v.tables.get(name="Commitments").fields.get(name="ReportingNote")
    editor.new_value_list(cpuc_admin, note, "reporting_note_kind", codes="Delay, A delay\nOther, Anything else, 2029", reason="New codes")
    from cedars.services.specifications import examples

    example = v.examples.get(slug=examples.GENERATED)  # an example that fails, for the Examples page's report
    rows = example.rows
    rows["Commitments"][0]["ReportingNote"] = "Unlisted"
    examples.replace_rows(cpuc_admin, example, rows, "Show a failure")
    from cedars.services.specifications import impact
    from cedars.services.specifications.models import ImpactTest

    ImpactTest.objects.create(  # an impact test's report with every part, for the Impact test page
        version=v,
        created_by=cpuc_admin,
        state=impact.state(v),
        report={
            "filings": [
                {"pa": "PGE", "filing": "PGE 2028 March monthly report", "submission_version": 1, "number": 1, "checked_with":
                 "Monthly reports 2026", "records": 120, "before": {"rejected": 0, "warned": 2}, "after": {"rejected": 3, "warned": 2},
                 "newly_rejected": 3, "newly_warned": 0, "cleared": 0, "absent": ["Commitments.ReportingNote"], "blank": {}, "note": ""},
            ],
            "rules": [
                {"rule_id": "MON-LIST", "severity": "reject", "table": "Commitments", "field": "ReportingNote", "message": "Not listed",
                 "records": 3, "by_pa": {"PGE": 3},
                 "examples": [{"pa": "PGE", "row": 2, "record_id": "PGE_Example", "message": "Not listed"}]},
            ],
            "fields": [{"field": "Commitments.ReportingNote", "absent": ["PGE"], "blank": {}}],
            "records": 120,
            "newly_rejected": 3,
            "newly_warned": 0,
            "cleared": 0,
        },
    )  # fmt: skip


def _specification_proposed(cpuc_admin, pge, pge_admin):
    """A budget filing version proposed for comment (Budget filings 2031), with a filer's comment the CPUC answered and one not answered
    yet, for the proposed version's page, its Comments and Publish pages."""
    from datetime import timedelta

    from django.utils import timezone

    from cedars.services.specifications import comments, editor
    from cedars.services.specifications import service as specifications
    from cedars.services.specifications.models import Specification, SpecificationVersion

    spec = Specification.objects.get(code="budget_filing")
    v = editor.start_draft(cpuc_admin, specifications.current(spec), "Budget filings 2031", "2031")
    delivery = v.tables.get(name="Measure").fields.get(name="DeliveryType")
    editor.change_field(cpuc_admin, delivery, guidance="Use the delivery type the program's implementation plan names.", reason="Clearer")
    SpecificationVersion.objects.filter(pk=v.pk).update(  # proposed as editor.propose does, its examples aside
        status="proposed", proposals=1, proposed_at=timezone.now(), proposed_by=cpuc_admin,
        proposal_note="Look at the new guidance on DeliveryType.", comments_close_at=timezone.now() + timedelta(days=10),
    )  # fmt: skip
    v.refresh_from_db()
    asked = comments.post(pge_admin, v, "Is this the plan as filed or as approved?", about="Measure.DeliveryType", organisation=pge)
    comments.reply(cpuc_admin, asked, "As approved.")
    comments.post(pge_admin, v, "Please give a worked example.", organisation=pge)


def _claims_package(cpuc_admin) -> bytes:
    """A package of a claims version from "another environment" (a draft exported, then discarded), for the import page's preview."""
    from cedars.services.specifications import editor, transfer
    from cedars.services.specifications import service as specifications
    from cedars.services.specifications.models import Specification

    v = editor.start_draft(cpuc_admin, specifications.current(Specification.objects.get(code="claims")), "Claims 2029", "2029")
    editor.add_field(cpuc_admin, v, "Claim", "ClaimNote", type="text", max_length=500, definition="A note on the claim")
    content = transfer.export(cpuc_admin, v)
    editor.discard(cpuc_admin, v, "Moved to the other environment")
    return content


def _grey_png(width, height) -> bytes:
    """A plain grey PNG, for a screenshot sent with a request."""
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + b"\xc8" * width for _ in range(height))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b"")


def _role_templates_and_feedback(cpuc_admin, pge, pge_admin, analyst, make_user):
    """The starter role templates (seeded by a migration, which the transactional tests flush, so seeded again),
    a member granted one, a retired template; a new feedback message from a member and a closed one sent signed out."""
    import importlib

    from django.apps import apps

    from cedars.services.accounts.models import RoleTemplate
    from cedars.services.feedback import service as feedback

    importlib.import_module("cedars.services.accounts.migrations.0007_role_templates").add_starters(apps, None)
    consultant = RoleTemplate.objects.get(name="Consultant")
    service.apply_role_template(pge_admin, make_user("consultant@example.org", "Con Sultant"), pge, consultant, reason="2028 filing")
    old = service.create_role_template(cpuc_admin, name="Contractor (old)", kinds=["pa"], permissions=["programs.read"])
    service.change_role_template(cpuc_admin, old, reason="replaced by Implementer", active=False)
    new = feedback.submit(
        page="/budgets/?year=2028",
        message="The year filter cannot be reached with a keyboard.",
        user=analyst,
        organisation=pge,
        kind="barrier",
        screenshot=_grey_png(320, 200),
        screenshot_description="The Budgets page with the year filter boxed",
        marks=[{"kind": "box", "color": "red", "x": 20, "y": 30, "x2": 160, "y2": 80}, {"kind": "text", "x": 30, "y": 100, "text": "Here"}],
        captured=True,
    )
    closed = feedback.submit(page="/data/overview/", message="Could the chart show 2027 too?\nThanks!", address="203.0.113.5")
    feedback.close(cpuc_admin, closed, "Added in the next release.")
    asked = feedback.submit(page="/claims/", message="Where is the 2027 claim?", user=analyst, organisation=pge, kind="help")
    feedback.add_note(cpuc_admin, asked, "Probably the legacy import.")
    feedback.ask(cpuc_admin, asked, "Which program administrator's claim?")
    settled = feedback.submit(page="/budgets/", message="Could budgets show the cap?", user=analyst, organisation=pge, kind="idea")
    feedback.answer(cpuc_admin, settled, "It is on the Budget page under Limits.")
    feedback.settle(analyst, settled)
    # work items: two in the backlog (one joined to the new request, with a decline and a public item proposed by a backlog
    # manager), one proposed, one declined
    from cedars.services.accounts import permissions as perms
    from cedars.services.work import service as work

    manager = make_user("backlog@cpuc.example.org", "Bea Backlog")
    service.grant(cpuc_admin, manager, service.cpuc(), perms.WORK_MANAGE, reason="backlog manager")
    item = work.propose(
        manager,
        request=new,
        title="The year filter cannot be reached by keyboard",
        kind="problem",
        who="A PA filer",
        pages="/budgets/",
        need="To choose the year without a mouse",
        why="The budget filing can be reviewed by keyboard",
        severity="blocks",
        size="S",
        workaround="Add ?year=2028 to the page's address.",
    )
    work.accept(manager, item)
    work.accept(manager, work.propose(manager, title="Show the cap on the Budgets page", kind="improvement"))
    work.decline(manager, item, "It may already be fixed in the next release.")
    work.make_public(manager, item)
    proposed = work.propose(manager, title="Explain the claim year on Claims", kind="improvement")
    declined = work.propose(manager, title="A dark header", kind="improvement")
    work.decline(cpuc_admin, declined, "The header follows the state's web standards.")
    # a release plan proposed by the manager with one ready item, and an empty one being filled; the first item has a test too
    work.add_test(manager, item, title="The year can be chosen by keyboard", steps="Open Budgets\nTab to Year\nPress Down", expected="2028")
    planned = work.propose(
        manager, title="Name the claim year in the Claims heading", kind="improvement", who="A PA filer", pages="/claims/", need="To see it"
    )
    work.edit(manager, planned, size="S")
    work.add_test(
        manager, planned, title="The heading names the year", steps="Open Claims", expected="Claims for 2028", library_id="PAF-023"
    )
    work.accept(manager, planned)
    release = work.create_plan(manager, name="1.5", expected_on=date(2028, 12, 3), note="Accessibility fixes found in testing.")
    work.plan_item(manager, planned, release)
    work.propose_plan(manager, release)
    draft = work.create_plan(manager, name="1.6")
    # the developers' tracker said a pull request names the planned item, and that its issue is open
    from django.db import transaction

    with transaction.atomic():
        work.record_issue(manager, planned, "https://github.com/example-org/cedars/issues/34")
        work.issue_closed(planned, False, timezone.now())
        work.pull_seen(planned, number=41, url="https://github.com/example-org/cedars/pull/41", state="open", when=timezone.now())
    # what anyone reads: a public problem the analyst follows, and a public improvement in a release whose plan is approved
    known = work.propose(
        manager,
        title="The budget table runs off a narrow screen",
        kind="problem",
        who="A PA filer",
        pages="/budgets/",
        need="To read every column on a phone",
        severity="workaround",
        size="M",
        workaround="Turn the phone on its side.",
    )
    work.accept(manager, known)
    known = work.make_public(cpuc_admin, known)
    work.follow(analyst, known)
    coming = work.propose(
        manager,
        title="Show each program's cap beside its budget",
        kind="improvement",
        who="A PA filer",
        pages="/budgets/",
        need="To see it",
    )
    work.edit(manager, coming, size="S")
    work.add_test(manager, coming, title="The cap is shown", steps="Open Budgets", expected="A Cap column")
    work.accept(manager, coming)
    coming = work.make_public(cpuc_admin, coming)
    approved = work.create_plan(cpuc_admin, name="1.4", expected_on=date(2028, 11, 5), note="Small improvements to Budgets.")
    work.plan_item(cpuc_admin, coming, approved)
    work.propose_plan(cpuc_admin, approved)
    work.mark_built(cpuc_admin, coming)  # ready for the CPUC's go or no-go
    # a release that went out, with its one work item done
    shipped = work.propose(
        manager,
        title="Name the filing year in the Budgets heading",
        kind="improvement",
        who="A PA filer",
        pages="/budgets/",
        need="To see it",
    )
    work.edit(manager, shipped, size="S")
    work.add_test(manager, shipped, title="The heading names the year", steps="Open Budgets", expected="Budgets for 2028")
    work.accept(manager, shipped)
    shipped = work.make_public(cpuc_admin, shipped)
    out = work.create_plan(cpuc_admin, name="1.3", expected_on=date(2028, 10, 1))
    work.plan_item(cpuc_admin, shipped, out)
    work.propose_plan(cpuc_admin, out)
    work.mark_built(cpuc_admin, shipped)
    work.release_goes(cpuc_admin, out, date(2028, 10, 2))
    return {
        "work_release_built": approved.pk,
        "work_release_out": out.pk,
        "work_done": shipped.pk,
        "work_known": known.pk,
        "work_coming": coming.pk,
        "work_release": release.pk,
        "work_release_draft": draft.pk,
        "work_planned": planned.pk,
        "work_item": item.pk,
        "work_proposed": proposed.pk,
        "work_declined": declined.pk,
        "role_template": consultant.pk,
        "feedback": new.pk,
        "feedback_closed": closed.pk,
        "feedback_asked": asked.pk,
        "feedback_settled": settled.pk,
    }


def _testing(cpuc_admin, analyst, built_release):
    """Testing: a loaded version of two short scripts, an open round with one script assigned to the analyst (one test passed,
    one failed with a note on a step, one typed and not saved) and the other not assigned, and a closed round."""
    from cedars.services.testing import service as testing

    def test(test_id, title, account, steps, expected, priority="P1"):
        return {
            "id": test_id,
            "title": title,
            "pri": priority,
            "acct": account,
            "pre": f"Signed in as {account}.",
            "steps": steps,
            "exp": expected,
        }

    site = "https://tests.example.org"
    version = testing.load_scripts(
        None,
        {
            "site": site,
            "how": ["Record a result for every test.", "For Failed or Blocked, say what you saw and what you expected."],
            "scripts": [
                {
                    "code": "PAF",
                    "num": "03",
                    "title": "PA filer",
                    "who": "Program administrator staff who prepare and file budgets, claims and monthly reports.",
                    "scope": "The Filings page, My queue and quarterly claims.",
                    "accounts": [
                        ["PG&E Filer", "Main account: read, submit and confirm for PG&E."],
                        ["SCE Filer", "For statewide claims."],
                    ],
                    "before": [f"A claim year is set up. See {site}/filings/."],
                    "order": [],
                    "sections": [
                        {
                            "title": "Your work, Filings and My queue",
                            "tests": [
                                test(
                                    "PAF-001",
                                    "Your work on the front page",
                                    "PG&E Filer",
                                    [f"Open {site}/."],
                                    "Your work shows My queue's top items.",
                                ),
                                test(
                                    "PAF-002",
                                    "The Filings page",
                                    "PG&E Filer",
                                    [
                                        f"Open {site}/filings/.",
                                        "Read PG&E's own filings at the top.",
                                        "Select a status badge for another PA.",
                                    ],
                                    "PG&E's own filings come first with Start, Continue or Open.",
                                ),
                            ],
                        },
                        {
                            "title": "Claims",
                            "tests": [
                                test(
                                    "PAF-003",
                                    "Upload a claims file",
                                    "PG&E Filer",
                                    [f"Open {site}/claims/.", "Upload test file (a)."],
                                    "The checks run.",
                                    "P2",
                                )
                            ],
                        },
                    ],
                },
                {
                    "code": "PUB",
                    "num": "01",
                    "title": "Public visitor",
                    "who": "Anyone, signed out.",
                    "scope": "The public pages.",
                    "accounts": [],
                    "before": [],
                    "order": [],
                    "sections": [
                        {"title": "Front page", "tests": [test("PUB-001", "The front page opens", "", [f"Open {site}/."], "It shows.")]}
                    ],
                },
            ],
        },
        "2026-11-12",
    )
    today = timezone.localdate()
    open_round = testing.create_campaign(
        cpuc_admin,
        name="Release 0.3 acceptance test",
        version=version,
        starts_on=today,
        ends_on=today + timedelta(days=14),
        note="Everything in release 0.3.",
    )
    paf = version.scripts.get(code="PAF")
    run = testing.assign(cpuc_admin, open_round, paf, analyst)
    first, second, third = paf.tests.all()
    testing.record(run, first, outcome="passed")
    testing.save_draft(run, third, outcome="blocked", comment="Test file (a) is not on the site yet.")  # typed, not saved
    testing.record(
        run, second, outcome="failed", comment="The badge opens the wrong PA's filing.", step_notes=["", "", "Opened SCE for SDG&E"]
    )
    closed = testing.create_campaign(cpuc_admin, name="Release 0.2 retest", version=version, starts_on=today - timedelta(days=40))
    old = testing.assign(cpuc_admin, closed, version.scripts.get(code="PUB"), analyst)
    testing.record(old, old.script.tests.get(), outcome="na", comment="")
    testing.close_campaign(cpuc_admin, closed, "Release 0.2 shipped.")
    from cedars.services.testing.models import Finding

    finding = Finding.objects.filter(result__assignment=run, feedback__isnull=False).order_by("pk").first()
    # the built release's acceptance testing: its work item's tests name a passed and a failed test of the open round, which is
    # the release's round (its first test names none and is checked by hand)
    from cedars.services.work import service as work
    from cedars.services.work.models import ReleasePlan

    plan = ReleasePlan.objects.get(pk=built_release)
    item = plan.items.get()
    work.add_test(cpuc_admin, item, title="My queue lists the filing", steps="Open My queue", expected="It is listed", library_id="PAF-001")
    work.add_test(cpuc_admin, item, title="The badge opens the filing", steps="Choose the badge", expected="It opens", library_id="PAF-002")
    plan.campaign = open_round
    plan.save()
    return {
        "testing_round": open_round.pk,
        "testing_closed": closed.pk,
        "testing_run": run.pk,
        "testing_old_run": old.pk,
        "testing_finding": finding.feedback_id,  # a failed result of the open run, in the requests inbox
    }


def _admin_drafts(rules):
    """Gap 10: a draft copy of the published rules with a changed rule, and the sector value list with a published
    version and a draft that adds a code. Made directly (the scene has no engine to copy the shipped list from)."""
    from cedars.services.dictionary.models import Code, ValueList, ValueListVersion

    draft = RuleSet.objects.create(
        code="claims", label="Quarterly claims", effective_from=date(2027, 1, 1), based_on=rules, reason="D.26-01-001", source="Copied"
    )
    for r in rules.rules.all():
        Rule.objects.create(
            rule_set=draft,
            **{f: getattr(r, f) for f in ("rule_id", "severity", "table", "field", "message", "fix", "kind", "definition", "modules")},
        )
    Rule.objects.filter(rule_set=draft, rule_id="W4d5e6f").update(rule_id="V7a8b9c", severity="reject", replaces="W4d5e6f")
    sector = ValueList.objects.create(name="sector", label="Sector")
    v1 = ValueListVersion.objects.create(value_list=sector, number=1, based_on="the list shipped with ReCET")
    rows = [("Residential", 2019, None), ("Commercial", 2019, None), ("Res", 2013, 2018)]
    Code.objects.bulk_create(Code(version=v1, code=c, start_year=a, end_year=b) for c, a, b in rows)
    ValueListVersion.objects.filter(pk=v1.pk).update(status="published", effective_from=date(2026, 1, 1), reason="First version")
    v2 = ValueListVersion.objects.create(value_list=sector, number=2, based_on="version 1")
    Code.objects.bulk_create(Code(version=v2, code=c, start_year=a, end_year=b) for c, a, b in rows)
    new = Code.objects.create(version=v2, code="Tribal", description="Tribal communities", start_year=2028, added_in_draft=True)
    return draft, new.pk


def _documents(cpuc_admin, cpuc, pge, hvac, community, pge_admin, analyst):
    """The library: an EM&V report published with a newer version waiting, a PA's joint memo not yet published, a download of each
    kind. The value lists are seeded by a migration, which the transactional tests flush, so they are seeded again here."""
    import importlib

    from django.apps import apps
    from django.core.files.uploadedfile import SimpleUploadedFile

    from cedars.modules.documents import comments, deliverables, studies, subscriptions
    from cedars.modules.documents import service as documents
    from cedars.modules.documents.models import AttributeOption, Document, LegacyLink

    importlib.import_module("cedars.modules.documents.migrations.0002_value_lists").seed(apps, None)
    importlib.import_module("cedars.modules.documents.migrations.0005_study_lists").seed(apps, None)

    def opt(code, label):
        return AttributeOption.objects.get(attribute_list__code=code, label=label)

    def files(*names):
        return [documents.Upload(n, SimpleUploadedFile(n, b"%PDF-1.7 scene")) for n in names]

    documents.retire_option(cpuc_admin, opt("portfolio_cycle", "2006-2008"), reason="closed cycle")
    work_order = studies.add_work_order(cpuc_admin, number="ED_D_Res_1", name="Residential impact evaluations", firm_name="An evaluator")
    task = studies.add_task(cpuc_admin, work_order, "Task 3: HVAC")
    study = studies.create_study(
        cpuc_admin,
        cpuc,
        studies.StudyData(
            title="Residential HVAC impact evaluation",
            manager=cpuc,
            lead=opt("study_lead", "CPUC"),
            study_type=opt("study_type", "Impact Evaluation"),
            sectors=[opt("sector", "Residential")],
            funding_cycles=[opt("portfolio_cycle", "2022"), opt("portfolio_cycle", "2023")],
            budget=850000,
            status=opt("study_status", "Data/Analysis"),
            work_order=work_order,
            description="Gross and net savings of residential HVAC measures.",
            next_activity="Draft report",
            next_activity_due=date.today() + timedelta(days=20),
            contacts="Evaluation contractor's project manager",
        ),
    )
    study.psr = {
        "project": study.number,
        "study_id": study.study_id,
        "fields": {"Study manager": "DNV GL", "Group": "Cross-Cutting (Group B)"},
    }
    study.save(update_fields=["psr"])
    studies.change_study(
        cpuc_admin,
        study,
        studies.StudyData(
            title=study.title,
            manager=cpuc,
            lead=study.lead,
            study_type=study.study_type,
            sectors=list(study.sectors.all()),
            funding_cycles=list(study.funding_cycles.all()),
            budget=900000,
            status=opt("study_status", "Draft Report"),
            work_order=work_order,
            description=study.description,
        ),
        reason="Draft report delivered",
    )
    studies.set_coverage(cpuc_admin, study, hvac, 2022, 2024, whole=False, note="Heat pumps and furnaces")
    report = documents.create_document(
        cpuc_admin,
        cpuc,
        "emv",
        documents.Details(
            opt("deliverable_type", "Final Evaluation Report"),
            "PY2022-2024 Residential HVAC impact evaluation",
            summary="Gross and net savings of residential HVAC measures, program years 2022 to 2024.",
            pas=[pge],
            programs=[hvac],
            first_year=2022,
            last_year=2024,
            attributes=[opt("study_type", "Impact Evaluation"), opt("sector", "Residential"), opt("study_lead", "CPUC")],
            study=study,
            work_order=work_order,
            task=task,
        ),
        files("hvac_impact_final.pdf", "hvac_impact_appendices.pdf"),
        publish=True,
    )
    documents.add_version(cpuc_admin, cpuc, report, files("hvac_impact_final_rev1.pdf"), reason="Table 4-2 corrected")
    Document.objects.filter(pk=report.pk).update(pda_id=4210, calmac_id="CPU0213.01")  # as the PDA migration leaves it
    memo = documents.create_document(
        None,  # as an import would file it; PG&E's members file their own
        pge,
        "pa",
        documents.Details(opt("pa_report_type", "Joint Cooperation Memo"), "PG&E and BayREN Joint Cooperation Memo 2026", first_year=2026),
        files("jcm_2026.pdf"),
    )
    documents.create_document(  # a placeholder implementation plan, shown on the program's page
        None,
        pge,
        "program",
        documents.Details(
            opt("program_file_type", "Implementation plan"), "Residential HVAC implementation plan", programs=[hvac], first_year=2028
        ),
        files("hvac_ip_placeholder.pdf"),
        publish=True,
        placeholder=True,
    )
    f = report.versions.get(number=1).files.first()
    documents.record_download(None, f)
    documents.record_download(cpuc_admin, f, viewed=True)
    # A deliverable: a draft workplan commented on, the final results, PG&E asked to respond; a second one with its comments open now.
    today = date.today()
    plan = documents.create_document(
        cpuc_admin,
        cpuc,
        "emv",
        documents.Details(opt("deliverable_type", "Evaluation Plan"), "Residential HVAC impact evaluation deliverable", study=study),
        files("workplan_draft.pdf"),
        publish=True,
        deliverable=True,
        stage="draft_workplan",
        comment_period=(today - timedelta(days=3), today + timedelta(days=11)),
    )
    question = comments.post(
        community,
        None,
        plan.versions.get(),
        comments.NewComment("question", "Baseline year", "Which baseline year does the workplan use?", section="Page 12"),
    )
    comments.respond(cpuc_admin, cpuc, question, "2019, as section 3 says.")
    comments.post(
        community, None, plan.versions.get(), comments.NewComment("comment", "Sample frame", "Please include heat pump water heaters.")
    )
    comments.set_period(cpuc_admin, plan.versions.get(), today - timedelta(days=30), today - timedelta(days=1), reason="closed")
    documents.add_version(cpuc_admin, cpuc, plan, files("results_final.pdf"), reason="Final results", publish=True, stage="final_results")
    documents.add_version(cpuc_admin, cpuc, plan, files("results_final_rev1.pdf"), reason="Table 5 corrected", stage="final_results")
    deliverables.request_responses(cpuc_admin, plan, [pge], today + timedelta(days=30))
    service.grant(pge_admin, analyst, pge, "documents.submit")  # files PG&E's response
    open_plan = documents.create_document(
        cpuc_admin,
        cpuc,
        "emv",
        documents.Details(opt("deliverable_type", "Draft Report"), "Commercial lighting market study", study=study),
        files("draft_results.pdf"),
        publish=True,
        deliverable=True,
        stage="draft_results",
        comment_period=(today - timedelta(days=1), today + timedelta(days=13)),
    )
    # Search by a file's text, key dates on the home page, and subscriptions.
    documents.create_document(
        cpuc_admin,
        cpuc,
        "guidance",
        documents.Details(opt("guidance_type", "Guidance document"), "Field verification guidance"),
        [documents.Upload("field_checks.txt", SimpleUploadedFile("field_checks.txt", b"Refrigerant charge checks for heat pumps & AC."))],
        publish=True,
    )
    subscriptions.add_key_date(
        cpuc_admin,
        today + timedelta(days=6),
        "EM&V stakeholder workshop",
        detail="Draft results of the HVAC study.",
        link="https://www.cpuc.ca.gov/",
    )
    subscriptions.add_key_date(cpuc_admin, today - timedelta(days=4), "Workplan comments closed")
    subscriptions.subscribe(community, collection="emv")
    subscriptions.subscribe(community, option=opt("sector", "Residential"), channel="in_app")
    subscriptions.subscribe(community, study=study)
    subscriptions.subscribe(community, work_order=work_order)
    subscriptions.subscribe(cpuc_admin, collection="guidance")
    return {
        "document": report,
        "document_draft": memo,
        "study": study.number,
        "work_order": work_order.pk,
        "deliverable": plan.pk,
        "deliverable_open": open_plan.pk,
        "legacy_link": LegacyLink.objects.create(path="/guidance-document/hvac-impact", document=report).pk,
    }


def _downloads(community):
    """Background record downloads: one ready (the file made from the forecast records) and one queued."""
    from cedars.modules.data import jobs, records

    page = records.page(records.from_params({"dataset": ["forecast"]}), limit=0)
    ready = jobs.request(community, page, "csv")
    jobs.run(jobs._claim())
    queued = jobs.request(community, page, "parquet")
    return {"ready_download": ready.pk, "queued_download": queued.pk}


def _saved_views(community, cpuc_admin, pge_admin, pge):
    """Saved views: one of the community account's, shared by name and asked to be published, with a history; one published; its own
    default record columns."""
    from cedars.modules.data import saved
    from cedars.services.notifications import service as notifications

    view = saved.save(community, name="Residential lighting", page="overview", query="by=program&sector=Residential", description="Mine")
    saved.share_with(community, view, pge_admin.email)
    saved.request_publication(community, view, "The working group asked for it")
    # The administrators read the request's notification: an unread count on the bell would widen the header that
    # test_the_full_header_stays_on_one_row_at_1280 measures for cpuc_admin.
    notifications.mark_read(cpuc_admin)
    shown = saved.save(pge_admin, name="PG&E by sector", page="overview", query="by=sector&pa=PGE")
    saved.set_organisation(pge_admin, shown, pge)
    saved.publish(cpuc_admin, shown, "For the quarterly report")
    saved.set_default_columns(community, ["CEInputID", "PrgID", "TotalSystemBenefit"])
    return {"saved_view": view.pk, "published_view": shown.pk}


def _publication_hold(pge):
    """A published filing whose snapshot the scan for personal information held, for the Publication holds pages. Not
    released, so the dashboards' releases are unchanged."""
    from cedars.services.snapshots.models import PIIScan, Snapshot
    from cedars.services.submissions.models import SubmissionVersion

    version = (
        SubmissionVersion.objects.filter(status="published", snapshot__isnull=True, submission__organisation=pge)
        .exclude(origin="imported")
        .order_by("pk")
        .first()
    )
    snap = Snapshot(dataset="claims", version=version, organisation=pge, rows=6, bytes=1, sha256="ab" * 32)
    snap.key = f"claims/{snap.id}/results.parquet"
    snap.save()
    finding = {"column": "MeasDescription", "pattern": "phone", "records": 1, "examples": ["4**-***-****"], "record_ids": ["M6"]}
    PIIScan.objects.create(
        snapshot=snap,
        outcome="held",
        findings=[finding],
        columns=["MeasDescription"],
        skipped=["CEInputID", "PrgID"],
        patterns=["email", "phone"],
        scanned_at=timezone.now(),
    )
    return {"held_snapshot": snap.pk}


def _dashboard_data(version, pge):
    """The portfolio dashboard's forecast: a snapshot of the confirmed TUAL with measure-level results, released."""
    from cedars.services.snapshots import service as snapshots
    from cedars.services.snapshots.models import Snapshot

    from ..test_data_query import results_file

    data = results_file()
    snap = Snapshot(dataset="forecast", version=version, organisation=pge, rows=5, bytes=len(data), sha256="ab" * 32)
    snap.key = f"forecast/{snap.id}/results.parquet"
    storage.store("snapshots").put_bytes(snap.key, data)
    snap.save()
    snapshots.rebuild("forecast", "scene")


def _budgets(cpuc_admin, pge, pge_admin, analyst, make_user):
    """A TUAL priced, confirmed and published, and an MCAL whose upload has rejected records. The scene's impact-profile pack is a
    draft, which a filing's run refuses, so the TUAL's run is recorded as the Calculations module records a finished one."""
    from cedars.modules.budgets import service as budgets

    from ..test_budgets import group_sums, job

    for p in ("budgets.submit", "budgets.confirm"):
        service.grant(pge_admin, analyst, pge, p)
    registry.create_program(pge_admin, prg_id="PGE_Com_Ltg", administrator=pge, valid_from=date(2024, 1, 1), name="Commercial lighting")
    tual = budgets.add_filing(
        cpuc_admin, first_year=2028, kind="True-up advice letter (TUAL)", due_at=timezone.now() + timedelta(days=30), acc_version="2026"
    )
    mcal = budgets.add_filing(
        cpuc_admin, first_year=2028, kind="Mid-cycle advice letter (MCAL)", due_at=timezone.now() + timedelta(days=400), acc_version="2026"
    )
    application = budgets.add_filing(  # no PA has started it, so its program years still change on its calendar page
        cpuc_admin,
        first_year=2032,
        last_year=2039,
        name="2032-2039 Business plan application",
        kind="Business plan application",
        due_at=timezone.now() + timedelta(days=700),
        acc_version="2026",
    )
    v = budgets.upload(analyst, tual, pge, job(), "tual.zip")
    key = "runs/scene/out/_results/group_sums2_measure_level_run.parquet"
    storage.store("results").put_bytes(key, group_sums())
    details = {"job_sha256": budgets.job_file(v)["sha256"], "acc": "2026", "release": "0.1.80", "results": {"group_sums": key}}
    v = submissions.record_calculation(None, v, run="scene", input_hash="h", details=details)
    v = budgets.confirm(analyst, v)
    _dashboard_data(v, pge)
    bad = job(costs=["PGE_Res_HVAC|2027|2027Q1|PGE|1|0|0|0|0|0|0|0|0|0|0"], measures=["M1|NOPE|2028Q1|1|0|0|0|0"])
    draft = budgets.upload(analyst, mcal, pge, bad, "mcal.zip")
    from cedars.services.specifications import service as specifications

    doc = specifications.stored_starting("budget_filing")  # a later version, for the page that moves the TUAL's set to it
    doc["version"]["name"] = "Budget filings, August update"
    later = specifications.load(doc)
    return {
        "later_budget_spec": later,
        "tual": tual,
        "mcal": mcal,
        "application": application,
        "budget_version": v,
        "budget_draft": draft,
        **_fund_shifts(cpuc_admin, pge, analyst, tual.cycle, make_user),
    }


def _monthly(cpuc_admin, pge, pge_admin, analyst):
    """2028's monthly reports: January priced (estimates recorded as the Calculations module records a finished run), confirmed and
    published against the TUAL's operating budget; February uploaded with rejected records. Every month is open now."""
    from cedars.modules.monthly import service as monthly
    from cedars.services.submissions.models import Deadline

    from ..test_budgets import group_sums
    from ..test_monthly import report

    for p in ("monthly.submit", "monthly.confirm"):
        service.grant(pge_admin, analyst, pge, p)
    monthly.set_up_year(cpuc_admin, year=2028, acc_version="2026", due_day=20)
    Deadline.objects.filter(module="monthly").update(opens_at=None, due_at=timezone.now() + timedelta(days=30))
    jan, feb, mar = monthly.months(2028)[:3]
    v = monthly.upload(analyst, jan, pge, report(), "january.zip")
    key = "runs/monthly/out/_results/group_sums2_measure_level_run.parquet"
    storage.store("results").put_bytes(key, group_sums())
    details = {"job_sha256": monthly.job_file(v)["sha256"], "acc": "2026", "release": "0.1.80", "results": {"group_sums": key}}
    v = submissions.record_calculation(None, v, run="monthly", input_hash="h", details=details)
    v = monthly.confirm(analyst, v)
    bad = report("202802", commitments=["PGE|NOPE|202802|0|0|1|0|0|0|0|0|0|", "PGE|PGE_Res_HVAC|202801|0|0|1|0|0|0|0|0|0|"])
    draft = monthly.upload(analyst, feb, pge, bad, "february.zip")
    return {"monthly_jan": jan, "monthly_feb": feb, "monthly_mar": mar, "monthly_version": v, "monthly_draft": draft}


def _corrections(cpuc_admin, pge, analyst, budgets_scene, monthly_scene):
    """A business plan corrected after its due date and April's monthly report corrected after its due date: each correction's
    publication writes its change letter. Neither touches the filings the other pages show."""
    from cedars.modules.budgets import service as budgets
    from cedars.modules.monthly import service as monthly

    from ..test_budgets import job
    from ..test_monthly import report

    plan = budgets.add_filing(
        cpuc_admin, first_year=2028, kind="Business plan application", due_at=timezone.now() - timedelta(days=60), acc_version="2026"
    )
    key = "runs/scene/out/_results/group_sums2_measure_level_run.parquet"
    april = monthly.months(2028)[3]
    reopen = {m: submissions.policy(m).reopen_after_due for m in ("budgets", "monthly")}
    for m in reopen:
        submissions.set_policy(cpuc_admin, m, reopen_after_due="open")

    def priced(module, v, run):
        details = {"job_sha256": module.job_file(v)["sha256"], "acc": "2026", "release": "0.1.80", "results": {"group_sums": key}}
        return submissions.record_calculation(None, v, run=run, input_hash=run, details=details)

    v = budgets.confirm(analyst, priced(budgets, budgets.upload(analyst, plan, pge, job(), "plan.zip"), "plan1"))
    submissions.request_reopen(analyst, v.submission, "The lighting program's marketing was left out")
    more = job(
        costs=[
            "PGE_Res_HVAC|2028|2028Q1|PGE|1000|500|200|0|0|0|0|100|0|5000|0",
            "PGE_Res_HVAC|2029|2029Q1|PGE|1100|500|200|0|0|0|0|100|0|0|0",
            "PGE_Com_Ltg|2028|2028Q1|PGE|300|0|900|0|0|0|0|0|0|0|0",
        ]
    )
    v2 = budgets.confirm(analyst, priced(budgets, budgets.upload(analyst, plan, pge, more, "plan_correction.zip"), "plan2"))
    m = monthly.upload(analyst, april, pge, report("202804", measures=[]), "april.zip")
    monthly.price(analyst, m)
    m = monthly.confirm(analyst, SubmissionVersion.objects.get(pk=m.pk))
    submissions.move_deadline(cpuc_admin, april, timezone.now() - timedelta(days=1), "the scene's correction")
    submissions.request_reopen(analyst, m.submission, "A late lighting invoice")
    lighting = "PGE_Com_Ltg|2028|2028Q2|PGE|450|0|0|0|0|0|0|0|0|50|0"
    m2 = monthly.upload(analyst, april, pge, report("202804", measures=[], costs=[lighting]), "april_correction.zip")
    monthly.price(analyst, m2)
    m2 = monthly.confirm(analyst, SubmissionVersion.objects.get(pk=m2.pk))
    for module, policy in reopen.items():
        submissions.set_policy(cpuc_admin, module, reopen_after_due=policy)
    return {"budget_letter": v2.budget_change_letter.pk, "monthly_letter": m2.monthly_change_letter.pk}


def _follows(pge_admin, community, pge, hvac):
    """What the notification settings page shows filled in: chosen PAs, a followed program, reminders; a community member who follows
    a program from its page."""
    notifications.set_follows(pge_admin, pa_scope="chosen", pas=[pge], programs=[hvac])
    notifications.set_reminders(pge_admin, [(14, "budgets", "email"), (2, "", "in_app")])
    notifications.subscribe(pge_admin, "submission.published", module="budgets")
    notifications.follow_program(community, hvac)


def _fund_shifts(cpuc_admin, pge, analyst, cycle, make_user):
    """A shift in effect, a statewide one waiting for its co-funder (SCE, by a confirmed allocation version), an unbalanced draft and a
    statewide draft whose lead PA has covered part of its portion."""
    from cedars.modules.budgets import shifts

    from ..test_fund_shifts import FACTORS, L

    registry.confirm_allocation(cpuc_admin, registry.import_allocation_csv(cpuc_admin, FACTORS.encode(), label="SW X", purpose="filing"))
    sw_x = registry.create_program(cpuc_admin, prg_id="SW_X", administrator=None, statewide=True, valid_from=date(2024, 1, 1), name="SW X")
    from cedars.services.accounts.models import Organisation

    sce = Organisation.objects.get(code="SCE")
    # PG&E leads SW_X; PG&E's and SCE's IDs of it follow it (the statewide program as the source of truth)
    registry.set_lead(cpuc_admin, sw_x, pge, "PG&E leads SW_X")
    for org, name in ((pge, "Statewide X"), (sce, "SCE's X")):
        registry.create_program(
            cpuc_admin, prg_id=f"{org.code}_SW_X", administrator=org, valid_from=date(2024, 1, 1), name=name, segment="market_support"
        )
    registry.follow_statewide(None, sw_x, effective=date(2026, 1, 1), reason="the scene", apply=True)
    registry.create_program(cpuc_admin, prg_id="SCE_Ind", administrator=sce, valid_from=date(2024, 1, 1), name="Industrial")
    sce_admin, sce_user = make_user("admin@sce.example.org", "Addy Min"), make_user("budgets@sce.example.org", "Sky Edison")
    service.grant(cpuc_admin, sce_admin, sce, perms.ORG_ADMIN)
    service.grant(sce_admin, sce_user, sce, "budgets.confirm")
    made = {}
    for key, title, lines, submit in [
        ("shift_effective", "Into residential HVAC", L(("PGE_Res_HVAC", 2029, 100), ("PGE_Com_Ltg", 2028, -100)), True),
        ("shift_waiting", "Into SW X", L(("SW_X", 2028, 50), ("PGE_Com_Ltg", 2028, -30)), True),
        ("shift_draft", "Not balanced yet", L(("PGE_Res_HVAC", 2028, 10), ("PGE_Com_Ltg", 2028, -5000)), False),
        ("shift_sw_draft", "More for SW X", L(("SW_X", 2028, 40), ("PGE_Com_Ltg", 2028, -10)), False),
    ]:
        s = shifts.create(analyst, pge, cycle, title=title, reason="the scene's shift")
        shifts.set_lines(analyst, s, lines)
        made[key] = (shifts.submit(analyst, s) if submit else s).pk
    return {**made, "sce_user": sce_user}


def _claims(cpuc_admin, pge, pge_admin, analyst, pii_filer):
    """2028's claims: Q1 priced (recorded as the Calculations module records a finished run), confirmed and published, then corrected
    after its due date (a claim withdrawn, with its change letter) with its PII kept in the vault; Q2 uploaded with rejected records (an
    unknown program, another PA's claim) and a PII file that failed its checks; Q3 not started. The analyst and pii_filer already hold
    the claims grants, pii_filer the approved PII grant too."""
    from unittest import mock

    from cedars.modules.claims import service as claims

    from ..test_budgets import group_sums
    from ..test_claims import claim, claims_zip, row, tables

    due = {kind: timezone.now() + timedelta(days=30 * (i + 1)) for i, (kind, _) in enumerate(claims.PERIODS)}
    claims.add_year(cpuc_admin, year=2028, acc_version="2026", due=due)
    q1, q2, q3 = claims.periods(2028)[:3]
    first = tables(
        claim("PGE-2028-001", prg="PGE_Res_HVAC"),
        claim("PGE-2028-002", prg="PGE_Res_HVAC", NumUnits="4"),
        ProgramCost=[row("ProgramCost", PrgID="PGE_Res_HVAC")],
        Site=[row("Site", SiteID="PGE-S1")],
        ContactClaim=[row("ContactClaim", ClaimID=c, ContactID="PGE-C1") for c in ("PGE-2028-001", "PGE-2028-002")],
    )
    # the accessibility job runs without the engine, so the claims rule set's findings are left out here (tests/test_claims.py runs them)
    for c in first["Claim"]:
        c["ProjectID"] = "PGE-P1"  # two meters of one project (the project key)
        c["CMPA_ApplicationID"] = "PGE-APP-1"  # a custom claim's application
    no_rules = mock.patch.object(claims, "_rule_findings", return_value=([], [], ""))
    with no_rules:
        v = claims.upload_claims(analyst, q1, pge, claims_zip(first, full=True), "q1.zip")
    key = "runs/claims/out/_results/group_sums2_measure_level_run.parquet"
    storage.store("results").put_bytes(key, group_sums())
    details = {"job_sha256": v.findings["job_sha256"], "acc": "2026", "release": "0.1.80", "results": {"group_sums": key}}
    v = submissions.record_calculation(None, v, run="claims", input_hash="h", details=details)
    v = claims.confirm(analyst, v)
    # Q1 corrected after its due date: PGE-2028-002 withdrawn, PGE-2028-001's units changed; its publication writes a change letter
    submissions.move_deadline(cpuc_admin, q1, timezone.now() - timedelta(days=1), "the scene's correction")
    reopen = submissions.policy("claims").reopen_after_due
    submissions.set_policy(cpuc_admin, "claims", reopen_after_due="open")
    v2 = claims.request_reopen(analyst, v.submission, "PGE-2028-002 was canceled; PGE-2028-001 had 12 units")
    submissions.set_policy(cpuc_admin, "claims", reopen_after_due=reopen)
    kept = claim("PGE-2028-001", prg="PGE_Res_HVAC", NumUnits="12")
    kept["Claim"][0].update(ProjectID="PGE-P1", CMPA_ApplicationID="PGE-APP-1")
    fixed = tables(
        kept,
        ProgramCost=first["ProgramCost"],
        Site=first["Site"],
        ContactClaim=first["ContactClaim"][:1],  # the withdrawn claim's records are left as they were filed
        Withdrawal=[row("Withdrawal", ClaimID="PGE-2028-002", WithdrawalReason="The customer canceled the project")],
    )
    with no_rules:
        v2 = claims.upload_claims(analyst, q1, pge, claims_zip(fixed, full=True), "q1_correction.zip")
    contacts = {"PII_Contact.csv": "ContactID,ContactName,ContactEmail\nPGE-C1,A. Customer,a@example.com\n",
                "PII_Site.csv": "SiteID,SiteAddress,ElectricServiceAccountID\nPGE-S1,1 Market St,1234567890\n"}  # fmt: skip
    claims.upload_pii(pii_filer, v2, _zip(contacts), "pii.zip", "mfa")
    details = {**details, "job_sha256": v2.findings["job_sha256"]}
    v2 = claims.confirm(analyst, submissions.record_calculation(None, v2, run="claims2", input_hash="h2", details=details))
    bad = tables(claim("PGE-2028-003", prg="NOPE", quarter="2028Q2"), claim("SCE-2028-1", prg="PGE_Res_HVAC", quarter="2028Q2"))
    with no_rules:
        q2v = claims.upload_claims(analyst, q2, pge, claims_zip(bad, full=True), "q2.zip")
    wrong = {"PII_Contact.csv": "ContactID,ContactName,ContactPhoneNumber\nPGE-C9,A. Customer,415-555-0100\n",
             "PII_Site.csv": "SiteID,SiteAddress\nPGE-S1,1 Market St\n"}  # fmt: skip
    claims.upload_pii(pii_filer, q2v, _zip(wrong), "pii.zip", "mfa")
    # 2029's Q1 uploaded and priced, waiting to be confirmed: the filing page and the version page both offer Confirm and publish
    claims.add_year(cpuc_admin, year=2029, acc_version="2026", due={k: d + timedelta(days=365) for k, d in due.items()})
    next_q1 = claims.periods(2029)[0]
    priced = tables(
        claim("PGE-2029-001", prg="PGE_Res_HVAC", quarter="2029Q1"),
        ProgramCost=[row("ProgramCost", PrgID="PGE_Res_HVAC", PrgYear="2029", ClaimYearQuarter="2029Q1")],
        Site=first["Site"],
        ContactClaim=[row("ContactClaim", ClaimID="PGE-2029-001", ContactID="PGE-C1")],
    )
    priced["Claim"][0]["CMPA_ApplicationID"] = "PGE-APP-2"
    with no_rules:
        q4v = claims.upload_claims(analyst, next_q1, pge, claims_zip(priced, full=True), "2029_q1.zip")
    details = {**details, "job_sha256": q4v.findings["job_sha256"]}
    q4v = submissions.record_calculation(None, q4v, run="claims2029", input_hash="h2029", details=details)
    # the filing's discussion: CPUC staff ask, with a file; PG&E answers, so the reply waits on the claims approver's queue
    from cedars.services.submissions import comments

    note = ("review_notes.txt", io.BytesIO(b"PGE-2028-002: 4 units filed, 3 installed."))
    comments.post(cpuc_admin, v, "Please check PGE-2028-002's unit count before the next quarter.", [note])
    comments.post(analyst, v, "It was canceled.\nThe correction withdraws it.")
    restatement = _restatement(analyst, pge, v2, group_sums)
    # correcting the Q2 draft's records in place: a partial correction waiting in its preview
    from cedars.services.submissions import corrections

    fix = _zip({"Measure.csv": "ClaimID,PrgID,NumUnits\nPGE-2028-003,PGE_Res_HVAC,4\n",
                "Delete.csv": "Table,ClaimID\nClaim,SCE-2028-1\nMeasure,SCE-2028-1\n"})  # fmt: skip
    with no_rules:
        preview = corrections.preview(analyst, q2v, fix, "q2_fix.zip")
    return {
        "restatement": restatement,
        "claims_draft": q2v,
        "claims_preview": preview.token,
        "claims_q1": q1,
        "claims_q2": q2,
        "claims_q3": q3,
        "claims_next_q1": next_q1,
        "claims_priced": q4v,
        "claims_sw_q1": claims.periods(2028, statewide=True)[0],
        "claims_version": v,
        "claims_corrected": v2,
        "claims_letter": v2.change_letter,
    }


def _restatement(analyst, pge, v, group_sums):
    """The corrected Q1 restated on the 2024 ACC for PG&E, both runs finished, so the page shows the split."""
    from cedars.modules.calculations import service as calculations
    from cedars.modules.calculations.models import Run
    from cedars.modules.claims import restatements

    rs = restatements.start(analyst, v, organisation=pge, release="0.1.78", acc_version="2024", reason="The 2024 ACC's effect")
    for role, scale in (("bridge", 1.1), ("restated", 1.4)):
        run = Run.objects.get(pk=rs.runs[role])
        calculations.mark_started(run, worker="scene")
        storage.store("results").put_bytes(run.storage_prefix + "out/_results/group_sums2_measure_level_run.parquet", group_sums(scale))
        calculations.finish(run, exit_code=0, receipt={"packs": {"files": {}}})
    restatements.refresh(rs)
    return rs


def _legacy():
    """Legacy CEDARS years loaded from made-up downloads as the load commands load them: 2023's claims (PG&E's, with a PAC benefit that
    differs from ratio x cost so the reconciliation shows a difference, and the statewide unallocated claims) and the 2021 budget filing."""
    import tempfile

    from cedars.modules.budgets import legacy as budget_legacy
    from cedars.modules.claims import legacy as claims_legacy
    from cedars.services.legacy import service as staging

    from ..legacy_fixtures import csv_text, filing_row, legacy_claim, manifest_row, manifest_text, write_zip

    folder = Path(tempfile.mkdtemp())
    pge_claims = [
        legacy_claim("PGE-2023-0001", "PGE", "PGE_Com_Legacy", 2023),
        legacy_claim("PGE-2023-0002", "PGE", "PGE_Com_Legacy", 2023, **{"PAC Benefits": "49.0"}),
    ]
    statewide = [legacy_claim("SW-2023-0001", "SW", "SW_HVAC_Legacy", 2023)]
    files = [
        ("claims", "2023", "all", write_zip(folder / "claims/all_2023.zip", {"all.csv": csv_text("claims_b", pge_claims)})),
        ("claims", "2023", "SW", write_zip(folder / "claims/sw_2023.zip", {"sw.csv": csv_text("claims_b", statewide)})),
        (
            "filings",
            "2021",
            "all",
            write_zip(
                folder / "filings/all_2021.zip", {"f.csv": csv_text("filings", [filing_row("PGE-2021-1", "PGE", "PGE_Com_Legacy", 2021)])}
            ),
        ),
    ]
    assert staging.stage(None, manifest_text([manifest_row(*f) for f in files]), folder).ok
    assert claims_legacy.load(2023).published == ["PGE", "SW"]
    assert budget_legacy.load(budget_legacy.BY_KEY["2021"]).published == ["PGE"]
    versions = SubmissionVersion.objects.filter(origin=SubmissionVersion.Origin.IMPORTED).select_related("submission__organisation")
    claims_pge = versions.get(submission__deadline__module="claims", submission__organisation__code="PGE")
    return {
        "legacy_claims": claims_pge,
        "legacy_claims_sw": versions.get(submission__deadline__module="claims", submission__organisation__code="SW"),
        "legacy_claims_period": claims_pge.submission.deadline,
        "legacy_budget": (budget := versions.get(submission__deadline__module="budgets")),
        "legacy_filing": budget.submission.deadline,
    }


def _etrm(cpuc_admin):
    """The eTRM sample download as a published permutations pack (the deemed checks' source)."""
    from cedars.services.refdata import etrm

    sample = Path(__file__).parent.parent / "data" / "etrm_permutations_export.csv"
    return refdata.publish_pack(cpuc_admin, etrm.load(cpuc_admin, [sample], label="eTRM published permutations", version="2026-10-30"))


SCENE_SET = """\
schema_version: 1
id: EE-2028-neb
workstream: EE
version: '2026-11-03'
label: ''
description: EE cost tests with a health benefit.
draft: true
program_years: {from: 2028, to: null}
pricings:
  primary: {label: TRC avoided costs, acc_rows: trc, discount_rate_quarterly: DiscountRateQtr, discount_rate_annual: DiscountRateAnnual,
            suffix: '', participant_suffix: ''}
streams:
  ElecBen: {source: engine, kind: benefit, fuel: elec, pricings: [primary], naming: suffix, gross: divide_ntg, unit: $ (PV),
            definition: Electric avoided-cost benefits.}
  RebatesandIncentsPV: {source: engine, kind: cost, pricings: [primary], naming: participant_suffix, gross: same, unit: $ (PV),
                        definition: Rebates and incentives.}
  NEBHealth: {source: input, kind: benefit, columns: [UnitHealthBens], basis: one_time, ntg: kwh, market_effects: benefits,
              pricings: [primary], naming: none, gross: divide_ntg, unit: $, definition: Health benefits per unit.}
  ProgramCosts: {source: program, kind: cost, unit: $ (PV), definition: The program's costs.}
aggregates:
  NetElec: {pricing: primary, plus: [ElecBen, NEBHealth], minus: [], unit: $ (PV), definition: Electric and health benefits.}
tests:
  PAC: {label: Program Administrator Cost, pricing: primary, benefits: [ElecBen, NEBHealth], costs: [RebatesandIncentsPV],
        program_costs: {share: positive_benefits}, headline: true, definition: The administrator's costs.}
"""


def _retail_rates(cpuc_admin, pge, pge_admin):
    """PG&E's 2026 ACC rates: a published version 1 and a draft 10% higher, so the set page shows the draft's checks, Publish and
    the differences; PG&E's administrator keeps and publishes the rates. Built from small tables (this job has no engine)."""
    from cedars.services.refdata import rates

    service.grant(None, pge_admin, pge, perms.RATES_MANAGE, reason="keeps the rates")
    service.grant(None, pge_admin, pge, perms.RATES_PUBLISH, reason="publishes the rates")
    rate_set = rates.set_for(pge, 2026)

    def tables(scale):
        return {
            "electric_rates": {
                "columns": ["Schedule", "Year", "RateE"],
                "rows": [
                    [s, y, round(r * scale * 1.03 ** (y - 2026), 6)]
                    for s, r in (("RESIDENTIAL", 0.39), ("COMMERCIAL", 0.42))
                    for y in range(2026, 2031)
                ],
            },
            "gas_rates": {"columns": ["Schedule", "Year", "RateG"], "rows": [["RESIDENTIAL", y, 3.1] for y in range(2026, 2031)]},
            "electric_mapping": {
                "columns": ["TargetSector", "Schedule"],
                "rows": [["Residential", "RESIDENTIAL"], ["Commercial", "COMMERCIAL"]],
            },
            "gas_mapping": {"columns": ["GasSector", "Schedule"], "rows": [["Residential", "RESIDENTIAL"]]},
        }

    v1 = rates._new_version(
        None,
        rate_set,
        tables(1.0),
        rates._content_checks("PGE", tables(1.0), None),
        reason="CET's own rates",
        source_name="engine",
        status=rates.Status.PUBLISHED,
    )
    rates._new_version(
        pge_admin, rate_set, tables(1.1), rates._content_checks("PGE", tables(1.1), v1), reason="New tariffs", source_name="pge_2026.xlsx"
    )
    return {}


def _cost_test_builds(analyst, cpuc_admin):
    """The set builder: an analyst's set started from a file, with its label left blank (a problem the set step shows), a manager's
    own copy (Review then offers Register), and an analyst's set offered to the CPUC."""
    mine = builder.start_from_file(analyst, SCENE_SET.encode(), "neb.yaml")
    managers = builder.start_from_file(cpuc_admin, SCENE_SET.replace("label: ''", "label: EE with health").encode(), "neb.yaml")
    managers.parent_data = {**managers.data, "tests": {}}  # as a copy of another set: Review lists what changed
    managers.save(update_fields=["parent_data"])
    offered = builder.start_from_file(
        analyst, SCENE_SET.replace("label: ''", "label: Offered set").replace("2026-11-03", "v2").encode(), "o.yaml"
    )
    builder.offer(analyst, offered, note="For everyone's analysis runs")  # the managers' Offered table and Decline
    return {"build": mine.pk, "manager_build": managers.pk, "offered_build": offered.pk}


def _releases(cpuc_admin):
    """Release notes: one coming (a limit change, at short notice, so every page shows the banner), one in effect, one withdrawn and a
    draft with a change."""
    from unittest import mock

    from cedars.services.releases import service as releases

    def note(title, days, version="", **change):
        n = releases.create_draft(
            cpuc_admin, title=title, summary=f"{title}: what changes and why.", effective_on=today + timedelta(days=days), version=version
        )
        releases.add_change(cpuc_admin, n, **{"kind": "system", "area": "claims", "text": "Claims uploads are compiled faster.", **change})
        return n

    today = timezone.localdate()
    coming = note("Larger uploads", 7, "0.3.0", kind="limit", limit="upload_mb", limit_value="200 MB", text="Each file may be larger.")
    releases.publish(cpuc_admin, coming, short_notice_reason="The Q4 claims need it.")
    with mock.patch.object(releases, "today", return_value=today - timedelta(days=40)):
        done = note("Release notes and limits", 20, "0.2.0", area="everyone", action="Nothing.")
        releases.publish(cpuc_admin, done)
        gone = note("A rule change", 30, kind="rule", area="budgets")
        releases.publish(cpuc_admin, gone)
    releases.withdraw(cpuc_admin, gone, "Replaced by the 2028 rule set.")
    draft = note("Next release", 45, "0.4.0")
    return {"release_note": coming.pk, "release_done": done.pk, "release_draft": draft.pk}


def _mandates(cpuc_admin, rules):
    """Gaps 33 and 30: a field retiring in 30 days (a new catalog version), and the register of CPUC-mandated changes with a published
    entry (linked to the rules, the field and the version, changed once so it has a history) and a draft."""
    from cedars.services.dictionary import changes
    from cedars.services.releases import mandates

    today = timezone.localdate()
    version, _ = changes.retire(
        cpuc_admin,
        "LevNetBenRIMGas",
        retired_from=today + timedelta(days=30),
        reason="No report or dashboard reads it.",
        usage="Never filed; read by no download in 2025 or 2026.",
        audience="No published dataset shows it.",
        regulatory="The Standard Practice Manual does not require it.",
    )
    entry = mandates.create_draft(
        cpuc_admin,
        reference="Res. E-0000",
        authority="resolution",
        title="Tax credits in the TRC",
        requirement="Count tax credits as a TRC benefit from the 2026 claims.",
        area="both",
        effective_on=today - timedelta(days=200),
        document_url="https://docs.cpuc.ca.gov/example.pdf",
    )
    mandates.add_link(cpuc_admin, entry, "rule_set", str(rules.pk))
    mandates.add_link(cpuc_admin, entry, "field", "TaxCredits")
    mandates.add_link(cpuc_admin, entry, "catalog", str(version.pk))
    mandates.publish(cpuc_admin, entry)
    mandates.update(
        cpuc_admin, entry, status="implemented", implemented_on=today - timedelta(days=10), status_note="In the 2026 rules.", reason="Done"
    )
    draft = mandates.create_draft(
        cpuc_admin,
        reference="D.00-00-001",
        title="A new output",
        requirement="Report a new output.",
        effective_on=today + timedelta(days=90),
    )
    return {"mandate": entry.pk, "mandate_draft": draft.pk, "catalog_retired": version.pk}


def _zip(files: dict[str, str]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return out.getvalue()


def _session_cookie(user, method, site):
    s = SessionStore()
    s[SESSION_KEY] = str(user.pk)
    s[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
    s[HASH_SESSION_KEY] = user.get_session_auth_hash()
    records = [{"method": "password", "at": 0}] + ([{"method": method, "at": 0}] if method != "password" else [])
    s["account_authentication_methods"] = records
    s["account_authentication_methods_user"] = str(user.pk)
    s.create()
    return {"name": settings.SESSION_COOKIE_NAME, "value": s.session_key, "url": site.url}


def _run_purpose(cpuc_admin):
    """A run purpose of the scene's own (the starting purposes are data a flushed test database no longer holds)."""
    from cedars.modules.calculations import purposes

    p = purposes.add_purpose(
        cpuc_admin, key="scene-claims", name="Scene claims", kind="claims", settings={"acc_version": "2024"}, reason="for the pages"
    )
    return p.key


def _result_view(analyst):
    """The analyst's saved Results view, so Results and Compare show the views list and its delete."""
    from cedars.modules.calculations import result_views

    return result_views.save(analyst, "Benefits and ratios", ["TotalSystemBenefit", "TRC_ratio"])


def _open(browser, site, scene, path, who, **context_args):
    context = browser.new_context(**context_args)
    if who is not None:
        context.add_cookies([_session_cookie(scene[who], "password" if who == "password" else "mfa", site)])
    page = context.new_page()
    from cedars.services.accounts.models import Organisation

    ids = {k: (v.code if isinstance(v, Organisation) else getattr(v, "pk", v)) for k, v in scene.items()}
    response = page.goto(site.url + path.format(**ids))
    assert response.status == 200, f"{path} answered {response.status} at {page.url}"
    if who is not None:  # a check that reached the sign-in page instead would pass without having seen the page
        assert "/accounts/login/" not in page.url, f"{path} sent {who} to {page.url}"
    # Edit inputs draws its spreadsheet after the page loads (calculations/edit_grid.js): check the page once it is drawn
    if page.locator("#editor").count():
        page.wait_for_selector("#editor[data-ready]", state="attached")
    return context, page


def _violations(page, axe_source, header_menus=True):
    page.add_script_tag(content=axe_source)
    # Check what is folded away too: every disclosure on the page is opened, except the header's menus, which are dropdowns. An open
    # dropdown covers whatever is under it, as it should, so each menu is opened on its own and only the header is checked in that state.
    # The header's menus are the same on every page for one kind of user, so the every-page check leaves them to
    # test_header_menus_axe_clean, which opens them on one page for each kind of user.
    page.evaluate("document.querySelectorAll('details:not(.top nav details)').forEach(d => d.open = true)")
    found = _run_axe(page)
    if not header_menus:
        return found
    for i in range(page.evaluate("document.querySelectorAll('.top nav details').length")):
        page.evaluate("(i) => document.querySelectorAll('.top nav details').forEach((d, j) => { d.open = j === i })", i)
        found += [v for v in _run_axe(page, within=".top") if v not in found]
    return found


def _run_axe(page, within="html"):
    result = page.evaluate("async ([tags, within]) => await axe.run(within, {runOnly: {type: 'tag', values: tags}})", [TAGS, within])
    return [
        {"id": v["id"], "impact": v["impact"], "help": v["help"], "targets": [n["target"] for n in v["nodes"]][:5]}
        for v in result["violations"]
    ]


# The header sticks to the top of a window at least 861 px wide and 480 px tall (app.css). A long page with links and fields all the way
# down: going back up through it with Shift+Tab is where a sticky header would hide the focus (2.4.11).
STICKY_PAGE = ("/data/overview/?by=program", None)


def _header_box(page):
    return page.evaluate(
        "(() => { const r = document.querySelector('body > header').getBoundingClientRect(); return [r.top, r.bottom]; })()"
    )


# Seen if any of five points down the middle of an element shows the element itself rather than something over it.
SEEN = """(e) => { const r = e.getBoundingClientRect(), x = Math.min(Math.max(r.left + r.width / 2, 0), innerWidth - 1);
  return [0.1, 0.3, 0.5, 0.7, 0.9].some(f => { const y = r.top + r.height * f; if (y < 0 || y >= innerHeight) return false;
    const hit = document.elementFromPoint(x, y); return hit && (e === hit || e.contains(hit)); }) }"""
FOCUS_SEEN = f"""(() => {{ const e = document.activeElement;
  return e === document.body || !!e.closest('body > header') || ({SEEN})(e); }})()"""
# Chromium centers what it scrolls to on focus; other browsers scroll it just into view, which is where a sticky header covers it. This
# does that from the bottom of the page for every visible link and field in the content, and lists the ones left out of sight.
NEAREST_HIDDEN = f"""(() => {{ const seen = {SEEN}, out = [];
  for (const e of document.querySelectorAll('main a[href], main button, main input, main select, main summary, main [tabindex]')) {{
    if (!e.checkVisibility()) continue;  // folded away in a closed disclosure: not reachable
    window.scrollTo(0, document.documentElement.scrollHeight);
    e.scrollIntoView({{block: 'nearest'}});
    if (!seen(e)) out.push(e.outerHTML.slice(0, 80));
  }}
  return out; }})()"""


def test_header_stays_in_view_and_never_hides_the_focus(browser, site, scene):
    context, page = _open(browser, site, scene, *STICKY_PAGE, viewport={"width": 1280, "height": 720})
    assert page.evaluate("document.documentElement.scrollHeight") > 720 + 400, "the page is too short to show anything"
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    top, bottom = _header_box(page)
    assert top == 0 and bottom > 0, "the header scrolled away"
    hidden = []
    page.evaluate("[...document.querySelectorAll('footer a')].pop().focus()")
    for _ in range(60):  # back up the page with Shift+Tab, as a keyboard user does
        page.keyboard.press("Shift+Tab")
        if not page.evaluate(FOCUS_SEEN):
            hidden.append(page.evaluate("document.activeElement.outerHTML.slice(0, 80)"))
    hidden += page.evaluate(NEAREST_HIDDEN)
    context.close()
    assert not hidden, f"focus hidden under the header: {hidden}"


def test_the_full_header_stays_on_one_row_at_1280(browser, site, scene):
    """A CPUC system administrator has every menu and the account cluster; at 1280 px they fit one row (UAT F16), so the sticky header
    does not double in height."""
    context, page = _open(browser, site, scene, "/data/overview/?by=program", "cpuc_admin", viewport={"width": 1280, "height": 720})
    top_h = page.evaluate("document.querySelector('.top').getBoundingClientRect().height")
    first = page.evaluate("document.querySelector('.top .brand').getBoundingClientRect().top")
    who = page.evaluate("document.querySelector('.top .who').getBoundingClientRect().top")
    context.close()
    assert top_h <= 64 and abs(who - first) < 20, f"header row {top_h:.0f} px tall; account cluster {who - first:.0f} px below the brand"


def test_wide_pages_use_the_window_and_prose_keeps_its_measure(browser, site, scene):
    """At 1920 px a filing's program table (wider than the old 1,200 px page) fits without scrolling, the page spans the window like
    the header, and a paragraph still stops at a readable measure (DESIGN.md, App shell)."""
    context, page = _open(browser, site, scene, "/claims/versions/{claims_version}/", "community", viewport={"width": 1920, "height": 1000})
    sizes = page.evaluate(
        """() => {
          const main = document.querySelector('main.page').getBoundingClientRect().width;
          const box = document.querySelector('main .hscroll');
          const prose = [...document.querySelectorAll('main.page p:not([class])')].map(p => p.getBoundingClientRect().width);
          const font = parseFloat(getComputedStyle(document.body).fontSize);
          return {main, scrolls: box.scrollWidth - box.clientWidth, prose: Math.max(...prose), font};
        }"""
    )
    context.close()
    assert sizes["main"] == 1920, f"the page is {sizes['main']:.0f} px wide in a 1920 px window"
    assert sizes["scrolls"] <= 0, f"the program table scrolls by {sizes['scrolls']} px at 1920 px"
    assert sizes["prose"] <= 50 * sizes["font"], f"a paragraph runs {sizes['prose']:.0f} px wide"


def test_new_run_lays_its_fields_out_across_a_wide_window(browser, site, scene):
    """New run was one 640 px column, about 3,650 px tall at 1920 px (Jake, 2026-11-03). Its sections now span the window and their
    fields flow into columns, in reading order; at 320 px every section is one column (the reflow test checks it does not scroll)."""
    found = {}
    for width in (1920, 320):
        context, page = _open(browser, site, scene, "/calculations/new/", "analyst", viewport={"width": width, "height": 960})
        folded = not page.evaluate("document.querySelector('#advanced').hidden")
        found[width] = page.evaluate(
            """() => {
              // Start the run in view when the page opens in a 1920 x 1080 browser (about 960 px of page; Jake, 2026-11-06)
              const start = document.querySelector('main form button.primary').getBoundingClientRect().bottom;
              const closed = document.documentElement.scrollHeight;
              document.querySelector('#advanced').hidden = false;  // Advanced (Jake, 2026-12-12): laid out the same way
              const form = document.querySelector('main form').getBoundingClientRect().width;
              const cols = [...document.querySelectorAll('main form .field-grid')]
                .map(g => getComputedStyle(g).gridTemplateColumns.split(' ').length);
              // reading order: each field starts at or after the one before it, left to right within a row
              const fields = [...document.querySelectorAll('main form .field-grid > *')].map(f => f.getBoundingClientRect());
              const backwards = fields.filter((r, i) => i && r.top < fields[i - 1].top - 1 && r.left > fields[i - 1].left).length;
              return {form, cols, backwards, closed, start, height: document.documentElement.scrollHeight};
            }"""
        )
        context.close()
        assert not folded, "Advanced is shown on a fresh New run page (Basic is the first mode)"
    wide, narrow = found[1920], found[320]
    assert wide["form"] > 1800, f"the New run form is {wide['form']:.0f} px wide in a 1920 px window"
    assert min(wide["cols"]) >= 3 and max(wide["cols"]) >= 5, f"field columns at 1920 px: {wide['cols']}"
    assert wide["height"] < 2400, f"New run is {wide['height']} px tall at 1920 px"
    assert wide["closed"] < 1400, f"New run is {wide['closed']} px tall at 1920 px in Basic"
    assert wide["start"] <= 960, f"Start the run ends {wide['start']:.0f} px down at 1920 px, below a 1920 x 1080 browser's first screen"
    assert wide["backwards"] == 0, "a field sits above and to the right of the one read before it"
    assert set(narrow["cols"]) == {1}, f"field columns at 320 px: {narrow['cols']}"


def test_wide_tables_fit_1440(browser, site, scene):
    """UI review 3, U9: at 1440 px New run's two tables (opened), the allocation factors for one year and budget Compare's opening four
    figures fit without scrolling sideways; the allocation page opens on one year, not 300 rows. (The review's +316 px on New run was
    the closed "Which ACC applies to my filing?" disclosure measured at its summary's width; opened, it fits.)"""
    from unittest import mock

    acc_rows = [
        {"acc": a, "filings": ["2024-2027 business plan", "2026 TUAL", "2027 ABAL"], "claims": "2024, 2025, 2026", "available": True}
        for a in (2021, 2022, 2024, 2026, 2028)
    ]
    found = {}
    for key, path, who, boxes in (
        ("new run", "/calculations/new/?mode=advanced", "analyst", ("#acc-help .hscroll",)),
        ("allocation", "/allocations/{allocation}/", "cpuc_admin", (".hscroll:has(table.factors)",)),
        ("compare", "/budgets/compare/?a={budget_version}&b={budget_version}", "analyst", (".hscroll:has(#cmp-caption)",)),
    ):
        with mock.patch("cedars.modules.calculations.service.acc_table", return_value=acc_rows):
            context, page = _open(browser, site, scene, path, who, viewport={"width": 1440, "height": 900})
        page.evaluate("document.querySelectorAll('main details').forEach(d => d.open = true)")
        for box in boxes:
            found[f"{key} {box}"] = page.evaluate(
                "(sel) => { const b = document.querySelector('main ' + sel); return b ? b.scrollWidth - b.clientWidth : null; }", box
            )
        if key == "allocation":
            rows = page.evaluate("document.querySelectorAll('table.factors tbody tr').length")
        context.close()
    assert rows <= 50, f"the allocation page opens on {rows} rows"
    for key, over in found.items():
        assert over is not None and over <= 0, f"{key}: the table scrolls {over} px sideways at 1440 px"


def test_new_run_switch_and_purpose_work_with_the_keyboard(browser, site, scene):
    """Basic and Advanced (Jake, 2026-12-12): the switch shows Advanced at once and says which is pressed, and the
    page always opens in Basic again (Jake, 2026-12-14);
    choosing another purpose fills in its settings, and changing one makes the run Custom, in the box that says what the run will use."""
    context, page = _open(browser, site, scene, "/calculations/new/?mode=basic", "analyst", viewport={"width": 1280, "height": 900})
    advanced = page.locator("#advanced")
    assert not advanced.is_visible()
    switch = page.get_by_role("button", name="Advanced", exact=True)
    switch.focus()
    page.keyboard.press("Enter")
    assert advanced.is_visible() and switch.get_attribute("aria-pressed") == "true"
    page.goto(f"{site.url}/calculations/new/")
    assert not page.locator("#advanced").is_visible(), "New run opens in Basic every time"
    page.goto(f"{site.url}/calculations/new/?mode=advanced")
    assert page.locator("#advanced").is_visible()
    page.get_by_label("Run purpose").select_option(label="Scene claims")
    assert page.locator("#uses-name").inner_text() == "Scene claims (version 1)"
    assert page.locator("#id_acc_version").input_value() == "2024"
    checks = page.locator("#id_filing_validation option")
    assert checks.all_inner_texts() == ["None", "Claims rules"], "a claims purpose offers only its own filing checks"
    page.get_by_label("Run purpose").select_option(value="")
    assert checks.count() == 3, "Custom offers every filing check"
    page.get_by_label("Run purpose").select_option(label="Scene claims")
    page.locator("#id_acc_version").select_option("2026")
    assert page.locator("#uses-name").inner_text() == "Custom (from Scene claims)"
    assert "ACC" in page.locator("#uses-foot").inner_text()
    page.get_by_role("button", name="Basic", exact=True).click()
    page.wait_for_timeout(300)
    assert not page.locator("#advanced").is_visible()
    context.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_new_run_names_what_the_chosen_zip_holds(browser, axe_source, site, scene, scheme):
    """Choosing a job zip lists its files as the platform will read them, before anything is sent (Jake, 2026-12-12): a name it does
    not take gets the nearest one it does, and RunOptions' settings are shown."""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("Measure.csv", "CEInputID|PrgID\nM1|P\n")
        z.writestr("RunParamters.csv", "PA\n")
        z.writestr("RunOptions.csv", "Setting,Value\ncompare_with,2026\n")
        z.writestr("__MACOSX/._Measure.csv", "")
    viewport = {"width": 1280, "height": 900}
    context, page = _open(
        browser, site, scene, "/calculations/new/?mode=basic", "analyst", viewport=viewport, color_scheme=scheme, bypass_csp=True
    )
    page.set_input_files("#id_job", files=[{"name": "job.zip", "mimeType": "application/zip", "buffer": buf.getvalue()}])
    box = page.locator("#zip-contents")
    box.wait_for(state="visible")
    text = box.inner_text()
    assert "The zip holds 3 files; 1 to fix" in text, text
    assert "did you mean RunParameters.csv?" in text and "Measure records (required)" in text
    page.wait_for_function("document.querySelector('#zip-contents').innerText.includes('compare_with = 2026')")
    found = _violations(page, axe_source, header_menus=False)
    assert not found, found
    context.close()


def test_new_run_hints_are_behind_info_buttons(browser, site, scene):
    """New run's field hints sit behind an "i" button beside each label (Jake, 2026-11-09), not under the controls. Each button is
    named for its field, opens its hint with the keyboard, a click or a resting mouse; the hint stays open while the pointer is on it
    and closes with Escape, the focus staying on the button (2.1.1, 1.4.13). The control is still described by the hint."""
    context, page = _open(browser, site, scene, "/calculations/new/?mode=advanced", "analyst", viewport={"width": 1280, "height": 900})
    shown = page.evaluate("[...document.querySelectorAll('main form .helptext')].filter(h => h.offsetParent).length")
    assert shown == 0, f"{shown} hints are still shown under the New run controls"
    button = page.get_by_role("button", name="About Market effects")
    hint = page.locator("#id_market_effects_info")
    described = page.evaluate(
        "document.getElementById(document.getElementById('id_market_effects').getAttribute('aria-describedby')).textContent"
    )
    assert "D.12-11-015" in described
    button.focus()
    page.keyboard.press("Enter")
    assert hint.is_visible()
    assert hint.inner_text().startswith("Budget filing forecasts use 0% market effects and claims actuals use 5% market effects.")
    hint_box, button_box = hint.bounding_box(), button.bounding_box()
    assert abs(hint_box["y"] - (button_box["y"] + button_box["height"])) < 12, "the hint is not placed under its button"
    page.keyboard.press("Escape")
    assert not hint.is_visible()
    assert page.evaluate("document.activeElement.getAttribute('popovertarget')") == "id_market_effects_info"
    button.click()
    assert hint.is_visible()
    page.mouse.click(5, 890)
    assert not hint.is_visible(), "a click elsewhere leaves the hint open"
    button.hover()
    page.wait_for_timeout(500)
    assert hint.is_visible(), "resting the mouse on the button does not open the hint"
    hint.hover()
    page.wait_for_timeout(600)
    assert hint.is_visible(), "the hint closes as the pointer moves onto it (1.4.13)"
    page.mouse.move(5, 890)
    page.wait_for_timeout(600)
    assert not hint.is_visible(), "a hint opened by hovering stays open after the pointer leaves"
    size = button.bounding_box()
    context.close()
    assert size["width"] >= 24 and size["height"] >= 24


@pytest.mark.parametrize("viewport", [{"width": 320, "height": 640}, {"width": 1280, "height": 400}], ids=["narrow", "short"])
def test_header_scrolls_away_where_there_is_no_room(browser, site, scene, viewport):
    context, page = _open(browser, site, scene, *STICKY_PAGE, viewport=viewport)
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    _, bottom = _header_box(page)
    context.close()
    assert bottom <= 0, f"the header stays on a {viewport['width']} x {viewport['height']} window"


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("name,path,who", PAGES, ids=[p[0] for p in PAGES])
def test_axe_clean(browser, axe_source, site, scene, name, path, who, scheme):
    # axe is injected inline, so this context bypasses the page's CSP; nothing else does
    context, page = _open(browser, site, scene, path, who, color_scheme=scheme, bypass_csp=True)
    found = _violations(page, axe_source, header_menus=False)
    context.close()
    assert not found, f"{name} ({scheme}): " + json.dumps(found, indent=1)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_workbook_preview_axe_clean(browser, axe_source, site, scene, scheme):
    """The draft's Workbook page once a changed workbook is loaded: its differences, one the editor refuses, and the confirm form."""
    import io

    from openpyxl import load_workbook

    base = "/specifications/monthly/monthly-reports-2029/edit/workbook/"
    context, page = _open(browser, site, scene, base, "cpuc_admin", color_scheme=scheme, bypass_csp=True)
    wb = load_workbook(io.BytesIO(page.request.get(site.url + base + "draft.xlsx").body()))
    settings, fields = wb["Settings"], wb["Fields"]
    for r in range(2, settings.max_row + 1):
        if settings.cell(r, 1).value == "Summary":
            settings.cell(r, 2).value = "Changed in the workbook"
    for r in range(fields.max_row, 1, -1):
        if fields.cell(r, 1).value == "Measure" and fields.cell(r, 2).value == "PrgID":  # locked: its removal is refused
            fields.delete_rows(r)
    out = io.BytesIO()
    wb.save(out)
    page.set_input_files("#workbook-form input[type=file]", files=[{"name": "draft.xlsx", "mimeType": "application/octet-stream",
                                                                    "buffer": out.getvalue()}])  # fmt: skip
    page.locator("#workbook-form button[type=submit]").click()
    page.wait_for_selector("#workbook-changes")
    assert page.locator("#workbook-problems").count() == 1 and page.locator("#workbook-confirm").count() == 1
    found = _violations(page, axe_source, header_menus=False)
    context.close()
    assert not found, f"workbook preview ({scheme}): " + json.dumps(found, indent=1)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_rules_page_with_fields_and_rules_out_of_step_axe_clean(browser, axe_source, site, scene, django_db_blocker, scheme):
    """A claims draft whose rule set, copied from the scene's published claims rules, disagrees with its fields: the Rules page lists
    where, with the form that brings them in line. Made for this test and discarded after it (a specification has one draft, and the
    import preview loads a claims package)."""
    from cedars.services.specifications import editor
    from cedars.services.specifications import service as specifications
    from cedars.services.specifications.models import Specification

    with django_db_blocker.unblock():
        admin = scene["cpuc_admin"]
        v = editor.start_draft(admin, specifications.current(Specification.objects.get(code="claims")), "Claims 2032", "2032")
    try:
        context, page = _open(browser, site, scene, f"/specifications/claims/{v.slug}/edit/rules/", "cpuc_admin", color_scheme=scheme,
                              bypass_csp=True)  # fmt: skip
        assert page.locator("#in-step-differences").count() == 1 and page.locator("#align-form").count() == 1
        found = _violations(page, axe_source, header_menus=False)
        context.close()
    finally:
        with django_db_blocker.unblock():
            editor.discard(admin, v, "Only for the accessibility check")
    assert not found, f"rules page out of step ({scheme}): " + json.dumps(found, indent=1)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_import_preview_axe_clean(browser, axe_source, site, scene, scheme):
    """The import page once a package is loaded: what it would make, what differs here, and the confirm form."""
    context, page = _open(browser, site, scene, "/specifications/import/", "cpuc_admin", color_scheme=scheme, bypass_csp=True)
    page.set_input_files("#import-form input[type=file]", files=[{"name": "claims_package.zip", "mimeType": "application/zip",
                                                                  "buffer": scene["claims_package"]}])  # fmt: skip
    page.locator("#import-form button[type=submit]").click()
    page.wait_for_selector("#import-preview")
    assert page.locator("#import-confirm").count() == 1, page.locator("#import-preview").inner_text()
    found = _violations(page, axe_source, header_menus=False)
    context.close()
    assert not found, f"import preview ({scheme}): " + json.dumps(found, indent=1)


# The header's menus on one page for each kind of user (signed out and every role in PAGES): the first page PAGES lists for it.
HEADER_PAGES = []
for _page in PAGES:
    if _page[2] not in [p[2] for p in HEADER_PAGES]:
        HEADER_PAGES.append(_page)


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("name,path,who", HEADER_PAGES, ids=[p[2] or "signed-out" for p in HEADER_PAGES])
def test_header_menus_axe_clean(browser, axe_source, site, scene, name, path, who, scheme):
    context, page = _open(browser, site, scene, path, who, color_scheme=scheme, bypass_csp=True)
    found = _violations(page, axe_source)
    context.close()
    assert not found, f"{name} as {who or 'signed out'} ({scheme}), header menus: " + json.dumps(found, indent=1)


# Markup checks axe does not make (UI review 2, 2026-10-31): an id used twice (a label's for and a hint's aria-describedby reach only the
# first; Django gives every form the same id_<field> ids unless the view sets auto_id), a checkbox or radio squeezed below 24 px by a
# flex row, a summary under 24 px tall (2.5.8), a table without a caption, and a label or legend ending in a colon (the field template
# writes none, batch B of the review, and neither do the hand-written labels).
MARKUP = """() => {
  const ids = {}; document.querySelectorAll('[id]').forEach(e => { ids[e.id] = (ids[e.id] || 0) + 1; });
  const seen = e => e.getClientRects().length > 0;
  const size = e => { const r = e.getBoundingClientRect(); return [Math.round(r.width), Math.round(r.height)]; };
  return {
    duplicate_ids: Object.keys(ids).filter(k => ids[k] > 1),
    small_boxes: [...document.querySelectorAll('input[type=checkbox], input[type=radio]')].filter(seen)
      .filter(e => size(e)[0] < 24 || size(e)[1] < 24).map(e => e.outerHTML.slice(0, 80) + ' ' + size(e)),
    short_summaries: [...document.querySelectorAll('main summary')].filter(seen).filter(e => size(e)[1] < 24)
      .map(e => e.textContent.trim().slice(0, 60) + ' ' + size(e)),
    tables_without_caption: [...document.querySelectorAll('table')].filter(t => !t.querySelector('caption'))
      .map(t => (t.closest('[aria-label]') || t).getAttribute('aria-label') || t.outerHTML.slice(0, 80)),
    label_colons: [...document.querySelectorAll('label, legend')].map(e => e.textContent.trim()).filter(t => t.endsWith(':')).slice(0, 10),
  }; }"""


@pytest.mark.parametrize("name,path,who", PAGES, ids=[p[0] for p in PAGES])
def test_reflows_at_320px_with_sound_markup(browser, site, scene, name, path, who):
    context, page = _open(browser, site, scene, path, who, viewport={"width": 320, "height": 640})
    page.evaluate("document.querySelectorAll('main details').forEach(d => d.open = true)")  # what is folded away reflows too
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    markup = page.evaluate(MARKUP)
    context.close()
    assert overflow <= 0, f"{name} scrolls sideways by {overflow} px at 320 px wide"
    problems = {k: v for k, v in markup.items() if v}
    assert not problems, f"{name}: " + json.dumps(problems, indent=1)


# The error pages (UI review 3, U4; cedars/core/errors.py) answer 403, 404 or 500, so they are not in PAGES (whose pages answer 200). A
# page that does not exist and one the account cannot open are one page; a form sent without its security token is refused as a browser
# would send it; the 500 page is its handler's HTML, which renders with no request, drawn at the site's address so its links resolve.
ERROR_PAGES = [
    ("not-found-signed-out", "/claims/no-such-page/", None, 404),
    ("not-found-member", "/admin/role-templates/", "iou_filer", 404),
    ("not-allowed", "/admin/retention/", "analyst", 403),
    ("form-expired", "/feedback/", "analyst", 403),
    ("server-error", "", None, 500),
]


def _open_error(browser, site, scene, name, path, who, status, **context_args):
    from cedars.core import errors

    context = browser.new_context(**context_args)
    if who is not None:
        context.add_cookies([_session_cookie(scene[who], "mfa", site)])
    page = context.new_page()
    if status == 500:
        page.goto(site.url + "/help/")
        page.set_content(errors.server_error(None).content.decode())
    elif name == "form-expired":
        page.goto(site.url + "/help/")
        with page.expect_navigation() as sent:
            page.evaluate(
                f"() => {{ const f = document.createElement('form'); f.method = 'post'; f.action = '{path}'; document.body.append(f); "
                "f.submit(); }"
            )
        assert sent.value.status == status
    else:
        response = page.goto(site.url + path)
        assert response.status == status, f"{path} answered {response.status}"
    return context, page


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("name,path,who,status", ERROR_PAGES, ids=[p[0] for p in ERROR_PAGES])
def test_error_pages_axe_clean_and_reflow(browser, axe_source, site, scene, name, path, who, status, scheme):
    context, page = _open_error(browser, site, scene, name, path, who, status, color_scheme=scheme, bypass_csp=True)
    assert page.locator(".page-title > h1 + .page-help").count() == 1, f"{name}: no (?) beside the heading"
    assert page.locator("main .error-sentence").count() == 1 and page.locator("main form[aria-label='Search CEDARS']").count() == 1
    if status != 500:  # the 500 page has no request, so its (?) is a link to its help and there is no dialog to tour with
        steps = page.evaluate("window.cedarsTourFound ? window.cedarsTourFound() : null")
        assert steps and not [s["title"] for s in steps if not s["found"] and not s["optional"]], f"{name}: {steps}"
    found = _violations(page, axe_source)
    page.set_viewport_size({"width": 320, "height": 640})
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    markup = {k: v for k, v in page.evaluate(MARKUP).items() if v}
    context.close()
    assert not found, f"{name} ({scheme}): " + json.dumps(found, indent=1)
    assert overflow <= 0, f"{name} scrolls sideways by {overflow} px at 320 px wide"
    assert not markup, f"{name}: " + json.dumps(markup, indent=1)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_a_run_link_that_opens_no_run_is_axe_clean_and_reflows(browser, axe_source, site, scene, scheme):
    """Testing answers 403 with its own page (how to open your run) for a run link that opens no run and for a run that is not this
    browser's, so the page is checked here and not with the pages that answer 200."""
    name = "test-run-not-open-here"
    context, page = _open_error(
        browser, site, scene, name, "/testing/open/not-a-run-link/", None, 403, color_scheme=scheme, bypass_csp=True
    )
    assert page.locator(".page-title > h1 + .page-help").count() == 1, f"{name}: no (?) beside the heading"
    steps = page.evaluate("window.cedarsTourFound ? window.cedarsTourFound() : null")
    assert steps and not [s["title"] for s in steps if not s["found"] and not s["optional"]], f"{name}: {steps}"
    found = _violations(page, axe_source)
    page.set_viewport_size({"width": 320, "height": 640})
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    markup = {k: v for k, v in page.evaluate(MARKUP).items() if v}
    context.close()
    assert not found, f"{name} ({scheme}): " + json.dumps(found, indent=1)
    assert overflow <= 0, f"{name} scrolls sideways by {overflow} px at 320 px wide"
    assert not markup, f"{name}: " + json.dumps(markup, indent=1)


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_request_form_holds_a_question_with_what_may_answer_it(browser, axe_source, site, scene, scheme):
    """A question is held once with the parts of Help that match it: the held form is checked here (it is reached by sending the
    form, not by an address), then sent."""
    from cedars.services.feedback.models import Feedback

    before = Feedback.objects.count()
    context, page = _open(
        browser, site, scene, "/feedback/?from=/limits/&help=releases/limits", "analyst", color_scheme=scheme, bypass_csp=True
    )
    page.get_by_label("Your message").fill("How do I reset my password or my authenticator?")
    page.get_by_role("button", name="Send", exact=True).click()
    assert "These may answer it" in page.locator("#matches").inner_text() and Feedback.objects.count() == before
    assert page.locator("#matches a").count() >= 1
    found = _violations(page, axe_source)
    steps = page.evaluate("window.cedarsTourFound ? window.cedarsTourFound() : null")
    page.set_viewport_size({"width": 320, "height": 640})
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    page.get_by_role("button", name="Send", exact=True).click()
    page.wait_for_url("**/limits/")
    context.close()
    assert not found, json.dumps(found, indent=1)
    assert steps and not [s["title"] for s in steps if not s["found"] and not s["optional"]], steps
    assert overflow <= 0, f"the held form scrolls sideways by {overflow} px at 320 px wide"
    assert Feedback.objects.count() == before + 1


def _screenshot_to_form(page, scroll=400):
    """Scrolls the page, chooses Screenshot feedback by keyboard and waits for the form with the picture open to mark up."""
    page.evaluate(f"window.scrollTo(0, {scroll})")
    button = page.get_by_role("button", name="Screenshot feedback")
    button.wait_for(state="visible")
    button.focus()
    page.keyboard.press("Enter")
    page.wait_for_url(re.compile(r"/feedback/\?from="))
    page.locator("#shot-editor").wait_for(state="visible")


def _mark_by_keyboard(page):
    """A box drawn with the arrow keys and Enter, then text placed the same way: two marks, each listed and announced."""
    canvas = page.locator("#shot-canvas")
    canvas.focus()
    page.keyboard.press("Enter")
    for key in ["Shift+ArrowRight"] * 6 + ["Shift+ArrowDown"] * 3:
        page.keyboard.press(key)
    page.keyboard.press("Enter")
    page.wait_for_function("document.getElementById('announcer').textContent.indexOf('Box added') >= 0")
    page.get_by_role("button", name="Text", exact=True).click()
    page.get_by_label("Text to add").fill("This total is wrong")
    page.keyboard.press("Enter")  # from the text field, back to the picture
    page.keyboard.press("Shift+ArrowLeft")
    page.keyboard.press("Enter")
    page.wait_for_function("document.querySelectorAll('#shot-marks li').length === 2")


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_screenshot_feedback_by_keyboard(browser, axe_source, site, scene, scheme):
    """Screenshot feedback takes a picture of what the window shows and opens the form with it; marks are drawn with the keyboard,
    listed, removed by their buttons, and the form with the editor open is axe clean and reflows. Sending it keeps the picture with
    the request."""
    from cedars.services.feedback.models import Feedback

    before = set(Feedback.objects.values_list("pk", flat=True))
    context, page = _open(
        browser, site, scene, "/limits/", "pge_admin", color_scheme=scheme, bypass_csp=True, viewport={"width": 1280, "height": 720}
    )
    _screenshot_to_form(page)
    size = page.evaluate("[document.getElementById('shot-canvas').width, document.getElementById('shot-canvas').height]")
    _mark_by_keyboard(page)
    assert "Text, red" in page.locator("#shot-marks").inner_text()
    page.get_by_role("button", name="Remove mark 2, text").click()
    assert page.locator("#shot-marks li").count() == 1
    found = _violations(page, axe_source)
    steps = page.evaluate("window.cedarsTourFound ? window.cedarsTourFound() : null")
    page.set_viewport_size({"width": 320, "height": 640})
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    page.set_viewport_size({"width": 1280, "height": 720})
    page.get_by_label("Your message").fill("The limits table is cut off on the right.")
    page.get_by_label("What the screenshot shows (optional)").fill("The Limits page, with the table boxed")
    page.get_by_role("button", name="Send", exact=True).click()
    page.wait_for_url("**/limits/")
    context.close()
    assert 1200 <= size[0] <= 1280 and size[1] == 720, size
    assert not found, json.dumps(found, indent=1)
    assert steps and not [s["title"] for s in steps if not s["found"] and not s["optional"]], steps
    assert overflow <= 0, f"the form with the screenshot editor scrolls sideways by {overflow} px at 320 px wide"
    sent = Feedback.objects.exclude(pk__in=before).get()
    shot = sent.screenshot
    assert (shot.kind, shot.content_type, len(shot.marks), shot.marks[0]["kind"]) == ("captured", "image/png", 1, "box")
    assert shot.description == "The Limits page, with the table boxed" and (shot.width, shot.height) == tuple(size)
    sent.delete()  # leave the scene as it was for the other checks


def test_screenshot_feedback_under_the_sites_csp(browser, site, scene):
    """The capture runs under the site's own Content-Security-Policy (same-origin scripts, no inline styles), with no refusal in the
    console, and the button stays clear of what it could cover: the foot leaves room for it at the end of the page."""
    from cedars.services.feedback.models import Feedback

    before = set(Feedback.objects.values_list("pk", flat=True))
    context, page = _open(browser, site, scene, "/limits/", "pge_admin", viewport={"width": 1280, "height": 720})
    refused = []
    page.on("console", lambda m: refused.append(m.text) if "Content Security Policy" in m.text or "Refused" in m.text else None)
    page.evaluate("window.scrollTo(0, document.documentElement.scrollHeight)")
    fab = page.evaluate("document.getElementById('shot-fab').getBoundingClientRect().top")
    links = page.evaluate("Math.max(...[...document.querySelectorAll('footer a')].map(a => a.getBoundingClientRect().bottom))")
    _screenshot_to_form(page, scroll=0)
    problem = page.locator("#shot-problem").is_visible()
    page.get_by_label("Your message").fill("A screenshot under the site's policy.")
    page.get_by_role("button", name="Send", exact=True).click()
    page.wait_for_url("**/limits/")
    context.close()
    assert links <= fab, "the button covers the foot's links at the end of the page"
    assert not problem and not refused, refused
    Feedback.objects.exclude(pk__in=before).delete()


def test_a_test_keeps_what_is_typed(browser, site, scene):
    """What a tester types into a test is kept a moment after they stop, said in words under the buttons and spoken once; the page
    comes back with it after a reload and says it is not saved; discarding goes back to the saved result."""
    path = f"/testing/runs/{scene['testing_run']}/PAF-002/"
    context, page = _open(browser, site, scene, path, "analyst")
    status = page.locator("#draft-status")
    assert status.is_hidden()
    page.get_by_label("What happened").fill("The badge opens the wrong filing, twice now.")
    status.wait_for(state="visible")
    assert "It is not a result until you save it" in status.inner_text()
    page.wait_for_function("document.getElementById('announcer').textContent.indexOf('kept as you go') >= 0")
    page.reload()
    assert "have not saved it" in page.locator("#unsaved").inner_text()
    assert page.get_by_label("What happened").input_value() == "The badge opens the wrong filing, twice now."
    page.get_by_role("button", name="Discard what I typed").click()
    assert page.locator("#unsaved").count() == 0
    assert page.get_by_label("What happened").input_value() == "The badge opens the wrong PA's filing."
    context.close()


@pytest.mark.parametrize("who", [None, "pge_admin"], ids=["signed-out", "signed-in"])
def test_the_narrow_header_folds_behind_a_menu_button(browser, site, scene, who):
    """At 320 px the navigation is behind a Menu button, signed in or not (UI review 2, #42), and the button shows and hides it; signed
    in, the person's own controls fold with it and the notification count stays beside it."""
    context, page = _open(browser, site, scene, "/", who, viewport={"width": 320, "height": 640})
    btn = page.locator(".menu-btn")
    assert btn.is_visible() and btn.get_attribute("aria-expanded") == "false"
    assert not page.locator("#main-nav").is_visible()
    if who:  # the person's own controls fold with the navigation (UI review 3); the notification count stays in the top row
        assert not page.locator("#header-person").is_visible() and page.locator(".bell-compact").is_visible()
    btn.click()
    assert btn.get_attribute("aria-expanded") == "true" and page.locator("#main-nav").is_visible()
    if who:
        assert page.locator("#header-person").is_visible() and page.locator("#header-person a[href='/account/']").is_visible()
        assert not page.locator("#header-person .bell").is_visible()  # the top row's count is the one way to Notifications here
    btn.click()
    assert not page.locator("#main-nav").is_visible()
    context.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("who", [None, "pge_admin"], ids=["signed-out", "signed-in"])
def test_the_tour_by_keyboard(browser, axe_source, site, scene, scheme, who):
    """The front page's guided tour (core/tour.js): opened from the keyboard, each step's heading takes the focus and names the dialog,
    Back on the first step keeps the focus (aria-disabled), Next and the arrow keys move, the step's part of the page is outlined, axe
    finds nothing with the dialog open, and Escape closes it with the focus back on the link that opened it."""
    from cedars.core import help as site_help
    from cedars.services.accounts import service as access

    user = scene[who] if who else None
    orgs = list(access.organisations_of(user)) if user else []
    steps = site_help.tour_steps(
        site_help.Visitor(
            signed_in=bool(user),
            acting_for=bool(orgs),
            sysadmin=bool(user) and access.is_system_admin(user),
            org_admin=any(access.is_org_admin(user, o) for o in orgs),
            steward=bool(user) and access.is_steward(user),
        )
    )
    context, page = _open(browser, site, scene, "/", who, color_scheme=scheme, bypass_csp=True)
    page.add_script_tag(content=axe_source)
    start = page.locator("[data-tour-offer] [data-tour-start]")
    start.focus()
    page.keyboard.press("Enter")
    assert page.locator("#tour").evaluate("d => d.open")
    assert page.evaluate("document.activeElement.id") == "tour-title"
    assert page.locator("#tour-title").text_content() == f"Step 1 of {len(steps)}: {steps[0].title}"
    assert page.evaluate("document.querySelector('.tour-target').getAttribute('data-tour')") == "intro"
    page.locator("[data-tour-back]").focus()
    page.keyboard.press("Enter")  # nothing before the first step; the button keeps the focus
    assert page.evaluate("document.activeElement.hasAttribute('data-tour-back')")
    assert page.locator("[data-tour-back]").get_attribute("aria-disabled") == "true"
    page.locator("[data-tour-next]").focus()
    page.keyboard.press("Enter")
    assert steps[1].title in page.locator("#tour-title").text_content()
    assert page.evaluate("document.querySelector('.tour-target').getAttribute('data-tour')") == steps[1].target
    found = _run_axe(page)
    assert not found, f"tour ({scheme}): " + json.dumps(found, indent=1)
    page.keyboard.press("ArrowRight")
    assert steps[2].title in page.locator("#tour-title").text_content()
    page.keyboard.press("Tab")  # the focus stays inside the modal dialog
    assert page.evaluate("!!document.activeElement.closest('#tour')")
    if who:  # a header menu is opened for its step and closed after it
        i = next(k for k, step in enumerate(steps) if step.target == "nav-filings")
        page.evaluate("(n) => { for (let k = 0; k < n; k++) document.querySelector('[data-tour-next]').click(); }", i - 2)
        assert page.evaluate("document.querySelector('[data-tour=nav-filings] details').open")
        found = _run_axe(page)
        assert not found, f"tour, menu open ({scheme}): " + json.dumps(found, indent=1)
        page.evaluate("(n) => { for (let k = 0; k < n; k++) document.querySelector('[data-tour-next]').click(); }", 3)
        assert not page.evaluate("document.querySelector('[data-tour=nav-filings] details').open")
    page.keyboard.press("Escape")
    assert not page.locator("#tour").evaluate("d => d.open")
    # the dialog's "close" event, which clears the outline and returns the focus, runs as a task after Escape: wait for it
    page.wait_for_function("!document.querySelector('.tour-target') && !document.documentElement.classList.contains('touring')")
    assert page.evaluate("document.activeElement.hasAttribute('data-tour-start')")
    assert page.locator(".tour-target").count() == 0
    context.close()


def test_the_tour_without_scripts(browser, site, scene):
    """Without scripts the tour link opens the written tour, which lists every step."""
    context = browser.new_context(java_script_enabled=False)
    page = context.new_page()
    page.goto(f"{site.url}/")
    assert page.locator("#tour").evaluate("d => d.open") is False
    page.locator("[data-tour-offer] [data-tour-start]").click()
    assert page.url == f"{site.url}/help/tour/" and page.locator("ol.tour-list > li").count() >= 6
    context.close()


def test_other_filters_by_keyboard(browser, site, scene):
    """The Programs catalog's Other filters panel, with the script: opened, a field chosen and a value ticked from the keyboard, applied
    with Enter; the link carries only that filter. Without the script, "Show its options" shows the field's inputs."""
    context, page = _open(browser, site, scene, "/programs/", None)
    summary = page.locator(".other-filters > summary")
    summary.focus()
    page.keyboard.press("Enter")
    assert page.locator(".other-filters").evaluate("d => d.open")
    page.keyboard.press("Tab")
    assert page.evaluate("document.activeElement.id") == "other-field"
    assert page.locator(".other-pick button").is_hidden()  # only needed without the script
    page.select_option("#other-field", "status")
    assert page.locator(".other-field[data-field=status]").is_visible()
    assert page.locator(".other-field[data-field=bp_sector]").is_hidden()
    page.keyboard.press("Tab")
    page.keyboard.press("Space")
    assert page.evaluate("document.activeElement.name") == "status" and page.evaluate("document.activeElement.checked")
    value = page.evaluate("document.activeElement.value")
    with page.expect_navigation():
        page.locator("form.catalog-filters > button", has_text="Apply").press("Enter")
    assert page.url == f"{site.url}/programs/?status={value}"
    assert page.locator(".chips").is_visible()
    context.close()

    context = browser.new_context(java_script_enabled=False)
    page = context.new_page()
    page.goto(f"{site.url}/programs/")
    page.locator(".other-filters > summary").click()
    page.select_option("#other-field", "end_year")
    assert page.locator(".other-field[data-field=end_year]").is_hidden()
    page.locator(".other-pick button").click()
    assert page.locator(".other-filters").evaluate("d => d.open")
    assert page.locator(".other-field[data-field=end_year]").is_visible()
    page.fill("input[name=end_year_from]", "2030")
    page.locator("form.catalog-filters > button", has_text="Apply").click()
    assert "end_year_from=2030" in page.url and "End year: 2030 or later" in page.locator(".chips").inner_text()
    context.close()


def test_the_formula_bar_by_keyboard(browser, site, scene):
    """The set builder's test page (refdata/builder_formula.js): a name is suggested as it is typed and taken with Down and Enter, the
    check under the formula says what it reads, the lists follow the formula, and ticking a list rewrites the formula."""
    context, page = _open(browser, site, scene, "/reference-data/cost-tests/build/{build}/tests/PAC/", "analyst")
    ta = page.locator("#id_formula")
    assert ta.input_value() == "PAC = (ElecBen + NEBHealth) / (RebatesandIncentsPV + share x ProgramCosts)"
    ta.fill("")
    ta.focus()
    page.keyboard.type("PAC = (Ele")
    assert page.locator("#formula-suggest").is_visible()
    page.keyboard.press("ArrowDown")
    assert page.locator("#formula-suggest [aria-selected=true]").inner_text().startswith("ElecBen")
    assert ta.get_attribute("aria-activedescendant") == "formula-opt-0"
    page.keyboard.press("Enter")
    assert page.locator("#formula-suggest").is_hidden() and page.evaluate("document.activeElement.id") == "id_formula"
    page.keyboard.type(") / (RebatesandIncentsPV)")
    assert ta.input_value() == "PAC = (ElecBen) / (RebatesandIncentsPV)"
    check = page.locator("#formula-check")
    assert "Reads 1 benefit and 1 cost, with no program costs" in check.inner_text()
    assert page.locator("input[name=benefits][value=ElecBen]").is_checked()
    assert not page.locator("input[name=benefits][value=NEBHealth]").is_checked()
    assert page.locator("input[name=share][value='']").is_checked()
    page.keyboard.type(" + 2 x NEBHealth")
    assert "1 problem" in check.inner_text() and "engine change" in check.inner_text()
    page.locator("input[name=benefits][value=NEBHealth]").check()
    assert ta.input_value() == "PAC = (ElecBen + NEBHealth) / (RebatesandIncentsPV)"
    page.keyboard.press("Escape")
    context.close()


# ---------- Page help (Jake, 2026-10-31): the (?) beside every page's heading, its guide and the tour of the page ----------


@pytest.mark.parametrize("name,path,who", PAGES, ids=[p[0] for p in PAGES])
def test_every_page_has_help_and_its_tour_finds_the_page(browser, site, scene, name, path, who):
    """The (?) is beside the heading, and every tour step not marked optional finds its part of the page (cedars/core/page_help.py):
    a section renamed or removed fails here rather than leaving a tour that points at nothing."""
    context, page = _open(browser, site, scene, path, who)
    if name in HELP_ITSELF:  # a page's help on a page of its own has no (?) about itself (UI review 2, #41)
        assert page.locator(".page-help").count() == 0, f"{name}: a help page with a (?)"
        context.close()
        return
    assert page.locator(".page-title > h1 + .page-help").count() == 1, f"{name}: no (?) beside the heading"
    steps = page.evaluate("window.cedarsTourFound ? window.cedarsTourFound() : null")
    context.close()
    assert steps, f"{name}: no tour"
    missing = [s["title"] for s in steps if not s["found"] and not s["optional"]]
    assert not missing, f"{name}: tour steps whose part of the page is missing: {missing}"


# Each kind of person the tours are walked as (Jake, 2026-11-02: "parts of them don't work right depending on the profile type logged in").
ROLES = {
    "signed-out": None,
    "cpuc-system-admin": "cpuc_admin",
    "cpuc-approver": "approver",
    "iou-filer": "iou_filer",
    "ren-filer": "ren_filer",
    "cca-filer": "cca_filer",
    "org-admin": "pge_admin",
    "analyst": "analyst",
    "no-organization": "community",
}

# Clicks Next through the tour, recording each step once the page has come to rest: its title, whether one part of the page is marked
# and seen, and what the spotlight (core/tour.js's .tour-spot, which draws the outline and dims the rest) shows of it. The spotlight must
# cover the part (as much of it as a scrolling box around it shows), a heading's with what follows it, be in the window below the sticky
# header (as much of it as fits), and the dialog must hide almost none of it when both fit in the window together (a part at the top of
# a page that cannot scroll further may sit a little under it).
WALK_TOUR = """async () => {
  const frame = () => new Promise(r => requestAnimationFrame(() => r()));
  const dialog = document.getElementById('tour'), out = [];
  async function settle() {
    let last = '', same = 0;
    for (let k = 0; k < 120 && same < 5; k++) {
      await frame();
      const s = document.querySelector('.tour-spot:not([hidden])'), r = s && s.getBoundingClientRect();
      const key = (r ? [r.top, r.left, r.width, r.height].join() : '') + dialog.className + scrollY;
      same = key === last ? same + 1 : 0; last = key;
    }
  }
  const overlap = (a, b) => Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left)) *
                            Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
  const start = document.querySelector('#page-help [data-tour-start]') || document.querySelector('[data-tour-start]');
  if (!start) return null;
  start.click();
  for (let k = 0; k < 60 && dialog.open; k++) {
    await settle();
    const lit = document.querySelector('.tour-target'), spot = document.querySelector('.tour-spot:not([hidden])');
    const step = {
      title: document.querySelector('#tour-title').textContent,
      lit: !!lit,
      focus: document.activeElement && document.activeElement.id,
      many: document.querySelectorAll('.tour-target').length,
    };
    if (lit) {
      const r = lit.getBoundingClientRect(), s = spot && spot.getBoundingClientRect();
      step.seen = r.width > 0 && r.height > 0;
      step.spot = !!s && s.width > 0 && s.height > 0;
      if (step.spot) {
        let t = {top: r.top, left: r.left, bottom: r.bottom, right: r.right};
        for (let a = lit.parentElement; a && a !== document.body; a = a.parentElement) {
          const cs = getComputedStyle(a);
          if (cs.overflowX === 'visible' && cs.overflowY === 'visible') continue;
          const c = a.getBoundingClientRect();
          t = {top: Math.max(t.top, c.top), left: Math.max(t.left, c.left),
               bottom: Math.min(t.bottom, c.bottom), right: Math.min(t.right, c.right)};
        }
        step.covers = s.top <= t.top + 1 && s.left <= t.left + 1 && s.bottom >= t.bottom - 1 && s.right >= t.right - 1;
        const next = lit.nextElementSibling;
        step.heading_alone = /^H[2-4]$/.test(lit.tagName) && !!next && !/^H[1-4]$/.test(next.tagName) && next.getClientRects().length > 0 &&
                             s.height < r.height + 16;
        const pad = parseFloat(getComputedStyle(document.documentElement).scrollPaddingTop) || 0;
        const vh = innerHeight, top = lit.closest('body > header') ? 0 : pad;
        const shown = Math.max(0, Math.min(s.bottom, vh) - Math.max(s.top, top));
        step.in_view = Math.round(100 * shown / Math.min(s.height, vh - top)) / 100;
        // the share of the part's shown area under the dialog, when the two fit in the window together
        const d = dialog.getBoundingClientRect();
        const part = {top: Math.max(t.top, top), left: t.left, bottom: Math.min(t.bottom, vh), right: t.right};
        const area = Math.max(1, (part.right - part.left) * (part.bottom - part.top));
        step.hidden_by_dialog = s.height + d.height + 32 <= vh - top ? Math.round(100 * overlap(d, part) / area) / 100 : 0;
      }
    }
    out.push(step);
    document.querySelector('[data-tour-next]').click();
  }
  await frame();  // the dialog's close event comes in a task of its own
  return {steps: out, closed: !dialog.open, touring: document.documentElement.classList.contains('touring'),
          spot_left: !!document.querySelector('.tour-spot:not([hidden])')};
}"""


def _role_pages():
    seen, out = set(), []
    for name, path, who in PAGES:
        if who == "password" or name in HELP_ITSELF or path in seen:
            continue
        seen.add(path)
        out.append((name, path))
    return out


@pytest.mark.parametrize("role", list(ROLES))
def test_every_tour_for_each_kind_of_user(browser, site, scene, role):
    """Every page's tour, walked as each kind of person who can open the page: signed out, a CPUC system administrator, a CPUC approver,
    filers for an IOU, the RENs and a CCA (made with manage.py demo_account), an organization administrator, an analyst and a member of
    no organization. A page they cannot open (sent to sign in, refused, or another organization's) is left out; a page that fails is
    a problem. On each page they can: every step not marked optional finds its part of the page, and Next goes through every step found,
    each marking exactly one part that is seen, with the focus on the step's heading, until Finish closes the tour. Each step's spotlight
    covers its part (a heading's with what follows it), in the window below the sticky header, and the dialog hides almost none of it
    when the two fit in the window together (WALK_TOUR)."""
    from cedars.services.accounts.models import Organisation

    who = ROLES[role]
    context = browser.new_context(reduced_motion="reduce")  # steps scroll into view at once, so each is measured where it comes to rest
    if who is not None:
        context.add_cookies([_session_cookie(scene[who], "mfa", site)])
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    ids = {k: (v.code if isinstance(v, Organisation) else getattr(v, "pk", v)) for k, v in scene.items()}
    problems, walked = {}, 0
    for name, path in _role_pages():
        url = site.url + path.format(**ids)
        response = page.goto(url)
        if response is not None and response.status >= 500:
            problems[f"{name} {path}"] = [f"answered {response.status}"]  # a page that fails is not one to leave out
            continue
        if response is None or response.status != 200 or page.url.split("?")[0] != url.split("?")[0]:
            continue  # not theirs to open (or sent elsewhere, such as to sign in)
        if page.locator(".page-title > h1 + .page-help").count() != 1:
            continue
        if page.locator("#editor").count():  # Edit inputs draws its spreadsheet after the page loads (calculations/edit_grid.js)
            page.wait_for_selector("#editor[data-ready]", state="attached")
        found = page.evaluate("window.cedarsTourFound ? window.cedarsTourFound() : null") or []
        missing = [s["title"] for s in found if not s["found"] and not s["optional"]]
        walk = page.evaluate(WALK_TOUR)
        walked += 1
        bad = []
        if missing:
            bad.append({"not found": missing})
        if walk is None or not walk["steps"]:
            bad.append("the tour did not start")
        else:
            shown = [s for s in found if s["found"]]
            if len(walk["steps"]) != len(shown):
                bad.append(f"{len(walk['steps'])} steps shown of {len(shown)} found")
            for s in walk["steps"]:
                if s["focus"] != "tour-title" or s["many"] > 1:
                    bad.append(s)
                elif s["lit"] and not (s["seen"] and s["spot"] and s["covers"]) or s.get("heading_alone"):
                    bad.append(s)
                elif s["lit"] and (s["in_view"] < 0.9 or s["hidden_by_dialog"] > 0.05):
                    bad.append(s)
            if not walk["closed"] or walk["touring"] or walk["spot_left"]:
                bad.append("Finish did not close the tour")
        if errors:
            bad.append({"script errors": errors[:]})
            errors.clear()
        if bad:
            problems[f"{name} {path}"] = bad
    context.close()
    assert walked > 10, f"{role}: only {walked} pages walked"
    assert not problems, f"{role}: " + json.dumps(problems, indent=1)


HELP_ITSELF = {"help-pages", "help-page", "help-page-front"}  # core/help/pages.html and page.html (page_help.WITHOUT_HELP)

HELP_PAGES = [
    ("/data/overview/?by=sector", None),
    ("/budgets/filings/{tual}/", "analyst"),
    ("/calculations/runs/{finished_run}/", "analyst"),
    ("/documents/{deliverable}/", "cpuc_admin"),
]


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("path,who", HELP_PAGES, ids=[p[0].split("/")[1] for p in HELP_PAGES])
def test_page_help_by_keyboard(browser, axe_source, site, scene, path, who, scheme):
    """The (?) opens a modal dialog with the page's guide, named by its heading, which takes the focus; axe finds nothing with it open;
    Escape closes it with the focus back on the (?). Take a tour of this page closes it and starts the tour, and closing the tour puts
    the focus back on the (?) too."""
    context, page = _open(browser, site, scene, path, who, color_scheme=scheme, bypass_csp=True)
    page.add_script_tag(content=axe_source)
    button = page.locator(".page-help")
    assert button.get_attribute("aria-haspopup") == "dialog"
    box = button.bounding_box()
    assert box["width"] >= 24 and box["height"] >= 24
    button.focus()
    page.keyboard.press("Enter")
    assert page.locator("#page-help").evaluate("d => d.open")
    assert page.evaluate("document.activeElement.id") == "page-help-title"
    found = _run_axe(page)
    assert not found, f"page help ({scheme}): " + json.dumps(found, indent=1)
    page.keyboard.press("Escape")
    assert not page.locator("#page-help").evaluate("d => d.open")
    assert page.evaluate("document.activeElement.classList.contains('page-help')")
    page.keyboard.press("Enter")
    page.locator("#page-help [data-tour-start]").focus()
    page.keyboard.press("Enter")
    assert not page.locator("#page-help").evaluate("d => d.open") and page.locator("#tour").evaluate("d => d.open")
    assert page.evaluate("document.activeElement.id") == "tour-title"
    assert page.locator("#tour-title").text_content().startswith("Step 1 of ")
    assert page.locator(".tour-target").count() == 1
    found = _run_axe(page)
    assert not found, f"page tour ({scheme}): " + json.dumps(found, indent=1)
    page.keyboard.press("ArrowRight")
    assert page.locator("#tour-title").text_content().startswith("Step 2 of ")
    page.keyboard.press("Escape")
    assert not page.locator("#tour").evaluate("d => d.open")
    assert page.evaluate("document.activeElement.classList.contains('page-help')")
    context.close()


def test_page_help_without_scripts(browser, site, scene):
    """Without scripts the (?) is a link to the page's help on a page of its own, with the tour written out and a way back."""
    context = browser.new_context(java_script_enabled=False)
    page = context.new_page()
    page.goto(f"{site.url}/dictionary/")
    page.locator(".page-help").click()
    assert page.url.startswith(f"{site.url}/help/pages/dictionary/index/?from=")
    assert page.locator("ol.tour-list > li").count() >= 2
    assert page.locator("a", has_text="Back to the page").get_attribute("href") == "/dictionary/"
    assert page.locator("a", has_text="Take the tour on the page").get_attribute("href") == "/dictionary/?tour=1"
    context.close()


def test_the_tour_leaves_disclosures_as_they_were(browser, site, scene):
    """A step that points at a disclosure opens it and closes it after; every other disclosure stays as the visitor left it
    (UI review 2, #40)."""
    opened = "() => Array.from(document.querySelectorAll('main details')).map(d => d.open)"

    def tour(page):
        states = []
        page.locator(".page-help").click()
        page.locator("#page-help [data-tour-start]").click()
        while True:
            states.append((page.locator("#tour-title").text_content(), page.evaluate(opened)))
            nxt = page.locator("[data-tour-next]")
            if nxt.text_content() == "Finish":
                nxt.click()
                return states
            nxt.click()

    context, page = _open(browser, site, scene, "/admin/organizations/{pge}/", "pge_admin")
    page.evaluate("() => { document.querySelector('main details').open = true; }")  # a member's disclosure the visitor opened
    before = page.evaluate(opened)
    assert all(states == before for _title, states in tour(page))
    assert page.evaluate(opened) == before
    context.close()

    context, page = _open(browser, site, scene, "/programs/", None)
    other = "() => document.querySelector('main details.other-filters').open"
    assert not page.evaluate(other)
    at = page.evaluate(
        "() => Array.from(document.querySelectorAll('main details')).indexOf(document.querySelector('details.other-filters'))"
    )
    states = tour(page)
    assert any("Other filters" in title and state[at] for title, state in states)  # open while its step is shown
    assert not page.evaluate(other)  # and closed again after
    context.close()


def test_a_page_tour_starts_from_its_link(browser, site, scene):
    """The written tour's "Take the tour on the page" opens the page with its tour running."""
    context, page = _open(browser, site, scene, "/dictionary/?tour=1", None)
    assert page.locator("#tour").evaluate("d => d.open")
    assert page.evaluate("document.activeElement.id") == "tour-title"
    context.close()


def _accessibility_checks(cpuc_admin, document):
    """The document accessibility check: the scene's files are not real PDFs, so their checks say "not checked"; the report's
    main file is given findings (shown on its document page and as {access_check}), and one is reviewed."""
    from cedars.services.accessibility import service as accessibility
    from cedars.services.accessibility.models import FileCheck

    main = document.versions.order_by("-number").first().files.get(position=0)
    fc = FileCheck.objects.get(source="document", ref=str(main.pk))
    found = [{"code": "pdf_untagged", "where": "", "count": 1}, {"code": "pdf_no_language", "where": "", "count": 1}]
    FileCheck.objects.filter(pk=fc.pk).update(findings=found, note="")
    other = FileCheck.objects.exclude(pk=fc.pk).filter(source="document").first()
    FileCheck.objects.filter(pk=other.pk).update(findings=[{"code": "pdf_image_only", "where": "", "count": 1}], note="")
    accessibility.review(cpuc_admin, other, "An accessible copy is filed as the next version.")
    return {"access_check": fc.pk, "access_reviewed": other.pk}


# The dashboard's charts show each row's values under the pointer and on the keyboard, and its sections fold away and stay as they were
# left (Jake 2026-11-01). Checked in a browser because the script does it: keyboard, pointer, Escape (1.4.13), contrast of the shown
# values in both schemes, and the folded state surviving a reload.
CHART_PAGE = "/data/overview/?by=program"
TIP_SHOWN = "(li) => li.querySelector('.chart-tip').classList.contains('shown') && li.querySelector('.chart-tip').checkVisibility()"


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_dashboard_chart_values_on_keyboard_and_pointer(browser, axe_source, site, scene, scheme):
    context, page = _open(
        browser, site, scene, CHART_PAGE, None, color_scheme=scheme, bypass_csp=True, viewport={"width": 1280, "height": 900}
    )
    chart = page.locator(".chart[data-chart]").first
    assert chart.get_attribute("role") == "group" and "Bar chart" in chart.get_attribute("aria-label")
    rows = chart.locator(".chart-rows > li")
    assert rows.count() >= 2, "the scene's chart needs two rows"
    assert [rows.nth(i).get_attribute("tabindex") for i in range(2)] == ["0", "-1"]  # one tab stop

    rows.first.focus()
    assert rows.first.evaluate(TIP_SHOWN)
    name = rows.first.evaluate("li => li.querySelector('.chart-tip').textContent.replace(/\\s+/g, ' ').trim()")
    assert ":" in name and ("Forecast" in name or "Claimed" in name), name  # what is shown is what is read
    page.keyboard.press("ArrowDown")
    assert rows.nth(1).evaluate("li => li === document.activeElement")
    assert rows.nth(1).evaluate(TIP_SHOWN) and not rows.first.evaluate(TIP_SHOWN)
    assert rows.nth(1).get_attribute("tabindex") == "0" and rows.first.get_attribute("tabindex") == "-1"
    page.keyboard.press("Escape")
    assert not rows.nth(1).evaluate(TIP_SHOWN)
    page.keyboard.press("ArrowUp")
    assert rows.first.evaluate(TIP_SHOWN)

    page.add_script_tag(content=axe_source)
    found = _run_axe(page)  # with values shown
    assert not found, f"chart values ({scheme}): " + json.dumps(found, indent=1)

    page.evaluate("document.activeElement.blur()")
    rows.nth(1).hover()
    assert rows.nth(1).evaluate(TIP_SHOWN)
    rows.nth(1).locator(".chart-tip").hover()  # the pointer can rest on the values without them going (1.4.13 hoverable)
    assert rows.nth(1).evaluate(TIP_SHOWN)
    page.keyboard.press("Escape")  # and Escape hides them (dismissible)
    assert not rows.nth(1).evaluate(TIP_SHOWN)
    page.mouse.move(0, 0)
    context.close()


def test_dashboard_sections_fold_and_stay_folded(browser, site, scene):
    """Charts and tables start open and stay folded once folded; Change view starts folded on every page (the view is summed up in one
    line above it), opens by pointer or keyboard, and is not remembered."""
    context, page = _open(browser, site, scene, CHART_PAGE, None, viewport={"width": 1280, "height": 900})
    parts = page.locator("details.dash-part:not([data-part='filters'])")
    assert parts.count() >= 2 and all(parts.nth(i).evaluate("d => d.open") for i in range(parts.count()))
    filters = page.locator("details[data-part='filters']")
    assert not filters.evaluate("d => d.open") and page.locator("section.view-summary li").count() >= 5
    filters.locator("> summary").focus()
    page.keyboard.press("Enter")  # by keyboard as well as by pointer
    assert filters.evaluate("d => d.open") and page.locator("form.dash-controls").is_visible()
    page.locator("details[data-part$=':chart'] > summary").first.click()
    page.reload()
    assert not page.locator("details[data-part='filters']").evaluate("d => d.open")
    assert not page.locator("details[data-part$=':chart']").first.evaluate("d => d.open")
    assert page.locator("details[data-part$=':table']").first.evaluate("d => d.open")
    # a chart's state is its own page's
    page.goto(site.url + "/data/total-system-benefit/")
    assert not page.locator("details[data-part='filters']").evaluate("d => d.open")
    assert page.locator("details[data-part$=':chart']").first.evaluate("d => d.open")
    # a view that could not be shown keeps its controls open
    page.goto(site.url + "/data/overview/?by=colour")
    assert page.locator("details[data-part='filters']").evaluate("d => d.open")
    context.close()


def test_no_page_speaks_of_the_cpuc_as_a_filer(scene):
    """Every page, rendered for the CPUC administrator (acting for the CPUC): nothing such as "CPUC's operating budget", "TUAL: CPUC" or
    "CPUC's status"; the CPUC regulates the PAs' filings and has none of its own (Jake, 2026-11-02). Pages the CPUC may not open are
    skipped; the sign-in pages redirect it."""
    from django.test import Client

    from cedars.services.accounts.models import Organisation

    from ..test_regulator_wording import owned_by

    ids = {k: (v.code if isinstance(v, Organisation) else getattr(v, "pk", v)) for k, v in scene.items()}
    session = _session_cookie(scene["cpuc_admin"], "mfa", type("Site", (), {"url": "http://testserver"})())["value"]
    found, opened = {}, 0
    for name, path, who in PAGES:
        if who in (None, "password"):
            continue
        client = Client()
        client.cookies[settings.SESSION_COOKIE_NAME] = session
        r = client.get(path.format(**ids))
        if r.status_code != 200 or not r.get("Content-Type", "").startswith("text/html"):
            continue
        opened += 1
        if wrong := owned_by(scene["cpuc"].code, r.content.decode()):
            found[name] = wrong
    assert opened > 100 and not found, found


def test_the_pa_picker_by_keyboard(browser, site, scene):
    """The PA picker (Jake, 2026-11-02): closed it names what it keeps; open, All PAs and each PA type are tri-state boxes over their
    PAs, every level shows and hides with a button, Escape closes it, and a whole type goes to the server as its pa_type."""
    context, page = _open(browser, site, scene, "/data/overview/?series=forecast", None)
    page.evaluate("document.querySelectorAll('details.dash-filters, details[data-part=filters]').forEach(d => d.open = true)")
    summary = page.locator(".pa-menu > summary")
    assert summary.inner_text().endswith("All PAs")  # no statewide programs choice on a dashboard (Jake, 2026-11-02)
    assert page.locator("[data-pa-statewide]").count() == 0
    summary.focus()
    page.keyboard.press("Enter")
    assert page.evaluate("document.querySelector('.pa-menu').open")
    every = page.locator("[data-pa-all]")
    assert every.is_visible() and every.is_checked()  # nothing chosen: every PA, so every box shows ticked
    ious = page.locator("input[name='pa_type'][value='IOU']")
    assert not page.locator("input[name='pa'][value='SCE']").is_visible()  # each type starts folded
    page.locator("button[aria-controls]").filter(has_text="Show or hide the PAs of IOUs").press("Enter")
    sce = page.locator("input[name='pa'][value='SCE']")
    sce.focus()
    page.keyboard.press("Space")  # untick one IOU
    assert not ious.is_checked() and page.evaluate("document.querySelector(\"input[name='pa_type'][value='IOU']\").indeterminate")
    assert page.evaluate("document.querySelector('[data-pa-all]').indeterminate")
    every.focus()
    page.keyboard.press("Space")  # All PAs: half ticked -> ticked
    page.locator("input[name='pa_type'][value='CCA']").uncheck()
    page.locator("input[name='pa_type'][value='REN']").uncheck()  # the RENs of the scene's REN filer (_role_filers)
    assert "CCAs" not in summary.inner_text() and "RENs" not in summary.inner_text() and "All IOUs" in summary.inner_text()
    page.keyboard.press("Escape")
    assert not page.evaluate("document.querySelector('.pa-menu').open")
    assert page.evaluate("document.activeElement === document.querySelector('.pa-menu > summary')")
    sent = page.evaluate("[...new FormData(document.querySelector('.pa-picker').closest('form'))].filter(([k]) => k.startsWith('pa'))")
    context.close()
    types = sorted(v for k, v in sent if k == "pa_type")
    assert types == ["IOU"], sent
    assert ["pa", "SW"] not in sent and not any(k == "pa" and v in ("PGE", "SCE") for k, v in sent), sent  # a whole type goes as itself
    # the records page keeps statewide programs as their own choice
    context, page = _open(browser, site, scene, "/data/records/", None)
    page.evaluate("document.querySelectorAll('details').forEach(d => d.open = true)")
    summary = page.locator(".pa-menu > summary")
    assert summary.inner_text().endswith("All PAs and statewide programs")
    assert page.locator("[data-pa-statewide]").count() == 1
    context.close()


def test_add_a_rule_shows_the_chosen_kinds_part(browser, site, scene):
    """Add a rule asks the kind first (radio buttons marked data-reveal, core/pickers.js): only the chosen kind's part shows, the
    arrow keys switch it, and without scripts both parts show, each saying which kind reads it."""
    context, page = _open(browser, site, scene, "/rules/{rules_draft}/add/", "cpuc_admin")
    record, spec = page.locator("fieldset[data-reveal-for='rule']"), page.locator("fieldset[data-reveal-for='spec']")
    assert record.is_visible() and not spec.is_visible()
    assert not page.locator(".no-script-note").first.is_visible()
    page.locator("input[name='kind'][value='rule']").focus()
    page.keyboard.press("ArrowDown")
    assert page.locator("input[name='kind'][value='spec']").is_checked()
    assert spec.is_visible() and not record.is_visible()
    assert page.evaluate("document.activeElement.name") == "kind"
    page.keyboard.press("ArrowUp")
    assert record.is_visible() and not spec.is_visible()
    # the second to the fifth condition are folded; the field tested is a picker with the dictionary's names
    assert not page.locator("input[name='cond2_field']").is_visible()
    assert page.locator("input[name='field']").get_attribute("list") == "id_field-list"
    context.close()
    context, page = _open(browser, site, scene, "/rules/{rules_draft}/add/", "cpuc_admin", java_script_enabled=False)
    assert page.locator("fieldset[data-reveal-for='rule']").is_visible() and page.locator("fieldset[data-reveal-for='spec']").is_visible()
    assert page.locator(".no-script-note").first.is_visible()
    context.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_output_template_picker_by_keyboard(browser, axe_source, site, scene, scheme):
    """The output template page's two lists (ReCET's Templates page): a field added with Enter, moved with Alt+Up, removed with Delete,
    the Columns box kept in step, each change announced, and the page clean under axe. Without scripts: the text box and tick boxes."""
    context, page = _open(browser, site, scene, "/calculations/templates/new/", "analyst", color_scheme=scheme, bypass_csp=True)
    assert page.locator("#field-picker").is_visible() and page.locator("[data-without-picker]").is_hidden()
    page.fill("#pick-find", "CEInputID")
    page.locator("#pick-available").focus()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.fill("#pick-find", "")
    page.locator("#pick-available").focus()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    cols = page.locator("#id_columns").input_value().split()
    assert cols[0] == "CEInputID" and len(cols) == 2
    page.locator("#pick-selected").focus()
    page.locator("#pick-selected").select_option(cols[1])
    page.keyboard.press("Alt+ArrowUp")
    assert page.locator("#id_columns").input_value().split() == [cols[1], "CEInputID"]
    page.wait_for_selector("#announcer:has-text('position 1 of 2')", state="attached")
    page.keyboard.press("Delete")
    assert page.locator("#id_columns").input_value().split() == ["CEInputID"]
    page.locator("#pick-selected").select_option("CEInputID")
    page.locator("#pick-selected").dispatch_event("change")
    assert page.locator("#pick-def a", has_text="CEInputID").is_visible()
    page.add_script_tag(content=axe_source)
    assert _run_axe(page, within="main") == []
    context.close()  # the Columns box is what the form sends (saving is tests/test_output_templates.py's)

    context = browser.new_context(java_script_enabled=False)
    context.add_cookies([_session_cookie(scene["analyst"], "mfa", site)])
    page = context.new_page()
    page.goto(f"{site.url}/calculations/templates/new/")
    assert page.locator("#field-picker").is_hidden() and page.locator("[data-without-picker]").is_visible()
    context.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_results_column_picker_by_keyboard(browser, axe_source, site, scene, scheme):
    """Choose columns on Results as the output template page has it (Jake, 2026-11-04): a column added with Enter, moved with Alt+Up,
    removed with Delete, the hidden columns field kept in step and sent in that order, each change announced, and axe clean with the
    picker open. Without scripts: Find and the tick boxes."""
    from cedars.modules.calculations import results as results_mod

    if results_mod.engine() is None:
        pytest.skip("the Results pages use the ReCET engine's results code (the page says so instead)")
    path = "/calculations/runs/{finished_run}/results/?level=program&columns=TotalSystemBenefit&picker=1"
    context, page = _open(browser, site, scene, path, "analyst", color_scheme=scheme, bypass_csp=True)
    assert page.locator("#field-picker").is_visible() and page.locator("[data-without-picker]").is_hidden()
    assert page.locator("#pick-columns").input_value() == "TotalSystemBenefit"
    page.fill("#pick-find", "ElecBen")
    page.locator("#pick-available").focus()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    assert page.locator("#pick-columns").input_value() == "TotalSystemBenefit,ElecBen"
    page.locator("#pick-selected").focus()
    page.locator("#pick-selected").select_option("ElecBen")
    page.keyboard.press("Alt+ArrowUp")
    assert page.locator("#pick-columns").input_value() == "ElecBen,TotalSystemBenefit"
    page.wait_for_selector("#announcer:has-text('position 1 of 2')", state="attached")
    page.locator("#pick-selected").dispatch_event("change")
    assert "Electric benefits" in page.inner_text("#pick-def")
    found = _violations(page, axe_source)
    assert not found, f"results column picker ({scheme}): " + json.dumps(found, indent=1)
    page.locator("#field-picker").locator("xpath=..").locator("button[type=submit]").click()
    page.wait_for_load_state()
    assert "columns=ElecBen%2CTotalSystemBenefit" in page.url
    page.locator("#pick-selected").select_option("TotalSystemBenefit")
    page.locator("#pick-selected").focus()
    page.keyboard.press("Delete")
    assert page.locator("#pick-columns").input_value() == "ElecBen"
    context.close()

    context = browser.new_context(java_script_enabled=False)
    context.add_cookies([_session_cookie(scene["analyst"], "mfa", site)])
    page = context.new_page()
    page.goto(f"{site.url}{path.format(finished_run=scene['finished_run'].pk)}")
    assert page.locator("#field-picker").is_hidden() and page.locator("[data-without-picker]").is_visible()
    context.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_records_column_picker_by_keyboard(browser, axe_source, site, scene, scheme):
    """Record downloads choose columns with the same two lists (Jake, 2026-11-12): a column found by search and added with Enter,
    the right list kept in the file's order (no reordering), removed with Delete, the hidden comma field sent as the columns, and axe
    clean. Without scripts: the tick boxes by group, and the comma field is not sent."""
    path = "/data/records/?dataset=forecast&columns=none&col=TotalSystemBenefit"
    context, page = _open(browser, site, scene, path, None, color_scheme=scheme, bypass_csp=True)
    assert page.locator("#field-picker").is_visible() and page.locator("[data-without-picker]").first.is_hidden()
    assert page.locator("#records-cols").input_value() == "TotalSystemBenefit" and not page.locator("#records-cols").is_disabled()
    assert page.locator("#pick-up").count() == 0
    page.fill("#pick-find", "CEInputID")
    page.locator("#pick-available").focus()
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    assert page.locator("#records-cols").input_value() == "CEInputID,TotalSystemBenefit"  # the catalog's order, not the order added
    page.wait_for_selector("#announcer:has-text('2 columns in the download')", state="attached")
    found = _violations(page, axe_source, header_menus=False)
    assert not found, f"records column picker ({scheme}): " + json.dumps(found, indent=1)
    page.locator("#pick-selected").select_option("TotalSystemBenefit")
    page.locator("#pick-selected").focus()
    page.keyboard.press("Delete")
    assert page.locator("#records-cols").input_value() == "CEInputID"
    page.locator("form.records-form button[type=submit]").last.click()
    page.wait_for_load_state()
    assert "col=CEInputID" in page.url and "TotalSystemBenefit" not in page.url
    context.close()

    context = browser.new_context(java_script_enabled=False)
    page = context.new_page()
    page.goto(f"{site.url}{path}")
    assert page.locator("#field-picker").is_hidden() and page.locator("[data-without-picker]").first.is_visible()
    assert page.locator("#records-cols").is_disabled()
    context.close()


# ---------- Edit inputs as a spreadsheet (calculations/edit_grid.js, Tabulator 6.3.1 with ReCET's NVDA-tested fixes) ----------


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_edit_inputs_grid_by_keyboard(browser, axe_source, site, scene, scheme):
    """The spreadsheet replaces the paged table once drawn; it is one tab stop with the focus on a cell, the arrows move it and the help
    line follows, typing edits and the change is saved by itself, Tab leaves the grid (no keyboard trap, 2.1.2), the tabs follow the
    ARIA tabs pattern, and axe finds nothing with a cell being edited."""
    from cedars.modules.calculations import drafts

    if drafts.engine() is None:
        pytest.skip("Edit inputs needs the ReCET engine package (the page says so instead of drawing the grid)")
    context, page = _open(browser, site, scene, "/calculations/drafts/{draft}/", "analyst", color_scheme=scheme, bypass_csp=True)
    assert page.locator("#editor").count(), f"no grid at {page.url}: {page.title()}: {page.inner_text('main')[:800]}"
    assert page.get_attribute("#editor", "data-ready") == "1", page.inner_text("#save-status")
    assert not page.is_visible("#table-h") and page.is_visible("#grid-Measure .tabulator-cell")
    assert page.get_attribute("#grid-Measure", "aria-label") == "Measure table"
    page.focus("#help")  # the help line just before the grid
    page.keyboard.press("Tab")
    first = page.evaluate("document.activeElement.className")
    assert "tabulator" in first, first
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowRight")
    cell = page.evaluate(
        "[document.activeElement.classList.contains('tabulator-cell'), document.activeElement.getAttribute('tabulator-field')]"
    )
    assert cell[0] and cell[1], cell
    assert cell[1] in page.inner_text("#help")
    page.keyboard.press("Enter")
    page.wait_for_selector("#grid-Measure .tabulator-cell.tabulator-editing input")
    page.add_script_tag(content=axe_source)
    page.evaluate("window.scrollTo(0, 0)")  # the sticky header covers what the focus scrolled past; axe would call it obscured
    editing = _run_axe(page)
    assert not editing, f"grid with a cell being edited ({scheme}): " + json.dumps(editing, indent=1)
    page.keyboard.type("7")
    page.keyboard.press("Enter")
    page.wait_for_selector("#save-status.ok:has-text('Saved ')", timeout=10000)
    page.keyboard.press("Tab")
    assert not page.evaluate("document.getElementById('grid-Measure').contains(document.activeElement)")
    page.focus("#tab-Measure")
    page.keyboard.press("ArrowRight")
    assert page.evaluate("document.activeElement.id") == "tab-ProgramCost"
    assert page.get_attribute("#tab-ProgramCost", "aria-selected") == "true" and page.is_visible("#grid-ProgramCost")
    found = _violations(page, axe_source)
    context.close()
    assert not found, f"grid ({scheme}): " + json.dumps(found, indent=1)


def _charted_run(scene):
    """A finished run whose kept measure-level table has a real measure (tests/data/walkthrough_measures.json), so the walkthrough draws
    its charts. The walkthrough reads measures with the ReCET engine, so this needs it (the accessibility job runs without it)."""
    from cedars.modules.calculations import results as results_mod

    if results_mod.engine() is None:
        pytest.skip("the walkthrough reads a run's measures with the ReCET engine")
    import pyarrow as pa
    import pyarrow.parquet as pq

    from cedars.modules.calculations import walkthrough as walk
    from cedars.modules.calculations.models import EngineRelease

    job = Path(settings.CEDARS_STORAGE["root"]).parent / "job.zip"
    req = calculations.RunRequest(
        name="Charted run", release=EngineRelease.objects.get(release="0.1.78"), calculation="recet", acc_version="2024"
    )
    run = calculations.create_run(scene["analyst"], scene["pge"], req, job)
    calculations.mark_started(run, worker="scene")
    out = run.storage_prefix + "out/"
    storage.store("results").put_bytes(out + "measure_level_run.csv.zip", b"PK")
    write_results(storage.store("results").path(out), 1.0)
    rows = json.loads((Path(__file__).parent.parent / "data" / "walkthrough_measures.json").read_text())
    storage.store("results").put_bytes(
        out + "run_settings.json",
        json.dumps({"inputs": {"first_year": 2028}, "acc": {"settings_acc_version": 2024}, "config": {"market_effects": 0}}).encode(),
    )
    receipt = {
        "engine": {"release": "0.1.78", "commit": "91a88f5e43"},
        "cost_tests": ((run.spec or {}).get("context") or {}).get("cost_tests") or {},
    }
    calculations.finish(run, exit_code=0, receipt=receipt)
    run.refresh_from_db()
    key = walk._measure_key(run, "")
    pq.write_table(pa.Table.from_pylist(rows), storage.store("results").path(key))
    return run


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_walkthrough_chart_tooltips_by_keyboard_and_pointer(browser, axe_source, site, scene, scheme):
    """A walkthrough chart (calculations/walkthrough.js) is one tab stop: with the focus on it the arrow keys move from year to year, each
    year's values show beside its band and are spoken through the page's one live region, Home and End jump, Escape hides them. The
    pointer shows the year under it, and the values stay while the pointer rests on them. axe finds nothing with a tooltip shown."""
    run = _charted_run(scene)
    context, page = _open(
        browser,
        site,
        scene,
        f"/calculations/runs/{run.pk}/walkthrough/?measure=W1&step=life",
        "analyst",
        color_scheme=scheme,
        bypass_csp=True,
    )
    page.add_script_tag(content=axe_source)
    plot = page.locator(".walk-chart-plot[data-slots]").first
    fig = page.locator(".walk-chart").first
    n = int(plot.get_attribute("data-slots"))
    assert n > 1 and fig.locator(".walk-chart-hint").is_visible()
    assert plot.get_attribute("aria-describedby") == fig.locator(".walk-chart-hint").get_attribute("id")
    assert fig.locator("rect.hit title").count() == 0  # no second, native tooltip
    tip = fig.locator(".walk-tip")
    plot.focus()
    assert tip.is_visible() and tip.inner_text().startswith("Year 1 (starts ")
    page.keyboard.press("ArrowRight")
    assert tip.inner_text().startswith("Year 2 (starts ")
    page.wait_for_function("document.getElementById('announcer').textContent.startsWith('Year 2 (starts ')")
    assert fig.locator("rect.band.on").get_attribute("data-i") == "1"
    found = _run_axe(page)
    assert not found, f"walkthrough tooltip ({scheme}): " + json.dumps(found, indent=1)
    page.keyboard.press("End")
    assert tip.inner_text().startswith(f"Year {n} (starts ") and "Running total" in tip.inner_text()
    page.keyboard.press("Home")
    assert tip.inner_text().startswith("Year 1 (starts ")
    page.keyboard.press("Escape")
    assert tip.is_hidden() and page.evaluate("document.activeElement.classList.contains('walk-chart-plot')")
    page.evaluate("document.activeElement.blur()")
    third = fig.locator("rect.hit").nth(2)
    third.hover()
    assert tip.is_visible() and tip.inner_text().startswith("Year 3 (starts ")
    box = tip.bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.wait_for_timeout(400)
    assert tip.is_visible() and tip.inner_text().startswith("Year 3 (starts ")  # hoverable
    page.mouse.move(0, 0)
    page.wait_for_timeout(400)
    assert tip.is_hidden()
    context.close()


def _first_set_up_session(site):
    """A new account that has just added its first second factor (UI review 3, U6): an authenticator app and recovery codes, and the
    session's note of where its sign-in was heading."""
    from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
    from allauth.mfa.totp.internal.auth import TOTP, generate_totp_secret

    from cedars.services.accounts.models import User
    from cedars.services.accounts.signals import FIRST_SET_UP

    user, _ = User.objects.get_or_create(email="first-set-up@example.org")
    if not user.authenticator_set.exists():
        TOTP.activate(user, generate_totp_secret())
        RecoveryCodes.activate(user)
    return _fresh_session(user, site, mfa=True, extra={FIRST_SET_UP: {"next": "/calculations/"}})


def _fresh_session(user, site, mfa: bool, extra=None):
    """A session signed in moments ago (allauth asks for a recent sign-in before the second-factor pages), with a second factor or not."""
    import time

    now = time.time()
    cookie = _session_cookie(user, "mfa" if mfa else "password", site)
    s = SessionStore(session_key=cookie["value"])
    s["account_authentication_methods"] = [{"method": "password", "at": now, "reauthenticated": True}] + (
        [{"method": "mfa", "at": now}] if mfa else []
    )
    for k, v in (extra or {}).items():
        s[k] = v
    s.save()
    return cookie


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_first_recovery_codes_page(browser, axe_source, site, scene, scheme):
    """The recovery codes page right after the first second factor: the steps, the codes, Download, Print (shown by the script) and
    Continue; axe finds nothing in either scheme, and it reflows at 320 px."""
    cookie = _first_set_up_session(site)
    context = browser.new_context(color_scheme=scheme, bypass_csp=True)
    context.add_cookies([cookie])
    page = context.new_page()
    assert page.goto(site.url + "/accounts/2fa/recovery-codes/").status == 200
    assert page.locator("nav.set-up-steps li[aria-current=step]").count() == 1
    assert page.locator(".recovery-codes li").count() == 10
    assert page.get_by_role("button", name="Print the codes").is_visible()
    assert page.get_by_role("link", name="Continue to Ask for access").is_visible()
    found = _violations(page, axe_source)
    page.set_viewport_size({"width": 320, "height": 640})
    overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
    context.close()
    assert not found, json.dumps(found, indent=1)
    assert overflow <= 0


def test_the_set_up_page_sizes_the_code_field_and_shows_the_whole_key(browser, site, scene):
    from cedars.services.accounts.models import User

    user, _ = User.objects.get_or_create(email="setting-up@example.org")
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    context.add_cookies([_fresh_session(user, site, mfa=False)])
    page = context.new_page()
    assert page.goto(site.url + "/accounts/2fa/totp/activate/?next=/claims/").status == 200
    code = page.locator("#id_code").bounding_box()
    key = page.evaluate("(() => { const k = document.getElementById('authenticator_secret'); return [k.scrollWidth, k.clientWidth]; })()")
    steps = page.locator("nav.set-up-steps li[aria-current=step]").inner_text()
    context.close()
    assert code["width"] < 200, f"the six-digit field is {code['width']} px wide"
    assert key[0] <= key[1], "the key is clipped"
    assert "Set up your second factor" in steps


def test_notification_settings_set_a_whole_group_by_keyboard(browser, site, scene):
    """Notification settings (UI review 3, U15): choosing a value for a whole group ticks it on every row of the group and is announced;
    changing a row puts the group choice back; the Save bar stays in view; nothing is wider than a phone."""
    context, page = _open(browser, site, scene, "/notifications/settings/", "pge_admin", viewport={"width": 1280, "height": 800})
    group = page.locator("#eg1-all")
    group.focus()
    group.select_option("email")
    rows = page.locator("#eg1 tbody tr")
    checked = page.locator("#eg1 input[type=radio][value=email]:checked")
    assert checked.count() == rows.count() > 1
    page.wait_for_selector("#announcer:has-text('events set to')", state="attached")
    page.locator("#eg1 tbody tr").first.locator("input[value=off]").check()
    assert group.input_value() == ""
    bar = page.locator(".save-bar").bounding_box()
    assert bar["y"] + bar["height"] <= 800 + 1, "the Save bar is not in view"
    page.set_viewport_size({"width": 320, "height": 640})
    wide = page.evaluate("document.documentElement.scrollWidth")
    context.close()
    assert wide <= 320, f"the page is {wide} px wide at 320 px"

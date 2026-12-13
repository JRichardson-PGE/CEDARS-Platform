"""Retail rate sets per ACC (refdata/rates.py): each utility keeps one set per ACC, uploads drafts and publishes them; the engine's own
rates are version 1; a run gets the versions in force as the engine's rates file."""

import io
from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, InternalError, ProgrammingError, transaction
from django.test import Client
from django.utils import timezone

from cedars.services.accounts import permissions as perms
from cedars.services.accounts import service as access
from cedars.services.accounts.service import AccessDenied
from cedars.services.audit.models import AuditEvent
from cedars.services.refdata import rates
from cedars.services.refdata.models import RateSetVersion

from .conftest import page_only, sign_in

pytestmark = pytest.mark.django_db
ACC = 2026


@pytest.fixture
def utilities(cpuc_admin, pge):
    for code, name in (("SCE", "Southern California Edison"), ("SCG", "Southern California Gas")):
        access.create_organisation(cpuc_admin, code=code, name=name, kind="pa", pa_type="IOU")
    return {o.code: o for o in rates.utilities()}


@pytest.fixture
def v1(utilities):
    return {(v.rate_set.organization.code): v for v in rates.load_engine_rates([ACC])}


@pytest.fixture
def keeper(make_user, cpuc_admin, pge):
    u = make_user("rates@pge.example.org", "Rae Rates")
    access.grant(cpuc_admin, u, pge, perms.RATES_MANAGE, reason="keeps the rates")
    access.grant(cpuc_admin, u, pge, perms.RATES_PUBLISH, reason="publishes the rates")
    access.grant(cpuc_admin, u, pge, "calculations.submit", reason="starts runs")
    return u


@pytest.fixture
def analyst(make_user, cpuc_admin, pge, keeper):
    u = make_user("analyst@pge.example.org", "Ana Lyst")
    access.grant(cpuc_admin, u, pge, "calculations.submit", reason="starts runs")
    return u


def _book(version, change=None, drop=None) -> bytes:
    """The version's workbook, with every electric rate times `change` and the sheets in `drop` left out."""
    import pandas as pd  # with the engine (the accessibility job collects this file without it)

    data = rates.workbook(version)
    sheets = pd.read_excel(io.BytesIO(data), sheet_name=None)
    if change:
        sheets["ElectricRates"]["RateE"] *= change
    buf = io.BytesIO()
    with pd.ExcelWriter(buf) as xw:
        for name, df in sheets.items():
            if name not in (drop or ()):
                df.to_excel(xw, sheet_name=name, index=False)
    return buf.getvalue()


def test_version_1_is_the_engines_own_rates_and_the_other_fuel_is_not_kept(v1):
    assert set(v1) == {"PGE", "SCE", "SCG"}
    assert all(v.status == "published" and v.number == 1 and v.created_by is None for v in v1.values())
    assert set(v1["PGE"].tables) == {"electric_rates", "gas_rates", "electric_mapping", "gas_mapping"}
    assert "gas_rates" not in v1["SCE"].tables and "electric_rates" not in v1["SCG"].tables
    s = v1["PGE"].summary["electric_rates"]
    assert s["first"] == 2026 and s["last"] >= 2076  # CET Version 2028's rates, published with the 2026 ACC
    assert "CET Version 2028" in v1["PGE"].reason
    assert rates.load_engine_rates([ACC]) == []  # a set with a version is left alone
    assert rates.in_force(v1["PGE"].rate_set.organization, ACC) == v1["PGE"]


def test_the_rates_permissions_are_only_for_the_utilities(cpuc_admin, make_user):
    bayren = access.create_organisation(cpuc_admin, code="BAYREN", name="Bay Area REN", kind="pa", pa_type="REN")
    u = make_user("someone@bayren.example.org")
    ok, why = access.can_grant(cpuc_admin, u, bayren, perms.RATES_MANAGE)
    assert not ok and "PGE" in why
    assert perms.label(perms.RATES_PUBLISH) == "Retail rates: publish"


def test_an_upload_is_a_draft_checked_then_published_in_force(v1, keeper, pge):
    pge_v1 = v1["PGE"]
    data = _book(pge_v1, change=1.25, drop=("GasRates", "GasMapping"))
    d = rates.upload(keeper, pge, ACC, data, "pge.xlsx", reason="new tariffs")
    assert (d.number, d.status) == (2, "draft")
    assert d.tables["gas_rates"] == pge_v1.tables["gas_rates"]  # kept from the version in force
    found = {c["name"]: c["result"] for c in d.checks}
    assert found["Large change in the electric rates"] == "warning" and found["Every year of the electric rates"] == "passed"
    assert rates.in_force(pge, ACC) == pge_v1
    changes = rates.compare(d, rates.previous(d))
    assert changes and all(abs(c["change"] - 0.25) < 1e-6 for c in changes if c["fuel"] == "Electric")
    rates.publish(keeper, d)
    assert rates.in_force(pge, ACC).pk == d.pk
    assert AuditEvent.objects.filter(action__in=["rates.uploaded", "rates.published"], object_id=str(d.pk)).count() == 2


def test_a_later_in_force_day_keeps_the_version_in_force_until_then(v1, keeper, pge):
    later = timezone.localdate() + timedelta(days=30)
    d = rates.upload(keeper, pge, ACC, _book(v1["PGE"], change=1.01), "pge.xlsx", reason="next year", in_force_from=later)
    rates.publish(keeper, d)
    assert rates.in_force(pge, ACC) == v1["PGE"]
    assert rates.in_force(pge, ACC, later).pk == d.pk
    assert rates.in_force(pge, ACC, include_future=True).pk == d.pk


def test_checks_stop_another_utility_a_fuel_not_kept_and_year_gaps(v1, utilities, cpuc_admin, pge, keeper):
    import pandas as pd

    with pytest.raises(rates.RateError):  # PG&E's rows uploaded as SCE's
        rates.upload(None, utilities["SCE"], ACC, rates.workbook(v1["PGE"]), "x.xlsx", reason="wrong file")
    sheets = pd.read_excel(io.BytesIO(rates.workbook(v1["PGE"])), sheet_name=None)
    e = sheets["ElectricRates"]
    sheets["ElectricRates"] = e[e["Year"] != 2030]
    buf = io.BytesIO()
    with pd.ExcelWriter(buf) as xw:
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name, index=False)
    with pytest.raises(rates.RateError) as err:
        rates.upload(keeper, pge, ACC, buf.getvalue(), "gap.xlsx", reason="gap")
    assert any(c["result"] == "stops" and "Every year" in c["name"] for c in err.value.checks)
    with pytest.raises(AccessDenied):
        rates.upload(keeper, utilities["SCE"], ACC, rates.workbook(v1["SCE"]), "sce.xlsx", reason="not theirs")


def test_a_published_version_never_changes_and_a_withdrawal_brings_the_one_before_back(v1, keeper, pge, cpuc_admin):
    d = rates.publish(keeper, rates.upload(keeper, pge, ACC, _book(v1["PGE"], change=1.1), "pge.xlsx", reason="r"))
    with pytest.raises((IntegrityError, InternalError, ProgrammingError)), transaction.atomic():
        RateSetVersion.objects.filter(pk=d.pk).update(tables={})
    with pytest.raises((IntegrityError, InternalError, ProgrammingError)), transaction.atomic():
        RateSetVersion.objects.filter(pk=d.pk).delete()
    with pytest.raises(AccessDenied):
        rates.withdraw(keeper, d, "mistake")
    rates.withdraw(cpuc_admin, d, "published by mistake")
    assert rates.in_force(pge, ACC) == v1["PGE"]


def test_a_draft_is_discarded_with_a_reason(v1, keeper, pge):
    d = rates.upload(keeper, pge, ACC, _book(v1["PGE"], change=1.1), "pge.xlsx", reason="r")
    with pytest.raises(AccessDenied):
        rates.discard(keeper, d, "")
    rates.discard(keeper, d, "wrong year")
    assert not RateSetVersion.objects.filter(pk=d.pk).exists()
    assert AuditEvent.objects.filter(action="rates.discarded").exists()


def test_a_run_gets_the_versions_in_force_or_its_own_draft_as_the_engines_rates_file(v1, keeper, pge, tmp_path):
    from recet import overrides

    d = rates.upload(keeper, pge, ACC, _book(v1["PGE"], change=1.1), "pge.xlsx", reason="r")
    chosen = rates.for_run([ACC])
    assert chosen[(ACC, "PGE")] == v1["PGE"] and set(chosen) == {(ACC, "PGE"), (ACC, "SCE"), (ACC, "SCG")}
    assert rates.for_run([ACC], organisation=pge, drafts=True)[(ACC, "PGE")] == d
    f = tmp_path / "rates.xlsx"
    f.write_bytes(rates.run_file(chosen))
    tables, _notes = overrides.load_rates(f)
    elec = tables["electric_rates"]
    assert set(elec["PA"]) == {"PGE", "SCE"} and len(elec) == len(v1["PGE"].tables["electric_rates"]["rows"]) + len(
        v1["SCE"].tables["electric_rates"]["rows"]
    )
    assert [p["version"] for p in rates.pin(chosen)] == [1, 1, 1]


def test_the_pages(v1, keeper, pge, client, make_user):
    d = rates.upload(keeper, pge, ACC, _book(v1["PGE"], change=1.1), "pge.xlsx", reason="r")
    other = make_user("reader@example.org")
    sign_in(client, other)
    page = page_only(client.get("/reference-data/rates/").content.decode())
    assert "Version 1 in force" in page and "Draft version 2" not in page
    page = page_only(client.get(f"/reference-data/rates/PGE/{ACC}/").content.decode())
    assert "Version 1" in page and "Draft version" not in page and "Upload a new version" not in page
    assert client.get(f"/reference-data/rates/PGE/{ACC}/upload/").status_code == 404
    assert client.get(f"/reference-data/rates/PGE/{ACC}/v2.xlsx").status_code == 404
    assert client.get(f"/reference-data/rates/PGE/{ACC}/v1.xlsx").status_code == 200
    assert client.get("/reference-data/rates/BAYREN/2026/").status_code == 404

    c = Client()
    sign_in(c, keeper)
    assert "Draft version 2" in c.get("/reference-data/rates/").content.decode()
    page = c.get(f"/reference-data/rates/PGE/{ACC}/").content.decode()
    assert "Publish version 2" in page and "How version 2 differs from version 1" in page
    assert c.get(f"/reference-data/rates/PGE/{ACC}/template.xlsx").status_code == 200
    r = c.post(f"/reference-data/rates/PGE/{ACC}/", {"version": d.pk, "action": "publish"})
    assert r.status_code == 302 and rates.in_force(pge, ACC).pk == d.pk
    up = SimpleUploadedFile("pge.xlsx", _book(d, change=1.02))
    r = c.post(f"/reference-data/rates/PGE/{ACC}/upload/", {"file": up, "reason": "small change"})
    assert r.status_code == 302 and rates.set_for(pge, ACC).versions.filter(number=3, status="draft").exists()
    bad = SimpleUploadedFile("bad.csv", b"nothing,here\n1,2\n")
    page = c.post(f"/reference-data/rates/PGE/{ACC}/upload/", {"file": bad, "reason": "bad"}).content.decode()
    assert "Save as a draft" in page and not rates.set_for(pge, ACC).versions.filter(number=4).exists()


# --- runs


@pytest.fixture
def release_114(cpuc_admin):
    from cedars.modules.calculations import service

    return service.add_release(
        cpuc_admin, release="0.1.114", calculations=["recet", "cet-25.1"], accs={"recet": ["2026"], "cet-25.1": ["2026"]}
    )


def _request(release, **kw):
    from cedars.modules.calculations import service

    kw.setdefault("name", "rates run")
    kw.setdefault("calculation", "recet")
    kw.setdefault("acc_version", "2026")
    return service.RunRequest(release=release, **kw)


def test_a_run_is_priced_on_the_published_rates_and_records_them(v1, keeper, pge, release_114, tmp_path):
    from cedars.modules.calculations import service

    from .test_calculations import job_zip

    run = service.create_run(keeper, pge, _request(release_114), job_zip(tmp_path))
    assert "rates" in run.inputs and run.spec["inputs"]["rates"]["sha256"] == run.inputs["rates"]["sha256"]
    assert [(r["utility"], r["version"], r["status"]) for r in run.retail_rates] == [
        ("PGE", 1, "published"),
        ("SCE", 1, "published"),
        ("SCG", 1, "published"),
    ]
    replica = service.create_run(keeper, pge, _request(release_114, calculation="cet-25.1", name="replica"), job_zip(tmp_path))
    assert "rates" not in replica.inputs and replica.retail_rates == []


def test_an_analysis_run_may_use_its_own_utilitys_draft(v1, keeper, pge, release_114, tmp_path, analyst):
    from cedars.modules.calculations import service

    from .test_calculations import job_zip

    with pytest.raises(AccessDenied, match="no draft"):
        service.create_run(keeper, pge, _request(release_114, rates_draft=True), job_zip(tmp_path))
    d = rates.upload(keeper, pge, ACC, _book(v1["PGE"], change=1.1), "pge.xlsx", reason="r")
    run = service.create_run(keeper, pge, _request(release_114, rates_draft=True), job_zip(tmp_path))
    assert {r["utility"]: (r["version"], r["status"]) for r in run.retail_rates}["PGE"] == (d.number, "draft")
    with pytest.raises(AccessDenied, match="analysis runs only"):
        service.create_run(
            keeper, pge, _request(release_114, rates_draft=True, settings={"filing_validation": "claims"}), job_zip(tmp_path)
        )
    with pytest.raises(AccessDenied, match="keep its retail rates"):
        service.create_run(analyst, pge, _request(release_114, rates_draft=True), job_zip(tmp_path))


def test_new_run_offers_the_draft_rates_only_to_their_keepers_while_there_is_a_draft(v1, keeper, pge, release_114, analyst):
    c = Client()
    sign_in(c, keeper)
    page = page_only(c.get("/calculations/new/?mode=advanced").content.decode())
    assert "Retail rates" in page and "Each utility&#x27;s published rates" in page and "id_rates_draft" not in page
    rates.upload(keeper, pge, ACC, _book(v1["PGE"], change=1.1), "pge.xlsx", reason="r")
    assert "id_rates_draft" in c.get("/calculations/new/?mode=advanced").content.decode()
    sign_in(c, analyst)
    assert "id_rates_draft" not in c.get("/calculations/new/?mode=advanced").content.decode()

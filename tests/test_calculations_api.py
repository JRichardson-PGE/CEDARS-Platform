import json

import pytest
from django.test import Client

from cedars.modules.calculations import dispatch, output_templates
from cedars.modules.calculations.models import Run
from cedars.services.accounts import service as access
from cedars.services.accounts import tokens
from cedars.services.audit.models import AuditEvent
from cedars.services.dictionary import service as dictionary
from cedars.services.registry import service as registry

from .test_calculations import DATA, analyst, job_zip, release, worker  # noqa: F401 - fixtures
from .test_output_templates import CATALOG

pytestmark = pytest.mark.django_db


def bearer(key):
    return {"HTTP_AUTHORIZATION": f"Bearer {key}"}


@pytest.fixture
def key(analyst, pge):  # noqa: F811
    return tokens.create_token(analyst, pge, name="claims system", scopes=["calculations"], days=30)[1]


def start(key, tmp_path, **fields):
    fields.setdefault("name", "2028 claims")
    fields.setdefault("acc_version", "2024")
    with open(job_zip(tmp_path), "rb") as f:
        return Client().post("/api/v1/calculations/runs", {"job": f, **fields}, **bearer(key))


def test_start_follow_and_download_a_run(key, release, worker, tmp_path, analyst, pge):  # noqa: F811
    r = start(key, tmp_path)
    assert r.status_code == 201, r.content
    body = r.json()
    # every run started here is the caller's own (Jake, 2026-12-12), whatever organization the token acts for
    assert body["status"] == "queued" and body["organisation"] is None and body["owner"] == "analyst@pge.example.org"
    assert body["engine"] == {"release": "0.1.78", "calculation": "recet"} and body["acc"] == "2024" and body["measures"] == 3
    assert body["queue_position"] == 1 and body["estimate"]["done_in"] > 0 and body["files"] == []
    assert r["Location"] == body["url"]
    run = Run.objects.get()
    assert run.settings == {"include_societal": True, "emissions": True}
    e = AuditEvent.objects.get(action="calculation_run.queued")
    assert e.assurance == "token" and e.actor == analyst and e.organisation == pge  # the organization the token acts for

    dispatch.run_local(dispatch.claim_next("test"), poll=0.05)
    body = Client().get(f"/api/v1/calculations/runs/{run.pk}", **bearer(key)).json()
    assert body["status"] == "succeeded" and body["receipt"]["status"] == "succeeded"
    names = {f["name"]: f for f in body["files"]}
    assert "measure_level_run.csv" in names
    got = Client().get(names["measure_level_run.csv"]["url"], **bearer(key))
    assert got.status_code == 200 and b"CEInputID" in b"".join(got.streaming_content)
    assert Client().get(f"/api/v1/calculations/runs/{run.pk}/files/../job.json", **bearer(key)).status_code == 404

    listed = Client().get("/api/v1/calculations/runs?status=succeeded", **bearer(key)).json()
    assert listed["count"] == 1 and listed["runs"][0]["id"] == str(run.pk) and listed["next"] is None


def test_the_service_refuses_what_new_run_refuses(key, release, tmp_path):  # noqa: F811
    r = start(key, tmp_path, acc_version="2030")
    assert r.status_code == 400 and "no 2030 ACC" in r.json()["detail"]
    r = start(key, tmp_path, calculation="cet-25.1", allocate_statewide="true")
    assert r.status_code == 400 and "replica does not take statewide allocation" in r.json()["detail"]
    r = start(key, tmp_path, release="9.9.9")
    assert r.status_code == 400 and "No ReCET release 9.9.9" in r.json()["detail"]
    r = Client().post("/api/v1/calculations/runs", {"name": "x", "acc_version": "2024"}, **bearer(key))
    assert r.status_code == 400 and "job" in r.json()
    assert not Run.objects.exists()


def test_a_token_reaches_only_its_organisation_and_scopes(key, release, tmp_path, analyst, pge, pge_admin, make_user, cpuc_admin):  # noqa: F811
    assert start(key, tmp_path).status_code == 201
    pge_run = Run.objects.get()
    sce = access.create_organisation(cpuc_admin, code="SCE", name="Southern California Edison", kind="pa", pa_type="IOU")
    sce_admin, other = make_user("admin@sce.example.org"), make_user("analyst@sce.example.org")
    access.grant(cpuc_admin, sce_admin, sce, "org.admin", reason="first admin")
    access.grant(sce_admin, other, sce, "calculations.submit")
    sce_key = tokens.create_token(other, sce, name="sce", scopes=["calculations"], days=30)[1]
    assert Client().get(f"/api/v1/calculations/runs/{pge_run.pk}", **bearer(sce_key)).status_code == 404
    assert Client().get("/api/v1/calculations/runs", **bearer(sce_key)).json()["count"] == 0
    assert Client().post(f"/api/v1/calculations/runs/{pge_run.pk}/stop", **bearer(sce_key)).status_code == 404

    access.grant(pge_admin, analyst, pge, "claims.read")
    claims_key = tokens.create_token(analyst, pge, name="claims only", scopes=["claims"], days=30)[1]
    assert start(claims_key, tmp_path).status_code == 403
    assert Client().get("/api/v1/calculations/runs", **bearer(claims_key)).json()["count"] == 0
    assert Client().get("/api/v1/calculations/engines", **bearer(claims_key)).status_code == 403
    assert Client().get("/api/v1/calculations/runs").status_code in (401, 403)  # no credentials


def test_personal_runs(analyst, release, tmp_path, key):  # noqa: F811
    own = tokens.create_token(analyst, None, name="my scripts", scopes=["calculations"], days=30)[1]
    r = start(own, tmp_path)
    assert r.status_code == 201 and r.json()["organisation"] is None
    r = start(key, tmp_path, personal="true")
    assert r.status_code == 201 and r.json()["organisation"] is None
    r = start(key, tmp_path, personal="false")  # no longer used: accepted and ignored
    assert r.status_code == 201 and r.json()["organisation"] is None
    # an organization token also sees the caller's own runs
    assert Client().get("/api/v1/calculations/runs", **bearer(key)).json()["count"] == 3


def test_stop_a_queued_run(key, release, tmp_path):  # noqa: F811
    pk = start(key, tmp_path).json()["id"]
    r = Client().post(f"/api/v1/calculations/runs/{pk}/stop", {"reason": "wrong ACC"}, **bearer(key))
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert AuditEvent.objects.get(action="calculation_run.cancelled").reason == "wrong ACC"


def test_engines_and_schema(key, release):  # noqa: F811
    body = Client().get("/api/v1/calculations/engines", **bearer(key)).json()
    assert body["default"] == "0.1.78"
    calcs = {c["id"]: c for c in body["releases"][0]["calculations"]}
    assert calcs["cet-25.1"]["accs"] == ["2024", "2026"] and "allocate_statewide" in body["settings"]
    schema = Client().get("/api/v1/schema", HTTP_ACCEPT="application/vnd.oai.openapi+json").json()
    assert {"/api/v1/calculations/runs", "/api/v1/calculations/runs/{id}", "/api/v1/calculations/engines"} <= set(schema["paths"])


def test_statewide_run_names_its_allocation_version(key, release, tmp_path, cpuc_admin):  # noqa: F811
    content = (DATA / "statewide_factors_20260918.csv").read_bytes()
    version = registry.import_allocation_csv(cpuc_admin, content, label="2028 TUAL", purpose="filing")
    registry.confirm_allocation(cpuc_admin, version)
    r = start(key, tmp_path, allocate_statewide="true", allocation_version=version.pk)
    assert r.status_code == 201, r.content
    assert r.json()["allocation_version"] == str(version) and "sw_factors" in r.json()["inputs"]
    assert start(key, tmp_path, allocate_statewide="true", allocation_version=99999).json()["detail"] == "No allocation version 99999."


def test_a_run_names_its_output_template_or_columns(key, release, tmp_path, analyst, make_user):  # noqa: F811
    dictionary.load_catalog(None, json.loads(CATALOG.read_text(encoding="utf-8")))
    mine = output_templates.save(analyst, "Mine", ["CEInputID", "TRCRatio"])
    theirs = output_templates.save(make_user("someone@example.com"), "Theirs", ["CEInputID"])
    listed = Client().get("/api/v1/calculations/templates", **bearer(key)).json()
    assert [t["name"] for t in listed["templates"]] == ["Key results", "Participant costs", "Mine"] and listed["default"] is None
    assert listed["templates"][2] == {"id": mine.pk, "name": "Mine", "shared": False, "columns": ["CEInputID", "TRCRatio"]}

    assert start(key, tmp_path).status_code == 201
    assert "output_template" not in Run.objects.get().settings  # none named: every column
    r = start(key, tmp_path, output_template=mine.pk)
    assert r.status_code == 201, r.content
    assert r.json()["settings"]["output_template"] == ["CEInputID", "TRCRatio"] and r.json()["settings"]["output_template_name"] == "Mine"
    output_templates.set_default(analyst, mine)
    assert start(key, tmp_path, output_template="default").json()["settings"]["output_template_name"] == "Mine"
    r = start(key, tmp_path, output_columns="CEInputID, E3ClimateZone\nNetElecCO2")
    assert r.json()["settings"]["output_template"] == ["CEInputID", "AC_Climate_Zone", "FirstYearNetElecCO2"]  # canonical names

    for fields, message in (
        ({"output_template": theirs.pk}, f"No output template {theirs.pk}."),
        ({"output_template": "x"}, "No output template x."),
        ({"output_columns": "CEInputID, Nope"}, "Not measure-level columns: Nope."),
        ({"output_template": mine.pk, "output_columns": "CEInputID"}, "not both"),
    ):
        r = start(key, tmp_path, **fields)
        assert r.status_code == 400 and message in r.json()["detail"]
    assert Run.objects.count() == 4


def test_the_jobs_run_options_fill_in_what_the_call_leaves_out(key, release, tmp_path):  # noqa: F811
    options = "Setting,Value\nacc_version,2026\nportfolio_8760,yes\nprofile_years,2028-2030\nemissions,no\n"
    with open(job_zip(tmp_path, extra={"RunOptions.csv": options}), "rb") as f:
        r = Client().post("/api/v1/calculations/runs", {"job": f, "name": "options", "emissions": "true"}, **bearer(key))
    assert r.status_code == 201, r.content
    run = Run.objects.get()
    # an engine before 0.1.115 makes the 8,760 profile in kWh only (on/off); profile_years is retired and left alone
    assert run.acc_version == "2026" and run.settings["portfolio_8760"] is True and "profile_years" not in run.settings
    assert run.settings["emissions"] is True  # the call's own value wins
    assert "Settings from the job's RunOptions: acc_version, portfolio_8760." in run.spec["context"]["notes"]

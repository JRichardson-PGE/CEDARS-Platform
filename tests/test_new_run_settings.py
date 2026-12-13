"""New run's simplified settings (Jake, 2026-12-13): Output files beside the job file (the person's last choice, CSV past the Excel
limit), the Cost-test set and Statewide allocation as one dropdown each, a job's own CostTests.yaml chosen for it, and the societal
test and emissions always produced."""

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from cedars.modules.calculations import forms, service
from cedars.modules.calculations.models import Run
from cedars.services.registry import service as registry
from cedars.services.releases import limits

from .purpose_seed import example_purposes  # noqa: F401 - fixture
from .test_calculation_run_options import post_new, web  # noqa: F401 - fixtures
from .test_calculations import DATA, analyst, job_zip, release, request  # noqa: F401 - fixtures
from .test_cost_test_sets import registered, set_file

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("example_purposes")]


def made(r) -> Run:
    """The run a New run post made (runs have UUID keys, so the newest is found by the page it goes to)."""
    assert r.status_code == 302, r.content.decode()[:2000]
    return Run.objects.get(pk=r.url.rstrip("/").rsplit("/", 1)[1])


def with_yaml(tmp_path, **kw):
    path = job_zip(tmp_path, extra={"CostTests.yaml": set_file(sid="EE-2026", tests=("TRC", "RIM"))}, name="yaml.zip", **kw)
    return SimpleUploadedFile("yaml.zip", path.read_bytes(), content_type="application/zip")


def test_excel_past_the_limit_is_written_as_csv_and_the_run_says_why(analyst, pge, release, tmp_path, settings):  # noqa: F811
    settings.CALCULATIONS_EXCEL_MAX_MEASURES = 2
    assert limits.value("excel_measures") == 2 and dict(service.output_formats())["xlsx"] == "Excel (up to 2 measures)"
    small = service.create_run(analyst, pge, request(release, output_format="xlsx"), job_zip(tmp_path, rows=2, name="small.zip"))
    assert small.output_format == "xlsx" and not small.spec["context"].get("notes")
    big = service.create_run(analyst, pge, request(release, output_format="xlsx"), job_zip(tmp_path, rows=3))
    assert big.output_format == "csv.zip"
    assert any("3 measures, more than the 2" in n for n in big.spec["context"]["notes"])


def test_output_files_start_as_the_last_runs_choice(web, tmp_path, release):  # noqa: F811
    page = web.get("/calculations/new/").content.decode()
    assert 'id="output-format-note"' in page and "Your last run" not in page
    assert post_new(web, tmp_path, output_format="xlsx").status_code == 302
    form = web.get("/calculations/new/").context["form"]
    assert form["output_format"].value() == "xlsx"


def test_societal_and_emissions_are_always_produced(web, tmp_path, release):  # noqa: F811
    assert post_new(web, tmp_path, include_societal="", emissions="").status_code == 302
    run = Run.objects.get()
    assert run.settings["include_societal"] is True and run.settings["emissions"] is True


def test_statewide_allocation_is_one_dropdown(web, tmp_path, release, cpuc_admin):  # noqa: F811
    page = web.get("/calculations/new/").content.decode()
    assert "Don&#x27;t Allocate to the IOUs" in page or "Don't Allocate to the IOUs" in page
    version = registry.import_allocation_csv(
        cpuc_admin, (DATA / "statewide_factors_20260918.csv").read_bytes(), label="2028 TUAL", purpose="filing"
    )
    registry.confirm_allocation(cpuc_admin, version)
    assert "Allocate using 2028 TUAL" in web.get("/calculations/new/").content.decode()
    assert post_new(web, tmp_path, statewide="").status_code == 302
    assert not Run.objects.get().settings.get("allocate_statewide")
    run = made(post_new(web, tmp_path, statewide=str(version.pk)))
    assert run.settings["allocate_statewide"] is True and run.allocation_version == version
    assert made(post_new(web, tmp_path, statewide=forms.MOST_RECENT)).allocation_version == version


def test_cost_test_sets_are_one_grouped_dropdown(web, tmp_path, release, cpuc_admin):  # noqa: F811
    published = registered(cpuc_admin)
    draft = registered(cpuc_admin, publish=False, sid="EE-2028", version="2028-draft")
    form = web.get("/calculations/new/").context["form"]
    groups = {c[0]: c[1] for c in form.fields["cost_test"].choices if isinstance(c[1], list)}
    assert [v for v, _ in groups["Published"]] == [f"pack:{published.pk}"]
    assert [v for v, _ in groups["Drafts (analysis only)"]] == [f"pack:{draft.pk}"]
    words = form.purposes_json()["cost_tests"]
    assert words[f"pack:{published.pk}"] == {"tests": "PAC, TRC (headline)", "analysis": False}
    assert words[f"pack:{draft.pk}"]["analysis"] and words[forms.JOB_SET]["analysis"]
    r = post_new(web, tmp_path, cost_test=f"pack:{published.pk}")
    assert r.status_code == 302, r.content.decode()[:2000]
    assert Run.objects.get().cost_tests["pack"] == published.pk
    # the job's own set, chosen when the job has none, is refused
    r = post_new(web, tmp_path, cost_test=forms.JOB_SET)
    assert r.status_code == 200 and "The job has no CostTests.yaml" in r.content.decode()


def test_a_jobs_own_cost_test_set_is_chosen_for_it(web, tmp_path, release, cpuc_admin):  # noqa: F811
    r = post_new(web, tmp_path, job=with_yaml(tmp_path), filing_validation="claims", filing_year="2028")
    assert r.status_code == 302, r.content.decode()[:2000]
    run = Run.objects.get()
    assert "cost_tests" in run.inputs and not run.settings.get("filing_validation")
    # another set chosen over it: the job's file is left out, and the run's page says so
    published = registered(cpuc_admin)
    run = made(post_new(web, tmp_path, job=with_yaml(tmp_path), cost_test=f"pack:{published.pk}"))
    assert run.cost_tests["pack"] == published.pk
    assert any("CostTests.yaml was not used" in n for n in run.spec["context"]["notes"])


def test_the_excel_limit_is_listed_with_the_other_limits():
    assert "excel_measures" in {lim.key for _, group in limits.groups() for lim in group}

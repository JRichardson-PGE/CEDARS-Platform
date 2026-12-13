"""New run's engine options (ReCET UI parity PR 2): an ACC comparison, the First Year, market effects, ACC components, the combined
8,760 electric and monthly gas profiles (Jake, 2026-12-13: each a choice of none, kWh or therms, or with avoided costs; every year), the
"Which ACC applies" table, and the ACC tabs a comparison run gets on Results. Priced for, Exclude_From_CE in the summary and the
profile's years are retired (2026-12-13)."""

from datetime import date

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from cedars.modules.calculations import dispatch, forms, purposes, service, views
from cedars.modules.calculations.models import NewRunMode, Run
from cedars.services.accounts.service import AccessDenied
from cedars.services.refdata import service as refdata

from .conftest import sign_in
from .purpose_seed import example_purposes  # noqa: F401 - fixture
from .test_calculations import analyst, job_zip, release, request, worker  # noqa: F401 - fixtures
from .test_calculations_api import bearer, key  # noqa: F401 - fixtures

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("example_purposes")]


@pytest.fixture
def web(analyst):  # noqa: F811
    c = Client()
    sign_in(c, analyst)
    return c


def post_new(web, tmp_path, **fields):
    data = {
        "name": "options",
        "job": SimpleUploadedFile("job.zip", job_zip(tmp_path).read_bytes(), content_type="application/zip"),
        "engine": "0.1.78|recet",
        "acc_version": "2024",
        "market_effects": "0",
        "output_format": "csv.zip",
        **fields,
    }
    return web.post("/calculations/new/", data)


def test_new_run_sends_the_engine_options(web, tmp_path, release):  # noqa: F811
    page = web.get("/calculations/new/").content.decode()
    for label in (
        "Compare with another ACC",
        "First Year (optional)",
        "Market effects",
        "Price each ACC component separately",
        "Combined 8,760 electric profile",
        "Combined monthly gas profile",
        "Create Portfolio 8,760 Electric Impact Profile for kWh and Avoided Costs for All years",
        "Create Portfolio Monthly Gas Impact Profile for Therms for All years",
    ):
        assert label in page
    for gone in ("Leave Exclude_From_CE programs out", "Priced for", 'name="profile_years"'):
        assert gone not in page
    r = post_new(
        web,
        tmp_path,
        compare_with="2026",
        base_year="2028",
        market_effects="0.05",
        components="on",
        portfolio_8760="kwh",
    )
    assert r.status_code == 302, r.content.decode()[:2000]
    run = Run.objects.get()
    want = {
        "compare_with": "2026",
        "base_year": 2028,
        "market_effects": 0.05,
        "components": True,
        "portfolio_8760": True,  # ReCET 0.1.78 makes the kWh profile only: on or off
    }
    assert {k: run.settings.get(k) for k in want} == want
    assert {k: run.spec["settings"].get(k) for k in want} == want
    shown = dict(views.settings_view(run.settings))
    assert "5%" in shown.values() and "2026 ACC" in shown.values() and shown["Combined 8,760 electric profile"] == "kWh"


def test_the_engines_defaults_are_not_sent(web, tmp_path, release):  # noqa: F811
    assert post_new(web, tmp_path).status_code == 302
    st = Run.objects.get().settings
    for k in ("compare_with", "base_year", "market_effects", "components", "portfolio_8760", "portfolio_gas_monthly"):
        assert k not in st


def test_new_run_refuses_options_that_do_not_fit(web, tmp_path, release):  # noqa: F811
    html = post_new(web, tmp_path, compare_with="2024").content.decode()
    assert "Choose an ACC other than the run&#x27;s own" in html
    html = post_new(web, tmp_path, portfolio_8760="costs").content.decode()
    assert "ReCET 0.1.78 makes the combined 8,760 profile in kWh only; choose ReCET 0.1.115 or later" in html
    html = post_new(web, tmp_path, portfolio_gas_monthly="therms").content.decode()
    assert "ReCET 0.1.78 does not take combined monthly gas profile; choose ReCET 0.1.115 or later." in html
    html = post_new(web, tmp_path, portfolio_8760="hourly").content.decode()
    assert "Select a valid choice" in html
    assert not Run.objects.exists()


def test_the_service_checks_the_options(tmp_path, analyst, pge, release):  # noqa: F811
    with pytest.raises(AccessDenied, match="names the run's own ACC"):
        service.create_run(analyst, pge, request(release, settings={"compare_with": "2024"}), job_zip(tmp_path))
    with pytest.raises(AccessDenied, match="no 2030 ACC to compare with"):
        service.create_run(analyst, pge, request(release, settings={"compare_with": "2030"}), job_zip(tmp_path))
    with pytest.raises(AccessDenied, match="0% or 5%"):
        service.create_run(analyst, pge, request(release, settings={"market_effects": 0.1}), job_zip(tmp_path))
    with pytest.raises(AccessDenied, match="Combined monthly gas profile is therms or costs"):
        service.create_run(analyst, pge, request(release, settings={"portfolio_gas_monthly": "kwh"}), job_zip(tmp_path))
    # retired settings are accepted and dropped (one release): Priced for, the summary's Exclude_From_CE, the profile's years
    retired = {"acc_purpose": "claims", "apply_exclude_from_ce": True, "profile_years": [2028]}
    run = service.create_run(analyst, pge, request(release, name="retired", settings=retired), job_zip(tmp_path))
    assert not set(retired) & set(run.settings) and not set(retired) & set(run.spec["settings"])
    for refused in ({"compare_with": "2026"}, {"components": True}, {"portfolio_8760": True}, {"portfolio_gas_monthly": "therms"}):
        with pytest.raises(AccessDenied, match="A CET replica does not take"):
            service.create_run(analyst, pge, request(release, calculation="cet-25.1", settings=refused), job_zip(tmp_path))


def test_the_compared_accs_pack_is_pinned(tmp_path, analyst, pge, release, cpuc_admin):  # noqa: F811
    folder = tmp_path / "acc2026"
    folder.mkdir()
    (folder / "acc_2026.parquet").write_bytes(b"2026")
    refdata.register_pack(  # a draft: an analysis run takes it
        cpuc_admin,
        kind="acc_electric",
        label="2026 ACC",
        version="v1b",
        acc_year=2026,
        valid_from=date(2027, 1, 1),
        manifest=refdata.manifest_for(folder),
        storage_uri="s3://refdata/acc/2026-v1b/",
    )
    run = service.create_run(analyst, pge, request(release, settings={"compare_with": "2026"}), job_zip(tmp_path))
    assert "acc_electric:2026" in run.spec["context"]["packs"]
    plain = service.create_run(analyst, pge, request(release, name="plain"), job_zip(tmp_path, name="b.zip"))
    assert "acc_electric:2026" not in (plain.spec["context"].get("packs") or {})


def test_the_acc_table_shows_and_priced_for_is_gone(web, release):  # noqa: F811
    """Jake, 2026-12-13: no Priced for. ReCET flags every record whose own ACCVersion is not the run's ACC (a filing's run is on the
    filing's ACC); the "Which ACC applies to my filing?" table stays as help."""
    pytest.importorskip("recet.versions")
    rows = service.acc_table([release])
    assert {r["acc"] for r in rows if r["available"]} == {2021, 2022, 2024, 2026}
    page = web.get("/calculations/new/").content.decode()
    assert 'id="acc-help"' in page and "Which ACC applies to my filing?" in page
    assert 'name="acc_purpose"' not in page and not hasattr(service, "acc_purposes")


def test_the_api_takes_the_options(key, release, tmp_path):  # noqa: F811
    with open(job_zip(tmp_path), "rb") as f:
        r = Client().post(
            "/api/v1/calculations/runs",
            {
                "job": f,
                "name": "api options",
                "acc_version": "2024",
                "compare_with": "2026",
                "base_year": 2028,
                "market_effects": 0.05,
                "components": True,
                "portfolio_8760": True,  # an older call's on: kWh
                "profile_years": [2029, 2028],  # retired: accepted, not used
            },
            **bearer(key),
        )
    assert r.status_code == 201, r.content
    st = Run.objects.get().settings
    assert st["compare_with"] == "2026" and st["base_year"] == 2028 and float(st["market_effects"]) == 0.05
    assert st["components"] is True and st["portfolio_8760"] is True and "profile_years" not in st


# --- Results of a run compared with another ACC


def test_a_comparison_run_has_a_results_tab_for_each_acc_and_the_comparison(analyst, pge, release, worker, tmp_path, web):  # noqa: F811
    pytest.importorskip("recet.results_view")
    service.create_run(analyst, pge, request(release, settings={"compare_with": "2026"}), job_zip(tmp_path))
    run = dispatch.run_local(dispatch.claim_next("test"), poll=0.05)
    assert run.status == Run.Status.SUCCEEDED
    names = [f["name"] for f in service.output_files(run)]
    assert "comparison_summary_acc2024_vs_acc2026.csv" in names and not any("/_results/" in n for n in names)

    own = web.get(f"/calculations/runs/{run.pk}/results/").content.decode()
    assert "2024 ACC (the run&#x27;s own)" in own and "?acc=2026" in own and "?acc=comparison" in own
    assert "$23,100" in own  # the run's own ACC: 1,100 x (1 + ... + 6)
    other = web.get(f"/calculations/runs/{run.pk}/results/", {"acc": "2026"}).content.decode()
    assert "$25,410" in other and 'name="acc" value="2026"' in other  # the other ACC's tables (x 1.1), kept on every form
    assert "acc=2026&amp;level=" in other  # the column picker's Default columns link keeps it too
    comparison = web.get(f"/calculations/runs/{run.pk}/results/", {"acc": "comparison"}).content.decode()
    assert 'id="comparison-h"' in comparison and "TotalSystemBenefit" in comparison and "2,310" in comparison
    r = web.get(f"/calculations/runs/{run.pk}/results.csv", {"acc": "2026", "level": "program"})
    assert r.status_code == 200 and "_acc2026" in r["Content-Disposition"]
    # an ACC the run does not have falls back to the run's own
    assert "$23,100" in web.get(f"/calculations/runs/{run.pk}/results/", {"acc": "2030"}).content.decode()


def test_a_plain_run_has_no_acc_tabs(analyst, pge, release, worker, tmp_path, web):  # noqa: F811
    pytest.importorskip("recet.results_view")
    service.create_run(analyst, pge, request(release), job_zip(tmp_path))
    run = dispatch.run_local(dispatch.claim_next("test"), poll=0.05)
    html = web.get(f"/calculations/runs/{run.pk}/results/").content.decode()
    assert "?acc=comparison" not in html and 'name="acc"' not in html


def test_the_combined_profiles_are_a_choice_from_0_1_115(web, tmp_path, release, cpuc_admin, key):  # noqa: F811
    """Jake, 2026-12-13: the combined 8,760 electric and monthly gas profiles, each none, kWh or therms, or with avoided costs, by PA for
    every year (ReCET 0.1.115). The page, the API and RunOptions take them; a rerun keeps them."""
    service.add_release(cpuc_admin, release="0.1.115", calculations=["recet"], accs={"recet": ["2024", "2026"]})
    r = post_new(web, tmp_path, name="profiles", engine="0.1.115|recet", portfolio_8760="costs", portfolio_gas_monthly="therms")
    assert r.status_code == 302, r.content.decode()[:2000]
    run = Run.objects.get(name="profiles")
    assert run.settings["portfolio_8760"] == "costs" and run.settings["portfolio_gas_monthly"] == "therms"
    assert run.spec["settings"]["portfolio_8760"] == "costs" and run.spec["settings"]["portfolio_gas_monthly"] == "therms"
    shown = dict(views.settings_view(run.settings))
    assert (
        shown["Combined 8,760 electric profile"] == "With avoided costs (undiscounted)"
        and shown["Combined monthly gas profile"] == "Therms"
    )
    initial = forms.rerun_initial(run)
    assert initial["portfolio_8760"] == "costs" and initial["portfolio_gas_monthly"] == "therms"
    with open(job_zip(tmp_path, name="api.zip"), "rb") as f:
        r = Client().post(
            "/api/v1/calculations/runs",
            {
                "job": f,
                "name": "api profiles",
                "release": "0.1.115",
                "acc_version": "2024",
                "portfolio_8760": "kwh",
                "portfolio_gas_monthly": "costs",
            },
            **bearer(key),
        )
    assert r.status_code == 201, r.content
    st = Run.objects.get(name="api profiles").settings
    assert st["portfolio_8760"] == "kwh" and st["portfolio_gas_monthly"] == "costs"
    options = "Setting,Value\nportfolio_8760,yes\nportfolio_gas_monthly,costs\nprofile_years,2028-2030\n"
    upload = SimpleUploadedFile("opts.zip", job_zip(tmp_path, extra={"RunOptions.csv": options}, name="opts.zip").read_bytes())
    r = post_new(web, tmp_path, name="from options", engine="0.1.115|recet", job=upload)
    assert r.status_code == 302, r.content.decode()[:2000]
    st = Run.objects.get(name="from options").settings
    assert st["portfolio_8760"] == "kwh" and st["portfolio_gas_monthly"] == "costs" and "profile_years" not in st


def _section(page, start, end):
    return page[page.index(start) : page.index(end, page.index(start))]


def test_basic_asks_for_the_purpose_the_job_and_a_name_and_advanced_holds_the_rest(web, tmp_path, release):  # noqa: F811
    """Jake, 2026-12-12: Basic shows the run purpose, the job file and the run's name; every other setting is under Advanced, hidden
    until the switch shows it. Run for is gone: every run started here is the starter's own."""
    page = web.get("/calculations/new/").content.decode()
    job = _section(page, 'id="the-job"', "</fieldset>")
    # Jake, 2026-12-13: Output files sits beside the job file
    for name in ("purpose", "name", "job", "output_format"):
        assert f'name="{name}"' in job, name
    assert job.count("<select") + job.count("<input") == 4 and 'name="run_for"' not in page
    assert '<div id="advanced" class="stack" hidden>' in page
    assert 'value="basic" formnovalidate aria-pressed="true"' in page
    # Jake, 2026-12-12: Start the run follows the basic settings, then what the run will use, then Advanced
    assert page.index('id="the-job"') < page.index('class="primary">Start the run') < page.index('id="uses"') < page.index('id="advanced"')
    advanced = _section(page, 'id="advanced"', "</form>")
    for name in (
        "engine",
        "acc_version",
        "base_year",
        "market_effects",
        "compare_with",
        "cost_test",
        "statewide",
        "filing_validation",
        "portfolio_8760",
        "portfolio_gas_monthly",
        "output_template",
    ):
        assert f'name="{name}"' in advanced, name
    for name in ("acc_purpose", "profile_years", "apply_exclude_from_ce"):  # retired (Jake, 2026-12-13)
        assert f'name="{name}"' not in page, name
    # Jake, 2026-12-13: societal and emissions are always produced; one dropdown each for cost tests and statewide allocation
    for name in ("include_societal", "emissions", "allocate_statewide", "allocation_version", "cost_test_set", "cost_test_build"):
        assert f'name="{name}"' not in page, name
    # two groups: what changes the calculation, then what changes the outputs
    method, outputs = _section(advanced, 'id="method"', "</fieldset>"), _section(advanced, 'id="outputs"', "</fieldset>")
    assert 'name="cost_test"' in method and 'name="statewide"' in method and 'name="compare_with"' in outputs
    assert outputs.index('name="portfolio_8760"') < outputs.index('name="portfolio_gas_monthly"') < outputs.rindex('name="components"')
    # the first claims purpose is chosen, and the box says what the run will use
    uses = _section(page, 'id="uses"', "</section>")
    assert "2025 Claims (version 1)" in uses and "2022 ACC" in uses and "Allocated to the IOUs" in uses


def test_a_purpose_the_releases_cannot_run_is_not_offered(web, release, cpuc_admin):  # noqa: F811
    accs = {"recet": ["2024", "2026"], "cet-25.1": ["2024", "2026"]}
    service.change_release(cpuc_admin, release, calculations=["recet", "cet-25.1"], accs=accs, reason="no 2022 ACC")
    page = web.get("/calculations/new/").content.decode()
    assert "2025 Claims" not in page and "2026 Claims (version 1)" in _section(page, 'id="uses"', "</section>")
    assert "Filing checks never stop it" in page


def test_the_switch_works_without_scripts_and_is_kept_for_next_time(web, analyst, tmp_path, release):  # noqa: F811
    r = web.post("/calculations/new/", {"switch": "advanced", "name": "kept", "purpose": "", "acc_version": "2026", "emissions": "on"})
    html = r.content.decode()
    assert r.status_code == 200 and '<div id="advanced" class="stack">' in html and 'value="kept"' in html
    assert 'value="advanced" formnovalidate aria-pressed="true"' in html and "This field is required" not in html
    assert NewRunMode.objects.get(user=analyst).mode == "advanced"
    assert '<div id="advanced" class="stack">' in web.get("/calculations/new/").content.decode()
    # the page's script saves the switch the same way
    assert web.post("/calculations/new/mode/", {"mode": "basic"}).json() == {"mode": "basic"}
    assert web.post("/calculations/new/mode/", {"mode": "expert"}).status_code == 400
    assert '<div id="advanced" class="stack" hidden>' in web.get("/calculations/new/").content.decode()


def _purpose_post(web, tmp_path, version, release, **changes):  # noqa: F811
    values = forms.purpose_form_values(version, release)
    data = {k: v for k, v in values.items() if k not in forms.CHECKBOXES}
    data |= {k: "on" for k in forms.CHECKBOXES if values[k]}
    data |= {"emissions": "on", "purpose": version.purpose.key, "purpose_shown": version.purpose.key, "mode": "basic"}
    data |= changes
    return post_new(web, tmp_path, **data)


def _analysis(admin, short, name, **settings):
    return purposes.add_purpose(
        admin, key=short, name=name, kind="analysis", settings={"allocate_statewide": False, **settings}, reason="for the test"
    )


def test_a_purpose_sets_the_run_and_a_changed_setting_makes_it_custom(web, tmp_path, release, cpuc_admin):  # noqa: F811
    p = _analysis(cpuc_admin, "test-analysis", "Test analysis", acc_version="2026", market_effects=0.05)
    r = _purpose_post(web, tmp_path, p.current, release, name="as set")
    assert r.status_code == 302, r.content.decode()[:2000]
    run = Run.objects.get(name="as set")
    assert run.purpose_version == p.current and run.purpose_changes == [] and run.acc_version == "2026"
    assert run.settings["market_effects"] == 0.05
    _purpose_post(web, tmp_path, p.current, release, name="changed", acc_version="2024")
    run = Run.objects.get(name="changed")
    assert run.purpose_version == p.current and run.purpose_changes == ["acc_version"] and run.acc_version == "2024"
    # the person's last purpose is the one New run opens with next time, and the box names it
    uses = _section(web.get("/calculations/new/").content.decode(), 'id="uses"', "</section>")
    assert "Test analysis (version 1)" in uses and "2026 ACC" in uses and "Not allocated" in uses


def test_a_purpose_chosen_without_scripts_fills_in_what_was_left_as_shown(web, tmp_path, release, cpuc_admin):  # noqa: F811
    """Without scripts a new choice of purpose does not refill the fields: what the page showed for the first purpose is taken as left
    alone, so the run takes the chosen purpose's settings."""
    a = _analysis(cpuc_admin, "first", "First", acc_version="2024")
    b = _analysis(cpuc_admin, "second", "Second", acc_version="2026")
    r = _purpose_post(web, tmp_path, a.current, release, name="picked", purpose=b.key)
    assert r.status_code == 302, r.content.decode()[:2000]
    run = Run.objects.get(name="picked")
    assert run.purpose_version == b.current and run.purpose_changes == [] and run.acc_version == "2026"


def test_an_error_under_advanced_shows_advanced(web, tmp_path, release):  # noqa: F811
    html = post_new(web, tmp_path, mode="basic", compare_with="2024").content.decode()
    assert '<div id="advanced" class="stack">' in html and "Choose an ACC other than the run&#x27;s own" in html
    assert "Custom" in _section(html, 'id="uses"', "</section>")


def test_price_what_passes_is_an_option_from_the_release_that_takes_it(web, tmp_path, release, cpuc_admin):  # noqa: F811
    """Jake, 2026-12-13: an option that leaves out the records with a format problem and prices the rest (ReCET 0.1.110). An older
    release's worker would refuse the setting, so the platform refuses it first; a CET replica never takes it."""
    assert "Price what passes" in web.get("/calculations/new/?mode=advanced").content.decode()
    html = post_new(web, tmp_path, name="too old", price_what_passes="on").content.decode()
    assert "ReCET 0.1.78 does not take price what passes; choose ReCET 0.1.110 or later." in html
    assert not Run.objects.filter(name="too old").exists()
    service.add_release(cpuc_admin, release="0.1.110", calculations=["recet"], accs={"recet": ["2024", "2026"]})
    r = post_new(web, tmp_path, name="passes", engine="0.1.110|recet", price_what_passes="on")
    assert r.status_code == 302, r.content.decode()[:2000]
    run = Run.objects.get(name="passes")
    assert run.settings["price_what_passes"] is True and run.spec["settings"]["price_what_passes"] is True
    assert ("Price what passes", True) in views.settings_view(run.settings)
    assert forms.rerun_initial(run)["price_what_passes"] is True
    assert post_new(web, tmp_path, name="default", engine="0.1.110|recet").status_code == 302
    assert "price_what_passes" not in Run.objects.get(name="default").settings
    assert service.release_at_least("0.1.110", "0.1.110") and not service.release_at_least("0.1.99", "0.1.110")
    assert service.release_at_least("dev", "0.1.110")


def test_the_left_out_records_file_is_described_with_the_checks():
    from cedars.modules.calculations import run_files

    kind = next(k for k in run_files.KINDS if k[1] == r"left_out_records_")
    assert kind[0] == "checks"


def test_the_filing_checks_fit_the_purpose(web, tmp_path, release, cpuc_admin):  # noqa: F811
    """A claims purpose is checked against the claims rules or none, a budget filing purpose the budget filing rules or none; Custom
    and an analysis purpose take any (the page's script offers only those; the server refuses the rest)."""
    claims = purposes.add_purpose(
        cpuc_admin,
        key="claims-test",
        name="Claims test",
        kind="claims",
        settings={"acc_version": "2024", "allocate_statewide": False, "filing_validation": "claims"},
        reason="for the test",
    )
    assert forms.checks_for("claims") == ["", "claims"] and forms.checks_for("analysis") == ["", "claims", "budget_filing"]
    r = _purpose_post(web, tmp_path, claims.current, release, name="wrong rules", filing_validation="budget_filing")
    assert r.status_code == 200 and "Claims test is checked against claims rules or none" in r.content.decode()
    assert not Run.objects.filter(name="wrong rules").exists()
    r = _purpose_post(web, tmp_path, claims.current, release, name="no rules", filing_validation="")
    assert r.status_code == 302 and Run.objects.get(name="no rules").purpose_changes == ["filing_validation"]
    p = _analysis(cpuc_admin, "any-rules", "Any rules", acc_version="2024")
    r = _purpose_post(web, tmp_path, p.current, release, name="budget rules", filing_validation="budget_filing")
    assert r.status_code == 302, r.content.decode()[:2000]
    data = forms.NewRunForm(purposes=[claims, p], releases=[release]).purposes_json()
    assert data["purposes"]["claims-test"]["checks"] == ["", "claims"] and len(data["purposes"]["any-rules"]["checks"]) == 3

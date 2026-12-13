"""ReCET's optional input files (run parameters, statewide allocation factors, program metadata, 8,760 electric profiles, gas monthly
profiles; ReCET INPUT_FIELDS section 4) on the platform: in the job zip, as sheets of the job workbook, or uploaded on their own (New run,
the API). The program registry and the allocation version stay every run's; a CET replica takes none."""

import io
import json
import zipfile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client

from cedars.core import storage
from cedars.modules.calculations import drafts, jobfiles, service
from cedars.modules.calculations.models import Run
from cedars.services.accounts.service import AccessDenied

from .conftest import sign_in
from .test_calculation_workbooks import job_workbook
from .test_calculations import analyst, job_zip, release, request  # noqa: F401 - fixtures

pytestmark = pytest.mark.django_db
RUN_PARAMETERS = "PA,DiscountRateAnnual,DiscountRateAnnual_SCT,CO2Gas\nPGE,0.07,0.03,0.0053\n"
GAS_PROFILES = "Profile,Month,Impact\n" + "".join(f"Flat,{m},{1 / 12}\n" for m in range(1, 13))
SW = "Year,ProgramID,PGEElectricFactor\n2028,SW_X,1\n"
PROGRAMS = "PA,PrgID\nPGE,PGE_Res_HVAC\n"


def with_files(tmp_path, files: dict, name="opt.zip"):
    return job_zip(tmp_path, extra=files, name=name)


def test_a_zip_may_carry_recets_optional_files_by_name(tmp_path):
    info = jobfiles.inspect(
        with_files(
            tmp_path,
            {
                "RunParameters.csv": RUN_PARAMETERS,
                "job/gas_monthly_profiles.CSV": GAS_PROFILES,
                "template_sw_allocation_factors.csv": SW,
                "Programs.csv": PROGRAMS,
            },
        )
    )
    assert info.records == 3
    assert info.optional == {
        "run_parameters": "RunParameters.csv",
        "profiles_gas": "job/gas_monthly_profiles.CSV",
        "sw_factors": "template_sw_allocation_factors.csv",
        "programs": "Programs.csv",
    }
    with pytest.raises(jobfiles.JobFileError, match="ReCET's optional input files .*it also has notes.txt"):
        jobfiles.inspect(with_files(tmp_path, {"notes.txt": "x"}, name="notes.zip"))
    with pytest.raises(jobfiles.JobFileError, match="more than one Run parameters file"):
        jobfiles.inspect(with_files(tmp_path, {"RunParameters.csv": "x", "run_parameters.parquet": "y"}, name="two.zip"))


def test_the_worker_gets_the_job_zip_and_each_optional_file_as_its_own_input(tmp_path, analyst, pge, release):  # noqa: F811
    upload = with_files(tmp_path, {"RunParameters.csv": RUN_PARAMETERS, "Profiles8760.parquet": b"PAR1fake", "Programs.csv": PROGRAMS})
    run = service.create_run(analyst, pge, request(release), upload)
    uploads = storage.store("uploads")
    assert set(run.inputs) == {"job_zip", "run_parameters", "profiles_8760", "programs"}
    assert uploads.get_bytes(run.inputs["run_parameters"]["key"]).decode() == RUN_PARAMETERS
    assert run.inputs["profiles_8760"]["key"].endswith("/profiles_8760.parquet")  # ReCET reads each by its extension
    # the job zip the worker unpacks holds only Measure.csv and ProgramCost.csv (ReCET's jobzip refuses anything else)
    with zipfile.ZipFile(io.BytesIO(uploads.get_bytes(run.inputs["job_zip"]["key"]))) as z:
        assert sorted(z.namelist()) == ["Measure.csv", "ProgramCost.csv"]
        with zipfile.ZipFile(upload) as orig:
            assert z.read("Measure.csv") == orig.read("Measure.csv")
    assert run.inputs["job_zip"]["upload_sha256"] == storage.sha256_of(upload)
    # the program registry is still the program table, and the job's own is noted as not used
    assert run.inputs["programs"]["key"].endswith("/programs.csv") and run.inputs["programs"]["programs"] >= 0
    assert uploads.get_bytes(run.inputs["programs"]["key"]).decode() != PROGRAMS
    spec = json.loads(storage.store("results").get_bytes(run.storage_prefix + "job.json"))
    assert set(spec["inputs"]) == {"job_zip", "run_parameters", "profiles_8760", "programs"}
    assert spec["settings"]["programs_replace"] is True
    assert any("Program metadata" in n and "program registry" in n for n in spec["context"]["notes"])
    # a zip without optional files is stored as uploaded
    plain = service.create_run(analyst, pge, request(release), job_zip(tmp_path, name="plain.zip"))
    assert "upload_sha256" not in plain.inputs["job_zip"] and "notes" not in plain.spec["context"]


def test_supplied_statewide_factors_never_replace_the_allocation_version(tmp_path, analyst, pge, release):  # noqa: F811
    run = service.create_run(analyst, pge, request(release), with_files(tmp_path, {"SWAllocation.csv": SW}))
    assert "sw_factors" not in run.inputs
    assert any("does not allocate" in n for n in run.spec["context"]["notes"])
    run = service.create_run(analyst, pge, request(release), job_workbook(tmp_path, sheets={"SWAllocation": [["Year"], [2028]]}))
    assert any("SWAllocation sheet" in n for n in run.spec["context"]["notes"])


def test_files_uploaded_on_their_own(tmp_path, analyst, pge, release):  # noqa: F811
    supplied = {
        "run_parameters": SimpleUploadedFile("params.csv", RUN_PARAMETERS.encode()),
        "profiles_gas": SimpleUploadedFile("gas.xlsx", b"PK fake"),
    }
    run = service.create_run(analyst, pge, request(release, supplied=supplied), job_zip(tmp_path))
    assert set(run.inputs) == {"job_zip", "run_parameters", "profiles_gas", "programs"}
    assert run.inputs["profiles_gas"]["key"].endswith("/profiles_gas.xlsx")
    # a file uploaded on its own wins over the workbook's sheet, with a note
    sheets = {"RunParameters": [["PA", "DiscountRateAnnual"], ["PGE", 0.05]]}
    supplied = {"run_parameters": SimpleUploadedFile("params.csv", RUN_PARAMETERS.encode())}
    run = service.create_run(analyst, pge, request(release, supplied=supplied), job_workbook(tmp_path, sheets=sheets))
    assert "run_parameters" in run.inputs and any("not the workbook's RunParameters sheet" in n for n in run.spec["context"]["notes"])
    # but the same file in the zip and on its own is ambiguous
    supplied = {"run_parameters": SimpleUploadedFile("params.csv", RUN_PARAMETERS.encode())}
    with pytest.raises(AccessDenied, match="Run parameters given twice"):
        service.create_run(analyst, pge, request(release, supplied=supplied), with_files(tmp_path, {"RunParameters.csv": RUN_PARAMETERS}))
    with pytest.raises(AccessDenied, match="upload a .csv, .parquet or .xlsx"):
        service.create_run(
            analyst, pge, request(release, supplied={"profiles_gas": SimpleUploadedFile("gas.docx", b"x")}), job_zip(tmp_path)
        )


def test_a_replica_takes_no_optional_file(tmp_path, analyst, pge, release):  # noqa: F811
    replica = request(release, calculation="cet-25.1")
    with pytest.raises(AccessDenied, match="cannot use the run parameters file"):
        service.create_run(analyst, pge, replica, with_files(tmp_path, {"RunParameters.csv": RUN_PARAMETERS}))
    supplied = {"profiles_8760": SimpleUploadedFile("p.csv", b"end_use_name\n")}
    with pytest.raises(AccessDenied, match="cannot use the 8,760 electric profiles file"):
        service.create_run(analyst, pge, request(release, calculation="cet-25.1", supplied=supplied), job_zip(tmp_path))
    # its program table is the registry's anyway, so a job's own Programs.csv is only noted
    run = service.create_run(analyst, pge, replica, with_files(tmp_path, {"Programs.csv": PROGRAMS}, name="p.zip"))
    assert "programs" in run.inputs and run.spec["context"]["notes"]


def test_new_run_and_the_api_take_optional_files(tmp_path, analyst, pge, release):  # noqa: F811
    c = Client()
    sign_in(c, analyst)
    page = c.get("/calculations/new/").content.decode()
    # every optional file comes in the job zip (Jake, 2026-12-12): the page lists them and has no upload box of its own
    # Jake, 2026-12-13: the Advanced list of them is gone; the templates under the file selector name them
    assert "Optional input files" not in page and "#4-supplied-input-files" in page
    assert 'name="run_parameters"' not in page and 'name="cet_outputs"' not in page and 'name="cost_tests_file"' not in page
    r = c.post(
        "/calculations/new/",
        {
            "name": "With parameters",
            "job": SimpleUploadedFile(
                "job.zip", with_files(tmp_path, {"Programs.csv": PROGRAMS, "RunParameters.csv": RUN_PARAMETERS}).read_bytes()
            ),
            "engine": f"{release.release}|recet",
            "acc_version": "2024",
            "include_societal": "on",
            "output_format": "csv.zip",
        },
    )
    assert r.status_code == 302, r.content.decode()[:3000]
    run = Run.objects.get(name="With parameters")
    assert "run_parameters" in run.inputs
    page = c.get(r["Location"]).content.decode()
    assert "Program metadata (the file supplied) not used: the program registry" in page


def test_a_zip_carries_avoided_costs_cost_tests_cet_outputs_and_run_options(tmp_path, analyst, pge, release):  # noqa: F811
    """Jake, 2026-12-12: everything a run needs can come in one upload. The zip's own avoided costs and cost-test set are for
    analysis runs only; RunOptions sets the settings the page leaves as they were filled in."""
    info = jobfiles.inspect(
        with_files(
            tmp_path,
            {
                "ACCElectric.csv": "hour,value\n",
                "gas_avoided_costs.csv": "month,value\n",
                "CostTests.yaml": "id: mine\n",
                "job_outputs.csv": "CET_ID,TRCCost\n",
                "Run-Options.csv": "Setting,Value\ncompare_with,2026\n",
            },
        )
    )
    assert info.extras == {
        "acc_electric": "ACCElectric.csv",
        "acc_gas": "gas_avoided_costs.csv",
        "cost_tests": "CostTests.yaml",
        "cet_outputs": "job_outputs.csv",
        "run_options": "Run-Options.csv",
    }
    with pytest.raises(jobfiles.JobFileError, match=r"RunParamters.csv \(did you mean RunParameters.csv\?\)"):
        jobfiles.inspect(with_files(tmp_path, {"RunParamters.csv": RUN_PARAMETERS}, name="typo.zip"))

    c = Client()
    sign_in(c, analyst)
    fields = {"engine": f"{release.release}|recet", "acc_version": "2024", "include_societal": "on", "output_format": "csv.zip"}
    job = with_files(
        tmp_path, {"ACCElectric.csv": "hour,value\n", "RunOptions.csv": "Setting,Value\ncomponents,yes\nbase_year,2028\n"}, name="acc.zip"
    )
    r = c.post("/calculations/new/", {**fields, "name": "Own ACC", "job": SimpleUploadedFile("acc.zip", job.read_bytes())})
    assert r.status_code == 302, r.content.decode()[:3000]
    run = Run.objects.get(name="Own ACC")
    assert "acc_electric" in run.inputs and run.settings["components"] is True and run.settings["base_year"] == 2028
    assert "acc_electric" in run.spec["inputs"], run.spec["context"].get("notes")
    page = c.get(r["Location"]).content.decode()
    assert "the job zip&#x27;s own file is used in place of the 2024 ACC&#x27;s" in page
    assert "Settings from the job&#x27;s RunOptions: base_year, components" in page
    # a setting changed on the page wins over RunOptions
    r = c.post(
        "/calculations/new/", {**fields, "name": "Page wins", "base_year": "2030", "job": SimpleUploadedFile("acc.zip", job.read_bytes())}
    )
    assert Run.objects.get(name="Page wins").settings["base_year"] == 2030
    # avoided costs of one's own are refused for a run with filing checks
    r = c.post(
        "/calculations/new/",
        {**fields, "name": "Filing", "filing_validation": "claims", "job": SimpleUploadedFile("acc.zip", job.read_bytes())},
    )
    assert r.status_code == 200 and "for analysis runs only" in r.content.decode()
    # RunOptions naming a setting it does not take
    bad = with_files(tmp_path, {"RunOptions.csv": "Setting,Value\nout_dir,/tmp\n"}, name="bad.zip")
    r = c.post("/calculations/new/", {**fields, "name": "Bad", "job": SimpleUploadedFile("bad.zip", bad.read_bytes())})
    assert r.status_code == 200 and "RunOptions names out_dir" in r.content.decode()


def test_edit_inputs_takes_a_zip_with_optional_files(tmp_path, analyst, pge):  # noqa: F811
    pytest.importorskip("recet.editor", reason="Edit inputs uses the ReCET engine's editor code")
    d = drafts.create_from_zip(analyst, pge, "With files", with_files(tmp_path, {"RunParameters.csv": RUN_PARAMETERS}))
    assert d.measure_count == 3


def test_new_run_offers_each_template_blank_and_as_an_example(tmp_path, analyst, release):  # noqa: F811
    """Jake, 2026-12-12: the job workbook and the job zip for the installed engine, each blank (header rows only) or as an example with
    made-up rows in every file; the example's files are all ones a job takes, by their names."""
    pytest.importorskip("recet.templates", reason="the templates are the engine's own")
    from recet import templates

    c = Client()
    sign_in(c, analyst)
    page = c.get("/calculations/new/").content.decode()
    assert "Templates for ReCET" in page and "Runs started here are only visible to you." in page
    for kind in ("workbook", "zip"):
        assert f'href="/calculations/input-templates/{kind}"' in page and f'href="/calculations/input-templates/{kind}?example=1"' in page
    for name in ("Measure.csv", "ElectricProfiles8760.csv", "GasProfilesMonthly.csv", "CostTests.yaml"):
        assert name in page

    def get(url):
        r = c.get(url)
        assert r.status_code == 200, url
        return r, b"".join(r.streaming_content)

    r, blank = get("/calculations/input-templates/zip")
    assert "template_job.zip" in r["Content-Disposition"]
    with zipfile.ZipFile(io.BytesIO(blank)) as z:
        names = set(z.namelist())
        assert z.read("Measure.csv").decode().split("\r\n")[0].split("|") == list(templates.MEASURE_COLUMNS)
        assert z.read("Measure.csv").decode().strip().count("\n") == 0  # the header row only
    assert names == {
        "Measure.csv",
        "ProgramCost.csv",
        "RunParameters.csv",
        "ElectricProfiles8760.csv",
        "GasProfilesMonthly.csv",
        "RunOptions.csv",
        "CETOutputs.csv",
        "ACCElectric.csv",
        "ACCGas.csv",
        "CostTests.yaml",
    }
    r, example = get("/calculations/input-templates/zip?example=1")
    assert "example_job.zip" in r["Content-Disposition"]
    runnable = tmp_path / "runnable.zip"  # the example without its analysis-only files, as the page says
    with zipfile.ZipFile(io.BytesIO(example)) as z, zipfile.ZipFile(runnable, "w") as out:
        for n in z.namelist():
            if n not in ("ACCElectric.csv", "ACCGas.csv", "CostTests.yaml"):
                out.writestr(n, z.read(n))
    info = jobfiles.inspect(runnable)
    assert info.records == len(templates.EXAMPLE_MEASURES) and info.programcost
    assert set(info.optional) == {"run_parameters", "profiles_8760", "profiles_gas"}
    assert set(info.extras) == {"cet_outputs", "run_options"}
    assert jobfiles.run_options(runnable) == {"compare_with": "2024", "output_format": "xlsx"}
    (tmp_path / "x").mkdir()
    cet = jobfiles.extract_members(runnable, {"cet_outputs": info.extras["cet_outputs"]}, tmp_path / "x")["cet_outputs"]
    jobfiles.check_cet_outputs(cet)
    r, book = get("/calculations/input-templates/workbook?example=1")
    (tmp_path / "example.xlsx").write_bytes(book)
    info = jobfiles.inspect(tmp_path / "example.xlsx")
    assert info.kind == jobfiles.WORKBOOK and info.records == len(templates.EXAMPLE_MEASURES)
    assert set(info.sheets) == {"Measure", "ProgramCost", "RunParameters", "GasProfilesMonthly", "ElectricProfiles8760"}
    assert jobfiles.run_options(tmp_path / "example.xlsx") == {"compare_with": "2024", "output_format": "xlsx"}
    assert get("/calculations/input-templates/workbook")[1][:2] == b"PK"
    assert c.get("/calculations/input-templates/measure").status_code == 404  # one workbook and one zip now

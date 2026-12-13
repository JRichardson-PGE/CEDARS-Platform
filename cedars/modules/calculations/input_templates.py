"""The job templates New run offers (Jake, 2026-12-12): the job workbook and the job zip, each blank (header rows only) or as an example
with a few rows of made-up data in every file, so people unsure of the values can see what they look like. Built from the installed
engine's own templates (`recet.templates.write_template`, blank or `example=True`), never a copy kept here, so a template always has the
pinned engine's columns. The platform adds the files only it reads: RunOptions (Setting,Value rows by the job API's names) and CETOutputs
(a CET run's outputs to compare with). Each file is written once per engine version and ACC into a temporary folder and served from there.

The workbook holds the sheets the platform reads (WORKBOOK_SHEETS, plus RunOptions); the zip holds every file a job zip can hold except
SWAllocation and Programs: the program registry and the allocation version are every run's (forms.SUPPLIED_FIELDS)."""

from __future__ import annotations

import os
import secrets
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Template:
    kind: str
    label: str  # what it is, for New run
    blank_name: str  # the downloaded file's name
    example_name: str


TEMPLATES = {
    t.kind: t
    for t in (
        Template("workbook", "Job workbook (.xlsx), one sheet per file below", "template_job_workbook.xlsx", "example_job_workbook.xlsx"),
        Template("zip", "Job zip (.zip of CSV files), every file a job zip can hold", "template_job.zip", "example_job.zip"),
    )
}

# The workbook's data sheets (ReCET workbook.SHEETS names) that the platform reads; RunOptions is added after them.
WORKBOOK_SHEETS = ("Measure", "ProgramCost", "RunParameters", "GasProfilesMonthly", "ElectricProfiles8760")

# Each file of the job zip, for New run's list: (file, needed, what it is, what the example holds). Analysis-only files are marked so.
ZIP_FILES = (
    (
        "Measure.csv",
        "Required",
        "The measure records",
        "Five measures: a lighting retrofit, an air conditioner, a fuel substitution, a boiler replaced early (two baselines), "
        "a water-saving showerhead",
    ),
    ("ProgramCost.csv", "Optional", "Program costs", "The example program's costs for its year"),
    (
        "RunParameters.csv",
        "Optional",
        "Discount rates, base year and gas CO2 for the PAs it lists",
        "The four IOUs' built-in values for the ACC",
    ),
    (
        "ElectricProfiles8760.csv",
        "Optional",
        "8,760 electric profiles the measures name",
        "One cooling profile (8,760 hours) that the air conditioner names",
    ),
    (
        "GasProfilesMonthly.csv",
        "Optional",
        "Gas monthly profiles the measures name",
        "One heating profile (12 months) that the boiler names",
    ),
    (
        "RunOptions.csv",
        "Optional",
        "Run settings as Setting,Value rows, by the job API's names",
        "Two settings: compare_with,2024 and output_format,xlsx",
    ),
    ("CETOutputs.csv", "Optional", "A CET run's outputs to compare with", "Made-up outputs for the five measures"),
    (
        "ACCElectric.csv, ACCGas.csv",
        "Optional, analysis only",
        "Avoided costs in place of the ACC's",
        "A slice of the ACC, to show the columns",
    ),
    ("CostTests.yaml", "Optional, analysis only", "A cost-test set of your own", "The built-in set, to start from"),
)

RUN_OPTIONS_EXAMPLE = (("compare_with", "2024"), ("output_format", "xlsx"))


def engine():
    """recet.templates and the engine's version, or None when the engine is not installed."""
    try:
        import recet
        from recet import templates
    except ImportError:
        return None
    return templates, recet.__version__


def _run_options(path: Path, example: bool) -> Path:
    rows = ["Setting,Value"] + ([f"{k},{v}" for k, v in RUN_OPTIONS_EXAMPLE] if example else [])
    path.write_text("\r\n".join(rows) + "\r\n", encoding="utf-8")
    return path


def _cet_outputs(path: Path, example: bool) -> Path:
    """CETOutputs.csv: CET_ID and the CET output columns the engine compares (recet.outputs.CET_COMPARED, by CET's names)."""
    from recet import fieldnames, outputs, templates

    cols = [fieldnames.OUTPUT_TO_CET.get(c, c) for c in outputs.CET_COMPARED]
    lines = [",".join(["CET_ID", *cols])]
    if example:
        for i, m in enumerate(templates.EXAMPLE_MEASURES, start=1):
            lines.append(",".join([m["CEInputID"], *(f"{(i * 1000 + j * 37) / 10:.2f}" for j in range(len(cols)))]))
    path.write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
    return path


def _cost_tests(path: Path) -> Path:
    """The engine's built-in cost-test set (its newest published one), to start a set of one's own from."""
    from recet import cost_test_sets

    sets = cost_test_sets.builtin()
    newest = sets[sorted(sets)[-1]]
    shutil.copyfile(newest.path, path)
    return path


def _workbook(templates, out: Path, acc: str, example: bool) -> Path:
    from openpyxl import load_workbook
    from openpyxl.styles import Font, PatternFill

    templates.write_template("workbook", out, acc, example=example, sheets=list(WORKBOOK_SHEETS))
    wb = load_workbook(out)
    head = wb["Measure"].cell(1, 1)
    ws = wb.create_sheet("RunOptions")
    for j, name in enumerate(("Setting", "Value"), start=1):
        c = ws.cell(1, j, name)
        c.font, c.fill = Font(name="Arial", bold=True, color="FFFFFF", size=10), PatternFill("solid", fgColor=head.fill.fgColor.rgb)
    if example:
        for i, (k, v) in enumerate(RUN_OPTIONS_EXAMPLE, start=2):
            ws.cell(i, 1, k), ws.cell(i, 2, v)
    ws.column_dimensions["A"].width, ws.column_dimensions["B"].width = 24, 16
    wb.save(out)
    return out


def _zip(templates, out: Path, acc: str, example: bool) -> Path:
    work = out.parent / f".{secrets.token_hex(4)}"
    work.mkdir()
    try:
        files = [
            templates.write_template("measure", work / "Measure.csv", acc, example=example),
            templates.write_template("programcost", work / "ProgramCost.csv", acc, example=example),
            templates.write_template("run-parameters", work / "RunParameters.csv", acc, example=example),
            templates.write_template("profiles-8760", work / "ElectricProfiles8760.csv", acc, example=example),
            templates.write_template("profiles-gas", work / "GasProfilesMonthly.csv", acc, example=example),
            _run_options(work / "RunOptions.csv", example),
            _cet_outputs(work / "CETOutputs.csv", example),
            templates.write_template("acc-electric", work / "ACCElectric.csv", acc, example=example),
            templates.write_template("acc-gas", work / "ACCGas.csv", acc, example=example),
            _cost_tests(work / "CostTests.yaml"),
        ]
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for f in files:
                z.write(f, f.name)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return out


def path(kind: str, acc: str, example: bool = False) -> Path:
    """The template file, written by the engine on first use. Raises KeyError for a template not offered, LookupError without the engine."""
    t = TEMPLATES[kind]
    eng = engine()
    if eng is None:
        raise LookupError("The engine is not installed on this server.")
    templates, version = eng
    folder = Path(tempfile.gettempdir()) / "cedars-input-templates" / version / acc
    out = folder / (t.example_name if example else t.blank_name)
    if not out.exists():
        folder.mkdir(parents=True, exist_ok=True)
        tmp = folder / f".{secrets.token_hex(4)}{out.suffix}"  # written aside, then moved in place: a reader never sees half a file
        (_workbook if kind == "workbook" else _zip)(templates, tmp, acc, example)
        os.replace(tmp, out)
    return out

"""A job's upload: one .zip holding Measure.csv and, optionally, ProgramCost.csv, as CET and ReCET take a job (ReCET 0.1.35), and any of
ReCET's optional input files (`OPTIONAL`: run parameters, statewide allocation factors, program metadata, 8,760 electric profiles, gas
monthly profiles; ReCET INPUT_FIELDS section 4), or ReCET's
job workbook (.xlsx / .xlsm: a Measure sheet and the optional ProgramCost, RunParameters, SWAllocation, GasProfilesMonthly, Programs and
ElectricProfiles8760 sheets; ReCET `recet/workbook.py`), which the worker takes as its `workbook` input. The platform reads the upload once,
streaming, before the job is queued: the files or sheets it holds (the same rules as the engine's `web/jobzip.py` and `workbook.py`, so a
wrong file is refused here and not after a wait in the queue), the number of measure records (the queue lane, the estimate, the record
cap) and the earliest claim year (the statewide allocation version a run naming none uses). The engine checks everything else."""

from __future__ import annotations

import codecs
import csv
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

NAMES = {"measure": "measures", "programcost": "programcost"}
SUFFIXES = (".csv", ".txt")
SKIPPED_NAMES = {"thumbs.db", "desktop.ini"}
YEAR_COLUMNS = ("ClaimYearQuarter",)
# The job workbook's sheets (ReCET workbook.SHEETS), matched as the engine matches them: ignoring case, spaces and underscores. Any other
# sheet (Instructions ...) is ignored, and a sheet with a header row but no data rows counts as not given.
SHEETS = ("Measure", "ProgramCost", "RunParameters", "SWAllocation", "GasProfilesMonthly", "Programs", "ElectricProfiles8760")
# The profile sheets' names before ReCET 0.1.111, still read (ReCET workbook.ALIASES).
SHEET_ALIASES = {"GasProfiles": "GasProfilesMonthly", "Profiles8760": "ElectricProfiles8760"}
WORKBOOK = "workbook"
ZIP = "zip"
# ReCET's optional input files (its New run's uploads and job spec inputs, ReCET `recet/jobspec.py` FILE_INPUTS): the job spec input name
# -> (the workbook sheet that carries the same table, its label, the ReCET INPUT_FIELDS section). In a job zip each is found by its
# file name, matched like a sheet name (case, spaces, underscores and dashes ignored; a "template" prefix, as ReCET's template files have,
# also ignored): the sheet's name or the file name ReCET writes for that sheet.
OPTIONAL = {
    "run_parameters": ("RunParameters", "Run parameters", "45-run-parameters-csv-parquet-or-xlsx"),
    "sw_factors": ("SWAllocation", "Statewide allocation factors", "46-sw-allocation-factors-csv-parquet-or-xlsx"),
    "programs": ("Programs", "Program metadata", "48-program-metadata-csv-or-xlsx"),
    "profiles_8760": ("ElectricProfiles8760", "8,760 electric profiles", "41-8760-hour-electric-profiles-csv-or-parquet-long-format"),
    "profiles_gas": ("GasProfilesMonthly", "Gas monthly profiles", "42-gas-monthly-profiles-csv-or-parquet"),
}
OPTIONAL_FILE_NAMES = {  # normalized file stem -> input name
    "runparameters": "run_parameters",
    "swallocation": "sw_factors",
    "swallocationfactors": "sw_factors",
    "swfactors": "sw_factors",
    "programs": "programs",
    "programmetadata": "programs",
    "electricprofiles8760": "profiles_8760",
    "profiles8760": "profiles_8760",
    "electric8760profiles": "profiles_8760",
    "gasprofilesmonthly": "profiles_gas",
    "gasprofiles": "profiles_gas",
    "gasmonthlyprofiles": "profiles_gas",
}
OPTIONAL_SUFFIXES = (".csv", ".txt", ".parquet")  # in a zip; an upload of its own may also be .xlsx (ReCET reads each by its extension)
UPLOAD_SUFFIXES = (".csv", ".txt", ".parquet", ".xlsx")
SHEET_INPUT = {sheet: name for name, (sheet, _label, _doc) in OPTIONAL.items()}  # workbook sheet -> input name
# Other files a job zip may carry (Jake, 2026-12-12: everything a run needs in one upload): input name -> (its label, the suffixes it
# takes). Avoided costs and a cost-test set of one's own are for analysis runs only; CET outputs make the run a parallel run; RunOptions
# (Setting,Value rows, the API's setting names) sets the run's settings. The workbook takes RunOptions as a sheet; the rest only in a zip.
EXTRA = {
    "acc_electric": ("Electric avoided costs", (".parquet", ".csv")),
    "acc_gas": ("Gas avoided costs", (".parquet", ".csv")),
    "cost_tests": ("Cost-test set", (".yaml", ".yml")),
    "cet_outputs": ("CET outputs to compare with", (".csv", ".txt")),
    "run_options": ("Run options", (".csv", ".txt")),
}
EXTRA_FILE_NAMES = {
    "accelectric": "acc_electric",
    "avoidedcostselectric": "acc_electric",
    "electricavoidedcosts": "acc_electric",
    "accgas": "acc_gas",
    "avoidedcostsgas": "acc_gas",
    "gasavoidedcosts": "acc_gas",
    "costtests": "cost_tests",
    "costtestset": "cost_tests",
    "cetoutputs": "cet_outputs",
    "runoptions": "run_options",
}
# every name a job zip's file may have, for the nearest-name suggestion
KNOWN_NAMES = {
    "measure": "Measure.csv",
    "programcost": "ProgramCost.csv",
    **{k: f"{OPTIONAL[v][0]}.csv" for k, v in OPTIONAL_FILE_NAMES.items()},
    "accelectric": "ACCElectric.parquet",
    "accgas": "ACCGas.csv",
    "costtests": "CostTests.yaml",
    "cetoutputs": "CETOutputs.csv",
    "runoptions": "RunOptions.csv",
}
MAX_MEMBER_BYTES = 1024 * 1024 * 1024  # an optional file's unzipped size, as the engine caps a job zip's (RECET_WEB_MAX_UNZIPPED_MB)


class JobFileError(ValueError):
    """The upload cannot be used; the message says why, for the person who uploaded it."""


@dataclass
class JobInfo:
    measures: str  # the Measure file's name in the zip, or the Measure sheet's name in a workbook
    programcost: str | None
    records: int
    first_year: int | None
    kind: str = ZIP  # ZIP or WORKBOOK
    sheets: tuple[str, ...] = ()  # a workbook's sheets with data rows, by their canonical names (SHEETS)
    optional: dict[str, str] | None = None  # a zip's optional input files: input name -> its file name in the zip
    extras: dict[str, str] | None = None  # a zip's other files (EXTRA): input name -> its file name in the zip
    options: dict[str, str] | None = None  # a workbook's RunOptions sheet: setting -> value


def _stem(filename: str) -> str:
    p = PurePosixPath(filename.replace("\\", "/"))
    stem = re.sub(r"[\s_\-]", "", p.stem).lower()
    return stem.removeprefix("template")


def optional_name(filename: str) -> str | None:
    """The optional input a file is, by its name (None when it is not one)."""
    return OPTIONAL_FILE_NAMES.get(_stem(filename))


def extra_name(filename: str) -> str | None:
    """The other input (EXTRA) a file is, by its name and suffix (None when it is not one). A CET run's own outputs file
    (<job>_outputs.csv) is taken as CET outputs too."""
    suffix = PurePosixPath(filename.replace("\\", "/")).suffix.lower()
    name = EXTRA_FILE_NAMES.get(_stem(filename))
    if name is None and suffix in (".csv", ".txt") and _stem(filename).endswith("outputs"):
        name = "cet_outputs"
    return name if name is not None and suffix in EXTRA[name][1] else None


def suggestion(filename: str) -> str:
    """ " (did you mean RunParameters.csv?)" for a file whose name is close to one a job zip takes, else ""."""
    import difflib

    close = difflib.get_close_matches(_stem(filename), list(KNOWN_NAMES), n=1, cutoff=0.75)
    return f" (did you mean {KNOWN_NAMES[close[0]]}?)" if close else ""


def _skipped(name: str) -> bool:
    p = PurePosixPath(name)
    return "__MACOSX" in p.parts or p.name.startswith(".") or p.name.lower() in SKIPPED_NAMES


def members(z: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    found: dict[str, zipfile.ZipInfo] = {}
    other: list[str] = []
    for info in z.infolist():
        if info.is_dir() or _skipped(info.filename):
            continue
        p = PurePosixPath(info.filename.replace("\\", "/"))
        key = NAMES.get(p.stem.lower()) if p.suffix.lower() in SUFFIXES else None
        if key is None and p.suffix.lower() in OPTIONAL_SUFFIXES:
            key = optional_name(info.filename)
        if key is None:
            key = extra_name(info.filename)
        if key is None or len(p.parts) > 2:
            other.append(info.filename)
            continue
        if key in found:
            own = OPTIONAL[key][1] if key in OPTIONAL else EXTRA[key][0] if key in EXTRA else None
            label = {"measures": "Measure", "programcost": "ProgramCost"}.get(key) or own
            raise JobFileError(f"The zip has more than one {label} file ({found[key].filename} and {info.filename}).")
        if (key in OPTIONAL or key in EXTRA) and info.file_size > MAX_MEMBER_BYTES:
            raise JobFileError(f"{info.filename} is larger than {MAX_MEMBER_BYTES // 1024**2:,} MB unzipped.")
        found[key] = info
    if other:
        shown = ", ".join(f"{o}{suggestion(o)}" for o in other[:5]) + (f" and {len(other) - 5} more" if len(other) > 5 else "")
        raise JobFileError(
            f"The zip may hold only Measure.csv, ProgramCost.csv, ReCET's optional input files ({optional_file_list()}) and "
            f"{extra_file_list()}; it also has {shown}."
        )
    if "measures" not in found:
        raise JobFileError("The zip has no Measure.csv.")
    if any(i.flag_bits & 0x1 for i in found.values()):
        raise JobFileError("The zip is password-protected; upload it without a password.")
    return found


def optional_file_list() -> str:
    return "RunParameters.csv, SWAllocation.csv, Programs.csv, ElectricProfiles8760.csv or GasProfilesMonthly.csv, or .parquet"


def extra_file_list() -> str:
    return "ACCElectric and ACCGas (.parquet or .csv), CostTests.yaml, CETOutputs.csv and RunOptions.csv"


def extract_optional(path: Path, info: JobInfo, folder: Path) -> dict[str, Path]:
    """A zip's optional files copied out to `folder` under fixed names (the member's own path is never used): {input name: file}."""
    return extract_members(path, info.optional or {}, folder)


def extract_members(path: Path, wanted: dict[str, str], folder: Path) -> dict[str, Path]:
    """Members of a zip ({input name: member}) copied out to `folder` under fixed names (the member's own path is never used)."""
    out = {}
    with zipfile.ZipFile(path) as z:
        for name, member in wanted.items():
            suffix = PurePosixPath(member.replace("\\", "/")).suffix.lower()
            dest = folder / f"{name}{'.csv' if suffix == '.txt' else suffix}"
            written = 0
            with z.open(member) as src, open(dest, "wb") as f:
                while chunk := src.read(1 << 20):
                    written += len(chunk)
                    if written > MAX_MEMBER_BYTES:
                        raise JobFileError(f"{member} is larger than {MAX_MEMBER_BYTES // 1024**2:,} MB unzipped.")
                    f.write(chunk)
            out[name] = dest
    return out


def job_only_zip(path: Path, info: JobInfo, dest: Path) -> Path:
    """The job zip the worker takes (Measure.csv and ProgramCost.csv only; ReCET's jobzip refuses any other file): the upload's two
    members copied into a new zip, byte for byte."""
    with zipfile.ZipFile(path) as z, zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as out:
        for member, name in ((info.measures, "Measure.csv"), (info.programcost, "ProgramCost.csv")):
            if member:
                with z.open(member) as src, out.open(name, "w", force_zip64=True) as f:
                    while chunk := src.read(1 << 20):
                        f.write(chunk)
    return dest


def _year(value: str) -> int | None:
    value = (value or "").strip()
    return int(value[:4]) if len(value) >= 4 and value[:4].isdigit() else None


def scan_measures(stream) -> tuple[int, int | None]:
    """(records, earliest claim year) of a Measure file (pipe- or comma-delimited, UTF-8 or cp1252), read line by line."""
    reader = codecs.getreader("utf-8")(stream, errors="replace")
    header = reader.readline().lstrip("﻿")
    if not header.strip():
        raise JobFileError("Measure.csv is empty.")
    sep = "|" if header.count("|") > header.count(",") else ","
    columns = next(csv.reader(io.StringIO(header), delimiter=sep))
    at = next((columns.index(c) for c in YEAR_COLUMNS if c in columns), None)
    records, first = 0, None
    for row in csv.reader(reader, delimiter=sep):
        if not row or not any(cell.strip() for cell in row):
            continue
        records += 1
        if at is not None and at < len(row):
            y = _year(row[at])
            if y is not None and (first is None or y < first):
                first = y
    return records, first


def _sheet_key(name: str) -> str:
    return re.sub(r"[\s_]", "", name).lower()


_SHEET_KEYS = {_sheet_key(n): n for n in SHEETS} | {_sheet_key(old): new for old, new in SHEET_ALIASES.items()}


def is_workbook(z: zipfile.ZipFile) -> bool:
    """An Excel workbook (an .xlsx is itself a zip), told by its contents, not its file name."""
    names = set(z.namelist())
    return "[Content_Types].xml" in names and "xl/workbook.xml" in names


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def inspect_workbook(path: Path) -> JobInfo:
    """A job workbook: its Measure sheet's records and earliest claim year, and which of the engine's sheets have data, read row by row."""
    from openpyxl import load_workbook

    fh = open(path, "rb")  # a file, not its path: openpyxl refuses a path by its extension, and an upload's temporary file has none
    try:
        wb = load_workbook(fh, read_only=True, data_only=True)
    except Exception:  # openpyxl raises several kinds for a file that is not a workbook
        fh.close()
        raise JobFileError("The job file is not a valid Excel workbook (.xlsx).") from None
    try:
        found = {}
        for name in wb.sheetnames:
            canon = _SHEET_KEYS.get(_sheet_key(name))
            if canon is None:
                continue
            if canon in found:
                raise JobFileError(f"The workbook has more than one {canon} sheet ({found[canon]!r} and {name!r}).")
            found[canon] = name
        if "Measure" not in found:
            raise JobFileError(
                "The workbook has no Measure sheet. Name the sheet of measure records Measure, as in the job workbook template."
            )
        counts, first = {}, None
        for canon, name in found.items():
            rows = wb[name].iter_rows(values_only=True)
            header = None
            for r in rows:
                if r and any(c is not None and str(c).strip() for c in r):
                    header = [_cell(c).strip() for c in r]
                    break
            n = 0
            at = next((header.index(c) for c in YEAR_COLUMNS if c in header), None) if header and canon == "Measure" else None
            for r in rows if header else ():
                if not r or not any(_cell(c) for c in r[: len(header)]):
                    continue
                n += 1
                if at is not None and at < len(r):
                    y = _year(_cell(r[at]))
                    if y is not None and (first is None or y < first):
                        first = y
            counts[canon] = n
    finally:
        wb.close()
        fh.close()
    sheets = tuple(c for c in SHEETS if counts.get(c))
    if "Measure" not in sheets:
        raise JobFileError(f"The workbook's {found['Measure']} sheet has no records.")
    return JobInfo(
        found["Measure"], found.get("ProgramCost") if "ProgramCost" in sheets else None, counts["Measure"], first, WORKBOOK, sheets
    )


def inspect(path: Path) -> JobInfo:
    """A job zip or a job workbook, told apart by its contents."""
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise JobFileError(
            "The job file is not a valid .zip or Excel workbook. Zip Measure.csv (and ProgramCost.csv) together, or use the job "
            "workbook (.xlsx), and upload that."
        ) from None
    if is_workbook(z):
        z.close()
        return inspect_workbook(path)
    with z:
        found = members(z)
        try:
            with z.open(found["measures"]) as f:
                records, first = scan_measures(f)
        except (zipfile.BadZipFile, EOFError, NotImplementedError, csv.Error) as e:
            raise JobFileError(f"Measure.csv could not be read: {e}") from None
    optional = {k: v.filename for k, v in found.items() if k in OPTIONAL}
    extras = {k: v.filename for k, v in found.items() if k in EXTRA}
    return JobInfo(
        found["measures"].filename,
        found["programcost"].filename if "programcost" in found else None,
        records,
        first,
        optional=optional,
        extras=extras,
    )


def read_run_options(rows) -> dict[str, str]:
    """RunOptions' Setting,Value rows as {setting: value}; a header row (Setting, Value) and blank rows are skipped. A setting named
    twice is refused."""
    out: dict[str, str] = {}
    for row in rows:
        cells = [str(c).strip() if c is not None else "" for c in row]
        if not cells or not cells[0]:
            continue
        key, value = cells[0], cells[1] if len(cells) > 1 else ""
        if not out and key.lower() == "setting":
            continue
        if key in out:
            raise JobFileError(f"RunOptions names {key} twice.")
        out[key] = value
    return out


def run_options_file(path: Path) -> dict[str, str]:
    """A RunOptions.csv (comma- or pipe-delimited)."""
    text = path.read_bytes().decode("utf-8-sig", errors="replace")
    first = text.splitlines()[0] if text.strip() else ""
    return read_run_options(csv.reader(io.StringIO(text), delimiter="|" if first.count("|") > first.count(",") else ","))


def run_options(path: Path) -> dict[str, str]:
    """The settings a job file carries (a zip's RunOptions.csv or a workbook's RunOptions sheet), {} when it has none. Reads only that
    table: for New run and the API to apply before the run is checked."""
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        return {}
    with z:
        if is_workbook(z):
            return _workbook_options(path)
        member = next(
            (i.filename for i in z.infolist() if not i.is_dir() and not _skipped(i.filename) and extra_name(i.filename) == "run_options"),
            None,
        )
        if member is None:
            return {}
        with z.open(member) as f:
            data = f.read(1 << 20)
    text = data.decode("utf-8-sig", errors="replace")
    first = text.splitlines()[0] if text.strip() else ""
    return read_run_options(csv.reader(io.StringIO(text), delimiter="|" if first.count("|") > first.count(",") else ","))


def _workbook_options(path: Path) -> dict[str, str]:
    from openpyxl import load_workbook

    with open(path, "rb") as fh:
        try:
            wb = load_workbook(fh, read_only=True, data_only=True)
        except Exception:
            return {}
        try:
            name = next((n for n in wb.sheetnames if _sheet_key(n) == "runoptions"), None)
            return read_run_options([[_cell(c) for c in r] for r in wb[name].iter_rows(values_only=True)]) if name else {}
        finally:
            wb.close()


def check_cet_outputs(path: Path) -> None:
    """A CET outputs file to compare a run against (the engine's RunConfig.cet_outputs): a CET run's *_outputs.csv, comma- or
    pipe-delimited, with its CET_ID column (CEInputID also accepted). Only the header is read here; the engine matches the rows."""
    with open(path, "rb") as f:
        head = f.read(65536)
    if not head.strip():
        raise JobFileError("The CET outputs file is empty.")
    try:
        text = head.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = head.decode("cp1252", errors="replace")
    first = text.splitlines()[0]
    names = {c.strip().strip('"').lower() for c in first.split("|" if first.count("|") > first.count(",") else ",")}
    if not names & {"cet_id", "ceinputid"}:
        raise JobFileError("The CET outputs file has no CET_ID column: upload the outputs CSV of the CET run to compare with.")


def preview_names() -> dict:
    """What New run's script needs to name the files of a chosen job zip as the platform will (KNOWN, the stems; labels; suffixes):
    the same rules as members(), shown before the upload."""
    names = {"measure": "Measure records (required)", "programcost": "Program costs"}
    names |= {stem: OPTIONAL[n][1] for stem, n in OPTIONAL_FILE_NAMES.items()}
    names |= {stem: EXTRA[n][0] for stem, n in EXTRA_FILE_NAMES.items()}
    suffixes = {"measure": list(SUFFIXES), "programcost": list(SUFFIXES)}
    suffixes |= {stem: list(OPTIONAL_SUFFIXES) for stem in OPTIONAL_FILE_NAMES}
    suffixes |= {stem: list(EXTRA[n][1]) for stem, n in EXTRA_FILE_NAMES.items()}
    not_used = [stem for stem, n in OPTIONAL_FILE_NAMES.items() if n in ("programs", "sw_factors")]
    analysis = [stem for stem, n in EXTRA_FILE_NAMES.items() if n in ("acc_electric", "acc_gas", "cost_tests")]
    return {
        "labels": names,
        "suffixes": suffixes,
        "known": KNOWN_NAMES,
        "not_used": not_used,
        "analysis_only": analysis,
        "skipped": sorted(SKIPPED_NAMES),
    }

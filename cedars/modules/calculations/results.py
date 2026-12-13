"""A run's Results and Compare tables, built by ReCET's own results code (`recet.results_view`, imported
unchanged) over the group sums the worker keeps beside the measure-level table (`out/_results/group_sums<N>_<file>.parquet`: one row
per PA, program, sector, segment and program year, with every additive output column summed). So a 1,000,000-measure run's Results
open from a file of a few hundred rows, never the measure-level table; ratios are recomputed from the summed benefits and costs.

Files are read from the results area into a local cache (`CALCULATIONS_RESULTS_CACHE`) once per run: an ended run's files never change.
The measure level is offered for runs of up to the engine's MAX_RUN_MEASURE_ROWS (50,000) and reads the kept measure-level parquet.
Without the engine installed the pages say so."""

from __future__ import annotations

import shutil
from functools import lru_cache
from pathlib import Path, PurePosixPath

from django.conf import settings

from cedars.core import storage

from .models import Run

RESULTS_DIR = "_results/"
# The page's headline numbers, as ReCET's own run page shows them (recet/web/app.py Ctx.HEADLINE).
HEADLINE = [
    ("TotalSystemBenefit", "Total system benefit"),
    ("TotalExpenditures", "Budget"),
    ("TRC_ratio", "TRC"),
    ("PAC_ratio", "PAC"),
    ("RIM_ratio", "RIM"),
    ("SCB_ratio", "SCT Base"),
]
# What each tile is, as the run page's "What these numbers are" says it (ReCET's OUTPUT_FIELDS definitions, in short).
HEADLINE_HELP = {
    "Measures": "The measure records the run priced.",
    "TotalSystemBenefit": "Net lifecycle system benefit: every benefit less every supply-type cost, in present-value dollars to the run's "
    "First Year (the other benefits and costs undiscounted).",
    "TotalExpenditures": "The budget: what the programs spend on the measures, their rebates and incentives plus their share of the "
    "program costs, in nominal (undiscounted) dollars.",
    "TRC_ratio": "Total Resource Cost test: TRC benefits over TRC costs, recomputed from the run's summed benefits and costs.",
    "PAC_ratio": "Program Administrator Cost test: PAC benefits over PAC costs, recomputed from the summed benefits and costs.",
    "RIM_ratio": "Ratepayer Impact Measure test: RIM benefits over RIM costs, recomputed from the summed benefits and costs.",
    "SCB_ratio": "Societal Cost Test, base case: SCT benefits over SCT costs (blank on the TRC-only 2021 and 2022 ACCs).",
}
# The headline totals in dollars, shown with "$" as the Results page shows them.
MONEY = {"TotalSystemBenefit", "TotalExpenditures"}


def headline_totals(totals: dict, measures: int | None) -> list[dict]:
    """The run page's tiles from the receipt's portfolio totals, labeled and formatted as the Results page shows them: the measure
    count, then HEADLINE's columns the run has (whole dollars with "$"; ratios to two decimals)."""
    out = [] if measures is None else [{"label": "Measures", "value": f"{int(measures):,}", "help": HEADLINE_HELP["Measures"]}]
    for key, label in HEADLINE:
        if key in totals and totals[key] is not None:
            value = format_total(key, totals[key])
            if key in MONEY and value[:1].isdigit():
                value = "$" + value
            elif key in MONEY and value.startswith("-") and value[1:2].isdigit():
                value = "-$" + value[1:]
            out.append({"label": label, "value": value, "help": HEADLINE_HELP.get(key, "")})
    return out


def format_total(key: str, value) -> str:
    """A receipt total as text: ratios to two decimals, dollars and quantities to the whole number, blank for nothing."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if v != v:  # NaN
        return "–"
    return f"{v:,.2f}" if key.lower().endswith(("_ratio", "ratio", "rationoadmin")) else f"{v:,.0f}"


def other_totals(totals: dict) -> list[tuple[str, str]]:
    """Every other total of the receipt, formatted, for the run page's full list."""
    shown = {k for k, _ in HEADLINE}
    return [(k, format_total(k, v)) for k, v in totals.items() if k not in shown]


class NoResults(Exception):
    """The run has no Results tables; the message says why."""


def engine():
    """recet.results_view, or None when the engine is not installed."""
    try:
        from recet import results_view
    except ImportError:
        return None
    return results_view


def _cache_root() -> Path:
    return Path(getattr(settings, "CALCULATIONS_RESULTS_CACHE", "var/cache/results"))


def acc_parts(run: Run) -> list[str]:
    """The ACCs of a run compared with another ACC (settings compare_with): the run's own first, then the other. Each was priced in
    its own folder, out/run_acc<ACC>/, with its own Results tables (ReCET jobs.run_compare). [] for any other run."""
    other = (run.settings or {}).get("compare_with")
    return [run.acc_version, str(other)] if other else []


def _part(run: Run, acc: str | None) -> str:
    """The folder under out/ whose Results to read: "" for a plain run, run_acc<ACC>/ for one ACC of a comparison (the run's own by
    default)."""
    parts = acc_parts(run)
    if not parts:
        return ""
    return f"run_acc{acc if acc in parts else parts[0]}/"


def _files(run: Run, part: str = "") -> dict[str, str]:
    """{name under out/: storage key} of the run's kept results files (out/[run_acc<ACC>/]_results/...)."""
    prefix = run.storage_prefix + "out/"
    return {f.key[len(prefix) :]: f.key for f in storage.store("results").list(prefix + part + RESULTS_DIR)}


def _fetch(run: Run, key: str) -> Path:
    """A local copy of one of the run's files (downloaded once; an ended run's files never change). Kept under its path in the run's
    folder: the two ACCs of a comparison have files of the same name."""
    rel = key[len(run.storage_prefix) :] if key.startswith(run.storage_prefix) else PurePosixPath(key).name
    dest = _cache_root() / str(run.pk) / PurePosixPath(rel)
    if dest.is_file():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    src = storage.store("results").open(key)
    try:
        with open(tmp, "wb") as f:
            shutil.copyfileobj(src, f, 1 << 20)
    finally:
        src.close()
    tmp.replace(dest)
    return dest


def sources(run: Run, part: str = "") -> dict[str, str | None]:
    """The storage keys of the run's group sums and its measure-level parquet (None when it has none)."""
    rv = engine()
    files = _files(run, part)
    sums = next((k for n, k in sorted(files.items()) if PurePosixPath(n).name.startswith(f"group_sums{rv.CUBE_VERSION}_")), None)
    measures = next(
        (k for n, k in sorted(files.items()) if PurePosixPath(n).name.startswith("measure_level_") and n.endswith(".parquet")), None
    )
    return {"sums": sums, "measures": measures}


@lru_cache(maxsize=16)
def _load(run_pk: str, finished_at: str, part: str = ""):
    import pandas as pd

    rv = engine()
    run = Run.objects.get(pk=run_pk)
    src = sources(run, part)
    if src["sums"]:
        res = rv.RunResults(pd.read_parquet(_fetch(run, src["sums"])))
    elif src["measures"]:
        res = rv.RunResults.from_file(_fetch(run, src["measures"]))  # builds the sums and keeps them beside the cached file
    else:
        raise NoResults("This run wrote no Results tables (a check-inputs-only run, or it stopped early).")
    res.measure_source = src["measures"]
    return res


def load(run: Run, acc: str | None = None):
    """The run's recet.results_view.RunResults (for a comparison with another ACC, `acc`'s, the run's own by default). Raises
    NoResults with the reason when there are none to show."""
    if engine() is None:
        raise NoResults("The Results tables need the ReCET engine package installed on this server (engine/README.md).")
    if run.status != Run.Status.SUCCEEDED:
        ended = {Run.Status.FAILED: "failed", Run.Status.REFUSED: "was refused by the engine", Run.Status.CANCELLED: "was stopped"}
        if run.status in ended:  # an ended run never will have results (UI review 2, #28)
            raise NoResults(f"This run {ended[run.status]}, so it has no results. Its page says why.")
        raise NoResults("Results are shown once the run has finished.")
    return _load(str(run.pk), run.finished_at.isoformat() if run.finished_at else "", _part(run, acc))


def acc_comparison(run: Run) -> dict | None:
    """A comparison run's portfolio comparison (the engine's comparison_summary_acc<A>_vs_acc<B> table) as text cells: {columns,
    rows}. None when the run has none or the engine is not installed here."""
    if not acc_parts(run) or run.status != Run.Status.SUCCEEDED:
        return None
    a, b = acc_parts(run)
    prefix = run.storage_prefix + "out/"
    stem = f"{prefix}comparison_summary_acc{a}_vs_acc{b}."  # list() takes a folder: the summary sits at the top of out/
    key = next((f.key for f in storage.store("results").list(prefix) if f.key.startswith(stem)), None)
    if key is None:
        return None
    try:
        from recet import outputs
    except ImportError:
        return None
    t = outputs.read_table(_fetch(run, key))
    rows = []
    for r in t.itertuples(index=False):
        cells = []
        for v in r:
            if isinstance(v, int | float) and not isinstance(v, bool):
                cells.append(("" if v != v else (f"{v:,.4f}" if abs(v) < 100 else f"{v:,.0f}"), True))
            else:
                cells.append(("" if v is None else str(v), False))
        rows.append(cells)
    return {"columns": [str(c) for c in t.columns], "rows": rows, "file": key[len(prefix) :]}


# The IOU prefixes statewide allocation puts before a statewide program's PrgID (ReCET: "<IOU>_" + PrgID).
ALLOCATED_PREFIXES = ("PGE_", "SCE_", "SDGE_", "SCG_")


@lru_cache(maxsize=64)
def _excluded(run_pk: str, key: str) -> frozenset[str]:
    import csv
    import io

    try:
        src = storage.store("uploads").open(key)
    except Exception:  # noqa: BLE001 - a run whose program table is gone: nothing to leave out
        return frozenset()
    try:
        text = src.read().decode("utf-8-sig")
    finally:
        src.close()
    yes = {"true", "1", "yes", "y", "t"}
    return frozenset(
        (r.get("PrgID") or "").strip()
        for r in csv.DictReader(io.StringIO(text))
        if str(r.get("Exclude_From_CE") or "").strip().lower() in yes and (r.get("PrgID") or "").strip()
    )


def excluded_programs(run: Run) -> frozenset[str]:
    """The PrgIDs flagged Exclude_From_CE in the program table the run was priced with (its inputs' programs.csv, the registry's
    programs as they stood when the run started). Empty for a run without one."""
    key = ((run.inputs or {}).get("programs") or {}).get("key")
    return _excluded(str(run.pk), key) if key else frozenset()


def _is_excluded(prg, excluded: frozenset[str]) -> bool:
    prg = str(prg)
    if prg in excluded:
        return True
    return any(prg.startswith(p) and prg[len(p) :] in excluded for p in ALLOCATED_PREFIXES)


def has_excluded(res, excluded: frozenset[str]) -> bool:
    """Whether any of the run's measures belong to a program in `excluded`."""
    return bool(excluded) and "_prg" in res.sums and bool(res.sums["_prg"].map(lambda p: _is_excluded(p, excluded)).any())


def without_excluded(res, excluded: frozenset[str]):
    """`res` with the measures of the programs in `excluded` left out (the Results page's "Leave out Exclude_From_CE programs"): a
    RunResults over the other programs' group sums, whose measure level drops those programs' rows too."""
    if not has_excluded(res, excluded):
        return res
    rv = engine()
    keep = ~res.sums["_prg"].map(lambda p: _is_excluded(p, excluded))
    out = rv.RunResults(res.sums[keep].reset_index(drop=True), frame=res.frame, path=res.path, cset=res.cset)
    out.measure_source = res.measure_source
    rows = out._measure_rows

    def measure_rows(pa, cols, years=None):
        f = rows(pa, cols, years)
        return f[~f["PrgID"].map(lambda p: _is_excluded(p, excluded))] if "PrgID" in f else f

    out._measure_rows = measure_rows
    return out


def with_measure_rows(run: Run, res):
    """`res` able to show the measure level: its measure-level parquet fetched (only for runs small enough to show it)."""
    if res.path is None and res.measure_source and res.measure_level_available():
        res.path = _fetch(run, res.measure_source)
    return res


def cet_comparison(run: Run, files: list[dict]) -> dict | None:
    """A parallel run's comparison with CET (the engine's cet_comparison_summary_* file): each summed metric's ReCET and CET totals
    over the measures matched by CET_ID, and their ratio. None when the run has none, or the engine is not installed."""
    if "cet_outputs" not in run.inputs or run.status != Run.Status.SUCCEEDED:
        return None
    names = {PurePosixPath(f["name"]).name.split("_", 3)[2] if f["name"].startswith("cet_comparison_") else "": f["name"] for f in files}
    if "summary" not in names:
        return None
    try:
        from recet import outputs
    except ImportError:
        return None
    t = outputs.read_table(_fetch(run, run.storage_prefix + "out/" + names["summary"]))
    rows = []
    for r in t.to_dict("records"):
        ours, cet, ratio = r.get("POC"), r.get("CET"), r.get("POC/CET")
        rows.append(
            {
                "metric": r["metric"],
                "recet": f"{ours:,.0f}",
                "cet": f"{cet:,.0f}",
                "ratio": "" if ratio is None or ratio != ratio else f"{ratio:.4f}",  # NaN: CET's total is 0
            }
        )
    return {"rows": rows, "summary": names["summary"], "measures": names.get("measures")}


def tiles(res, pa: str, years=None) -> list[dict]:
    """The headline numbers for the PA and program years picked: measures, then HEADLINE's columns this run has."""
    rv = engine()
    cat = res.catalog()
    keys = [k for k, _ in HEADLINE if k in cat]
    t = res.table("portfolio", pa, keys, years)
    if not len(t):
        return []
    row, labels = t.iloc[0], dict(HEADLINE)
    out = [{"label": "Measures", "value": f"{int(row['Measures']):,}", "help": "Measures in the tables below"}]
    return out + [{"label": labels[k], "value": rv.format_value(cat[k], row[k]) or "–", "help": cat[k].help or cat[k].label} for k in keys]


def sector_bars(res, pa: str, years=None, limit: int = 12) -> dict | None:
    """Total system benefit by program sector, as bars (widths in percent of the largest value; negative values marked in words)."""
    rv = engine()
    cat = res.catalog()
    key = "TotalSystemBenefit"
    if key not in cat:
        return None
    t = res.table("sector", pa, [key], years)
    if len(t) < 2 or key not in t:
        return None
    t = t.sort_values(key, ascending=False).head(limit)
    top = max(float(t[key].abs().max()), 1e-9)
    bars = [
        {
            "name": str(r["Program sector"]) or "(blank)",
            "value": rv.format_value(cat[key], r[key]),
            "pct": round(100 * abs(float(r[key])) / top, 1),
            "negative": float(r[key]) < 0,
        }
        for _, r in t.iterrows()
    ]
    return {"title": "Total system benefit by program sector", "bars": bars}


def definition(key: str, column) -> str:
    """A Results column's definition: the engine's, else what the column is."""
    return column.help or f"Output column {key}, summed over the measures in each row."


def picker_groups(cat) -> list[tuple[str, list]]:
    """The column picker's groups in the engine's order: [(group, [(key, label, help)])]."""
    rv = engine()
    out: dict[str, list] = {g: [] for g in rv.GROUP_ORDER}
    for k, c in cat.items():
        out[rv.column_group(c)].append((k, rv.display_label(c), definition(k, c)))
    return [(g, items) for g, items in out.items() if items]


def sort_rows(table, column: str, descending: bool):
    """The table sorted on one of its columns (numbers as numbers, blanks last), or unchanged for an unknown column."""
    if column not in table.columns:
        return table
    return table.sort_values(column, ascending=not descending, na_position="last", kind="stable")


def filter_rows(table, text: str):
    """The rows whose text columns contain `text` (case ignored)."""
    text = (text or "").strip().lower()
    if not text or not len(table):
        return table
    import pandas as pd

    textual = [c for c in table.columns if not pd.api.types.is_numeric_dtype(table[c])]
    if not textual:
        return table
    hit = table[textual].astype(str).apply(lambda col: col.str.lower().str.contains(text, regex=False)).any(axis=1)
    return table[hit]


# --- the run page's input check and log (ReCET's own run page shows both: recet/web/app.py check_summary and the Log card)

# Findings that leave measures unpriced, listed first on the card (ReCET web app.UNPRICED_CODES)
UNPRICED_CODES = ("no_electric_profile", "no_electric_profile_2nd", "no_water_profile", "no_gas_profile")
SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
SEVERITY_WORDS = {"error": "Stops the run", "warning": "Warning", "info": "Note"}
LOG_NAME = "log.txt"  # the worker's log, sent beside progress.json while the run runs and kept with its outputs (ReCET 0.1.90)
LOG_PAGE_BYTES = 200_000  # the page shows the log's last 200 KB; the whole log is a download


def _out(run: Run, name: str) -> bytes | None:
    key = run.storage_prefix + "out/" + name
    store = storage.store("results")
    return store.get_bytes(key) if store.exists(key) else None


def input_check(run: Run) -> dict | None:
    """The engine's input check (preflight.json) as the run page shows it: counts by severity, the findings that leave measures
    unpriced, the ACC check, the stats and every finding, errors first. None before the check has run. A run compared with another
    ACC checked its inputs once per ACC, in its own folder (out/run_acc<ACC>/): the card shows the run's own ACC's check, and says so."""
    import json

    part = _part(run, None)
    raw = _out(run, part + "preflight.json") if part else None
    if not raw:
        part, raw = "", _out(run, "preflight.json")
    if not raw:
        return None
    try:
        report = json.loads(raw)
    except ValueError:
        return None
    issues = sorted(report.get("issues") or [], key=lambda i: SEVERITY_ORDER.get(i.get("severity"), 3))
    for i in issues:
        # the energy the finding's records carry: "12,346 first-year net kWh"
        i["impact_text"] = "; ".join(f"{v:,.0f} {k}" for k, v in (i.get("impact") or {}).items() if isinstance(v, int | float))
        i["severity_words"] = SEVERITY_WORDS.get(i.get("severity"), (i.get("severity") or "").capitalize())
        i["examples"] = [str(e) for e in (i.get("examples") or [])][:5]
    n = {k: sum(1 for i in issues if i.get("severity") == k) for k in SEVERITY_ORDER}
    acc = report.get("acc_check") or None
    if acc:
        flagged = [r for r in acc.get("by_acc_and_year") or [] if r.get("status") == "flagged"]
        acc = {**acc, "flagged_rows": flagged} if acc.get("flagged") else None
    return {
        "n": n,
        "issues": issues,
        "unpriced": [i for i in issues if i.get("code") in UNPRICED_CODES and i.get("count")],
        "acc": acc,
        "stats": [(str(k).strip(), v) for k, v in (report.get("stats") or {}).items()],
        "findings_file": part + "preflight_findings.xlsx"
        if storage.store("results").exists(run.storage_prefix + "out/" + part + "preflight_findings.xlsx")
        else "",
        "acc_part": part.removeprefix("run_acc").rstrip("/"),
    }


def run_log(run: Run, limit: int | None = LOG_PAGE_BYTES) -> tuple[str, bool]:
    """The run's log (its last `limit` bytes, cut at a line) and whether it was cut. ("", False) when the worker has sent none."""
    raw = _out(run, LOG_NAME)
    if not raw:
        return "", False
    cut = limit is not None and len(raw) > limit
    if cut:
        raw = raw[-limit:]
        raw = raw[raw.find(b"\n") + 1 :]
    return raw.decode("utf-8", "replace"), cut

import re

from django import forms
from django.core.files.uploadedfile import SimpleUploadedFile

from cedars.core import uploads
from cedars.services.accounts.service import AccessDenied
from cedars.services.refdata import builder, rates
from cedars.services.refdata.models import CostTestBuild, PackVersion
from cedars.services.registry.models import AllocationVersion
from cedars.services.submissions.models import Deadline

from . import output_templates, service
from .models import EngineRelease, OutputTemplate, RunPurpose

ACC_PURPOSES = [
    ("", "Any filing"),
    ("claims", "Claims"),
]
MARKET_EFFECTS = [("0", "0%"), ("0.05", "5% (benefits and costs)")]


def parse_years(text: str) -> list[int]:
    """'2028, 2029', '2028 2029' or a range '2028-2035' (mixed too: '2028-2030, 2035') as a sorted list of years; raises
    ValidationError on anything else."""
    out = []
    text = re.sub(r"\s*[-\u2013\u2014]\s*", "-", text or "")  # "2028 - 2035" and en / em dashes are ranges too
    for part in text.replace(",", " ").split():
        first, dash, last = part.partition("-")
        ends = [first, last] if dash else [first]
        if not all(e.isdigit() and 2000 <= int(e) <= 2100 for e in ends):
            raise forms.ValidationError(f"Write the years as four-digit numbers or a range, e.g. 2028, 2029 or 2028-2035 (got {part!r}).")
        lo, hi = int(ends[0]), int(ends[-1])
        if hi < lo:
            raise forms.ValidationError(f"A range runs from the earlier year to the later one, e.g. 2028-2035 (got {part!r}).")
        out.extend(range(lo, hi + 1))
    return sorted(set(out))


# ReCET's optional input files a rerun may use again (jobfiles.OPTIONAL). New run takes every optional file in the job zip or workbook
# (Jake, 2026-12-12), not as uploads of their own; the job API still takes them on their own.
SUPPLIED_FIELDS = ("run_parameters", "profiles_8760", "profiles_gas")


# New run's fields a run purpose sets (calculations.purposes.FIELDS), by the form's name for each
PURPOSE_FORM_FIELDS = (
    "engine",
    "acc_version",
    "market_effects",
    "base_year",
    "acc_purpose",
    "filing_validation",
    "filing_year",
    "cost_test_set",
    "include_societal",
    "allocate_statewide",
    "allocation_version",
)
PURPOSE_KEY = {"engine": "release", **{f: f for f in PURPOSE_FORM_FIELDS if f != "engine"}}
CHECKBOXES = ("include_societal", "allocate_statewide")
CUSTOM = ""  # the purpose choice for a run that sets every setting itself


def purpose_form_values(version, default_release) -> dict:
    """A purpose version's settings as New run's fields hold them (a select's value, a box's text, a tick as True or False)."""
    from . import purposes

    st = purposes.full(version.settings)
    release = st["release"] or (default_release.release if default_release else "")
    return {
        "engine": f"{release}|recet",
        "acc_version": str(st["acc_version"]),
        "market_effects": "0.05" if st["market_effects"] else "0",
        "base_year": "",
        "acc_purpose": st["acc_purpose"] or "",
        "filing_validation": st["filing_validation"] or "",
        "filing_year": str(st["filing_year"] or ""),
        "cost_test_set": str(st["cost_test_set"] or ""),
        "include_societal": bool(st["include_societal"]),
        "allocate_statewide": bool(st["allocate_statewide"]),
        "allocation_version": str(st["allocation_version"] or ""),
    }


def runnable(purposes, releases) -> list:
    """The purposes the releases here can run: a purpose whose release or ACC is not offered is not offered either."""
    releases = list(releases)
    default = next((r for r in releases if r.default), releases[0] if releases else None)
    out = []
    for p in purposes:
        if p.current is None:
            continue
        v = purpose_form_values(p.current, default)
        release = next((r for r in releases if f"{r.release}|recet" == v["engine"]), None)
        if release is not None and v["acc_version"] in service.accs_for(release, service.RECET):
            out.append(p)
    return out


def _text(v) -> str:
    """A field's value as New run compares it: blank, None and an unticked box are blank; 0.05 and "0.05" are the same."""
    v = getattr(v, "pk", v)
    if v is None or v is False or v == "":
        return ""
    if v is True:
        return "on"
    try:
        return f"{float(v):g}"
    except (TypeError, ValueError):
        return str(v)


def checks_for(kind: str) -> list[str]:
    """The filing checks a run of a purpose of this kind may take: its own kind's or none; an analysis purpose (and Custom) any."""
    if kind == RunPurpose.Kind.ANALYSIS:
        return list(service.FILING_CHECKS)
    return ["", kind]


class NewRunForm(forms.Form):
    """New run: the run purpose, the job file and, under Advanced, every setting. A purpose fills in the settings it sets; a setting the
    person changes wins and makes the run Custom. Every run started here is its starter's own (Jake, 2026-12-12): an organization sees
    only what goes through the filing modules. The API takes the same settings."""

    help_as_info = True  # each field's hint is behind an "i" button beside its label (Jake, 2026-11-09; django/forms/field.html)

    purpose = forms.ChoiceField(
        label="Run purpose",
        required=False,
        help_text="A set of settings the CPUC keeps for one kind of run (a year's claims, a budget filing), listed on Reference data, Run "
        "purposes: the engine, ACC, market effects, filing checks, cost-test set and statewide allocation. Choose Custom to set each one "
        "yourself under Advanced, for an analysis run",
    )
    name = forms.CharField(label="Run name (optional)", max_length=200, required=False, help_text="Defaults based on file name")
    job = forms.FileField(
        label="Job file (.zip or .xlsx)",
        help_text=uploads.limit_text(
            "Measure.csv and, optionally, ProgramCost.csv and any optional file (Optional input files, in Advanced, lists them), zipped "
            "together, or ReCET's job workbook",
            False,
        ),
        validators=[uploads.check_size],
    )
    engine = forms.ChoiceField(label="Calculation engine", help_text="ReCET's own, or an exact replica of a past CET release")
    acc_version = forms.ChoiceField(label="ACC")
    compare_with = forms.ChoiceField(
        label="Compare with another ACC (optional)",
        required=False,
        help_text="Prices the job on this ACC too and writes the per-measure comparison; Results has a tab for each ACC",
    )
    base_year = forms.IntegerField(
        label="First Year (optional)",
        required=False,
        min_value=2000,
        max_value=2100,
        help_text="The year benefits and costs are discounted to; blank is the earliest claim year in the job",
    )
    market_effects = forms.TypedChoiceField(
        label="Market effects",
        choices=MARKET_EFFECTS,
        coerce=float,
        required=False,
        empty_value=None,
        initial="0",
        help_text="Budget filing forecasts use 0% market effects and claims actuals use 5% market effects. Market effects were "
        "established at a default 5% in CPUC decision D.12-11-015. D.19-08-034 further clarified the exclusion of market effects "
        "from forecasts.",
    )
    acc_purpose = forms.ChoiceField(
        label="Priced for",
        required=False,
        choices=ACC_PURPOSES,
        help_text="Records on an ACC that does not apply to their program year are flagged, not stopped",
    )
    allocate_statewide = forms.BooleanField(label="Allocate statewide programs to the IOUs", required=False)
    allocation_version = forms.ModelChoiceField(
        label="Allocation version",
        required=False,
        queryset=AllocationVersion.objects.filter(status=AllocationVersion.Status.CONFIRMED),
        empty_label="The most recent for the job's program year",
    )
    cost_test_set = forms.ModelChoiceField(
        label="Cost-test set",
        required=False,
        queryset=PackVersion.objects.filter(kind=PackVersion.Kind.COST_TESTS).exclude(status=PackVersion.Status.WITHDRAWN),
        empty_label="The set in force for the job's first program year",
        help_text="The cost tests it is priced on (ReCET's own calculation). A draft set is for analysis runs only",
    )
    cost_test_build = forms.ModelChoiceField(
        label="Or one of my cost-test sets",
        required=False,
        queryset=CostTestBuild.objects.none(),
        empty_label="None",
        help_text="A set you built (or one shared with your organization) on Cost-test sets, for an analysis run only, sent as its file",
    )
    filing_validation = forms.ChoiceField(
        label="CEDARS filing checks",
        required=False,
        choices=list(service.FILING_CHECKS.items()),
        help_text="The CEDARS rules the records are checked against; a finding never stops the run. A claims purpose offers the claims "
        "rules or none, a budget filing purpose the budget filing rules or none, Custom every one",
    )
    filing_year = forms.IntegerField(label="Filing year (optional)", required=False, min_value=2000, max_value=2100)
    include_societal = forms.BooleanField(label="Societal cost test (SCB and SCH)", required=False, initial=True)
    components = forms.BooleanField(
        label="Price each ACC component separately",
        required=False,
        help_text="Adds each component's value per measure and a components summary (ReCET's own calculation)",
    )
    emissions = forms.BooleanField(label="Emissions", required=False, initial=True)
    price_what_passes = forms.BooleanField(
        label="Price what passes",
        required=False,
        help_text="Leave out the records with a format problem (a value of the wrong kind, a repeated CEInputID) and price the rest, "
        "instead of stopping the run. Each record left out is listed, with its problem, in a file on the run's page",
    )
    rates_draft = forms.BooleanField(
        label="Price bills on my utility's draft retail rates",
        required=False,
        help_text="Your utility's newest draft on Reference data, Retail rates, in place of its published rates; other utilities keep "
        "theirs. For analysis runs only: not with filing checks or Priced for",
    )
    apply_exclude_from_ce = forms.BooleanField(
        label="Leave Exclude_From_CE programs out of the portfolio summary",
        required=False,
        help_text="They are still priced and in the measure-level file",
    )
    portfolio_8760 = forms.BooleanField(
        label="Combined 8,760 electric load profile",
        required=False,
        help_text="The portfolio's hourly net kWh by PA and climate zone, with its peak hours (ReCET's own calculation)",
    )
    profile_years = forms.CharField(
        label="Years of the combined profile (optional)",
        required=False,
        max_length=60,
        help_text="e.g. 2028-2035, or 2028, 2029; blank is every year the measures cover",
    )
    output_format = forms.ChoiceField(label="Output files", choices=list(service.OUTPUT_FORMATS.items()), initial="csv.zip")
    output_template = forms.ModelChoiceField(
        label="Output template",
        required=False,
        queryset=OutputTemplate.objects.none(),
        empty_label="All columns",
        help_text="The measure-level file's columns, in order; the Results tables still use every column",
    )

    def __init__(self, *args, releases=(), user=None, draft=None, rerun=None, purposes=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.purposes = {p.key: p for p in purposes if p.current is not None}
        self.fields["purpose"].choices = [(k, p.name) for k, p in self.purposes.items()] + [(CUSTOM, "Custom: choose each setting")]
        self.draft = draft
        self.rerun = rerun
        self.kept = []  # a rerun's stored optional inputs offered again: [(name, label, keep field name)]
        if draft is not None:
            del self.fields["job"]  # the draft's tables are the job
        if rerun is not None:  # "Rerun with different settings": the run's own inputs unless others are uploaded
            self.fields["job"].required = False
            self.fields["job"].label = "Another job file (optional)"
            self.fields["job"].help_text = "Leave it empty to run the same job file again"
            for name, label in service.reusable_inputs(rerun):
                field = f"keep_{name}"
                # lower the first letter of a word ("Run parameters"), never of an acronym ("CET outputs" stayed "cET outputs")
                lead = label if label[1:2].isupper() else label[:1].lower() + label[1:]
                self.fields[field] = forms.BooleanField(label=f"Use the run's {lead} again", required=False, initial=True)
                self.kept.append((name, label, field))
        if user is not None:
            self.fields["cost_test_build"].queryset = builder.mine(user).filter(status__in=["building", "offered", "registered"])
            self.fields["cost_test_build"].label_from_instance = lambda b: (
                f"{b}{f' ({b.label})' if b.label else ''}"
                + (f", {b.open_problems} problem{'s' if b.open_problems != 1 else ''}" if b.open_problems else "")
            )
            self.fields["output_template"].queryset = output_templates.visible(user)
            self.fields["output_template"].initial = output_templates.default_for(user)
        if user is None or not rates.has_drafts(user):  # offered only to a utility's rate keepers while it has a draft
            del self.fields["rates_draft"]
        engines, accs = [], set()
        for r in releases:
            for calc in r.calculations:
                engines.append((f"{r.release}|{calc}", f"{service.calculation_label(calc)} (ReCET {r.release})"))
                accs.update(service.accs_for(r, calc))
        self.fields["engine"].choices = engines
        self.fields["acc_version"].choices = [(a, f"{a} ACC") for a in sorted(accs, reverse=True)]
        recet_accs = sorted({a for r in releases for a in service.accs_for(r, service.RECET)}, reverse=True)
        self.fields["compare_with"].choices = [("", "No comparison")] + [(a, f"{a} ACC") for a in recet_accs]
        self.fields["acc_purpose"].choices = service.acc_purposes()
        self.releases = {r.release: r for r in releases}
        self.default_release = next((r for r in releases if r.default), releases[0] if releases else None)
        self.purposes = {p.key: p for p in runnable(self.purposes.values(), releases)}
        self.fields["purpose"].choices = [(k, p.name) for k, p in self.purposes.items()] + [(CUSTOM, "Custom: choose each setting")]
        self.purpose_version = None
        self.purpose_changes: list[str] = []

    # Basic (Jake, 2026-12-12): the purpose, the job file and the name. Every other field is under Advanced.
    JOB_FIELDS = ("purpose", "name", "job")

    def purpose_values(self, key: str) -> dict:
        """The purpose's settings as the fields hold them; Custom's are the form's own starting values."""
        p = self.purposes.get(key or "")
        if p is None:
            return {f: self.initial.get(f, self.fields[f].initial) for f in PURPOSE_FORM_FIELDS}
        return purpose_form_values(p.current, self.default_release)

    def purposes_json(self) -> dict:
        """What the page's script needs to fill the settings in when the purpose changes, to tell when the run is Custom and to name
        the settings changed."""
        return {
            "purposes": {
                k: {
                    "name": p.name,
                    "version": p.current.number,
                    "kind": p.kind,
                    "values": self.purpose_values(k),
                    "checks": checks_for(p.kind),
                }
                for k, p in self.purposes.items()
            },
            "fields": list(PURPOSE_FORM_FIELDS),
            "labels": {f: str(self.fields[f].label).removesuffix(" (optional)") for f in PURPOSE_FORM_FIELDS},
        }

    def _field_text(self, name: str) -> str:
        """A purpose field's value as the page holds it now (posted, or the starting value)."""
        if self.is_bound:
            if name in CHECKBOXES:
                return _text(name in self.data and self.data.get(name) not in ("", "off", "false"))
            return _text(self.data.get(name, ""))
        return _text(self[name].value())

    def changed_from(self, key: str) -> list[str]:
        """The purpose fields the page now holds other values for than purpose `key` sets."""
        want = self.purpose_values(key)
        return [f for f in PURPOSE_FORM_FIELDS if self._field_text(f) != _text(want.get(f))]

    def _words(self, name: str) -> str:
        bf = self[name]
        value = bf.value()
        if name in CHECKBOXES:
            return "On" if value else "Off"
        if name == "base_year":
            return str(value) if value else "The earliest claim year in the job"
        for k, label in bf.field.choices:
            if _text(getattr(k, "value", k)) == _text(value):
                return str(label)
        return str(value or "")

    def uses(self) -> dict:
        """The "This run will use" box: the purpose (or Custom), what the run will be priced with, and the settings changed."""
        key = self["purpose"].value() or CUSTOM
        p = self.purposes.get(key)
        changed = self.changed_from(key) if p else []
        if self.cost_test_build_or_file():
            changed.append("cost_test_set")
        if p is None:
            title = "Custom"
        elif changed:
            title = f"Custom (from {p.name})"
        else:
            title = f"{p.name} (version {p.current.number})"
        statewide = "Not allocated"
        if self._field_text("allocate_statewide"):
            newest = "newest confirmed factors for the job's year"
            statewide = "Allocated to the IOUs, " + (
                self._words("allocation_version") if self._field_text("allocation_version") else newest
            )
        rows = [
            ("Engine", self._words("engine")),
            ("ACC", self._words("acc_version")),
            ("Market effects", self._words("market_effects")),
            ("First Year", self._words("base_year")),
            ("Filing checks", self._words("filing_validation")),
            ("Cost-test set", "Your own set" if self.cost_test_build_or_file() else self._words("cost_test_set")),
            ("Statewide programs", statewide),
            ("Retail rates", self.rates_words()),
        ]
        labels = [str(self.fields[f].label).removesuffix(" (optional)") for f in dict.fromkeys(changed)]
        return {"title": title, "rows": rows, "changed": labels, "custom": p is None or bool(changed)}

    def rates_words(self) -> str:
        """The "This run will use" box's retail rates (new_run.js says the same)."""
        if "rates_draft" in self.fields and self._checked("rates_draft"):
            return "Your utility's newest draft; the other utilities' published rates"
        return "Each utility's published rates for the run's ACC"

    def _checked(self, name: str) -> bool:
        if self.is_bound:
            return self.data.get(name) not in (None, "", "off", "false")
        return bool(self[name].value())

    def cost_test_build_or_file(self) -> bool:
        return bool(self.is_bound and self.data.get("cost_test_build"))

    def _apply_purpose(self, data: dict, options: dict | None = None) -> None:
        """Fill in the settings the person did not change: from the job's RunOptions where it sets them, else from the purpose; and note
        the purpose's settings the run changes (Jake, 2026-12-12: a setting changed on the page wins over RunOptions, which wins over
        the purpose). Changed on the page means the page sent another value than it was filled in with (`purpose_shown`, the purpose
        whose settings the page showed: without scripts a new choice of purpose does not refill the fields, so a value left as it was
        filled in is never taken for a change)."""
        options = options or {}
        key = data.get("purpose") or CUSTOM
        p = self.purposes.get(key)
        shown_key = self.data.get("purpose_shown", key)
        shown = self.purpose_values(shown_key if shown_key in self.purposes or shown_key == CUSTOM else key)
        chosen = {f for f in PURPOSE_FORM_FIELDS if self._field_text(f) != _text(shown.get(f))}
        if p is not None:
            mine = purpose_form_values(p.current, self.default_release)
            for f in PURPOSE_FORM_FIELDS:
                if f not in chosen:
                    data[f] = self._typed(f, mine[f])
        self._apply_options(data, options, chosen)
        if p is None:
            return
        self.purpose_version = p.current
        self.purpose_changes = [PURPOSE_KEY[f] for f in PURPOSE_FORM_FIELDS if _text(data.get(f)) != _text(mine[f])]
        if self.cost_test_build_or_file() and "cost_test_set" not in self.purpose_changes:
            self.purpose_changes.append("cost_test_set")

    @staticmethod
    def _typed(f: str, v):
        """A purpose setting as the form's cleaned data holds it."""
        if f == "market_effects":
            return float(v) if v not in ("", None) else None
        if f in ("base_year", "filing_year"):
            return int(v) if v else None
        if f == "cost_test_set":
            return PackVersion.objects.filter(pk=v).first() if v else None
        if f == "allocation_version":
            return AllocationVersion.objects.filter(pk=v).first() if v else None
        return v

    # RunOptions' settings (service.RUN_OPTIONS, the job API's names) by the field each sets here; release and calculation set the
    # engine together. On New run the purpose chosen on the page is the run's: RunOptions' run_purpose is for the API.
    OPTION_FIELD = {o: o for o in service.RUN_OPTIONS if o not in ("run_purpose", "release", "calculation")}
    YES = {"1", "true", "yes", "y", "on"}
    NO = {"0", "false", "no", "n", "off", ""}

    def _apply_options(self, data: dict, options: dict, chosen: set) -> None:
        """The job's RunOptions, for each setting the person did not change on the page."""
        self.applied_options = []
        if "release" in options or "calculation" in options:
            if "engine" not in chosen:
                release, _, calc = (self.data.get("engine") or "").partition("|")
                engine = f"{options.get('release') or release}|{options.get('calculation') or calc or service.RECET}"
                if engine in {k for k, _ in self.fields["engine"].choices}:
                    data["engine"] = engine
                    self.applied_options += [o for o in ("release", "calculation") if o in options]
                else:
                    self.add_error(None, f"RunOptions: no engine {engine.replace('|', ', ')} here.")
        for option, f in self.OPTION_FIELD.items():
            if option not in options:
                continue
            raw = options[option]
            if f in chosen or (f not in PURPOSE_FORM_FIELDS and self._changed_on_page(f)):
                continue
            try:
                data[f] = self._option_value(f, raw)
            except forms.ValidationError as e:
                self.add_error(None, f"RunOptions: {option} {raw!r}: {' '.join(e.messages)}")
                continue
            self.applied_options.append(option)

    def _changed_on_page(self, f: str) -> bool:
        """Whether the page sent another value for a setting no purpose sets than the page opened with."""
        start = self.initial.get(f, self.fields[f].initial)
        if isinstance(self.fields[f], forms.BooleanField):
            return (f in self.data) != bool(start)
        return _text(self.data.get(f, "")) != _text(start)

    def _option_value(self, f: str, raw: str):
        field = self.fields[f]
        if isinstance(field, forms.BooleanField):
            if raw.strip().lower() in self.YES:
                return True
            if raw.strip().lower() in self.NO:
                return False
            raise forms.ValidationError("write yes or no.")
        if f == "cost_test_set":  # by its id, as the API takes it
            pack = field.queryset.filter(label=raw).order_by("-registered_at").first()
            if pack is None and raw:
                raise forms.ValidationError("no such cost-test set.")
            return pack
        if f == "profile_years":
            return raw
        return field.clean(raw)

    def _advanced(self):
        return [f for f in self if f.name not in self.JOB_FIELDS]

    @property
    def advanced_errors(self) -> list[str]:
        """The Advanced options fields with an error: the disclosure opens itself to show them."""
        return [f.name for f in self._advanced() if f.errors] if self.is_bound else []

    @property
    def advanced_open(self) -> bool:
        return bool(self.advanced_errors)

    def clean(self):
        data = super().clean()
        try:
            options = service.job_options(data.get("job"))
        except AccessDenied as e:
            self.add_error("job", str(e))
            options = {}
        self._apply_purpose(data, options)
        p = self.purposes.get(data.get("purpose") or CUSTOM)
        checks = data.get("filing_validation") or ""
        if p is not None and checks not in checks_for(p.kind):
            self.add_error(
                "filing_validation",
                f"{p.name} is checked against {service.FILING_CHECKS[p.kind].lower()} or none. Choose Custom as the run purpose to "
                f"check the records against {service.FILING_CHECKS[checks].lower()}.",
            )
        engine = data.get("engine", "")
        release, _, calc = engine.partition("|")
        data["release"] = self.releases.get(release)
        data["calculation"] = calc
        data["organisation"] = None  # every run started here is its starter's own (Jake, 2026-12-12)
        if data.get("compare_with") and data.get("compare_with") == data.get("acc_version"):
            self.add_error("compare_with", "Choose an ACC other than the run's own, or no comparison.")
        try:
            data["profile_years"] = parse_years(data.get("profile_years", ""))
        except forms.ValidationError as e:
            self.add_error("profile_years", e)
        build = data.get("cost_test_build")
        if build is not None:
            if build.open_problems:
                self.add_error("cost_test_build", f"{build} has {build.open_problems} problem(s); fix them on its Review step first.")
            elif data.get("cost_test_set"):
                self.add_error("cost_test_build", "Choose one cost-test set: a registered one or one of yours.")
        if data.get("profile_years") and not data.get("portfolio_8760"):
            self.add_error("profile_years", "Tick Combined 8,760 electric load profile to choose its years.")
        return data

    def run_request(self) -> service.RunRequest:
        d = self.cleaned_data
        st = {
            "acc_purpose": d.get("acc_purpose") or None,
            "allocate_statewide": d.get("allocate_statewide") or None,
            "filing_validation": d.get("filing_validation") or None,
            "filing_year": d.get("filing_year"),
            "include_societal": bool(d.get("include_societal")),
            "emissions": bool(d.get("emissions")),
            "compare_with": d.get("compare_with") or None,
            "base_year": d.get("base_year"),
            "market_effects": d.get("market_effects") or None,  # 0% is the engine's default: not sent
            "components": d.get("components") or None,
            "apply_exclude_from_ce": d.get("apply_exclude_from_ce") or None,
            "portfolio_8760": d.get("portfolio_8760") or None,
            "profile_years": d.get("profile_years") or None,
            "preflight_only": bool(self.data.get("preflight_only")) or None,  # the "Check the inputs only" button
            "price_what_passes": d.get("price_what_passes") or None,
            **output_templates.settings_for(d.get("output_template")),
        }
        return service.RunRequest(
            name=d.get("name") or "",
            release=d["release"],
            calculation=d["calculation"],
            acc_version=d["acc_version"],
            output_format=d["output_format"],
            settings=st,
            allocation_version=d.get("allocation_version"),
            cost_test_set=d.get("cost_test_set"),
            cost_tests_file=self._build_file(d.get("cost_test_build")),
            cost_test_build=d.get("cost_test_build"),
            purpose_version=self.purpose_version,
            purpose_changes=tuple(self.purpose_changes),
            options_applied=tuple(getattr(self, "applied_options", ())),
            rates_draft=bool(d.get("rates_draft")),
        )

    @staticmethod
    def _build_file(build):
        """One of the user's own sets as the file the run is priced on: what the builder's Review step downloads."""
        if build is None:
            return None
        return SimpleUploadedFile(builder.file_name(build), builder.to_yaml(build.data), content_type="application/yaml")

    def reused(self) -> list[str]:
        """The rerun's stored inputs to use again: its job file unless another is uploaded, and each optional input kept (ticked) and
        not replaced by an upload."""
        if self.rerun is None:
            return []
        d = self.cleaned_data
        out = [] if d.get("job") else ["job_zip", "workbook"]
        return out + [n for n, _, field in self.kept if d.get(field) and not d.get(n)]


def rerun_initial(run) -> dict:
    """New run's fields as `run` had them, for "Rerun with different settings" (the run's name marked as a rerun)."""
    st = run.settings or {}
    initial = {
        "name": f"{run.name} (rerun)"[:200],
        "engine": f"{run.engine_release}|{run.calculation}",
        "acc_version": run.acc_version,
        "output_format": run.output_format,
        "include_societal": st.get("include_societal", True),
        "emissions": st.get("emissions", True),
        "allocation_version": run.allocation_version_id,
        "market_effects": "0.05" if st.get("market_effects") else "0",
    }
    for k in ("acc_purpose", "allocate_statewide", "filing_validation", "filing_year", "base_year", "price_what_passes"):
        if st.get(k) is not None:
            initial[k] = st[k]
    return initial


class OutputTemplateForm(forms.Form):
    """An output template: its name and its columns in file order (text, one per line), plus columns ticked from the catalog, which are
    added at the end. Works without scripts."""

    name = forms.CharField(label="Name", max_length=output_templates.MAX_NAME)
    columns = forms.CharField(
        label="Columns, in file order",
        required=False,
        widget=forms.Textarea(attrs={"rows": 14, "spellcheck": "false"}),
        help_text="One per line (or separated by commas). Reorder by moving lines; CET names are taken as the field's name.",
    )
    add = forms.MultipleChoiceField(label="Add columns", required=False, widget=forms.CheckboxSelectMultiple)
    shared = forms.BooleanField(label="Offer it to everyone", required=False)
    make_default = forms.BooleanField(label="Start my new runs with this template", required=False)

    def __init__(self, *args, catalog=None, can_share=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.catalog = catalog or output_templates.Catalog()
        self.fields["add"].choices = [(f.name, f.name) for _g, fields in self.catalog.groups for f in fields]
        if not can_share:
            del self.fields["shared"]

    def picked(self) -> list[str]:
        """The columns as saved: the text's, then the ticked ones not already in it."""
        d = self.cleaned_data
        return output_templates.parse(d.get("columns", "")) + list(d.get("add") or [])


def parse_calculations(text: str) -> dict[str, list[str]]:
    """{"recet": ["2024", "2026"], "cet-25.1": ["2024"]} from the Calculations box: one "calculation: ACC, ACC" per line, the calculation
    by its code or the name the releases table shows it by."""
    out: dict[str, list[str]] = {}
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        name, sep, accs = line.partition(":")
        years = [a.strip() for a in accs.replace(";", ",").split(",") if a.strip()]
        if not sep or not years:
            raise forms.ValidationError(f"Write each line as calculation: ACC, ACC, e.g. recet: 2024, 2026 (got {line.strip()!r}).")
        code = service.calculation_code(name)
        if not code:
            raise forms.ValidationError(
                f"{name.strip()!r} is not a calculation. Use recet (ReCET's own) or cet-<release> for a CET replica, e.g. cet-25.1."
            )
        bad = [y for y in years if not (y.isdigit() and len(y) == 4)]
        if bad:
            raise forms.ValidationError(f"Name each ACC by its year, e.g. 2024 (got {', '.join(bad)} for {code}).")
        if code in out:
            raise forms.ValidationError(f"{code} is on two lines; put its ACCs on one.")
        out[code] = years
    if not out:
        raise forms.ValidationError("Name at least ReCET's own calculation and its ACCs, e.g. recet: 2024, 2026.")
    if service.RECET not in out:
        raise forms.ValidationError('Add ReCET\'s own calculation: a line "recet: " followed by its ACCs, e.g. recet: 2024, 2026.')
    return out


STANDARD_ACCS = ("2020", "2021", "2022", "2024", "2026")  # the ACCs ReCET carries; any other year a release has is offered too
EXTRA_ROWS = 1  # an empty calculation row below a release's own, for adding one without scripts


def acc_years() -> list[str]:
    """The ACC years to tick: ReCET's, and every year a release already names (CET replicas reach back to 2017)."""
    years = set(STANDARD_ACCS)
    for accs in EngineRelease.objects.values_list("accs", flat=True):
        for values in (accs or {}).values():
            years.update(str(y) for y in values)
    return sorted(years)


def known_calculations() -> list[str]:
    """ReCET's own first, then every CET replica a release offers: the suggestions in each row's Calculation box."""
    seen = {c for cs in EngineRelease.objects.values_list("calculations", flat=True) for c in (cs or [])}
    return [service.RECET, *sorted(seen - {service.RECET})]


class EngineReleaseChangeForm(forms.Form):
    """What a release offers and how it is run; its number never changes (its runs name it). Its calculations are rows: each row a
    calculation (recet, or cet-25.1 for a CET replica) with its ACCs ticked from a list, and a box for an ACC year the list lacks. A posted
    `calculations` text ("recet: 2024, 2026" a line, as the form took them before) is still read."""

    image = forms.CharField(label="Worker image (optional)", max_length=300, required=False)
    batch_job_definition = forms.CharField(label="AWS Batch job definition (optional)", max_length=200, required=False)
    notes = forms.CharField(label="Notes", required=False, widget=forms.Textarea(attrs={"rows": 2}))
    reason = forms.CharField(
        label="Why it is changed",
        max_length=300,
        help_text="Kept in the audit trail, e.g. the data pack that added an ACC.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        initial = self.initial.get("calculations") or {}
        if isinstance(initial, str):
            try:
                initial = parse_calculations(initial) if initial.strip() else {}
            except forms.ValidationError:
                initial = {}
        years = acc_years()
        if self.is_bound:
            count = len({k.split("_", 1)[1] for k in self.data if k.startswith("calc_") and k[5:].isdigit()})
        else:
            count = len(initial) + EXTRA_ROWS
        count = max(count, 1)
        self.calculation_codes = known_calculations()
        rows = list(initial.items())
        self.row_names = []
        for i in range(count):
            code, accs = rows[i] if i < len(rows) else ("", [])
            self.fields[f"calc_{i}"] = forms.CharField(
                label="Calculation",
                required=False,
                max_length=40,
                initial=code,
                help_text="recet for ReCET's own, or cet- and the CET release for a replica, e.g. cet-25.1" if i == 0 else "",
                widget=forms.TextInput(attrs={"list": "calculation-codes", "autocomplete": "off"}),
            )
            self.fields[f"accs_{i}"] = forms.MultipleChoiceField(
                label="ACCs it has",
                required=False,
                choices=[(y, f"{y} ACC") for y in sorted(set(years) | set(accs))],
                initial=list(accs),
                widget=forms.CheckboxSelectMultiple,
            )
            self.fields[f"more_{i}"] = forms.CharField(
                label="Another ACC year (optional)", required=False, max_length=60, help_text="Years separated by commas, e.g. 2028"
            )
            self.row_names.append((f"calc_{i}", f"accs_{i}", f"more_{i}"))
        self.order_fields([n for n in self.fields if n == "release"] + [n for names in self.row_names for n in names])

    @property
    def lead_fields(self):
        """The fields above the calculation rows (the release's number on Add a release)."""
        return [self[n] for n in self.fields if n == "release"]

    @property
    def rest_fields(self):
        rows = {n for names in self.row_names for n in names}
        return [self[n] for n in self.fields if n != "release" and n not in rows]

    def calculation_rows(self):
        """Each row's (number, calculation box, ACC ticks, other years box), for the template."""
        return [(i + 1, self[c], self[a], self[m]) for i, (c, a, m) in enumerate(self.row_names)]

    def clean(self):
        d = super().clean()
        if "calculations" in self.data:  # the earlier form's text, one "calculation: ACC, ACC" a line
            try:
                d["calculations"] = parse_calculations(self.data["calculations"])
            except forms.ValidationError as e:
                self.add_error(None, e)
            return d
        out: dict[str, list[str]] = {}
        for calc, accs, more in self.row_names:
            name = (d.get(calc) or "").strip()
            extra = [y.strip() for y in (d.get(more) or "").replace(";", ",").split(",") if y.strip()]
            bad = [y for y in extra if not (y.isdigit() and len(y) == 4)]
            if bad:
                self.add_error(more, f"Name each ACC by its year, e.g. 2028 (got {', '.join(bad)}).")
                continue
            years = sorted(set(d.get(accs) or []) | set(extra))
            if not name:
                if years:
                    self.add_error(calc, "Name the calculation these ACCs are for, or untick them.")
                continue
            code = service.calculation_code(name)
            if not code:
                self.add_error(calc, f"{name!r} is not a calculation. Use recet (ReCET's own) or cet- and a CET release, e.g. cet-25.1.")
                continue
            if code in out:
                self.add_error(calc, f"{code} is in two rows; tick all its ACCs in one.")
                continue
            if not years:
                self.add_error(accs, f"Tick at least one ACC for {code}.")
                continue
            out[code] = years
        if not self.errors:
            if not out:
                self.add_error("calc_0", "Name at least ReCET's own calculation (recet) and tick its ACCs.")
            elif service.RECET not in out:
                self.add_error(None, "Add ReCET's own calculation: a row with recet and its ACCs ticked.")
        d["calculations"] = out
        return d


class EngineReleaseForm(EngineReleaseChangeForm):
    release = forms.CharField(label="ReCET release", max_length=40, help_text="The version number only, e.g. 0.1.90")
    default = forms.BooleanField(label="Make it the default for new runs", required=False)
    retire_previous = forms.BooleanField(label="Retire the release it replaces as the default", required=False)
    reason = forms.CharField(
        label="Why it is added",
        max_length=300,
        help_text="Kept in the audit trail, e.g. the release's change or the decision that calls for it.",
    )
    field_order = ["release", "default", "retire_previous", "image", "batch_job_definition", "notes", "reason"]

    def __init__(self, *args, current_default=None, **kwargs):
        # a new release usually offers what the default does: start from its calculations and ACCs
        kwargs.setdefault("initial", {"calculations": service.calculations_text(current_default)})
        super().__init__(*args, **kwargs)
        if current_default is None:
            del self.fields["retire_previous"]
        else:
            self.fields["retire_previous"].label = f"Retire {current_default}, the current default (its runs keep naming it)"
            self.fields["retire_previous"].help_text = "Only when this release is made the default."

    def clean_release(self):
        number = service.release_number(self.cleaned_data["release"])
        if not number:
            raise forms.ValidationError(f"Name the release by its version number, e.g. 0.1.90 (got {self.cleaned_data['release']!r}).")
        return number


class RunPurposeForm(forms.Form):
    """A run purpose: its details (name, kind, description, order, the dates it is offered) and the settings a run of it takes. A change
    to the settings is a new version; the reason is kept in the audit trail. `key` only when it is added (it never changes)."""

    key = forms.SlugField(
        label="Short name",
        max_length=60,
        help_text="Used by the API and job files, e.g. 2026-claims: lower-case letters, digits and dashes. It never changes.",
    )
    name = forms.CharField(label="Name", max_length=120, help_text="As New run lists it, e.g. 2026 Claims")
    kind = forms.ChoiceField(label="Kind", choices=RunPurpose.Kind.choices)
    description = forms.CharField(label="Description (optional)", required=False, max_length=1000, widget=forms.Textarea(attrs={"rows": 2}))
    position = forms.IntegerField(label="Order on the list", min_value=0, max_value=32767, initial=100, help_text="Smallest first")
    offered_from = forms.DateField(label="Offered from (optional)", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    offered_until = forms.DateField(label="Offered through (optional)", required=False, widget=forms.DateInput(attrs={"type": "date"}))
    deadline = forms.ModelChoiceField(
        label="Filing it is for (optional)",
        required=False,
        queryset=Deadline.objects.active().order_by("due_at"),
        empty_label="None: not for one filing",
        help_text="Its engine release is pinned now; a change after the filing is due is a correction, shown on the purpose page",
    )
    release = forms.ChoiceField(label="Engine release", required=False)
    acc_version = forms.ChoiceField(label="ACC")
    market_effects = forms.TypedChoiceField(label="Market effects", choices=MARKET_EFFECTS, coerce=float, initial="0")
    acc_purpose = forms.ChoiceField(label="Priced for", required=False, choices=ACC_PURPOSES)
    filing_validation = forms.ChoiceField(label="CEDARS filing checks", required=False, choices=list(service.FILING_CHECKS.items()))
    filing_year = forms.IntegerField(
        label="Filing year (optional)",
        required=False,
        min_value=2000,
        max_value=2100,
        help_text="For the rules that name a filing's year; blank: each record's claim year",
    )
    cost_test_set = forms.ModelChoiceField(
        label="Cost-test set",
        required=False,
        queryset=PackVersion.objects.filter(kind=PackVersion.Kind.COST_TESTS).exclude(status=PackVersion.Status.WITHDRAWN),
        empty_label="The set in force for the job's first program year",
    )
    include_societal = forms.BooleanField(label="Societal cost test (SCB and SCH)", required=False, initial=True)
    allocate_statewide = forms.BooleanField(label="Allocate statewide programs to the IOUs", required=False)
    allocation_version = forms.ModelChoiceField(
        label="Allocation version",
        required=False,
        queryset=AllocationVersion.objects.filter(status=AllocationVersion.Status.CONFIRMED),
        empty_label="The most recent for the job's program year",
    )
    reason = forms.CharField(label="Why", max_length=500, help_text="Kept in the audit trail with the change")

    DETAILS = ("key", "name", "kind", "description", "position", "offered_from", "offered_until", "deadline")

    def __init__(self, *args, adding=True, correcting=False, releases=(), **kwargs):
        super().__init__(*args, **kwargs)
        if not adding:
            del self.fields["key"]
            self.fields["reason"].help_text = "Kept in the audit trail. A change to the settings makes a new version of the purpose."
        if correcting:  # its filing is due: the change is a correction, its explanation shown with the version (Jake, 2026-12-13)
            self.fields["reason"].label = "What is corrected, and why"
            self.fields["reason"].help_text = (
                "Shown on the purpose page with the new version and kept in the audit trail. Say whether runs already made "
                "for the filing should be run again."
            )
        self.fields["release"].choices = [("", "The default release")] + [(r.release, f"ReCET {r.release}") for r in releases]
        accs = sorted({a for r in releases for a in service.accs_for(r, service.RECET)}, reverse=True)
        self.fields["acc_version"].choices = [(a, f"{a} ACC") for a in accs]
        self.fields["acc_purpose"].choices = service.acc_purposes()

    @property
    def detail_fields(self):
        return [self[n] for n in self.DETAILS if n in self.fields]

    @property
    def setting_fields(self):
        return [self[n] for n in self.fields if n not in self.DETAILS and n != "reason"]

    def settings(self) -> dict:
        d = self.cleaned_data
        return {
            "release": d.get("release") or "",
            "acc_version": d["acc_version"],
            "market_effects": d.get("market_effects") or 0.0,
            "acc_purpose": d.get("acc_purpose") or "",
            "filing_validation": d.get("filing_validation") or "",
            "filing_year": d.get("filing_year"),
            "cost_test_set": d["cost_test_set"].pk if d.get("cost_test_set") else None,
            "include_societal": bool(d.get("include_societal")),
            "allocate_statewide": bool(d.get("allocate_statewide")),
            "allocation_version": d["allocation_version"].pk if d.get("allocation_version") else None,
        }

    def details(self) -> dict:
        d = self.cleaned_data
        return {n: d.get(n) for n in self.DETAILS if n in self.fields and n != "key"}


def purpose_initial(p) -> dict:
    """A purpose's form as it stands: its details and its current version's settings."""
    from . import purposes

    st = purposes.full(p.current.settings if p.current else {})
    return {
        "name": p.name,
        "kind": p.kind,
        "description": p.description,
        "position": p.position,
        "offered_from": p.offered_from,
        "offered_until": p.offered_until,
        "deadline": p.deadline_id,
        "release": st["release"],
        "acc_version": st["acc_version"],
        "market_effects": "0.05" if st["market_effects"] else "0",
        "acc_purpose": st["acc_purpose"],
        "filing_validation": st["filing_validation"],
        "filing_year": st["filing_year"],
        "cost_test_set": st["cost_test_set"],
        "include_societal": st["include_societal"],
        "allocate_statewide": st["allocate_statewide"],
        "allocation_version": st["allocation_version"],
    }

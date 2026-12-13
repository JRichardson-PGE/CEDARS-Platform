"""The limits people meet in CEDARS ("the UI shall always show current limits"), each read from the setting that enforces it,
so the public Limits page (/limits/) and the text beside each upload field say what the site does now. A planned change to a limit is
a release note's change naming the limit (models.Change.limit); the Limits page shows it as coming, with its date.

A new limit people can meet goes in LIMITS, read from its setting (never a copy of the number). An editable limit (`editable`, with
its `bounds`) is one a CPUC system administrator may change on Change limits (/limits/manage/, service.set_limit): its value is the
newest LimitChange for it, else its setting, which is then only the first-run default. Code that enforces it reads `value(key)`."""

from collections.abc import Callable
from dataclasses import dataclass

from django.conf import settings


def _rate(text: str) -> str:
    """DRF's "120/minute" as "120 calls a minute"."""
    try:
        n, per = text.split("/", 1)
    except ValueError:
        return text
    per = {"s": "second", "sec": "second", "m": "minute", "min": "minute", "h": "hour", "d": "day"}.get(per, per)
    return f"{int(n):,} calls a {per}"


def _rates() -> dict:
    return settings.REST_FRAMEWORK.get("DEFAULT_THROTTLE_RATES", {})


def _edit_rows():
    """Edit inputs' cap is the engine's own (ReCET's editor.MAX_EDIT_ROWS); None where the engine is not installed."""
    try:
        from recet import editor
    except ImportError:
        return None
    return editor.MAX_EDIT_ROWS


def _changed(key: str) -> int | None:
    """The value a CPUC system administrator set for an editable limit, or None for its setting (none set, or set back to it)."""
    from .models import LimitChange

    row = LimitChange.objects.filter(key=key).order_by("-changed_at", "-pk").values_list("value", flat=True).first()
    return row


def _editable(key: str, setting: str) -> Callable[[], int]:
    def read() -> int:
        v = _changed(key)
        return getattr(settings, setting) if v is None else v

    return read


@dataclass(frozen=True)
class Limit:
    key: str
    label: str
    group: str
    value: Callable[[], object]  # read when shown
    unit: str  # after the number: "MB", "files", "rows" ...; "" when value() is already text
    applies: str  # where it applies
    over: str  # what happens over it
    setting: str  # the setting that sets it (for administrators); for an editable limit, its first-run default
    editable: bool = False  # a CPUC system administrator may change it on Change limits
    bounds: tuple[int, int] | None = None  # an editable limit's lowest and highest value

    def default(self):
        """An editable limit's setting: the value it goes back to."""
        return getattr(settings, self.setting)

    def current(self) -> str:
        v = self.value()
        if v is None:
            return "Set by the calculation engine"
        if isinstance(v, int):
            return f"{v:,} {self.unit}".strip()
        return f"{v} {self.unit}".strip()


UPLOADS, RUNS, DOWNLOADS, API = "Uploads", "Calculations", "Downloads", "The API and signing in"
LIMITS = [
    Limit(
        "upload_mb",
        "Size of each uploaded file",
        UPLOADS,
        lambda: settings.CEDARS_UPLOAD_MAX_MB,
        "MB",
        "Each file uploaded to Budgets, Claims or Monthly reports, and a calculation job's .zip (pages and API).",
        "The upload is refused, naming the file and its size. Split a table into parts (Measure_1.csv, Measure_2.csv) across files.",
        "CEDARS_UPLOAD_MAX_MB",
    ),
    Limit(
        "upload_files",
        "Files in one filing upload",
        UPLOADS,
        lambda: settings.CEDARS_UPLOAD_MAX_FILES,
        "files",
        "One upload to Budgets, Claims or Monthly reports (joined into one filing), and the files on one comment on a filing.",
        "The upload is refused. Put more tables in a .zip.",
        "CEDARS_UPLOAD_MAX_FILES",
    ),
    Limit(
        "upload_unzipped_mb",
        "Size of an uploaded .zip or workbook once unpacked",
        UPLOADS,
        lambda: settings.CEDARS_UPLOAD_MAX_UNZIPPED_MB,
        "MB",
        "All the files inside one .zip or Excel workbook uploaded to Budgets, Claims, Monthly reports or the PII upload, or sent as a "
        "correction, counted together.",
        "The upload is refused before anything in it is read, naming the size. Split the tables across files.",
        "CEDARS_UPLOAD_MAX_UNZIPPED_MB",
    ),
    Limit(
        "restatement_acc_file_mb",
        "Size of a restatement's ACC by claim file",
        UPLOADS,
        _editable("restatement_acc_file_mb", "RESTATEMENT_ACC_FILE_MAX_MB"),
        "MB",
        "The optional file of ClaimIDs and ACCs uploaded with a restatement of confirmed claims, read while you wait.",
        "The restatement is refused, naming the limit. Restate on one ACC, or name fewer claims.",
        "RESTATEMENT_ACC_FILE_MAX_MB",
        editable=True,
        bounds=(1, 1024),
    ),
    Limit(
        "checker_mb",
        "Size of a file checked before upload",
        UPLOADS,
        _editable("checker_mb", "CEDARS_CHECKER_MAX_MB"),
        "MB",
        "The pre-upload checker (Rules, Check a file) and POST /api/v1/rules/check, which read the file while you wait.",
        "The check is refused, naming the file and its size. Check the table in parts.",
        "CEDARS_CHECKER_MAX_MB",
        editable=True,
        bounds=(1, 150),
    ),
    Limit(
        "check_wait_seconds",
        "Time to wait for a check while you wait",
        UPLOADS,
        _editable("check_wait_seconds", "RULES_CHECK_WAIT_SECONDS"),
        "seconds",
        "The rules run by the worker of the engine release a filing's specification version names, when the page waits for them: the "
        "pre-upload checker, a correction of a few records, the check of example files and the impact test. A filing's upload never "
        "waits: its page shows the check while it runs.",
        "The page says the rules were not checked yet and why. Check again in a minute; a correction is then checked as a whole.",
        "RULES_CHECK_WAIT_SECONDS",
        editable=True,
        bounds=(10, 600),
    ),
    Limit(
        "queued_check_records",
        "Records checked while you wait",
        UPLOADS,
        _editable("queued_check_records", "QUEUED_CHECK_RECORDS"),
        "records",
        "An upload to Budgets, Claims or Monthly reports, a PII upload, or Check again, counting the records it reads (for Claims, the "
        "year to date it is compiled over too).",
        "The upload is kept and checked by a worker instead of while you wait: the filing's page shows its place in the queue, then "
        "what the check found.",
        "QUEUED_CHECK_RECORDS",
        editable=True,
        bounds=(100, 10_000_000),
    ),
    Limit(
        "queued_check_mb",
        "Size of an upload checked while you wait",
        UPLOADS,
        _editable("queued_check_mb", "QUEUED_CHECK_MB"),
        "MB",
        "The same uploads, by what their files unpack to.",
        "The upload is checked by a worker instead of while you wait, as above.",
        "QUEUED_CHECK_MB",
        editable=True,
        bounds=(1, 1024),
    ),
    Limit(
        "queued_checks_at_once",
        "Queued checks run at the same time",
        UPLOADS,
        _editable("queued_checks_at_once", "QUEUED_CHECKS_AT_ONCE"),
        "checks",
        "Uploads checked by a worker (over either limit above), across every organization.",
        "Later uploads wait their turn; the filing's page shows how many are ahead.",
        "QUEUED_CHECKS_AT_ONCE",
        editable=True,
        bounds=(1, 50),
    ),
    Limit(
        "correction_rows",
        "Records in one partial correction",
        UPLOADS,
        lambda: settings.CEDARS_CORRECTION_MAX_ROWS,
        "records",
        "A partial correction of a draft filing's records (only the changed and new records, and the ones it deletes).",
        "The correction is refused before anything changes. Upload the whole corrected file instead.",
        "CEDARS_CORRECTION_MAX_ROWS",
    ),
    Limit(
        "correction_list",
        "Records listed on a correction page",
        UPLOADS,
        lambda: settings.CEDARS_CORRECTION_LIST_ROWS,
        "records",
        "The records with findings and the records found on Correct records, and the changes a partial correction's preview lists.",
        "The rest are counted: narrow the search, or download a preview's every change as CSV.",
        "CEDARS_CORRECTION_LIST_ROWS",
    ),
    Limit(
        "finding_records",
        "Records listed under each rule on a filing page",
        UPLOADS,
        lambda: settings.CEDARS_FINDING_RECORDS_SHOWN,
        "records",
        "A filing page's findings, grouped by rule: the records each rule found, with a link to correct each one.",
        "The rest are counted under the rule: every finding is in the findings CSV, and Correct records lists them all.",
        "CEDARS_FINDING_RECORDS_SHOWN",
    ),
    Limit(
        "correction_codes",
        "Codes suggested for a field on a record's page",
        UPLOADS,
        lambda: settings.CEDARS_CORRECTION_LIST_CODES,
        "codes",
        "A field whose value comes from a value list offers the list's codes as you type, when the list has no more codes than this.",
        "A longer list is not suggested: the field links to the list's page, where its codes can be searched.",
        "CEDARS_CORRECTION_LIST_CODES",
    ),
    Limit(
        "document_mb",
        "Size of each document file",
        UPLOADS,
        lambda: settings.DOCUMENTS_MAX_FILE_MB,
        "MB",
        "A document version's main file and each attachment, and each file attached to a comment on a filing.",
        "The file is refused.",
        "DOCUMENTS_MAX_FILE_MB",
    ),
    Limit(
        "comment_chars",
        "Length of a comment on a filing",
        UPLOADS,
        lambda: settings.CEDARS_COMMENT_MAX_CHARS,
        "characters",
        "One comment on a budget filing, monthly report or claims version, or what happened in one test of a test script.",
        "The comment is refused. Post it in parts.",
        "CEDARS_COMMENT_MAX_CHARS",
    ),
    Limit(
        "feedback_chars",
        "Length of a feedback message",
        UPLOADS,
        lambda: settings.CEDARS_FEEDBACK_MAX_CHARS,
        "characters",
        "One message sent from a page's Feedback link.",
        "The message is refused. Send it in parts.",
        "CEDARS_FEEDBACK_MAX_CHARS",
    ),
    Limit(
        "feedback_per_hour",
        "Feedback messages one person sends an hour",
        UPLOADS,
        lambda: settings.CEDARS_FEEDBACK_PER_HOUR,
        "messages",
        "Messages sent from the Feedback link by one account, or from one address while signed out.",
        "The message is refused until the hour has passed.",
        "CEDARS_FEEDBACK_PER_HOUR",
    ),
    Limit(
        "feedback_screenshot_mb",
        "Size of a screenshot sent with feedback",
        UPLOADS,
        lambda: settings.CEDARS_FEEDBACK_SCREENSHOT_MB,
        "MB",
        "The screenshot, taken from the page or chosen as a PNG or JPEG file, sent with one message from the Feedback form.",
        "The message is not sent. Take the screenshot of a smaller part of the page, or choose a smaller file.",
        "CEDARS_FEEDBACK_SCREENSHOT_MB",
    ),
    Limit(
        "load_shape_mb",
        "Size of a load shape upload",
        UPLOADS,
        lambda: settings.LOAD_SHAPE_MAX_UPLOAD_MB,
        "MB",
        "A measure package's load shapes (CSV, or a ZIP holding one), in Impact profiles.",
        "The upload is rejected with finding LS-F02.",
        "LOAD_SHAPE_MAX_UPLOAD_MB",
    ),
    Limit(
        "load_shape_unzipped_mb",
        "Size of the CSV inside a load shape ZIP",
        UPLOADS,
        lambda: settings.LOAD_SHAPE_MAX_UNZIPPED_MB,
        "MB",
        "The CSV file inside a zipped load shape upload.",
        "The upload is rejected with finding LS-F02.",
        "LOAD_SHAPE_MAX_UNZIPPED_MB",
    ),
    Limit(
        "custom_profile_mb",
        "Size of a custom impact profile file",
        UPLOADS,
        lambda: settings.IMPACT_PROFILES_CUSTOM_MAX_MB,
        "MB",
        "A PA's own impact profile, in Impact profiles.",
        "The file is rejected with finding LS-F02.",
        "IMPACT_PROFILES_CUSTOM_MAX_MB",
    ),
    Limit(
        "retail_rates_mb",
        "Size of a retail rates file",
        UPLOADS,
        lambda: settings.RETAIL_RATES_MAX_MB,
        "MB",
        "A utility's retail rates for one ACC, uploaded on Reference data, Retail rates.",
        "The file is refused, naming the limit. A utility's rates for one ACC are a few thousand rows.",
        "RETAIL_RATES_MAX_MB",
    ),
    Limit(
        "run_records",
        "Measures in one calculation run",
        RUNS,
        lambda: settings.CALCULATIONS_MAX_RECORDS,
        "measures",
        "Every run: New run, the API, and the runs that price budget filings, claims and monthly reports.",
        "The run is refused before pricing (too_many_records). Split the job.",
        "CALCULATIONS_MAX_RECORDS",
    ),
    Limit(
        "excel_measures",
        "Measures in a run written as Excel",
        RUNS,
        lambda: settings.CALCULATIONS_EXCEL_MAX_MEASURES,
        "measures",
        "New run and the API, when Excel is chosen for the output files.",
        "A larger run's outputs are written as CSV in zip files instead; New run switches the choice and the run's page says why.",
        "CALCULATIONS_EXCEL_MAX_MEASURES",
    ),
    Limit(
        "queued_runs",
        "Runs one account may have waiting or running",
        RUNS,
        _editable("queued_runs", "CALCULATIONS_MAX_QUEUED_PER_ACCOUNT"),
        "runs",
        "New run and the API, for each person's own runs and the runs they start for their organization. A filing's pricing runs "
        "are never counted or refused.",
        "The new run is refused until one of yours finishes or you stop one.",
        "CALCULATIONS_MAX_QUEUED_PER_ACCOUNT",
        editable=True,
        bounds=(1, 100),
    ),
    Limit(
        "run_notice_seconds",
        "Run length before a finished notice",
        RUNS,
        _editable("run_notice_seconds", "CALCULATIONS_NOTICE_AFTER_SECONDS"),
        "seconds",
        'Every run, counted from when it was started (queued) to when it ended: a run that finished sends its owner "Your run '
        'finished" on Notifications (and by email if they chose) only when it took longer than this. A failed or refused run always '
        "sends its notice.",
        "Nothing is refused: a run that finishes sooner sends no notice. Its page shows the results, and a filing's page updates itself.",
        "CALCULATIONS_NOTICE_AFTER_SECONDS",
        editable=True,
        bounds=(0, 86400),
    ),
    Limit(
        "small_run_records",
        "Measures in a run on the faster queue",
        RUNS,
        lambda: settings.CALCULATIONS_SMALL_RUN_RECORDS,
        "measures",
        "Runs up to this size go to the small-runs queue, so they do not wait behind large ones.",
        "Nothing is refused: a larger run takes the large-runs queue.",
        "CALCULATIONS_SMALL_RUN_RECORDS",
    ),
    Limit(
        "fast_lane_records",
        "Records priced or checked at once, with no start-up wait",
        RUNS,
        _editable("fast_lane_records", "CALCULATIONS_FAST_LANE_RECORDS"),
        "records",
        "A run of up to this many measures, or a filing check of up to this many rows, goes to the always-on worker, which starts it "
        "within seconds.",
        "Nothing is refused: a larger run or check goes to a worker started for it, which takes a minute or two to start.",
        "CALCULATIONS_FAST_LANE_RECORDS",
        editable=True,
        bounds=(1, 100_000),
    ),
    Limit(
        "edit_rows",
        "Measures in Edit inputs",
        RUNS,
        _edit_rows,
        "measures",
        "A job's tables edited row by row on the Edit inputs pages.",
        "Edit inputs is not offered; edit larger jobs offline and upload them.",
        "the engine (ReCET's editor.MAX_EDIT_ROWS)",
    ),
    Limit(
        "etrm_packages",
        "eTRM packages listed per search",
        RUNS,
        lambda: settings.ETRM_PACKAGE_LIST,
        "packages",
        "The measure packages Add a measure from eTRM lists for one search (Edit inputs).",
        "The first ones are listed and the page says there are more: narrow the search.",
        "ETRM_PACKAGE_LIST",
    ),
    Limit(
        "download_rows",
        "Rows in a download made while you wait",
        DOWNLOADS,
        lambda: settings.DATA_DOWNLOAD_MAX_ROWS,
        "rows",
        "Dashboard and record downloads.",
        "Nothing is refused: a larger download is made in the background and listed under your downloads (signed in).",
        "DATA_DOWNLOAD_MAX_ROWS",
    ),
    Limit(
        "download_jobs",
        "Background downloads waiting at once",
        DOWNLOADS,
        lambda: settings.DATA_DOWNLOAD_JOBS_PER_USER,
        "per person",
        "Downloads too large to make while you wait.",
        "Another request waits until one of yours is made.",
        "DATA_DOWNLOAD_JOBS_PER_USER",
    ),
    Limit(
        "saved_views",
        "Saved views one person keeps",
        DOWNLOADS,
        lambda: settings.DATA_SAVED_VIEWS_PER_USER,
        "views",
        "Views saved from the dashboard pages and the records page.",
        "Saving another is refused until you delete one under Saved views.",
        "DATA_SAVED_VIEWS_PER_USER",
    ),
    Limit(
        "saved_view_shares",
        "People one saved view is shared with by name",
        DOWNLOADS,
        lambda: settings.DATA_SAVED_VIEW_SHARES,
        "people",
        "Sharing a saved view by email address. Sharing with an organization's members has no limit.",
        "Sharing with one more person is refused; share the view with your organization instead.",
        "DATA_SAVED_VIEW_SHARES",
    ),
    Limit(
        "api_rate_user",
        "API calls with a token",
        API,
        lambda: _rate(_rates().get("user", "")),
        "",
        "Every call made with any of one person's tokens, or from their signed-in pages' scripts, counted together.",
        "The call gets 429 Too Many Requests with a Retry-After header in seconds.",
        "CEDARS_API_RATE_USER",
    ),
    Limit(
        "api_rate_anon",
        "API calls without a token",
        API,
        lambda: _rate(_rates().get("anon", "")),
        "",
        "Calls with no token, counted per address.",
        "The call gets 429 Too Many Requests with a Retry-After header in seconds.",
        "CEDARS_API_RATE_ANON",
    ),
    Limit(
        "api_data_rows",
        "Rows in one page of the data API",
        API,
        lambda: settings.DATA_API_MAX_ROWS,
        "rows",
        "Aggregated queries and record reads at /api/v1/data (each page; the next page is linked).",
        "The call gets 400 Bad Request. Ask for fewer rows with limit and read the next page.",
        "DATA_API_MAX_ROWS",
    ),
    Limit(
        "api_token_days",
        "Longest an API token lasts",
        API,
        lambda: settings.CEDARS_API_TOKEN_MAX_DAYS,
        "days",
        "A token made on your account page.",
        "The token stops working; make a new one.",
        "CEDARS_API_TOKEN_MAX_DAYS",
    ),
    Limit(
        "session_hours",
        "Longest a sign-in lasts",
        API,
        _editable("session_hours", "CEDARS_SESSION_MAX_HOURS"),
        "hours",
        "Every signed-in session on the site, from the moment you sign in (API tokens are not sessions).",
        "You are signed out and sign in again.",
        "CEDARS_SESSION_MAX_HOURS",
        editable=True,
        bounds=(1, 168),
    ),
    Limit(
        "session_idle_minutes",
        "Signed out after this long without using the site",
        API,
        _editable("session_idle_minutes", "CEDARS_SESSION_IDLE_MINUTES"),
        "minutes",
        "Every signed-in session: the time since your last page or call.",
        "You are signed out and sign in again.",
        "CEDARS_SESSION_IDLE_MINUTES",
        editable=True,
        bounds=(5, 1440),
    ),
]
BY_KEY = {lim.key: lim for lim in LIMITS}


def editable() -> list[Limit]:
    return [lim for lim in LIMITS if lim.editable]


def value(key: str):
    """A limit's value in force, for the code that enforces it."""
    return BY_KEY[key].value()


def current(key: str) -> str:
    """A limit's value as it stands, as text ("150 MB"), for FAQ answers and help text; "" for an unknown key."""
    lim = BY_KEY.get(key)
    return lim.current() if lim else ""


def groups() -> list[tuple[str, list[Limit]]]:
    out: dict[str, list[Limit]] = {}
    for lim in LIMITS:
        out.setdefault(lim.group, []).append(lim)
    return list(out.items())

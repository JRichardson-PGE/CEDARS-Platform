"""Settings every environment shares. Anything that differs between machines comes from an environment variable, never a file in git."""

import os
from pathlib import Path

import dj_database_url
from django.core.exceptions import ImproperlyConfigured

import cedars

BASE_DIR = Path(__file__).resolve().parent.parent.parent
VERSION = cedars.__version__


def env(name: str, default: str | None = None) -> str:
    """An environment variable, or the default; no default means it is required."""
    value = os.environ.get(name, default)
    if value is None:
        raise ImproperlyConfigured(f"set the environment variable {name}")
    return value


def env_list(name: str, default: str = "") -> list[str]:
    return [v.strip() for v in env(name, default).split(",") if v.strip()]


def env_bool(name: str, default: bool = False) -> bool:
    return env(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


# Which deployment this is: dev, test, sandbox, staging or prod. The sandbox shows a banner on every page.
ENVIRONMENT = "base"

SECRET_KEY = env("DJANGO_SECRET_KEY", "")
DEBUG = False
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS")
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    # shared services (cedars/services), then modules (cedars/modules); see docs/ARCHITECTURE_AS_BUILT.md
    "cedars.core",  # first, so its templates (allauth's layout and form elements) win
    "django.forms",  # after cedars.core, whose django/forms/field.html overrides Django's (FORM_RENDERER below)
    "cedars.services.accounts",
    "cedars.services.audit",
    "cedars.services.registry",
    "cedars.services.dictionary",
    "cedars.services.rules",
    "cedars.services.specifications",
    "cedars.services.submissions",
    "cedars.services.refdata",
    "cedars.services.notifications",
    "cedars.services.retention",
    "cedars.services.vault",
    "cedars.services.legacy",
    "cedars.services.snapshots",
    "cedars.services.releases",
    "cedars.services.feedback",
    "cedars.services.testing",
    "cedars.services.work",
    "cedars.services.sandbox",
    "cedars.services.accessibility",
    "cedars.modules.administration",
    "cedars.modules.impact_profiles",
    "cedars.modules.monthly",
    "cedars.modules.calculations",
    "cedars.modules.programs",
    "cedars.modules.budgets",
    "cedars.modules.claims",
    "cedars.modules.documents",
    "cedars.modules.data",
    "allauth",
    "allauth.account",
    "allauth.mfa",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.openid_connect",
    "rest_framework",
    "drf_spectacular",
]

AUTH_USER_MODEL = "accounts.User"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "cedars.core.middleware.SecurityHeadersMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",  # before RequireMFAMiddleware, whose redirect carries an error message
    "cedars.services.accounts.middleware.SessionTimeoutMiddleware",  # signs out long or unused sessions (limits a CPUC admin sets)
    "cedars.services.accounts.middleware.ActiveOrganisationMiddleware",
    "cedars.services.accounts.middleware.RequireMFAMiddleware",
    "cedars.services.audit.middleware.AuditContextMiddleware",
    "cedars.services.audit.middleware.PageViewMiddleware",  # each page a signed-in account opens, where CEDARS_PAGE_VIEWS is on
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "cedars.urls"
WSGI_APPLICATION = "cedars.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "cedars.core.context_processors.platform",
            ],
            # The (?) help button beside every page's heading, usable in any template without {% load %} (cedars/core/page_help.py).
            "builtins": ["cedars.core.templatetags.page_help", "cedars.core.templatetags.ui"],
        },
    },
]

# PostgreSQL only: the audit trail's append-only trigger and the registry's effective-date ranges need it.
DATABASES = {"default": dj_database_url.parse(env("DATABASE_URL", "postgres://cedars:cedars@localhost:5432/cedars"), conn_max_age=60)}
# The PII vault: its own database, set only where PII is held (never the sandbox). Without it PII uploads are refused.
if env("VAULT_DATABASE_URL", ""):
    DATABASES["vault"] = dj_database_url.parse(env("VAULT_DATABASE_URL"), conn_max_age=60)
# A second connection to the core database for check jobs (cedars/services/rules/jobs.py): a job written through it is seen by the
# worker at once, while the request that submitted it may still be inside its transaction, waiting for the findings.
DATABASES["jobs"] = {**DATABASES["default"]}
DATABASE_ROUTERS = ["cedars.services.rules.router.JobsRouter", "cedars.services.vault.router.VaultRouter"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# Sign-in: the platform directory with MFA for everyone; organizations that can federate sign in through their own
# directory as OpenID Connect providers (SOCIALACCOUNT_PROVIDERS["openid_connect"]["APPS"], one per organization, from the environment).
LOGIN_URL = "account_login"
LOGIN_REDIRECT_URL = "administration:account"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
ACCOUNT_LOGOUT_ON_PASSWORD_CHANGE = True
ACCOUNT_LOGIN_ON_EMAIL_CONFIRMATION = False
# A person changes their own email address on allauth's email page, linked from Your account: one address at a time, the new one taking
# over only once verified (CHANGE_EMAIL), after confirming their password again (REAUTHENTICATION_REQUIRED). The old address is told of
# the change, as of a password change (EMAIL_NOTIFICATIONS); accounts.signals audits it and ends the person's other sessions.
ACCOUNT_CHANGE_EMAIL = True
ACCOUNT_EMAIL_NOTIFICATIONS = True
ACCOUNT_REAUTHENTICATION_REQUIRED = True
ACCOUNT_RATE_LIMITS = {"login_failed": "10/m/ip,5/5m/key"}
# The platform's own wording on allauth's forms, pages and emails (cedars/core/templates/account, mfa); the subject prefix replaces
# allauth's "[<site domain>] ". CEDARS_SUPPORT_EMAIL is the address the sign-in pages and Help give for support (blank = none shown);
# CEDARS_FEEDBACK_URL a feedback form or survey that Help links to (blank = an email to the support address). Both are set per
# environment, never written into the code.
ACCOUNT_FORMS = {
    "login": "cedars.services.accounts.forms.LoginForm",
    "signup": "cedars.services.accounts.forms.SignupForm",
    "reset_password": "cedars.services.accounts.forms.ResetPasswordForm",
}
ACCOUNT_EMAIL_SUBJECT_PREFIX = "[CEDARS] "
CEDARS_SUPPORT_EMAIL = env("CEDARS_SUPPORT_EMAIL", "")
CEDARS_FEEDBACK_URL = env("CEDARS_FEEDBACK_URL", "")
# The developers' issue tracker, as "owner/repository" on GitHub: a ready work item's page then links to a new issue filled
# with its story and acceptance tests. Blank = no link. What is written there is read by whoever can read that repository.
CEDARS_ISSUE_REPOSITORY = env("CEDARS_ISSUE_REPOSITORY", "")
# The secret that tracker signs its events with (a GitHub webhook's secret). Set, with the repository above, the site takes
# signed events at /hooks/issue-tracker/: a pull request that names a work item, and a work item's issue closing or reopening.
# Blank = the address is not found.
CEDARS_ISSUE_WEBHOOK_SECRET = env("CEDARS_ISSUE_WEBHOOK_SECRET", "")
# A GitHub App installed on that repository with permission to write issues: its ID, its installation's ID and its private
# key (PEM; line breaks may be written as \n). With all three set, a backlog manager can post a work item's issue from the
# item's page after reading it. Blank = the issue is started by the pre-filled link only.
CEDARS_ISSUE_APP_ID = env("CEDARS_ISSUE_APP_ID", "")
CEDARS_ISSUE_APP_INSTALLATION_ID = env("CEDARS_ISSUE_APP_INSTALLATION_ID", "")
CEDARS_ISSUE_APP_PRIVATE_KEY = env("CEDARS_ISSUE_APP_PRIVATE_KEY", "")

# One cache that every web process shares, so rate limits (the API's and allauth's sign-in limits) count across all of them: a table
# in the core database (created by migration core 0001; `manage.py createcachetable` makes it again).
CACHES = {"default": {"BACKEND": "django.core.cache.backends.db.DatabaseCache", "LOCATION": "cedars_cache"}}
MFA_SUPPORTED_TYPES = ["totp", "recovery_codes", "webauthn"]
MFA_TOTP_ISSUER = "CEDARS"
MFA_PASSKEY_LOGIN_ENABLED = False
SOCIALACCOUNT_ONLY = False
SOCIALACCOUNT_EMAIL_AUTHENTICATION = False  # a directory's email claim never signs into an existing platform account by itself
SOCIALACCOUNT_PROVIDERS = {"openid_connect": {"APPS": []}}
CEDARS_REQUIRE_MFA = True
CEDARS_BASE_URL = env("CEDARS_BASE_URL", "http://localhost:8000")  # links in emails
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "cedars@localhost")

# The API (/api/v1): API tokens for members' systems, the session for the platform's own pages' scripts. JSON only (no
# browsable API pages); the OpenAPI description is at /api/v1/schema. Pages and the API call the same service functions.
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "cedars.services.accounts.api_auth.TokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_RENDERER_CLASSES": ["rest_framework.renderers.JSONRenderer"],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.MultiPartParser",
        "rest_framework.parsers.FormParser",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "UNAUTHENTICATED_USER": "django.contrib.auth.models.AnonymousUser",
    # Rate limits per user (every token and session of one person counts together) and per address for calls without one; over
    # the limit a call gets 429 with Retry-After. Counted in the shared cache below, so every web process sees the same count.
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.AnonRateThrottle", "rest_framework.throttling.UserRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {"user": env("CEDARS_API_RATE_USER", "120/minute"), "anon": env("CEDARS_API_RATE_ANON", "30/minute")},
    "NUM_PROXIES": int(env("CEDARS_NUM_PROXIES", "0")),  # proxies in front (prod: 1, the load balancer); 0 = the socket address
}
# allauth's sign-in, sign-up and password reset rate limits read the caller's address the same way.
ALLAUTH_TRUSTED_PROXY_COUNT = REST_FRAMEWORK["NUM_PROXIES"]
SPECTACULAR_SETTINGS = {
    "TITLE": "CEDARS API",
    "DESCRIPTION": (
        "The CEDARS platform's API. Authenticate with an API token from your account page: Authorization: Bearer <token>. "
        "Calls are rate limited per user (all of a user's tokens together) and per address without a token; over the limit a call "
        "gets 429 Too Many Requests with a Retry-After header in seconds."
    ),
    "VERSION": "1",
    "SERVE_INCLUDE_SCHEMA": False,
    "SCHEMA_PATH_PREFIX": "/api/v1",
}
CEDARS_API_TOKEN_MAX_DAYS = int(env("CEDARS_API_TOKEN_MAX_DAYS", "365"))

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 12}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "America/Los_Angeles"
USE_I18N = False
USE_TZ = True

DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024  # larger uploads spill to a temporary file

# Form fields render through the project's own field template (cedars/core/templates/django/forms/field.html): one .field block per
# field, so label, control, errors and hint stay together (the label without a colon, a checkbox inside its label). TemplatesSetting
# looks in the apps' template directories first.
FORM_RENDERER = "django.forms.renderers.TemplatesSetting"

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_ROOT = env("MEDIA_ROOT", str(BASE_DIR / "media"))  # default storage on a developer's machine; S3 elsewhere
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

# Object storage (cedars/core/storage.py): a local folder in development and tests, S3 in production (MinIO stands in locally through
# AWS_ENDPOINT_URL, which boto3 reads itself). Credentials are never settings: the task role in AWS, the environment elsewhere.
CEDARS_STORAGE = {
    "backend": env("CEDARS_STORAGE_BACKEND", "local"),
    "root": env("CEDARS_STORAGE_ROOT", str(BASE_DIR / "var" / "storage")),
    "buckets": {area: env(f"CEDARS_BUCKET_{area.upper()}", "") for area in ("uploads", "results", "refdata", "snapshots")},
}

# Calculations (cedars/modules/calculations): where runs are priced and how they queue.
CALCULATIONS_BACKEND = env("CALCULATIONS_BACKEND", "local")  # local (calculations_worker) | batch (AWS Batch)
CALCULATIONS_WORKER_COMMAND = env("CALCULATIONS_WORKER_COMMAND", "recet worker")  # the local backend's ReCET worker
CALCULATIONS_BATCH_QUEUES = {"small": env("CEDARS_BATCH_QUEUE_SMALL", ""), "large": env("CEDARS_BATCH_QUEUE_LARGE", "")}
CALCULATIONS_BATCH_JOB_DEFINITION = env("CEDARS_BATCH_JOB_DEFINITION", "")  # used when a release names none (infra/terraform)
CALCULATIONS_SMALL_RUN_RECORDS = int(env("CALCULATIONS_SMALL_RUN_RECORDS", "10000"))  # up to this many measures: the small-runs queue
# The fast lane (production): an always-on worker beside calculations_sync that takes check jobs and runs of up to
# CALCULATIONS_FAST_LANE_RECORDS records (an editable limit, fast_lane_records) while AWS Batch takes the rest, so small work starts in
# seconds. It is used only when on and a fast worker of the run's release has said it is ready (dispatch.fast_ready).
CALCULATIONS_FAST_LANE = env_bool("CALCULATIONS_FAST_LANE")
CALCULATIONS_FAST_LANE_RECORDS = int(env("CALCULATIONS_FAST_LANE_RECORDS", "5000"))
CALCULATIONS_FAST_READY_FILE = env("CALCULATIONS_FAST_READY_FILE", "/tmp/cedars-fast-lane-ready")  # noqa: S108 - the container's own
# The workers' shared reference folder that calculations_sync fills from the data packs (reference_folder.py); "" = not kept here.
CALCULATIONS_REFERENCE_FOLDER = env("CALCULATIONS_REFERENCE_FOLDER", "")
CALCULATIONS_REFERENCE_SYNC_SECONDS = int(env("CALCULATIONS_REFERENCE_SYNC_SECONDS", "300"))
CALCULATIONS_MAX_RECORDS = int(env("CALCULATIONS_MAX_RECORDS", "2000000"))  # the configurable record cap (the engine checks it too)
# Excel output holds up to this many measures; a larger run is written as CSV in zip files (the engine's RunConfig.excel_max_rows)
CALCULATIONS_EXCEL_MAX_MEASURES = int(env("CALCULATIONS_EXCEL_MAX_MEASURES", "50000"))
# Runs one account may have waiting or running at once (a filing's pricing runs are never counted or refused). A CPUC system
# administrator can change it on Change limits (/limits/manage/); this is its first-run default.
CALCULATIONS_MAX_QUEUED_PER_ACCOUNT = int(env("CALCULATIONS_MAX_QUEUED_PER_ACCOUNT", "5"))
# A run that finishes sooner than this (from being started to its end) sends its owner no "Your run finished" notice: its page
# already shows the results. A failed or refused run always does. Editable on Change limits; this is its first-run default.
CALCULATIONS_NOTICE_AFTER_SECONDS = int(env("CALCULATIONS_NOTICE_AFTER_SECONDS", "60"))
CALCULATIONS_RESULTS_CACHE = env(
    "CALCULATIONS_RESULTS_CACHE", str(BASE_DIR / "var" / "cache" / "results")
)  # local copies of runs' results files
CALCULATIONS_WORKERS = {"small": int(env("CALCULATIONS_WORKERS_SMALL", "1")), "large": int(env("CALCULATIONS_WORKERS_LARGE", "1"))}

# Rules (cedars/services/rules): a filing's rules run as check jobs in the worker of the engine release its specification version
# names (`recet worker check`, jobs.py). Off, they run in this website's copy of the engine (tests, and a server without workers).
RULES_RUN_IN_WORKER = env_bool("RULES_RUN_IN_WORKER", True)
RULES_JOBS_DATABASE = "jobs"
# How long a page waits for a check job (the pre-upload checker, a correction, examples, the impact test); a Change limits setting.
RULES_CHECK_WAIT_SECONDS = int(env("RULES_CHECK_WAIT_SECONDS", "120"))

# Queued checks (cedars/services/submissions/queued.py): a filing upload or Check again that reads more records, or unpacks to more MB,
# than these is not checked while the page waits; a worker checks it and the page shows its place in the queue. Both are Change limits
# settings; these are their first-run defaults. QUEUED_CHECKS_AT_ONCE: how many queued checks run at the same time (a Change limits
# setting too). The backend: local (`manage.py run_queued_checks --loop` takes them in turn), batch (an AWS Batch job each, on
# QUEUED_CHECKS_BATCH_QUEUE with QUEUED_CHECKS_BATCH_JOB_DEFINITION) or inline (run once the request commits; development and tests).
QUEUED_CHECKS_BACKEND = env("QUEUED_CHECKS_BACKEND", "local")
QUEUED_CHECK_RECORDS = int(env("QUEUED_CHECK_RECORDS", "25000"))
QUEUED_CHECK_MB = int(env("QUEUED_CHECK_MB", "25"))
QUEUED_CHECKS_AT_ONCE = int(env("QUEUED_CHECKS_AT_ONCE", "1"))
QUEUED_CHECKS_BATCH_QUEUE = env("QUEUED_CHECKS_BATCH_QUEUE", "")
QUEUED_CHECKS_BATCH_JOB_DEFINITION = env("QUEUED_CHECKS_BATCH_JOB_DEFINITION", "")
QUEUED_CHECKS_MAX_HOURS = int(env("QUEUED_CHECKS_MAX_HOURS", "6"))  # a check running longer is taken to have died with its worker

# Data, dashboards and downloads (cedars/modules/data): queries over the publication snapshots.
DATA_CACHE = env("DATA_CACHE", str(BASE_DIR / "var" / "cache" / "snapshots"))  # local copies of snapshots kept in S3
DATA_QUERY_THREADS = int(env("DATA_QUERY_THREADS", "2"))  # DuckDB threads per query
DATA_QUERY_MEMORY = env("DATA_QUERY_MEMORY", "512MB")  # DuckDB memory limit per query (it spills to disk beyond it)
DATA_QUERY_SPILL = env("DATA_QUERY_SPILL", "")  # where DuckDB spills beyond the limit; blank = a cedars-duckdb folder in the system temp
FRONT_PAGE_REFRESH_IN_BACKGROUND = env_bool("FRONT_PAGE_REFRESH_IN_BACKGROUND", True)  # stale front page cards: remade after the response
DATA_DOWNLOAD_MAX_ROWS = int(env("DATA_DOWNLOAD_MAX_ROWS", "200000"))  # rows or records made while the person waits; more: a background job
DATA_DOWNLOAD_JOBS_PER_USER = int(env("DATA_DOWNLOAD_JOBS_PER_USER", "3"))  # background downloads one person may have waiting at once
ROBOTS_DISALLOW_ALL = env_bool("ROBOTS_DISALLOW_ALL", False)  # robots.txt turns every crawler away (the sandbox and demos)
DATA_DOWNLOAD_INLINE_JOBS = env_bool("DATA_DOWNLOAD_INLINE_JOBS", False)  # development: make a queued download once its request commits
DATA_SAVED_VIEWS_PER_USER = int(env("DATA_SAVED_VIEWS_PER_USER", "200"))  # saved dashboard and records views one person may keep
DATA_SAVED_VIEW_SHARES = int(env("DATA_SAVED_VIEW_SHARES", "50"))  # people one saved view may be shared with by name
DATA_API_DEFAULT_ROWS = int(env("DATA_API_DEFAULT_ROWS", "100"))  # rows in a data API page when the call does not say
DATA_API_MAX_ROWS = int(env("DATA_API_MAX_ROWS", "1000"))  # the most rows one data API page holds (/api/v1/data/query and records)

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_HTTPONLY = True
CSRF_FAILURE_VIEW = "cedars.core.errors.csrf_failure"  # a refused form says why in words, in the site's layout
X_FRAME_OPTIONS = "DENY"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"

# Same-origin scripts and styles only (as ReCET's web app): vendored libraries, never a CDN.
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; object-src 'none'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)

# Impact profiles module. The restricted eTRM database is read with a read-only role; until we have access, a fixture file stands in.
ETRM_DATABASE_URL = env("ETRM_DATABASE_URL", "")
ETRM_SCHEMA = env("ETRM_SCHEMA", "etrm")
ETRM_FIXTURE = env("ETRM_FIXTURE", "")
# A nightly sync that fails is tried again after each of these waits (minutes); when the last attempt fails too, the CPUC's
# administrators are alerted. Empty = one attempt.
ETRM_SYNC_RETRY_MINUTES = [float(m) for m in env_list("ETRM_SYNC_RETRY_MINUTES", "10,30")]
# First-run defaults of two policy settings CPUC administrators change on Impact profiles' Settings page (impact_profiles/policy.py):
# the load-shape start date (earlier measure versions keep DEER impact profile IDs) and the IOU territories (below).
LOAD_SHAPE_FIRST_START = env("LOAD_SHAPE_FIRST_START", "2027-01-01")
LOAD_SHAPE_MAX_UPLOAD_MB = int(env("LOAD_SHAPE_MAX_UPLOAD_MB", "50"))
LOAD_SHAPE_MAX_UNZIPPED_MB = int(env("LOAD_SHAPE_MAX_UNZIPPED_MB", "1024"))
IMPACT_PROFILE_TERRITORIES = env_list("IMPACT_PROFILE_TERRITORIES", "PGE,SCE,SCG,SDGE")  # first-run default; see above
IMPACT_PROFILES_INLINE_JOBS = env_bool("IMPACT_PROFILES_INLINE_JOBS", False)  # development: run queued jobs in the request

# Job and system health (cedars/core/health.py, /admin/health/, `manage.py check_health`): minutes before a job counts as
# stalled, and how far back failures are listed.
HEALTH = {
    "queued": int(env("HEALTH_QUEUED_MINUTES", "30")),  # a calculation run or Impact profiles job still waiting to start
    "run_running": int(env("HEALTH_RUN_MINUTES", "120")),  # a calculation run still running (Batch stops a job at 60)
    "job_running": int(env("HEALTH_PROFILE_JOB_MINUTES", "240")),  # an Impact profiles job still running (library writes are long)
    "etrm": int(env("HEALTH_ETRM_MINUTES", str(36 * 60))),  # since the last successful eTRM sync (it runs nightly)
    "failures": int(env("HEALTH_FAILURES_MINUTES", str(24 * 60))),  # failed runs, jobs and emails listed this far back
    "worker_seen": int(env("HEALTH_WORKER_SEEN_MINUTES", "10")),  # a local calculations worker counts as running if it polled this recently
    "queued_check": int(env("HEALTH_QUEUED_CHECK_MINUTES", "30")),  # a queued filing check still waiting for a worker
}

# Documents & EM&V module: the largest file a document version may carry (the PDA's largest main files are tens of MB)
DOCUMENTS_MAX_FILE_MB = int(env("DOCUMENTS_MAX_FILE_MB", "200"))

# Limits people meet: every one is listed, as it stands, on the public Limits page (/limits/, cedars/services/releases/limits.py),
# and a planned change to one is announced in the release notes before it takes effect. Uploads: each file sent to Budgets, Claims or
# Monthly reports, or as a calculation job (.zip), and how many files one filing upload may hold.
CEDARS_UPLOAD_MAX_MB = int(env("CEDARS_UPLOAD_MAX_MB", "150"))
CEDARS_UPLOAD_MAX_FILES = int(env("CEDARS_UPLOAD_MAX_FILES", "20"))
# A restatement's optional "ACC by claim" file (ClaimID, ACC): read while the person waits. First-run default: the upload limit, so a file
# naming every claim of a large year fits (about 23 bytes a claim); a CPUC system administrator can change it on Change limits.
RESTATEMENT_ACC_FILE_MAX_MB = int(env("RESTATEMENT_ACC_FILE_MAX_MB", str(CEDARS_UPLOAD_MAX_MB)))
# What an uploaded .zip or Excel workbook may unpack to, all its files together, checked before any of it is unpacked (a small .zip
# can hold a very large file). The same as the calculation engine's own limit on a job's unzipped files.
CEDARS_UPLOAD_MAX_UNZIPPED_MB = int(env("CEDARS_UPLOAD_MAX_UNZIPPED_MB", "1024"))
# The pre-upload checker reads a file while you wait, so it takes smaller files than an upload (check a large table in parts).
# Sessions end this many hours after signing in, and after this many minutes without a page or call. CPUC system administrators can
# change all three on Change limits (/limits/manage/); these are their first-run defaults.
CEDARS_CHECKER_MAX_MB = int(env("CEDARS_CHECKER_MAX_MB", "25"))
CEDARS_SESSION_MAX_HOURS = int(env("CEDARS_SESSION_MAX_HOURS", "12"))
CEDARS_SESSION_IDLE_MINUTES = int(env("CEDARS_SESSION_IDLE_MINUTES", "60"))
SESSION_COOKIE_AGE = CEDARS_SESSION_MAX_HOURS * 3600  # a signed-in session's cookie follows its idle and absolute limits (middleware)
IMPACT_PROFILES_CUSTOM_MAX_MB = int(env("IMPACT_PROFILES_CUSTOM_MAX_MB", "20"))  # a PA's custom impact profile file
RETAIL_RATES_MAX_MB = int(env("RETAIL_RATES_MAX_MB", "10"))  # a utility's retail rates file for one ACC
CEDARS_COMMENT_MAX_CHARS = int(env("CEDARS_COMMENT_MAX_CHARS", "4000"))  # one comment on a filing version, or what happened in a test
# Testing: testers step through the loaded test scripts on this site and record a result for each test (services/testing). On where
# people test (the sandbox, staging and demo sites, and developers' machines); never in production, where its pages are not found.
CEDARS_TESTING = env_bool("CEDARS_TESTING", False)
# Switching views: an account holds only the permissions of the organization it is acting for, and a member of any organization may
# also take the community view (a member of none) from the header's Acting for list, so one test account in the CPUC and every PA can
# step through the site as each of them. On where people test (the sandbox and demo, developers' machines); never in production.
CEDARS_VIEW_SWITCHING = env_bool("CEDARS_VIEW_SWITCHING", False)
# Page views: each page a signed-in account opens is recorded with the organization it acted for, so a CPUC system administrator can see
# which test accounts are used and where (Administration, Sign-ins and page views). Sign-ins are audited everywhere; page views only where
# people test (the sandbox and demo). Kept for the page_view retention period.
CEDARS_PAGE_VIEWS = env_bool("CEDARS_PAGE_VIEWS", False)
# Correcting a filing's records in place: the most records one partial correction may change (a larger one is a new upload),
# and the most records a correction page lists at once (records found, a preview's changes; the rest are counted and downloadable).
CEDARS_CORRECTION_MAX_ROWS = int(env("CEDARS_CORRECTION_MAX_ROWS", "5000"))
CEDARS_CORRECTION_LIST_ROWS = int(env("CEDARS_CORRECTION_LIST_ROWS", "200"))
# A filing page lists each rule's findings with the records they are in: this many records under each rule (the rest are counted and in
# the findings CSV).
CEDARS_FINDING_RECORDS_SHOWN = int(env("CEDARS_FINDING_RECORDS_SHOWN", "10"))
CEDARS_CORRECTION_LIST_CODES = int(env("CEDARS_CORRECTION_LIST_CODES", "600"))
ETRM_PACKAGE_LIST = int(env("ETRM_PACKAGE_LIST", "300"))  # eTRM measure packages Add a measure from eTRM lists per search
# Feedback from every page's footer link: the most characters in one message, the most messages one sender sends an hour,
# and an optional team inbox that gets a copy of each (the CPUC system administrators are told of each one either way).
CEDARS_FEEDBACK_MAX_CHARS = int(env("CEDARS_FEEDBACK_MAX_CHARS", "4000"))
CEDARS_FEEDBACK_PER_HOUR = int(env("CEDARS_FEEDBACK_PER_HOUR", "10"))
CEDARS_FEEDBACK_SCREENSHOT_MB = int(env("CEDARS_FEEDBACK_SCREENSHOT_MB", "5"))  # the largest screenshot sent with one request
CEDARS_FEEDBACK_EMAIL = env("CEDARS_FEEDBACK_EMAIL", "")
# Release notes (cedars/services/releases): a note is published at least this many days before its changes take effect; a
# shorter notice needs a reason, which the note shows. Notes taking effect within this many days are announced on every page.
CEDARS_RELEASE_NOTICE_DAYS = int(env("CEDARS_RELEASE_NOTICE_DAYS", "14"))

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "plain"}},
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
}

"""The sandbox: the production stack with its own database, no PII, open to PAs for test submissions and runs.
Every page carries a banner saying so, every email's subject starts with [SANDBOX], and filings older than the sandbox_data
retention period (30 days by default) are deleted by the daily retention job."""

from .base import env_bool
from .prod import *  # noqa: F403
from .prod import DATABASES

ENVIRONMENT = "sandbox"
EMAIL_SUBJECT_PREFIX = "[SANDBOX] "
DATABASES.pop("vault", None)  # the sandbox never holds PII
ROBOTS_DISALLOW_ALL = env_bool("ROBOTS_DISALLOW_ALL", True)  # test data only: no crawler reads it
CEDARS_TESTING = env_bool("CEDARS_TESTING", True)  # where acceptance testing is done
CEDARS_VIEW_SWITCHING = env_bool("CEDARS_VIEW_SWITCHING", True)  # one test account steps through the site as each organization
CEDARS_PAGE_VIEWS = env_bool("CEDARS_PAGE_VIEWS", True)  # which test accounts are used, and the pages they open

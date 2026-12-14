# CEDARS Platform: architecture as built

This document describes the CEDARS Platform as the code in this repository builds it today: its processes, its code structure and the
rules that hold it together, its data model, who may do what, how filings move from upload to publication (statewide claims included),
how the ReCET engine is pinned, called and kept in step, what runs in the background, what is cached, and how it is deployed. Every
statement here is read from the code, the settings, the migrations, the Dockerfile, `docker-compose.yml` and `infra/terraform/`, not from
the plans. The design it implements is the CEDARS Replacement Architecture (in CEDARS-Research). Section 17 lists where each
part lives and how far it is built.

It describes the platform at the version in `cedars.__version__`, pinned to the ReCET engine in `engine/recet-commit` (its field
catalog is `data/dictionary/recet-<version>.json`). **It is kept current in the same pull request as the change** (see
[Keeping this document current](#16-keeping-this-document-current)); `tests/test_architecture_doc.py` fails when an app, a model, a
management command or an extension hook is added without being described here.

The diagrams are Mermaid, drawn by GitHub when the file is viewed there.

Contents

1. [System context](#1-system-context)
2. [Processes and deployment](#2-processes-and-deployment)
3. [Code structure and the rules between its parts](#3-code-structure-and-the-rules-between-its-parts)
4. [Data model](#4-data-model)
5. [Identity, organizations and roles](#5-identity-organizations-and-roles)
6. [The filing workflow](#6-the-filing-workflow)
7. [Statewide programs and statewide claims](#7-statewide-programs-and-statewide-claims)
8. [The filing modules](#8-the-filing-modules)
9. [The other modules](#9-the-other-modules)
10. [ReCET engine integration](#10-recet-engine-integration)
11. [Publication, snapshots and the query layer](#11-publication-snapshots-and-the-query-layer)
12. [Background work](#12-background-work)
13. [Caching](#13-caching)
14. [Cross-cutting services](#14-cross-cutting-services)
15. [Tests and CI](#15-tests-and-ci)
16. [Keeping this document current](#16-keeping-this-document-current)
17. [Each part in detail](#17-each-part-in-detail)

## 1. System context

One Django project (a modular monolith) serves every page and the API. It prices nothing itself: calculations are done by
the ReCET worker, a separate process that reads a job spec and writes its outputs to object storage. Personal information lives in a
second PostgreSQL database that only the claims PII pages reach.

```mermaid
flowchart LR
  subgraph people["People"]
    pub["Public, signed out:<br/>published data, documents,<br/>calendar, dictionary"]
    pa["Program administrators<br/>(IOU, REN, CCA):<br/>filers, confirmers,<br/>organization admins"]
    cpuc["CPUC staff:<br/>system admins, approvers,<br/>data stewards, Energy Division"]
    oth["Other organizations:<br/>evaluators, implementers,<br/>consultants"]
  end
  api["PA systems and open-data<br/>clients (REST API, /api/v1)"]
  plat["CEDARS Platform<br/>Django 5.2, gunicorn"]
  worker["ReCET worker<br/>recet worker run SPEC"]
  core[("PostgreSQL 16<br/>core database")]
  vault[("PostgreSQL 16<br/>PII vault database")]
  obj[("Object storage: uploads,<br/>results, refdata, snapshots")]
  etrm[("eTRM database<br/>read-only replica")]
  idp["Organization directories<br/>(OpenID Connect)"]
  mail["Email (SMTP)"]
  legacy["Legacy CEDARS downloads,<br/>PDA and PSR (imports)"]

  pub --> plat
  pa --> plat
  cpuc --> plat
  oth --> plat
  api --> plat
  plat --> core
  plat -- "claims PII pages only" --> vault
  plat --> obj
  plat -- "job spec, then progress<br/>and receipt" --> worker
  worker --> obj
  plat -- "nightly sync" --> etrm
  plat -- "federated sign-in" --> idp
  plat --> mail
  legacy -- "management commands" --> plat
```

| External system | How the platform uses it | Code |
| --- | --- | --- |
| ReCET worker | Started with a job spec URI; reads its inputs and writes outputs, `progress.json` and `receipt.json` under the run's folder | `cedars/modules/calculations/dispatch.py`, `jobspec.py` |
| Object storage | Four areas (uploads, results, refdata, snapshots): folders under `CEDARS_STORAGE_ROOT` locally, one S3 bucket each in AWS; large downloads are pre-signed URLs | `cedars/core/storage.py` |
| eTRM database | Measure packages and permutations pulled nightly into versioned snapshots (a fixture schema stands in until access is granted) | `cedars/modules/impact_profiles/etrm.py`, `etrm_fixture_schema.sql` |
| Directories | Each federating organization's directory as an allauth OpenID Connect app | `SOCIALACCOUNT_PROVIDERS` in `cedars/settings/base.py` |
| Email | Django's SMTP backend in production (console in development) | `cedars/settings/prod.py` |
| Legacy sources | Public record-level downloads, PDA and PSR responses, CEDARS' own documents, loaded by management commands | `cedars/services/legacy/`, `cedars/modules/*/legacy.py`, `cedars/modules/documents/*_import.py` |

## 2. Processes and deployment

### 2.1 The processes

Everything runs from one image (the `Dockerfile`); a process is the web server or one management command.

| Process | Command | What it does | Where it runs |
| --- | --- | --- | --- |
| Web | `gunicorn cedars.wsgi:application` (3 workers in the image) | Pages, API, uploads, module checks of uploads within the queued-check limits (larger ones are queued), Edit inputs, Results; queues runs and jobs; rereads the front page's stale claims rows on a thread after the response | ECS service behind the load balancer (AWS); `web` service (Compose) |
| Calculations worker, local backend | `manage.py calculations_worker [--lane small\|large] [--checks also\|only\|never] [--once]` | Takes a queued check job of its release first (`recet worker check`: a filing's rules, see [the filing workflow](#6-the-filing-workflow)), else claims a queued run from PostgreSQL (`SELECT ... FOR UPDATE SKIP LOCKED`, small lane first), runs `recet worker run`, copies progress, records the receipt; heartbeats as a `Worker` row | Development, sandbox and a single server |
| Calculations on AWS Batch | `recet worker run <spec URI>` in the release's job definition | The same worker, as a Batch job on the small-runs or large-runs queue; a check job is a job on the small-runs queue with its command overridden to `recet worker check <spec URI>`. It reads the reference data from the shared reference folder, mounted read-only (`RECET_DATA`) | AWS Batch on Fargate |
| Fast lane | `manage.py calculations_worker --fast` | With AWS Batch: the always-on worker that takes check jobs and runs of up to the `fast_lane_records` limit (5,000 records by default), so they start within seconds instead of waiting a minute or two for Batch to start a worker. It prices a one-measure job on each ACC of the reference folder before its heartbeat names the `fast` lane (ready), keeps a ready file fresh for its container's health check, and finishes what it is doing when stopped | Second container of the calculations-sync ECS task (`fast_lane.tf`) |
| Calculations sync | `manage.py calculations_sync --loop --sleep 10` | Copies Batch jobs' `progress.json` and `receipt.json` into their runs and check jobs; fails jobs Batch ended without a receipt; with queued checks on Batch, fails a queued check whose job ended unfinished and submits the next; hands queued fast-lane work to Batch when no fast worker of its release is ready, and fails fast-lane work left running by a worker that stopped; every 5 minutes, on a thread of its own, fills the workers' shared reference folder from the data packs (`reference_folder.py`) | Always-on ECS service with the fast lane (`fast_lane.tf`) |
| Queued checks, local backend | `manage.py run_queued_checks --loop` | Takes uploads too large to check while the page waits, oldest first, while fewer than the `queued_checks_at_once` limit run (an advisory lock keeps the count across workers), and checks each in a child process of its own (`run_queued_checks --check <id>`): the module's whole check (compile, module checks, record writes; its rules still go to the engine release's worker as check jobs) | A single server and the sandbox |
| Queued checks on AWS Batch | `manage.py run_queued_checks --check <id>` in the web image's `queued-checks` job definition | One queued check per job, with the web tasks' access and `queued_check_memory` (16 GiB by default) | AWS Batch on Fargate (`queued_checks.tf`) |
| Impact profiles jobs | `manage.py run_impact_profile_jobs --loop --sleep 5` | Upload checks, profile generation, eTRM syncs started from a page, library writes; one queue per PA plus `system`, one job at a time per queue | Always-on ECS service; inline in the request when `IMPACT_PROFILES_INLINE_JOBS` |
| Record downloads | `manage.py run_data_downloads --loop --sleep 10` | Background record downloads larger than `DATA_DOWNLOAD_MAX_ROWS` | Always-on ECS service; inline when `DATA_DOWNLOAD_INLINE_JOBS` |
| Scheduled jobs | `purge_expired`, `send_deadline_reminders`, `close_recertifications`, `documents_read_text`, `sync_etrm`, `check_health`, sandbox bundle or refresh | See [Background work](#12-background-work) | EventBridge Scheduler (AWS) |

### 2.2 The image

`Dockerfile`: `python:3.12-slim` with its Debian packages upgraded to their published security fixes, uv installs the locked dependencies (`uv sync --locked --no-dev`), then the pinned ReCET wheel if one
was built into `engine/wheels/` beforehand (`scripts/build_engine_wheel.sh`; the build itself never sees a token), with its `fast` extra
(ISA-L, which zips the CSV outputs of runs about 2.5 times faster than zlib; CI checks the image's engine uses it), then the code and
`data/` (the field catalog and ReCET's documents), `collectstatic` (WhiteNoise serves static files), and uv is uninstalled. It runs as
an unprivileged user (uid 10001), exposes port 8000, and its health check asks `/healthz`. Without the wheel the image still builds, and
the pages that call the engine say it is not installed.

### 2.3 Docker Compose

`docker-compose.yml` in this repository is the development shape: PostgreSQL 16 and the web app (`runserver`, `cedars.settings.dev`)
with the source mounted, on port 8000. `CEDARS_REQUIRE_MFA=0` lets a laptop demo sign in with a password alone (dev settings only).

```mermaid
flowchart LR
  dev["Browser<br/>localhost:8000"] --> web["web<br/>manage.py runserver<br/>cedars.settings.dev"]
  web --> db[("db<br/>postgres:16<br/>volume pgdata")]
  src["./cedars<br/>(mounted)"] -.-> web
```

A single-server demo or review instance uses the same image under Compose with the sandbox's settings (a banner on every page, no PII
vault, test or public data only). Its Compose file is kept outside this public repository; its shape is:

```mermaid
flowchart LR
  user["Browser (HTTPS)"] --> proxy["Reverse proxy<br/>TLS on 443"]
  proxy --> web["web<br/>migrate, then gunicorn"]
  init["init (one-off)<br/>owns the data volume"] -.-> vol[("cedars-data volume:<br/>storage, results cache, media")]
  web --> db[("db<br/>postgres:16")]
  w1["worker<br/>calculations_worker<br/>(any lane)"] --> db
  w2["worker-small<br/>calculations_worker --lane small"] --> db
  qc["checks<br/>run_queued_checks --loop"] --> db
  pj["profile-jobs<br/>run_impact_profile_jobs --loop"] --> db
  dl["downloads<br/>run_data_downloads --loop"] --> db
  web --> vol
  w1 --> vol
  w2 --> vol
  qc --> vol
  pj --> vol
  dl --> vol
```

There, every background queue has its own worker container, as on AWS: the two calculation workers run ReCET from the wheel in the
image (check jobs first, then runs; small runs never wait behind a large one), `checks` runs uploads too large to check while the page
waits (one at a time by default), and the impact-profile and record-download workers take their queues instead of the request. Object
storage is the local folder backend. (A small server may instead run impact-profile jobs and downloads in the request, with
`IMPACT_PROFILES_INLINE_JOBS` and `DATA_DOWNLOAD_INLINE_JOBS`.)

### 2.4 AWS (Terraform)

`infra/terraform/` describes the production, staging and sandbox stacks as one module (`modules/platform`). It is written and validated
in CI and applied only by the CPUC's cloud team in its own account.

```mermaid
flowchart TB
  users["Users and API clients"] --> waf["AWS WAF"] --> alb["HTTPS load balancer"]
  subgraph vpc["VPC"]
    alb --> web["ECS Fargate: web tasks<br/>(security group: web)"]
    subgraph jobs["ECS Fargate: background (security group: jobs, no vault URL)"]
      pj["profile-jobs<br/>run_impact_profile_jobs --loop"]
      cs["calculations-sync<br/>calculations_sync --loop<br/>+ fast lane: calculations_worker --fast"]
      dd["data-downloads<br/>run_data_downloads --loop"]
    end
    sched["EventBridge Scheduler<br/>daily jobs, check_health every 10 min"] --> jobs
    sched --> webjobs["scheduled tasks with the web task's access<br/>purge_expired, reminders, recertification"]
    web -- "SubmitJob" --> batch["AWS Batch on Fargate<br/>small-runs and large-runs queues"]
    web -- "SubmitJob" --> qcb["AWS Batch on Fargate: queued-checks queue<br/>web image, run_queued_checks --check<br/>(security group: web)"]
    qcb --> rds
    qcb --> rdsv
    rds[("RDS PostgreSQL 16<br/>core")]
    rdsv[("RDS PostgreSQL 16<br/>PII vault, own KMS key")]
    web --> rds
    web --> rdsv
    jobs --> rds
    webjobs --> rds
  end
  web --> s3[("S3: uploads, results,<br/>refdata, snapshots")]
  jobs --> s3
  batch -- "reads uploads,<br/>writes results" --> s3
  efs[("EFS: the workers'<br/>reference folder")]
  cs -- "fills from refdata<br/>(read-write)" --> efs
  batch -- "reads (read-only)" --> efs
  cs -- "DescribeJobs, SubmitJob<br/>(fallback)" --> batch
  cs -- "DescribeJobs, SubmitJob" --> qcb
  qcb --> s3
  web --> ses["SES SMTP"]
  web --> sm["Secrets Manager"]
  cw["CloudWatch alarms"] --> sns["SNS topic (email)"]
```

The background services and jobs that need no personal information run in the `jobs` security group, which reaches the core database
only and is given no vault URL; `purge_expired` and the account jobs run with the web task's access. Batch workers reach neither
database. Queued checks (`queued_checks.tf`) are the exception: they are the web request's own work moved to a Batch job, so they run in
the web security group with the web task's role, environment and secrets, PII vault included (a PII upload is checked there).
`monitoring.tf` adds metric filters on `check_health`'s JSON line and alarms for failing or silent checks, unhealthy web
tasks, a background service with no running task, 5xx answers, memory and database load.

The ReCET worker prices from a reference folder on its own file system (the ACC files and the impact-profile library, about 15 GB).
In AWS that folder is one EFS file system (`efs.tf`), reached only from the jobs and worker security groups, through one access point,
over TLS with the task's role. The calculations sync is its only writer: every 5 minutes it copies from the refdata bucket the files a
new run would be pinned to (per ACC year the newest published electric ACC pack, else the newest draft, and the impact-profile library
chosen the same way), checks each file's SHA-256 against its pack's manifest, and writes the folder's `manifest.json` in ReCET's format
(each file's size and SHA-256, a draft pack's ACC marked as a draft) so a worker never hashes the files. AWS Batch ReCET jobs and the
fast lane mount it read-only. A newly published pack reaches it on the next pass; a run pinned to it before then is refused by the
worker as having different reference files and can be started again, and the `calculations.reference_folder` health check lists what
the folder does not hold yet. Reads are free in bursting throughput mode; an alarm says when burst credits run low.

The calculations-sync service (`fast_lane.tf`) is one task with two containers: the sync and the fast lane's worker. A deploy starts
the new task beside the old one (minimum healthy 100%) and stops the old only once the new fast lane is healthy, that is warmed up on
every ACC (its health check reads the ready file; up to 10 minutes), so small work keeps its fast start through a deploy; the two syncs
overlap for those minutes, which they may, since every record change they make is conditional on the record's state.

The web and jobs tasks get their settings from the module's variables and their secrets from one Secrets Manager value
(`secrets.tf`): `support_email`, `feedback_url`, `issue_repository`, `issue_app_id` and `issue_app_installation_id` become the
`CEDARS_*` settings of 2.5, and the tracker's two secrets (`CEDARS_ISSUE_WEBHOOK_SECRET`, `CEDARS_ISSUE_APP_PRIVATE_KEY`) are passed
only once `issue_tracker` is set, as `ETRM_DATABASE_URL` is once `etrm_database` is (a key the secret lacks would stop the tasks
starting).

### 2.5 Settings

`cedars/settings/` has `base` (shared), `dev`, `test`, `sandbox` and `prod`. Everything machine-specific comes from the environment,
never from files: the database URLs, storage, the calculation backend, limits and integrations. The main switches:

| Setting (environment) | Default | Meaning |
| --- | --- | --- |
| `DATABASE_URL`, `VAULT_DATABASE_URL` | local `cedars` database; no vault | The core database; the vault alias exists only when its URL is set (`VaultRouter`). A second alias, `jobs`, is another connection to the core database through which check jobs are written (`RULES_JOBS_DATABASE`; nothing is migrated through it, `JobsRouter`) |
| `RULES_RUN_IN_WORKER`, `RULES_CHECK_WAIT_SECONDS` | on; 120 | A filing's rules run as check jobs by the worker of its engine release (off: in the website's copy of the engine, as in tests); how long a page that waits for a check job waits (the editable `check_wait_seconds` limit) |
| `CEDARS_STORAGE_BACKEND`, `CEDARS_STORAGE_ROOT`, `CEDARS_BUCKET_*` | `local`, `var/storage` | Object storage backend and its four areas |
| `CALCULATIONS_BACKEND` | `local` | `local` (worker processes) or `batch` (AWS Batch) |
| `QUEUED_CHECKS_BACKEND` | `local` (`inline` in dev and tests) | Where uploads too large to check while the page waits are checked: `local` (`run_queued_checks --loop`), `batch` (a Batch job each) or `inline` (once the request commits) |
| `QUEUED_CHECK_RECORDS`, `QUEUED_CHECK_MB`, `QUEUED_CHECKS_AT_ONCE` | 25,000; 25; 1 | First-run defaults of the editable `queued_check_records`, `queued_check_mb` and `queued_checks_at_once` limits: over either of the first two an upload is queued; how many queued checks run at once |
| `QUEUED_CHECKS_BATCH_QUEUE`, `QUEUED_CHECKS_BATCH_JOB_DEFINITION`, `QUEUED_CHECKS_MAX_HOURS` | blank; blank; 6 | The Batch queue and job definition of queued checks; a check running longer is taken to have died with its worker |
| `CALCULATIONS_WORKER_COMMAND` | `recet worker` | What the local backend runs |
| `CALCULATIONS_FAST_LANE`, `CALCULATIONS_FAST_LANE_RECORDS`, `CALCULATIONS_FAST_READY_FILE` | off; 5,000; `/tmp/cedars-fast-lane-ready` | With the batch backend, check jobs and runs up to that many records (the editable `fast_lane_records` limit) go to a ready fast worker (`calculations_worker --fast`), which keeps the ready file fresh for its health check |
| `CALCULATIONS_REFERENCE_FOLDER`, `CALCULATIONS_REFERENCE_SYNC_SECONDS` | blank; 300 | The workers' shared reference folder that `calculations_sync` fills from the data packs, and how often (blank: not kept here) |
| `CEDARS_BATCH_QUEUE_SMALL`, `CEDARS_BATCH_QUEUE_LARGE`, `CEDARS_BATCH_JOB_DEFINITION` | blank | The Batch queues and the job definition a release names none of |
| `CALCULATIONS_SMALL_RUN_RECORDS`, `CALCULATIONS_MAX_RECORDS` | 10,000; 2,000,000 | The small-runs lane's size; the largest job accepted |
| `CALCULATIONS_RESULTS_CACHE`, `DATA_CACHE` | under `var/cache` | Local copies of run group sums and of publication snapshots (the image makes `/app/var` writable by its user) |
| `FRONT_PAGE_REFRESH_IN_BACKGROUND` | on | The front page's stale claims rows are reread on a thread after the response |
| `IMPACT_PROFILES_INLINE_JOBS`, `DATA_DOWNLOAD_INLINE_JOBS` | off (on in dev) | Run queued jobs in the request instead of a worker |
| `CEDARS_SUPPORT_EMAIL`, `CEDARS_FEEDBACK_URL` | blank | The support address the sign-in pages and Help give (blank: none shown), and a feedback form or survey Help links to (blank: an email to the support address) |
| `CEDARS_ISSUE_APP_ID`, `CEDARS_ISSUE_APP_INSTALLATION_ID`, `CEDARS_ISSUE_APP_PRIVATE_KEY` | blank | A GitHub App installed on the issue repository with permission to write issues; with all three set a backlog manager can have the site post a work item's issue ([Work items](#143-work-items-and-the-backlog)) |
| `CEDARS_ISSUE_REPOSITORY`, `CEDARS_ISSUE_WEBHOOK_SECRET` | blank | The developers' issue tracker (`owner/repository` on GitHub) that a ready work item's issue is started in, and the secret that tracker signs its events with; with both set the site takes signed events at `/hooks/issue-tracker/` ([Work items](#143-work-items-and-the-backlog)) |
| `CEDARS_TESTING` | off (on in dev, test and the sandbox) | Testing on the site: testers step through the loaded test scripts and record results. Never on in production |
| `CEDARS_VIEW_SWITCHING` | off (on in dev and the sandbox) | Switching views: an account holds only the acting organization's permissions, and may take the community view from the header ([5.3](#53-signing-in-and-acting-for-an-organization)). Never on in production |
| `CEDARS_PAGE_VIEWS` | off (on in the sandbox) | Page views: each page a signed-in account opens is recorded with the organization it acted for (`PageView`, [5.3](#53-signing-in-and-acting-for-an-organization)), shown on Sign-ins and page views. Sign-ins are audited everywhere, whatever this says |
| `ETRM_DATABASE_URL`, `ETRM_SYNC_RETRY_MINUTES` | blank; 10, 30 | The eTRM source and the nightly sync's retries |
| `IMPACT_PROFILE_TERRITORIES`, `LOAD_SHAPE_FIRST_START` | PGE, SCE, SCG, SDGE; 2027-01-01 | First-run defaults only: CPUC administrators change both on Impact profiles' Settings page (`impact_profiles/policy.py`, `LibrarySettings`, one row per change) |
| `CEDARS_REQUIRE_MFA` | on (only dev may turn it off) | Every account needs a second factor |
| `CEDARS_API_RATE_USER`, `CEDARS_API_RATE_ANON`, `CEDARS_API_TOKEN_MAX_DAYS` | 120/min, 30/min, 365 | API throttles and token life |
| `CEDARS_NUM_PROXIES` | 0 (prod: 1) | Proxies in front; the API throttles and the sign-in rate limits take the caller's address from the entry the load balancer added to `X-Forwarded-For` |
| `CEDARS_UPLOAD_MAX_MB`, `CEDARS_UPLOAD_MAX_FILES`, `CEDARS_UPLOAD_MAX_UNZIPPED_MB` | 150, 20, 1,024 | Each uploaded file; files in one upload; what an uploaded .zip or workbook unpacks to |
| `HEALTH_*` | see `base.py` | Thresholds of the job and system health checks |
| `CALCULATIONS_WORKERS_SMALL`, `CALCULATIONS_WORKERS_LARGE` | 1, 1 | How many runs each lane is taken to work on at once, for the queue's wait estimates only; on AWS Batch the Terraform sets each to its queue's vCPU cap over a job's vCPUs (`small_run_max_vcpus`, `batch_max_vcpus`, `worker_vcpu`) |
| `DATA_QUERY_MEMORY`, `DATA_QUERY_SPILL` | 512MB; a folder in the system temp | DuckDB's memory limit per published-data query, and where it spills beyond it |
| `ETRM_SCHEMA` | `etrm` | The schema of eTRM's database the sync reads |
| `LOG_LEVEL`, `DJANGO_HSTS_SECONDS` | INFO; one year (prod) | The root logger's level; the HSTS header's age in production |

Every limit people meet (upload size and files, run records, Edit inputs rows, download rows, API rates, comment length ...) is such a
setting, listed by `cedars/services/releases/limits.py` on the public Limits page. A few are limits the CPUC sets without a release
(`Limit.editable`): runs one account may have waiting or running, how long a sign-in lasts and may sit unused, and the pre-upload
checker's file size, how long a page waits for a check job, how long a run takes before it sends a finished notice, and the size over
which an upload is checked by a worker instead of while the page waits and how many such checks run at once. A CPUC system administrator changes them on Change limits (`/limits/manage/`, `releases.service.set_limit`, each
change a `LimitChange` row with its reason and an audit event); the setting is then only the first-run default, and the code that
enforces one reads `limits.value(key)`.

## 3. Code structure and the rules between its parts

```text
cedars/
  settings/      base, dev, test, sandbox, prod
  core/          the site shell: base templates, header (nav.py), page help, help pages, search, My queue, Your work, health,
                 storage, uploads, workbooks, API base, front page and search wiring
  services/      shared services, one Django app each (accounts, audit, registry, dictionary, rules, specifications, submissions, refdata,
                 notifications, retention, vault, legacy, snapshots, releases, feedback, testing, sandbox, accessibility)
  modules/       one Django app per module (administration, impact_profiles, monthly, calculations, programs, budgets,
                 claims, documents, data)
engine/          recet-commit: the pinned ReCET commit; wheels/ (built, not committed)
data/            dictionary/recet-<version>.json (the engine's field catalog), recet_docs/ (the engine's documents)
infra/terraform/ the AWS stacks
scripts/         build_engine_wheel.sh, export_recet_dictionary.py, export_recet_docs.py
tests/           pytest-django on PostgreSQL; tests/a11y drives Chromium with axe-core
```

The apps, in `INSTALLED_APPS` order:

| Layer | App | What it owns |
| --- | --- | --- |
| Core | `cedars.core` | Base templates and static files, the header and its menus (`nav.py`), page help and tours (`page_help.py`), Help and the FAQ, site search (`search.py`), My queue (`queue.py`), Your work (`yourwork.py`), sortable and paged tables (`tables.py`), compact tick lists (`tick_lists.py`, with `TickListInput` for a form field), the shared program, field and member pickers (`pickers.py`, `ProgramsField` for several programs in a form; choices read from the registry, dictionary and accounts services), the two-list column picker every page that chooses columns uses (`core/_field_picker.html` and `core/field_picker.js`, loaded on every page: a catalog of columns with groups and definitions on the left, searched by name and definition, the chosen columns on the right in the order chosen or the catalog's order, filling the page's own text box or hidden comma field; an id prefix per picker so a page holds two; without scripts the page's own tick boxes; on output templates, Results and Compare, record downloads, the cost-test builder's input streams and the publication scan settings' columns left out, over the current data dictionary there), health checks (`health.py`), object storage (`storage.py`), uploads (`uploads.py`), accessible workbooks (`workbooks.py`), zip streaming, the API base and `/healthz`; the database cache table `cedars_cache` (migration) |
| Service | `cedars.services.accounts` | Users, organizations and their codes, memberships, grants, role templates, access requests, recertification, access policy, API tokens, sign-in middleware |
| Service | `cedars.services.audit` | The append-only audit trail, the request context it stamps on every event, each action in words (`words`) for the histories and the audit log, sign-ins, sign-outs and failed sign-ins (`audit/signals.py`), and the page views of signed-in accounts where they are recorded (`PageView`, `PageViewMiddleware`) |
| Service | `cedars.services.registry` | Programs and their effective-dated versions, statewide leads and IDs that follow a statewide program, filing cycles, reporting periods, statewide allocation versions, program change policy and requests, goal sets; the operating budget, reported spend, program records and evaluation hooks |
| Service | `cedars.services.dictionary` | Field catalog versions (the engine's and the platform's own records), aliases, usages, value lists, field retirement, templates and schemas, the legacy crosswalk |
| Service | `cedars.services.rules` | Rule sets and rules as data, run by the engine's rule runner; the pre-upload checker; the list of checks written in code |
| Service | `cedars.services.specifications` | Filing specifications: one per kind of filing, in versions the CPUC names, each holding the filing's tables and fields, the rule set and built-in checks it is checked against, what prices it, its file format and example records; the starting versions generated from the filing modules' layouts; the version each deadline is pinned to; the editor (`editor.py`: drafts copied from a published version, locked fields, which built-in checks run, the checks before publishing, proposing for comment, publishing with notice and a release note); comments on proposed versions (`comments.py`); legacy CEDARS' download layouts as read-only historic versions (`historic.py`); versions for correcting legacy filings of recent years (`legacy_corrections.py`) |
| Service | `cedars.services.submissions` | The filing calendar, the one state machine for every filing, workflow policy, reopen requests and delegations, comments, corrections in place, publication hooks, pricing through the registered pricer |
| Service | `cedars.services.refdata` | Reference-data packs (ACC, impact profiles, eTRM permutations, cost-test sets ...), tie-outs, pinning; the cost-test set builder |
| Service | `cedars.services.notifications` | Subscriptions fed from the audit trail, follows, deadline reminders, the notifications page, email |
| Service | `cedars.services.retention` | Retention periods per record class, legal holds, the purge job and its purgers |
| Service | `cedars.services.vault` | `PIIContact`, `PIISite` and their uploads in the vault database |
| Service | `cedars.services.legacy` | Staged legacy CEDARS downloads and imported years |
| Service | `cedars.services.snapshots` | Publication snapshots and releases, the personal-information scan |
| Service | `cedars.services.releases` | Release notes, the Limits page, the register of CPUC-mandated changes |
| Service | `cedars.services.feedback` | Requests from any page (a question, a problem, an idea, a comment), with a screenshot taken and marked up in the browser (`screenshots.py`, `capture.js`, `annotate.js`, the vendored html-to-image), the conversation that answers each, and My requests |
| Service | `cedars.services.testing` | Acceptance testing on the site: the loaded test scripts, rounds of testing, assignments and results |
| Service | `cedars.services.work` | Work items (a problem to fix or an improvement to make), the requests joined to each, and the one ordered backlog |
| Service | `cedars.services.sandbox` | The production bundle and the sandbox refresh |
| Service | `cedars.services.accessibility` | Accessibility checks of stored PDFs and workbooks |
| Module | `cedars.modules.administration` | Account, organizations (each with Members, Access requests, Recertification, API tokens and Details pages), members and grants, access requests, recertification, stewardship, role templates, audit log, health, section landing pages (no models of its own) |
| Module | `cedars.modules.impact_profiles` | eTRM sync, load-shape uploads and their checks, generated and custom impact profiles, the profile library |
| Module | `cedars.modules.monthly` | Monthly reports and the 13th-month report |
| Module | `cedars.modules.calculations` | Engine releases, run purposes, runs, dispatch, results, Compare, Edit inputs, output templates, the job API |
| Module | `cedars.modules.programs` | The program catalog and program pages, change forms, the program fields guide (models in the registry) |
| Module | `cedars.modules.budgets` | Budget filings, fund shifts, the operating budget, change letters |
| Module | `cedars.modules.claims` | Claim years, quarterly and statewide claims, links between claims, true-ups, PII uploads, restatements, the claims API |
| Module | `cedars.modules.documents` | The document library, EM&V deliverables, study register, work orders, public comment, subscriptions, PDA, PSR and CEDARS imports |
| Module | `cedars.modules.data` | The front page, dashboards, query layer, downloads, record downloads, saved views, the open data API, parity checks |

### 3.1 Dependency rules

```mermaid
flowchart TB
  mods["Modules (cedars/modules)<br/>programs, calculations, budgets, claims, monthly,<br/>impact_profiles, documents, data, administration"]
  svcs["Shared services (cedars/services)<br/>accounts, audit, registry, dictionary, rules, specifications,<br/>submissions, refdata, notifications, retention, vault, legacy, snapshots,<br/>releases, feedback, testing, sandbox, accessibility"]
  core["cedars.core: the site shell<br/>storage, uploads, nav, page help,<br/>My queue, Your work, health, search, API base"]
  eng["ReCET package<br/>(pinned, imported)"]
  worker["ReCET worker<br/>(separate process)"]
  mods -- "call service functions,<br/>read service models" --> svcs
  svcs -. "call back through hooks the<br/>modules register in ready()" .-> mods
  mods --> core
  svcs --> core
  core -. "front page (data)" .-> mods
  mods -- "Results, Edit inputs,<br/>ACC tables" --> eng
  svcs -- "rule runner, value lists,<br/>cost-test sets" --> eng
  mods -- "job spec (calculations)" --> worker
```

- **A module changes data only through a service's functions** (it may read a service's models to show them) **and never imports
  another module.** A search of `cedars/modules` finds no import of one module by another.
- **A service never imports a module.** Where a service needs a module's work (pricing a filing, publishing it, describing it in a
  notification, adding its rows to a program page), the module registers a function with the service in its `AppConfig.ready()`.
- `cedars.core` is the site shell above both: its URL configuration takes the front page from `cedars.modules.data`. Site search
  imports no module: the parts a service or module offers (filings, runs, confirmed claims, documents) are registered with it.
- The engine is a package dependency, never copied: the web process imports it for results, Edit inputs, rules, value lists,
  cost-test sets and the ACC tables; pricing always goes through the worker (see [ReCET engine integration](#10-recet-engine-integration)).

### 3.2 Extension hooks

Every point where a service calls back into a module is a registration function. These are the platform's internal interfaces:

| Hook | Service | Registered by | What the service calls it for |
| --- | --- | --- | --- |
| `register_pricer` | submissions | calculations | Price a validated filing version (`price_submission`) |
| `register_run_state` | submissions | calculations | Whether a version's pricing run is still running or ended without pricing it |
| `register_run_walkthrough` | submissions | calculations | The measure walkthrough of the run that priced a version, linked from the version's page |
| `register_restater` | submissions | calculations | Price a published filing again as an analysis run (restatements) |
| `register_legacy_corrections` | submissions | (claims, budgets: with their legacy correction pages) | The legacy year a deadline's imported filings are, and how an approved legacy correction's draft is prepared from the imported version |
| `register_publisher` | submissions | budgets, claims, monthly | Publish or withdraw a confirmed version's module data |
| `register_listener` | submissions | snapshots | Snapshot a published version after commit, or drop it on un-confirm |
| `register_reader` | submissions | budgets, claims, monthly | Who may read a filing on the Filings page |
| `register_version_page` | submissions | claims, budgets, monthly | A version's page, which the walkthrough of its pricing run links back to |
| `register_deadline_page`, `register_setup_page`, `register_setup_groups`, `register_setup_link` | submissions | budgets, claims, monthly | The calendar's links, its Add a filing choices, what clearing the calendar removes together, and the set-up page each filing belongs to (the Filing sets page and each deadline's page link it) |
| `register_nothing_to_file` | submissions | monthly | Deadlines that only mark a date (the 13th-month report is generated) |
| `register_filers`, `register_stream` | submissions | claims | Who files a deadline beyond its set-up's list of PAs (statewide: lead PAs), and the run of confirmations it belongs to (`statewide` or the PAs' own) |
| `register_acc_needs` | submissions | budgets, claims, monthly | ACCs the default engine release must carry |
| `register_claims_totals` | submissions | claims | A PA's confirmed claims for a year (read by Monthly reports) |
| `register_operating_budget` | registry | budgets | A PA's operating budget (read by Monthly reports, Claims, dashboards) |
| `register_reported_spend` | registry | monthly | Reported year-to-date spend (budget and spending dashboard) |
| `register_program_records` | registry | budgets, claims, monthly, documents | Each module's rows on a program page, under its own read rules |
| `register_evaluations`, `register_document_filing` | registry | documents | The studies that evaluate a program, and its Add a document link |
| `register_filing` | notifications | budgets, claims, monthly | What a filing version's events concern: its PAs, programs, a summary and the page to open |
| `register_concerns` | notifications | budgets (fund shifts), documents, releases, specifications | The same for a module's own records |
| `register_purger` | retention | calculations, data, feedback, notifications, submissions | Find and delete expired records of a class |
| `register_checker` | rules (`precheck.py`) | budgets, claims | The pre-upload checker runs the module's own rule-set step |
| `register_dispatcher` | rules (`jobs.py`) | calculations | How check jobs reach a worker: the release that checks a version naming none (the default), submitting a queued job (local queue or AWS Batch), whether a worker runs a release now |
| `register_queued_check` | submissions (`queued.py`) | budgets, claims, monthly | How a module checks an upload too large to check while the page waits, of each kind (`claims.upload`, `claims.check`, `claims.pii`, `budgets.upload`, `monthly.upload`): the same check the request would have run, as the person who sent it, returning what the filing page says |
| `register_finisher` | rules (`jobs.py`) | budgets, claims | A check job a filing's check submitted has ended: once all of that check's jobs have, the module checks the version again with them and takes their findings |
| `register_layout_provider` | rules | specifications (a service) | The tables a rule set's rules may test and read, and their key columns: those of the specification version that names it (`specifications.rule_set_layout`), else CEDARS' Measure and ProgramCost |
| `register_coded_checks` | rules (`coded.py`) | budgets, claims, monthly, impact_profiles, vault | The checks each upload runs in code beside the rule sets, listed read only on Built-in checks (`/rules/built-in/`); a check marked optional runs only when the filing's specification version lists it, with the severity the version gives it; an optional check may carry the rules that give its findings (`as_rules`, `coded.AsRule`), which a draft writes into its rule set in its place (`editor.write_as_rules`) |
| `register_impact_checker` | specifications (`impact.py`) | budgets, claims, monthly | How the impact test reads a confirmed filing's own records and checks them under a given specification version (the module's checks against the same year so far or month before, the version's rule set, value lists and built-in checks; nothing stored) |
| `register_filing_set` | specifications (`moving.py`) | budgets, claims, monthly | How a module's open versions are checked again after their filing set moves to another specification version (as CEDARS, from the files they were uploaded with), and which ACCs a filing set is priced on, checked against the engine release the version names |
| `register_example_checker` | specifications (`examples.py`) | budgets, claims, monthly | How a module's checks run on a specification version's example records (its own checks and the version's rule set, as a filing by the example PA, nothing stored), which of its built-in checks need reference data an example lacks (the program registry, eTRM, the year so far), and example values its checks accept |
| `register_locked_fields` | specifications (`editor.py`) | budgets, claims, monthly, vault | The fields each module's code reads, which a draft of its specification cannot remove, rename or retype, nor make optional where required (each module's `locked_fields.py`; a test holds the list to the field names its code names) |
| `register_engine_releases` | specifications (`editor.py`) | calculations | The engine releases a specification version may name (`release_list`: active releases with ReCET's own calculation) |
| `register_list` | dictionary `value_lists.py` | registry (a service) | A list a service keeps as a versioned value list, never handed to the engine: a program's status, segment, primary sector, implementer and category (first version from the program fields guide, read back by `field_guide.values`) |
| `register` | submissions `corrections.py` | budgets, claims, monthly | Each module's record editor for corrections in place |
| `register` | core `queue.py` | accounts, registry, submissions, snapshots, specifications, testing, budgets, documents | Items waiting on the signed-in user in My queue |
| `register` | core `yourwork.py` | accounts, submissions, refdata, calculations, data | The signed-in person's own work at the top of the front page and the Calculations, Reference data and Published data pages |
| `register` | core `health.py` | calculations, impact_profiles, documents, notifications, releases, submissions | Job and system health checks |
| `register` | core `page_access.py` | documents, impact_profiles, refdata, snapshots | Who may open a page outside the header's menus whose own check is finer than a role, so the Help guides link to it only for people it opens for |
| `register` | core `search.py` | submissions, calculations, claims, documents | Parts of the site search results: a signed-in person's own filings and the runs they see, a confirmed claim by its ClaimID, the document library's search (each under its own pages' rules; a hit the query names exactly leads as the best match) |

```mermaid
sequenceDiagram
  participant B as Budgets / Claims / Monthly
  participant S as submissions service
  participant C as Calculations module
  Note over C,S: start-up: AppConfig.ready()
  C->>S: register_pricer(price_submission)
  B->>S: register_publisher(module, on_publish, on_unpublish)
  Note over B,C: later, on a filing
  B->>S: submissions.price(version, job zip)
  S->>C: pricer(version, job zip, ACC, allocation ...)
  C-->>S: run id
  C->>S: record_calculation(version, run, input hash) when the run ends
  B->>S: submissions.confirm(version, current hash)
  S->>B: on_publish(version)
```

## 4. Data model

### 4.1 Where data lives

| Store | What | Notes |
| --- | --- | --- |
| Core PostgreSQL | Every model except the vault's (section 4.4) | Exclusion constraints on date ranges, partial unique constraints, check constraints and triggers enforce the invariants (section 4.3); also the `cedars_cache` table (Django's database cache) |
| Vault PostgreSQL | `PIIUpload`, `PIIContact`, `PIISite` | `VaultRouter` sends the `vault` app there and nothing else; references to core rows are plain integers (`organisation_id`, `version_id`), never foreign keys across databases |
| Object storage | Uploaded files, run inputs and outputs, reference-data packs, publication snapshots, document files, 8,760 shapes (one float64 array per SHA-256) | Keys such as `runs/<id>/job.zip` in four areas; SHA-256 recorded beside every file a record names |
| Parquet | Publication snapshots, run group sums, legacy tables, the impact-profile library | Read with pyarrow and DuckDB |

Most records keep the "versions, not edits" rule: confirmed filing versions, published rule sets, published specification versions, value lists, packs, catalog versions,
release notes, change letters, comments and the audit trail never change.

### 4.2 Entity-relationship diagrams

Model names are the classes in each app's `models.py` (code identifiers keep the original `Organisation` spelling). Only the main
relationships are drawn; who-did-it foreign keys to `User` (created_by, confirmed_by ...) are left out.

**Identity and access** (`cedars.services.accounts`, `cedars.services.audit`)

```mermaid
erDiagram
  User ||--o{ Membership : "belongs through"
  Organisation ||--o{ Membership : has
  Organisation ||--o{ OrganisationCode : "codes over time"
  Organisation |o--o{ Organisation : "successor of"
  Membership ||--o{ Grant : holds
  RoleTemplate |o--o{ Grant : "granted with"
  User ||--o{ AccessRequest : asks
  Organisation ||--o{ AccessRequest : "asked of"
  Organisation ||--o{ RecertificationCampaign : runs
  RecertificationCampaign ||--o{ RecertificationItem : lists
  Grant ||--o{ RecertificationItem : "certified in"
  User ||--o{ ApiToken : owns
  Organisation |o--o{ ApiToken : "acts for"
  User |o--o{ AuditEvent : actor
  Organisation |o--o{ AuditEvent : "active organization"
  User ||--o{ PageView : opened
  Organisation |o--o{ PageView : "acted for"
  User {
    string email UK
    string name
    bool is_active
    datetime deactivated_at
  }
  Organisation {
    string code UK
    string kind "pa, cpuc, other"
    string pa_type "IOU, REN, CCA"
    bool manages_allocation
    bool manages_backlog
    bool federated
    bool active "false once retired"
  }
  Grant {
    string permission "module.action or special"
    string status "pending, active, suspended, revoked, declined"
    datetime expires_at
  }
  AuditEvent {
    string action
    string object_type
    string object_id
    json before
    json after
    string assurance
  }
  PageView {
    datetime at
    string path
    string view_name
    bool community
    int status
  }
```

`AccessPolicy` and `PolicyChange` hold the access settings (two data stewards confirm a change); they have no relationships worth
drawing. A `PolicyChange` with the setting `organisation_federation` is a system administrator's proposal to switch an organization's
directory sign-in while its members hold or wait for PII access; its value names the organization, and a data steward other than the
proposer confirms it before it takes effect.

**Programs, periods and statewide allocation** (`cedars.services.registry`)

```mermaid
erDiagram
  Organisation |o--o{ Program : administers
  Organisation |o--o{ Program : "leads (statewide)"
  Program |o--o{ Program : "follows (PA ID of a statewide program)"
  Program ||--o{ ProgramVersion : "effective-dated versions"
  Program ||--o{ ProgramChangeRequest : "locked-field requests"
  ProgramVersion |o--o{ ProgramChangeRequest : "corrects (in place)"
  FilingCycle |o--o{ AllocationVersion : "for a cycle"
  AllocationVersion ||--o{ AllocationEntry : "per year and statewide PrgID"
  AllocationEntry ||--o{ AllocationShare : "per funding PA"
  GoalSet ||--o{ Goal : sets
  GoalSet ||--o{ GoalCountingRule : counts
  Program {
    string prg_id UK
    bool statewide
    bool portfolio_cost
    date follows_from
  }
  ProgramVersion {
    date valid_from
    date valid_to
    string name
    string segment
    json flags
    bool exclude_from_ce
    datetime corrected_at
  }
  FilingCycle {
    int first_year
    int last_year
  }
  ReportingPeriod {
    string kind "month, quarter, year"
    int year
    int number
  }
  AllocationShare {
    string funding_pa
    decimal electric
    decimal gas
    decimal weighted
  }
```

`ProgramChangePolicy` lists the locked program attributes. `ReportingPeriod` is referenced by filing deadlines (next diagram).

A program is added on its page (`registry.create_program`; `can_add_program`: a PA's organization or programs administrators for
that PA, CPUC system administrators for any PA and for statewide programs; `prg_id_problem`: the PrgID starts with one of the PA's
codes, or SW_, and is never reused in any case). A change starts a new version after the latest one. A **correction** puts right a
version's values in place, keeping its dates (`correct_version`: CPUC system administrators and programs approvers; the version
records `corrected_at` / `corrected_by` and the audit event `program.corrected` keeps the values before). A program's own
administrators send a correction as a `ProgramChangeRequest` with `corrects` set (`request_correction`), which `decide_change`
applies with `correct_version` when approved. Correcting a statewide program's version brings every ID that follows it into line
from that version's start (`_follow_from`); an ID that follows is corrected only through its statewide program.

**Filings** (`cedars.services.submissions` and the filing modules)

```mermaid
erDiagram
  ReportingPeriod |o--o{ Deadline : "on a period"
  FilingCycle |o--o{ Deadline : "on a cycle"
  Deadline ||--o{ Submission : "one per organization"
  Organisation }o--o{ Deadline : "expected filers"
  Organisation ||--o{ Submission : files
  Submission ||--o{ SubmissionVersion : "version 1..n"
  Submission ||--o{ ReopenRequest : "after the due date, or a legacy correction"
  SubmissionVersion ||--o{ Comment : discussed
  Comment ||--o{ Attachment : carries
  RuleSet |o--o{ SubmissionVersion : "checked with"
  SpecificationVersion |o--o{ Deadline : "pinned to"
  SpecificationVersion |o--o{ SubmissionVersion : "checked against"
  Deadline ||--o| FilingSetup : "budgets set-up"
  SubmissionVersion ||--o{ BudgetLine : "budgets"
  SubmissionVersion ||--o{ BudgetResult : "budgets, priced"
  SubmissionVersion ||--o{ ClaimProgramLine : "claims"
  SubmissionVersion ||--o{ ClaimResult : "claims, priced"
  SubmissionVersion ||--o{ ClaimRecord : "claims, per claim"
  SubmissionVersion ||--o{ Restatement : "claims, analysis"
  Restatement ||--o{ RestatementLine : lines
  SubmissionVersion ||--o{ LegacyReproduction : "claims, imported year on its replica"
  Deadline ||--o{ StatewideHoldRelease : "claims, hold released for a late lead PA"
  SubmissionVersion ||--o{ ReportLine : "monthly"
  SubmissionVersion ||--o{ MonthlyResult : "monthly, priced"
  SubmissionVersion ||--o| Snapshot : "published results"
  SubmissionVersion ||--o| LegacyImport : "imported year"
  Deadline ||--o{ QueuedCheck : "large uploads"
  SubmissionVersion |o--o{ QueuedCheck : "Check again, PII"
  Organisation ||--o{ FundShift : shifts
  FilingCycle ||--o{ FundShift : "within a cycle"
  FundShift ||--o{ FundShiftLine : lines
  FundShift ||--o{ FundShiftAcknowledgement : "co-funders and other leads"
  AllocationVersion |o--o{ FilingSetup : "pinned"
  AllocationVersion |o--o{ ClaimYear : "pinned"
  AllocationVersion |o--o{ YearSetup : "pinned"
  Deadline {
    string module "budgets, claims, monthly"
    string kind "e.g. Q1 claim, Q1 statewide claim"
    datetime opens_at
    datetime due_at
    datetime retired_at
  }
  SubmissionVersion {
    int number
    string status "draft, validated, confirmed, published"
    string origin "filed, imported"
    json files
    json findings
    json calculation "run, input_hash, results keys"
    json pack_versions
    bool late
  }
  QueuedCheck {
    uuid id
    string kind "claims.upload, claims.check, claims.pii, budgets.upload, monthly.upload"
    json files "kept until checked"
    int records
    string status "queued, running, succeeded, failed"
    json result "what the filing page says"
  }
  ClaimYear {
    int year UK
    string acc_version
  }
  ClaimResult {
    string run
    string pa "credited PA"
    string prg_id
    json values
  }
```

Each filing module also has an append-only `ChangeLetter` (budgets, claims and monthly each have their own, one per corrected
version against the one it replaces). `WorkflowPolicy` holds each module's correction policy, which a system administrator changes
on the workflow settings page (`/filings/workflow-settings/`, with a reason, audited). `Delegation` names an approver's delegate for
one module and a date range, with who named it and why; it is never deleted: ending it early sets `ended_at`, `ended_by` and a reason,
and `Delegation.objects.in_force(day)` is the one rule every reader (the approver check, the reviewer list, the header) uses. A `QueuedCheck`
is an upload (or a Check again) too large to check while the page waits, kept for a worker ([the filing workflow](#6-the-filing-workflow)). `ClaimYear` and `YearSetup` are tied to their deadlines by year; `FilingSetup` by a one-to-one key.

**Filing specifications** (`cedars.services.specifications`)

```mermaid
erDiagram
  Specification ||--o{ SpecificationVersion : "named versions"
  SpecificationVersion |o--o{ SpecificationVersion : "based on"
  SpecificationVersion ||--o{ SpecTable : "tables, in order"
  SpecTable ||--o{ SpecField : "fields, in order"
  SpecificationVersion ||--o{ CheckSetting : "built-in checks"
  SpecificationVersion ||--o{ ExampleSet : "example records"
  SpecificationVersion ||--o{ ImpactTest : "impact tests"
  SpecificationVersion ||--o{ SpecComment : "comments while proposed"
  SpecComment |o--o{ SpecComment : "the CPUC's answers"
  RuleSet |o--o{ SpecificationVersion : "its rules"
  PackVersion |o--o{ SpecificationVersion : "cost-test set"
  SpecificationVersion |o--o{ Deadline : "pinned to"
  ReleaseNote |o--o{ SpecificationVersion : "announced it"
  Specification {
    string code UK "claims, budget_filing, monthly"
    string module UK "claims, budgets, monthly"
    string name
  }
  SpecificationVersion {
    string name "the CPUC's, unique per specification"
    string slug
    string status "draft, proposed, published, withdrawn, historic"
    json legacy_layouts "historic: the legacy download layouts it records"
    int legacy_first_year "legacy correction: first year it corrects"
    int legacy_last_year "legacy correction: last year"
    string calculation "blank: ReCET; or a CET replica, cet-25.1"
    string rule_set_code
    string engine_release "blank: the default release"
    json file_format
    string fingerprint "SHA-256 of its content"
    date effective_on "first day new filing sets take it"
    string short_notice_reason
    string reason "why the draft was started"
    int proposals "times proposed for comment"
    datetime comments_close_at "end of the comment period"
    string proposal_note "what filers should look at"
  }
  SpecComment {
    int round "the proposal it was written on"
    string author_name
    string table "blank: the whole version"
    string field "blank: the table"
    string text "never changed"
  }
  SpecTable {
    string name
    json other_names
    bool required
    json keys
    string replace "key or claim"
    bool vault
    json refuse_without
  }
  SpecField {
    string name
    json other_names
    string requirement "required, optional, system"
    string type "text, number, integer, flag, date, year_quarter, year_month, phone, email"
    int max_length
    int decimals
    string value_list
    string default
    string example
  }
```

A version's fields take their meaning from the data dictionary and name a value list by its name; value lists keep their own versions
and are not frozen inside a specification version. A field's type is one of a fixed list, each with its own check and words. The
two PII tables are vault tables of the claims specification (`vault`): their fields and rules are public, their data only ever in the
vault.

Who reads a version (`specifications.can_read`): a published, withdrawn or historic one, anyone, signed in or not; a proposed one,
anyone signed in; a draft, CPUC system administrators. Every page, download and API answer below goes through it, and the API serves published and
withdrawn versions only.

**Editing a specification** (`specifications/editor.py`, `editor_views.py`). A CPUC system administrator starts a draft from a
published version (`start_draft`, one draft per specification): its rows are copied, and the rule set its filings are checked against
(`rule_set_of`: the one it names, else the one of its code in force) is copied as a draft in the rule library (`rules.new_version`),
linked to the draft and published only with it (`rules.publish` refuses it on its own). On the tables the rule set gives field
constraints for (Measure and ProgramCost), a field's requirement, type, largest length and value list are checked by those constraints
rather than by the module, so the two are **kept in step** (`specifications.rule_differences`, `editor.align_rules`): a field added,
changed or removed takes its field constraints with it (only the checks of the attributes that changed), every place where they still
disagree is listed on the draft's Rules page and stops it being published, and "Bring the rules in line with the fields" makes the rule
set give exactly what the fields ask for, with a reason (`specification.rules_aligned`). The fields decide; ranges, patterns,
uniqueness and two-column keys are the rule set's own. A rule that still reads a field the draft removes (in its test or a condition,
`rules.reads_field`) stops the draft until a person changes or removes it. The Rules page also offers **sets of rules kept as data**
(`rules/packs.py`, one JSON file per set in `rules/packs/`, for one rule-set code), such as CEDARS' 2026 claims data rules on
measures: "Add these rules" (`editor.add_rule_pack`, `rules.add_rule_pack`) takes out of the draft the rules of CEDARS' files the set
replaces and adds the set's rules it lacks, each audited as any rule added or removed (`rule.removed`, `rule.added`, with the set's
source), then `rule_set.pack_added`; a published rule set never changes, so a set reaches filings with the version it is added to.
The draft has a
page per part (Settings, Tables and fields, Rules, Built-in checks, Examples, Impact test, Workbook, Changes, Comments, Publish) and a form per field and table; every change is
audited with its reason (`specification.*` actions). A field's type is chosen from the fixed list. A **locked** field (`locks`) is a
table's key, a column an upload is refused without, a field a module's code reads (`register_locked_fields`) or one the installed
engine reads to price a Measure or ProgramCost record (`recet.editor.CALC_COLUMNS`): it is never removed or retyped, and a required one
stays required. **Publishing** (`publish`) needs the checks of `problems` passed (a summary, a registered active engine release if one
is named, a published cost-test set, keys and refused-without columns that are fields, known value lists, valid examples, every
locked field of the version it was copied from kept, fields and rules in step, and at least one change) and a day it takes effect after today, with the release
notes' notice (`CEDARS_RELEASE_NOTICE_DAYS`) unless a reason is given. It publishes the draft rule set to take effect that day, a
release note (one specification change, in the module's part of CEDARS) and the version, frozen with its fingerprint. New filing sets
take the newest published version in effect (`current`: `effective_on` passed or blank); a version announced but not yet in effect
is listed as coming.

**Proposing a version for comment** (`editor.propose`, `comments.py`; optional, from the draft's Publish page). A draft that passes
`problems` is proposed with the last day for comments (`comments_close_at`, the start of the next day) and a note on what filers
should look at: it becomes `proposed`, frozen like a published version (the version trigger, its parts' trigger, `rules._require_draft`
for its draft rule set and `value_lists._require_draft` for the codes of a list made in it), and each proposal counts a round
(`proposals`). Anyone signed in reads it, its template and examples, and comments (`comments.post`, while `open_for_comment`) on the
whole version, a table or a field, for their active organization; CPUC system administrators answer (`comments.reply`, a `SpecComment`
replying to it) while it is proposed or back in draft. Comments are never changed (trigger, migration 0008) and stay with the version
once it is published, readable by anyone signed in. A CPUC system administrator moves the last day or ends comments
(`change_comment_period`, `end_comments`, the only change a proposed version takes, migration 0008), returns it to draft to act on the
comments (`return_to_draft`; it may be proposed again), or publishes it once comments have closed (`publish` returns it to draft in the
same transaction and publishes it as any draft). Each step is audited (`specification.proposed`, `.commented`,
`.comment_period_changed`, `.returned_to_draft`); `specification.proposed` and `specification.commented` are notification events
(`comments.concern`, registered with `register_concerns`), the proposer is sent each filer's comment and the filer each answer
(`notifications.notify`, keyed so a subscriber hears once), and comments not yet answered are in every CPUC system administrator's My
queue (`comments.unanswered`).

**Legacy CEDARS layouts** (`specifications/historic.py`). The record-level downloads the legacy years were imported from came in six
published layouts (`dictionary/legacy.py`). Each is recorded as a `historic` version of the claims or budget filing specification
(five versions: claims 2016-2022, claims 2023-2026 with its participants file, budget filings 2017-2031, the 2024-2027 application, the
2026-2027 true-up), one table per download file and each column a field under CEDARS' own label, in the download's order, typed
number or text and saying the platform field it is loaded as; `legacy_layouts` names the layouts it holds. The documents are generated
from the crosswalk (`historic.documents`), stored as `historic/<slug>.json` (`manage.py specification_historic --write`, and without
`--write` a check that they still match; a test holds them to the crosswalk) and loaded by migration 0009. A historic version is never
current, never offered when a filing set is set up, never copied into a draft, exported, checked against or changed (the version
trigger freezes it and refuses deleting it, migration 0009), and has no template, schema or examples; `readable_versions` and the API
leave it out. Its page lists the legacy imports loaded from downloads in its layouts (`legacy.imports_in_layouts`), the specifications
page lists the layouts under each specification, and an imported version's page links its layout (`legacy.imported`,
`historic.for_layouts`).

**Legacy correction versions** (`specifications/legacy_corrections.py`). A correction of a recent year imported from legacy CEDARS is a
version filed on the platform, so it is checked against a published version made for it ahead of time. Each covers the legacy years it
corrects (`legacy_first_year`..`legacy_last_year`) and names the calculation that prices it (`calculation`): the CET replica of the
release legacy CEDARS priced those years with, in the current engine release (claims 2024-2025 on CET 24.3, 2026-2027 on CET 25.1).
A claims version holds the claim, measure, program cost and withdrawal tables of the starting claims version, a field the year's legacy
download did not hold made optional. Budget filings have versions too, by the filing's first program year and on the same replica as
that year's claims (2024-2025 on CET 24.3, 2026-2035 on CET 25.1), with the measure and program cost tables of the starting budget filing
version, a field any of the legacy filing layouts did not hold made optional. The documents are generated (`legacy_corrections.documents`),
stored as `legacy_corrections/<name>.json` (`manage.py specification_legacy_corrections --write`, and without `--write` a check; a test
holds them to the generator) and loaded published by migrations 0010 (claims) and 0011 (budget filings). Such a version is never a specification's current or coming version, never a choice when a filing set is
set up or moved (`current`, `coming`, `moving.choices` and `readable_versions` leave it out); `for_legacy(module, year)` finds the one
for a year, `calculation_of(version)` gives the calculation that prices a filing on a version ("recet" for every other version), and the
specifications page lists them apart. A draft copied from one keeps its years and calculation.

A locked period field (PrgYear, ClaimYearQuarter) may take its period's own type (whole number, year and quarter) in a draft:
the module reads the same text and the type checks it more closely (`editor.PERIOD_TYPES`). Every other locked field keeps its type.

**Renaming a field** (`editor.rename_field`): a field that is not locked keeps its place and attributes under a new name, recorded as
`SpecField.renamed_from` (migration 0004); the old name joins its other accepted names, so a file in the old layout still uploads, and
the draft rule set's rules that name it are rewritten (`rules.rename_field`, `rules.renamed_test`: the rule's field, the names in its
definition and its conditions on that table; a rewritten rule takes a new ID that records the one it replaces). `compare` shows it as
one renamed field and those rules as unchanged but for the name. Publishing renames the field in the data dictionary
(`dictionary.changes.rename_fields`); another specification's draft that still has the old name lists it as a rename to accept
(`pending_renames`). Data filed earlier is never rewritten and keeps the name it was filed with.

**New value lists** (`editor.new_value_list`): a field that is not locked can take its codes from a new list made in the draft, for
codes no list has. The list is a `ValueList` with `made_for` (the version, in words) and `made_in` (the draft) set (dictionary
migration 0006, `value_lists.create_list`), its first version a draft with the codes typed on the field's page; more are added or
loaded from a CSV on the list's own draft page. The engine has no such list, so `apply_to_engine` never hands it over: each filing
module checks the field itself (CLM-LIST, BUD-LIST, MON-LIST, CEDARS' own processing, so always run) with
`specifications.list_problems` against the codes of the version in force (`value_lists.codes_for_check`), each accepted from its
first to its last year. The list's first version is published only with the specification version, taking effect the same day (the
value-list pages refuse to publish or discard it on its own); a list no field names any more is dropped then, and discarding the
draft drops every list it made. `problems` refuses a draft whose new list has no codes, or that names another draft's unpublished list. The Tables and fields page also offers **sets of value lists kept as data** (`list_packs.py`, one JSON file per set in
`list_packs/` naming the specification it is for, each list's field and name, with its codes in a CSV beside it), such as CEDARS'
2026 claims value lists (nine Claim and Participant fields; the CMPA tool's lists are never kept as data, because they change as
projects go into that tool). `editor.add_value_list_pack` makes each list the draft's fields do not name yet as a list made in the
draft (`create_list`, then its codes by `upload_codes`) and points its field at it, a locked field included (its lock keeps its type
and requirement; the module reads whether it is filled, not its codes); a list the data dictionary already has is named as it is
(`change_field`). Each list and the set are audited (`specification.value_list_made`, `specification.value_list_pack_added`).

**Example files** (`examples.py`, the draft's Examples page): each `ExampleSet` holds records per table, checked by the same checks a
filing gets. A draft copied from a version with no example set gets one CEDARS writes (`generate_rows`: one record per table, the vault's
aside; each field's example or default, else the module's example value (`{year}` the example year) for a field its checks or CEDARS'
rules read, else for a required field a value of its type or a code its value list accepts in the example year, and one value per key
field across the tables so they link; any other optional field stays blank). The module's values make the claims and budget examples a
fully valid filing: no finding from any rule of CEDARS' published rule sets, and the engine's input check passes them
(`tests/test_valid_filings.py`). `check` lays the set on the draft's fields first (`fit`: a renamed field's column moved, a removed one dropped, a
new one filled) and stores its report on it (`ExampleSet.report`, migration 0005): the fields' own checks, then the module's checks
through `register_example_checker` (claims `derive_checks` and its rule-set step, budgets `derive` and its rules, monthly `derive`, each
with `apply_checks`, as the example PA's filing for this year, with an organization that is never saved so no program is its own); the
conditional rules whose condition no record meets (`rules.condition_met`); and the checks that need reference data, which do not count.
`checked` keeps the state (`examples.state`: the version as a document and its rules) the report belongs to; the Examples and
Publish pages and `publish` check again when it is stale, and `problems` refuses a draft whose example has a rejected finding. Staff
load an edited set from its workbook or .zip (`read_file`, `replace_rows`, audited), refused when a value looks like personal
information (the publication scan's patterns), or write the generated set again.

**Impact test** (`impact.py`, the draft's Impact test page): how real filings would fare under a draft before it is published. It
takes the latest confirmed version of each organization's most recent filing of the specification's module, filed on the platform
(`filings`; legacy years imported as published were never checked here), reads its own records through `register_impact_checker`,
lays them on each version's tables (`refit`: a renamed field's column moved, a column the version lacks dropped) and checks them twice
with the module's checks (and a value list the draft makes, until it is published, against its draft codes): under the version the filing was checked against and under the draft, both today, so the difference is the
draft's alone. Nothing it tests changes. Each run is an `ImpactTest` (migration 0006) with the draft's state (`impact.state`: its tables,
fields, checks and settings, its rules and the codes of the lists it makes) and its report: per filing the records rejected and warned before and now, newly rejected, newly warned and no
longer rejected (by table and line), and the required fields its tables lack or leave blank; per rule the new findings, by
organization, with up to five records. A run is audited (`specification.impact_tested`). The test does not stop publishing: the
Publish page shows whether it is current, and `publish` runs it again when the draft has changed since, so a published version keeps
the test it was published on.

**Editing in a workbook** (`workbook.py`, the draft's Workbook page). The draft downloads as a workbook (`draft_xlsx`: About, Settings,
Tables, Fields and Rules sheets; the About sheet names the draft, so another draft's workbook is refused), is changed in Excel and loaded
back. `read` turns the workbook into the changes it makes, each with its sheet and row: settings, a table's other names and guidance,
fields removed (a row deleted), renamed (the Rename to column), changed and added (a new row), the fields' order (the rows' order,
`editor.order_fields`, one audit event), then rules removed, changed (a changed test, as the JSON the engine reads, follows a field the
same workbook renames) and added (a row with no rule ID). `preview` makes every change in a transaction it rolls back, each in its own
savepoint, so the page shows every difference and each one the editor would refuse before anything changes. The workbook is held in the
session until it is confirmed with a reason (`load`): every change is made through the editor's own functions, checked and audited as on
its page, or none is, and the load itself is audited with the file's SHA-256 (`specification.workbook_loaded`).

**Export and import between environments** (`transfer.py`; Export on a version's page, the Import a version page). A version built
and tested in the sandbox moves to production as one package (`export`, any status): a .zip with the version document (tables, fields
with their definitions, built-in check settings, file format, guidance, examples), its rules, the value lists made for it with their
codes, the cost-test set's own file and what it changes from its base, and a manifest with each part's SHA-256, the environment, who
exported it (by name), when, and the version's fingerprint. `read` refuses a package whose parts or version no longer match the
manifest. `preview` shows what an import would make: a draft is made in a transaction that is rolled back, to list what it changes
from the version published here (`change_lines`) and what stops its publishing (`problems`). A specification with a draft already, a
name taken, or an engine release or cost-test set not registered here stops the import; a missing value list is made in the draft
from the package's codes (published or dropped with it); a list with other codes here and a definition that differs from the data
dictionary are reported, never overwritten. `import_package` always makes a draft, based on the version published here, with a draft
rule set of the package's rules, so it goes through this environment's own publish checks and impact test; its `imported`
field keeps the manifest, the package's SHA-256 and the document, and the version's page shows whether it is still identical to
what was exported or what changed (`provenance`). Both are audited with the file's name and SHA-256 (`specification.exported`,
`specification.imported`).

**Choosing and moving a version** (`moving.py`, the set-up pages and the Move to another specification version page). A filing set
(a claim year with its statewide claims, a budget filing, a year of monthly reports) is set up on the version a CPUC system
administrator chooses from the published versions of its specification in effect (`choices`, newest first; the current one is
offered). `setup_problems` refuses a version of another module, one not published or not yet in effect, and one whose engine release
does not have an ACC the set is priced on (`register_filing_set`'s `accs`); every deadline of the set is pinned to the version
(`submissions.add_deadline`), except one that takes no filing (the 13th-month report). A mistake in a version in use is fixed by
publishing the next version and moving the set to it (`move`): only to a version published after the ones the set follows (`later`),
with a reason, after the move page has shown the impact test on the set's own confirmed filings (`preview`: the latest confirmed
version of each organization in the set). `submissions.move_specification` re-pins each deadline, audits it
(`deadline.specification_moved`, a notification event of the filing calendar, so subscribers hear the reason) and voids the
calculation of each open version filed on the platform; each is then checked again through the module's `recheck`, one at a time, so
one that cannot be checked is reported and the others still are. Confirmed versions are not touched: they stay recorded against the
version they were checked with.

**Built-in checks follow the version.** Each check written in code (`rules.coded.CodedCheck`) is either CEDARS' own processing, which
always runs, or `optional` with the `severities` a version may give it (`choosable`: the claims module's data rules on the Claim and
Site tables, CLM-SITE to CLM-CCAREN, and the budgets and monthly warnings BUD-NOCOST, MON-NOCOST and MON-YTD). The claims, budgets and
monthly checks pass their findings through `specifications.apply_checks_for_filing` before they are stored: an optional check the
filing's version does not list is dropped, and a choosable severity takes the version's `CheckSetting.severity`; a version that lists
no checks, and a check added to the code after the version was published, keep every finding. A new draft lists the checks the code
has now (`_sync_checks`), and the draft's Built-in checks page sets which optional checks run and their severity (`set_checks`,
audited as `specification.checks_changed`).

```mermaid
stateDiagram-v2
  [*] --> Draft: start_draft (copy of a published version and its rules)
  [*] --> Draft: import_package (a package exported from another environment)
  Draft --> Draft: settings, fields (add, change, rename, remove, new value list), tables, rules, built-in checks, examples, impact test, a workbook loaded back (audited)
  Draft --> [*]: discard (with its draft rules and new value lists)
  Draft --> Published: publish (checks and examples passed, impact test kept, notice, release note, rules and new value lists published)
  Published --> Coming: effective_on after today
  Coming --> InEffect: on effective_on, new filing sets take it
  Published --> InEffect: effective_on reached
  InEffect --> InEffect: filing sets set up on it, or moved to it from an earlier version (open versions checked again)
  InEffect --> Withdrawn: only if no filing used it
```

**Calculations and reference data** (`cedars.modules.calculations`, `cedars.services.refdata`, `cedars.services.snapshots`)

```mermaid
erDiagram
  Organisation |o--o{ Run : "belongs to"
  User ||--o{ Run : owns
  AllocationVersion |o--o{ Run : "allocated with"
  SubmissionVersion |o--o{ Run : "prices"
  Run |o--o{ InputDraft : "drafted from or checked by"
  User ||--o{ InputDraft : owns
  User ||--o{ OutputTemplate : owns
  User ||--o{ ResultView : owns
  RunPurpose ||--|{ RunPurposeVersion : "settings, versioned"
  RunPurposeVersion |o--o{ Run : "started from"
  Deadline |o--o{ RunPurpose : "is for"
  PackVersion ||--o{ TieOut : "checked by"
  PackVersion ||--o{ EtrmPermutation : "eTRM pack rows"
  PackVersion ||--o{ EtrmPackage : "eTRM pack summary"
  PackVersion |o--o{ CostTestBuild : "started from"
  PackVersion |o--o{ FilingSetup : "cost-test set"
  PackVersion |o--o{ ClaimYear : "cost-test set"
  Organisation ||--o{ RateSet : "retail rates per ACC"
  RateSet ||--|{ RateSetVersion : "versions"
  Snapshot }o--o{ Release : "in force in"
  Snapshot ||--o| PIIScan : scanned
  EngineRelease {
    string release UK "e.g. 0.1.93"
    json calculations "recet, cet-25.1 ..."
    json accs
    bool default
    string image
    string batch_job_definition
  }
  Run {
    uuid id PK
    string name "the owner renames it"
    string note "the owner's note"
    string engine_release "release by value"
    string calculation
    string acc_version
    json settings
    json inputs "key and sha256 each"
    string input_hash
    string lane "small, large"
    json spec
    json progress
    json receipt
    string status
  }
  RunPurpose {
    string key UK "e.g. 2026-claims"
    string name
    string kind "claims, budget_filing, analysis"
    date offered_from
    date offered_until
  }
  RunPurposeVersion {
    int number "1, 2 ... per purpose"
    json settings "release, ACC, market effects, checks ..."
    string reason
    bool after_due "a correction after the filing was due"
  }
  Worker {
    string name UK "host:pid"
    string release
    json lanes
    datetime last_seen_at
  }
  PackVersion {
    string kind "acc_electric, acc_gas, impact_profiles, etrm_permutations, cost_tests ..."
    string label
    string status "draft, published, withdrawn"
    json manifest "path: sha256, bytes"
    string fingerprint
    json checks_at_publication "the checks it was published under"
  }
```

A run names its engine release by value (`Run.engine_release`), so it keeps naming the release it ran on whatever later happens to
the `EngineRelease` row. A run purpose (`RunPurpose`, Reference data, Run purposes, `calculations/purposes.py`) is a standard run (each
year's claims, each budget filing) kept by CPUC system administrators: its settings (`calculations.purposes.FIELDS`: release, ACC, market
effects, priced for, filing checks, cost-test set, societal test, statewide allocation; always ReCET's own calculation on the earliest
claim year in the job) are a `RunPurposeVersion`, never edited, a change being a new version with a reason. A run that names a purpose
(`run_purpose` on the API) takes its settings for whatever it leaves out, records the version (`Run.purpose_version`) and the purpose
settings it changed (`Run.purpose_changes`; any makes it Custom), in its job spec's context (`run_purpose`) and its audit event too. `TieOutRequirement` says which tie-outs each pack kind needs before it can be published: CPUC system
administrators add and retire them on the Pack acceptance checks page (`/reference-data/packs/checks/`), never edit one, and a pack
keeps the checks it was published under (`PackVersion.checks_at_publication`). A check's result is recorded from its JSON report on the
pack's page (`refdata.service.record_report`: `passed` or `status`, a SHA-256 that must name one of the pack's files) or by the
`record_tie_out` command. eTRM permutation packs are uploaded on a page (`/reference-data/packs/etrm-permutations/`, the
`load_etrm_permutations` command's `etrm.load`); the gigabyte ACC and profile-library packs stay registered from storage by command.
`ScanSettings` holds the publication scan's settings.

**Dictionary, rules and value lists** (`cedars.services.dictionary`, `cedars.services.rules`)

```mermaid
erDiagram
  CatalogVersion |o--o{ CatalogVersion : "based on"
  CatalogVersion ||--o{ Field : contains
  CatalogVersion ||--o{ FieldRename : "renames it made"
  Field ||--o{ Alias : "CET, legacy and former names"
  Field ||--o{ Usage : "templates using it"
  ValueList ||--o{ ValueListVersion : versions
  ValueListVersion ||--o{ Code : codes
  RuleSet |o--o{ RuleSet : "based on"
  RuleSet ||--o{ Rule : rules
  RuleSet |o--o{ CheckJob : "rules run by a worker"
  Field {
    uuid identity "the same in every catalog version"
    string name "canonical (ReCET) name"
    string kind "input, output, filed, record"
    json same_as "engine or filed fields a record column stores"
    string state "active, retired"
    date retired_from
  }
  RuleSet {
    string code "claims, budget_filing"
    date effective_from
    string status "draft or published"
  }
  CheckJob {
    uuid id
    string key "SHA-256 of release, rules, tables, context"
    string engine_release
    string table
    string status "queued, running, succeeded, failed, refused"
    json caller "module and version for a filing"
  }
```

The dictionary's list (`/dictionary/`) has two tabs. **Fields** lists every input, output and filed field once, with its older
names (its aliases) and every place it is used (`dictionary/places.py`: its calculation tables from `Usage`, "Calculation run, results"
for an output, and each filing specification table that has it under its name or another accepted name, read from each
specification's current version); it filters by kind, group and place and sorts by any column (`core/tables.py`). **Platform
columns** (`?view=columns`) lists the platform's own columns (kind `record`) with the field each one stores ("Same as"). Only CPUC
staff and CPUC system administrators see that tab, a column's own page, the "Stored in" list on a field's page, columns in the
catalog download and columns in site search (`places.sees_columns`). The lists fold rows together for reading only (the catalog
keeps every field and column): outputs in use with one group and one definition are one output-family row (`places.output_families`),
and a bookkeeping column two or more tables keep without storing a field (`places.BOOKKEEPING`: created_at, status, reason, ...) is one
row with a shared definition (`places.bookkeeping_columns`), unless a single table is chosen. A field's page has a "Used in" table
(`places.used_in`): the base definition (the dictionary's own) first, then each place with its type and definition there, and notes
where a specification table words, types or names it differently.

**PII vault** (`cedars.services.vault`, its own database)

```mermaid
erDiagram
  PIIUpload ||--o{ PIIContact : "rows"
  PIIUpload ||--o{ PIISite : "rows"
  PIIUpload {
    bigint organisation_id "core row id, not a foreign key"
    bigint version_id "claims version id, not a foreign key"
    string status
    json counts
    json findings "no values"
  }
```

**Impact profiles** (`cedars.modules.impact_profiles`)

```mermaid
erDiagram
  EtrmSyncRun ||--o{ PackageVersion : "synced"
  EtrmSyncRun ||--o{ ExcludedPackage : excludes
  MeasurePackage ||--o{ PackageVersion : versions
  PackageVersion ||--o{ Permutation : permutations
  MeasurePackage ||--o{ LoadShapeUpload : "uploads"
  LoadShapeUpload ||--o{ UploadFinding : findings
  MeasurePackage ||--o{ LoadShape : "load shapes"
  LoadShape ||--o{ LoadShapeVersion : versions
  LoadShapeVersion }o--|| Shape : "8,760"
  MeasurePackage |o--o{ ImpactProfile : "generated from"
  ImpactProfile ||--o{ ProfileVersion : versions
  ProfileVersion ||--o{ ProfileZone : "per climate zone"
  ProfileZone }o--|| Shape : "8,760"
  MeasurePackage ||--o{ ProfileMapping : "NR/NC rows"
  LoadShapeUpload |o--o{ ProcessingJob : "checked by"
  PackVersion |o--o{ LibraryExport : "registered as"
  LibrarySettings {
    json territories "a profile with no territory is written for each"
    date load_shape_first_start "the eTRM sync takes versions starting on or after"
    string reason "one row per change, the newest in force"
  }
  Shape {
    string sha256 UK "one float64 array in storage"
  }
  ProcessingJob {
    string kind "sync, check, generate, export"
    string queue "a PA code or system"
    string status
  }
```

**Documents and EM&V** (`cedars.modules.documents`)

```mermaid
erDiagram
  AttributeList ||--o{ AttributeOption : options
  Document ||--o{ DocumentVersion : versions
  DocumentVersion ||--o{ DocumentFile : files
  DocumentFile ||--o| FileText : "searchable text"
  DocumentVersion ||--o| CommentPeriod : "open for comment"
  DocumentVersion ||--o{ Comment : comments
  Comment ||--o{ CommentResponse : responses
  Document ||--o{ ResponseRequest : "PA responses asked"
  Document }o--o{ Program : "about"
  Document }o--o{ Organisation : "PAs named"
  WorkOrder ||--o{ Task : tasks
  WorkOrder |o--o{ Study : "funds"
  Study ||--o{ StudyProgram : "evaluates"
  StudyProgram }o--|| Program : program
  Study |o--o{ Document : deliverables
  Document ||--o{ LegacyLink : "old addresses"
  DocumentSubscription }o--o| Study : follows
  Document {
    string collection
    string title
  }
  DocumentVersion {
    int number
    string stage "EM&V deliverable stage"
    bool placeholder
    datetime published_at
  }
  Study {
    string study_id UK
  }
```

`KeyDate` holds the dates Energy Division posts on the library's home page. `LegacyLink` maps an address of the old CEDARS site or the
2006-2013 EM&V site to the migrated document or file it now opens; CPUC Energy Division's document administrators repoint one on
the Old links page, with a reason (audit `documents.legacy_link_repointed`).

**Work items**

```mermaid
erDiagram
  WorkItem ||--o{ RequestLink : "has as evidence"
  WorkItem ||--o{ AcceptanceTest : "is done when"
  ReleasePlan |o--o{ WorkItem : "is to hold"
  WorkItem ||--o{ Follow : "affects"
  WorkItem ||--o{ TrackerPull : "is named by"
  Campaign |o--o{ ReleasePlan : "tests the release of"
  User ||--o{ Follow : "says so"
  Feedback |o--o| RequestLink : "joined by"
  Organisation |o--o{ RequestLink : "sent for"
  User ||--o{ WorkItem : proposes
```

A `RequestLink` joins one request to one work item and keeps the request's kind, page, organization and date, so the evidence
stays when a closed request's retention period ends and the request is deleted (`feedback` is then empty).

**Testing**

```mermaid
erDiagram
  ScriptVersion ||--o{ Script : contains
  Script ||--o{ TestCase : contains
  ScriptVersion ||--o{ Campaign : "used by"
  Campaign ||--o{ Assignment : has
  Script ||--o{ Assignment : "assigned as"
  User ||--o{ Assignment : "tests"
  Assignment ||--o{ Result : records
  TestCase ||--o{ Result : "answered in"
  Assignment ||--o{ Draft : "typed, not saved"
  TestCase ||--o{ Draft : "typed against"
  Result ||--o| Finding : "failed or blocked"
  Feedback |o--o| Finding : "sent as"
```

### 4.3 Invariants the database enforces

| Invariant | How |
| --- | --- |
| A program's versions never overlap; an organization's codes never overlap and a code stays with one party | PostgreSQL exclusion constraints on date ranges (registry and accounts migrations) |
| One open membership per user and organization; one CPUC organization; one default engine release; one deadline per module, kind, name and period or cycle | Partial unique constraints |
| An imported version is published; a version's number is unique in its submission; an ID that follows a statewide program has a date | Check and unique constraints |
| The audit trail is append-only | Trigger, `audit` migration 0002 |
| Published rule sets, value list versions, reference packs, release notes and mandates never change; a published mandate is never deleted | Triggers (rules 0002, dictionary 0002, refdata 0002, releases 0001 and 0002) |
| A retail rate version that is not a draft never changes its tables, set or number and is never deleted; it never goes back to draft, and a withdrawn one stays withdrawn | Trigger `refdata_rate_version_guard` (refdata 0008) |
| A specification version that is not a draft never changes, except a proposed one being returned to draft, having its comment period moved or being published, and a published one withdrawn; a comment on a proposed version never changes; a published or historic one is never deleted; the tables, fields, checks and examples of a version that is not a draft never change; one draft per specification; a version's name is unique in its specification; a legacy correction version's years are in order; a draft's rule set is published only with its version | Triggers (specifications 0001, 0008, 0009), partial unique and check constraints; `rules.publish` |
| Change letters, filing comments and attachments never change | Triggers (budgets 0004, claims 0002, monthly 0003, submissions 0004) |
| Published document versions and their files, EM&V deliverable stages and placeholder flags never change | Triggers (documents 0003, 0007, 0016) |
| The vault holds only its own tables; nothing else migrates there | `VaultRouter.allow_migrate` and `allow_relation` |

### 4.4 Every model

`tests/test_architecture_doc.py` checks that every model is named here.

| App | Models |
| --- | --- |
| accounts | `User`, `Organisation`, `OrganisationCode`, `Membership`, `RoleTemplate`, `Grant`, `AccessRequest`, `RecertificationCampaign`, `RecertificationItem`, `AccessPolicy`, `PolicyChange`, `ApiToken` |
| audit | `AuditEvent`, `PageView` |
| registry | `Program`, `ProgramVersion`, `FilingCycle`, `ReportingPeriod`, `AllocationVersion`, `AllocationEntry`, `AllocationShare`, `ProgramChangePolicy`, `ProgramChangeRequest`, `GoalSet`, `Goal`, `GoalCountingRule` |
| dictionary | `CatalogVersion`, `Field`, `Alias`, `FieldRename`, `Usage`, `ValueList`, `ValueListVersion`, `Code` |
| rules | `RuleSet`, `Rule`, `CheckJob` |
| specifications | `Specification`, `SpecificationVersion`, `SpecTable`, `SpecField`, `CheckSetting`, `ExampleSet`, `ImpactTest`, `SpecComment` |
| submissions | `Deadline`, `WorkflowPolicy`, `Submission`, `SubmissionVersion`, `ReopenRequest`, `Delegation`, `Comment`, `Attachment`, `QueuedCheck` |
| refdata | `PackVersion`, `TieOutRequirement`, `TieOut`, `EtrmPermutation`, `EtrmPackage`, `CostTestBuild`, `RateSet`, `RateSetVersion` |
| notifications | `Subscription`, `Preference`, `DeadlineReminder`, `Notification` |
| retention | `RetentionPolicy`, `LegalHold`, `PurgeRun` |
| vault | `PIIUpload`, `PIIContact`, `PIISite` |
| legacy | `LegacySource`, `LegacyImport` |
| snapshots | `Snapshot`, `Release`, `ScanSettings`, `PIIScan` |
| releases | `ReleaseNote`, `Change`, `Mandate`, `MandateLink`, `LimitChange`, `SiteNotice` |
| feedback | `Feedback`, `Reply`, `Screenshot` |
| work | `WorkItem`, `RequestLink`, `AcceptanceTest`, `ReleasePlan`, `Follow`, `TrackerPull` |
| testing | `ScriptVersion`, `Script`, `TestCase`, `Campaign`, `Assignment`, `Result`, `Draft`, `Finding` |
| sandbox | `Refresh`, `CopiedRecord` |
| accessibility | `CheckSettings`, `FileCheck` |
| impact_profiles | `Shape`, `EtrmSyncRun`, `MeasurePackage`, `PackageVersion`, `Permutation`, `ExcludedPackage`, `LoadShapeUpload`, `UploadFinding`, `LoadShape`, `LoadShapeVersion`, `ImpactProfile`, `ProfileVersion`, `ProfileZone`, `ProfileMapping`, `ProcessingJob`, `LibraryExport`, `LibrarySettings` |
| monthly | `YearSetup`, `ReportLine`, `MonthlyResult`, `ChangeLetter` |
| calculations | `EngineRelease`, `InputDraft`, `Run`, `RunPurpose`, `RunPurposeVersion`, `OutputTemplate`, `OutputTemplateDefault`, `ResultView`, `Worker` |
| budgets | `FilingSetup`, `BudgetLine`, `BudgetResult`, `FundShift`, `FundShiftLine`, `FundShiftAcknowledgement`, `ChangeLetter` |
| claims | `ClaimYear`, `ClaimProgramLine`, `ClaimResult`, `ChangeLetter`, `ClaimRecord`, `Restatement`, `RestatementLine`, `LegacyReproduction`, `StatewideHoldRelease` |
| documents | `AttributeList`, `AttributeOption`, `Document`, `DocumentVersion`, `CommentPeriod`, `ResponseRequest`, `Comment`, `CommentResponse`, `DocumentFile`, `WorkOrder`, `LegacyLink`, `Task`, `Study`, `StudyProgram`, `FileText`, `DocumentSubscription`, `KeyDate` |
| data | `DownloadJob`, `SavedView`, `RecordColumnDefault` |

`core`, `administration` and `programs` have no models (Programs' records are the registry's).

## 5. Identity, organizations and roles

### 5.1 Accounts and organizations

- A **user** is one identity per person (email, unique without regard to case), whatever organizations they belong to. Accounts are
  deactivated, never deleted. An account with no membership is a **community account**: it reads what is public and runs its own
  calculations.
- **People pages** (`/admin/people/`, system administrators): find any account, correct its name (with a reason), deactivate or
  reactivate it. `accounts.deactivate_user` needs a reason, refuses the last system administrator and the last data steward, revokes
  the account's API tokens, ends its sessions and records who did it and why on the user (`deactivated_at`, `deactivated_by`,
  `deactivation_reason`); the account's runs, filings and history stay. A community account may close itself from its account page;
  only the CPUC reopens it (`reactivate_user`).
- People set their own **name** on their account page (`set_name`, audited). An **email change** is allauth's: the new address is
  verified by a link before it replaces the old one, the user signs in again to start it (`ACCOUNT_REAUTHENTICATION_REQUIRED`), and
  once it is made the platform audits `user.email_changed` (before and after), ends the user's other sessions and mails a notice to
  the old address (`accounts/signals.py`). A user created without an address record gets one, verified, the next time they sign in or
  open their account page (`ensure_email_record`), so the change page always has the current address.
- An **organization** is of kind `pa` (program administrator), `cpuc` (exactly one) or `other` (evaluators, implementers,
  consultants). A PA has a type, IOU, REN or CCA, which the dashboards and pickers group by, and the claims checks use (a REN's or CCA's
  claim must carry `CCAREN_Flag`). `SW` is the statewide pseudo-PA: statewide programs and the records CEDARS loaded under it; it does
  not file (`Organisation.files` is false for it).
- An organization's **codes** have dates (`OrganisationCode`): a rename closes the old code, a former code can be recorded, and two
  records of one party are merged (`successor`). Data keep the code as filed; `code_map` / `by_code` read any code as its party's.
- `manages_backlog` marks the developer's organization, whose members may hold `work.manage`.
- `manages_allocation` marks the funding PAs (the four IOUs by default) whose members may hold `allocation.manage`.
- A system administrator changes how an organization's members **sign in** on its page (`change_federation`: directory sign-in with
  its provider, or password and a second factor). It applies at once, unless the organization holds open `claims.pii` grants: then
  it is a proposal (`PolicyChange`, above) that a data steward confirms on the stewardship page.
- An organization is **retired** (`retire_organisation`, with a reason) when it stops filing without merging into another: `active`
  goes false, so it leaves the pickers, filing lists and token checks, while its codes, memberships, data and history stay. It can be
  brought back (`reinstate_organisation`). The CPUC and a merged organization cannot be retired.

### 5.2 Permissions and grants

A **grant** gives one permission to one membership, with who granted it and when, an optional expiry, approval, certification,
suspension and revocation; it is never deleted and every change is an audit event. The catalog (`accounts/permissions.py`):

| Permission | Meaning |
| --- | --- |
| `<module>.<action>` | For each module (programs, calculations, impact_profiles, budgets, claims, monthly, data, documents) and action (read, submit, confirm, approve, admin) |
| `org.admin` | An organization's administrator: manages its members and grants, runs its recertification (the CPUC grants only a PA's first administrator) |
| `claims.pii` | Reaches the PII vault for the organization's claims; a data steward approves every grant, and the CPUC can require a federated session for it |
| `allocation.manage` | Loads, confirms and discards statewide allocation versions; only in an organization marked `manages_allocation` |
| `rates.manage` | Uploads and discards draft versions of the organization's retail rates (Retail rates: manage); only in PG&E, SCE, SoCalGas and SDG&E (`permissions.RATE_UTILITIES`) |
| `rates.publish` | Publishes the organization's draft retail rates (Retail rates: publish); same organizations; one person may hold both |
| `system.admin` | A CPUC system administrator (CPUC organization only) |
| `support.answer` | The CPUC's support desk (CPUC organization only): reads and answers the requests sent from a page's Feedback link, except security concerns ([Requests](#142-requests)) |
| `work.manage` | A backlog manager: held only in the CPUC organization or in one the CPUC marks as managing the backlog (`Organisation.manages_backlog`, the developer's organization, whose administrators grant it); writes work items, accepts them into the backlog, orders it, proposes declining one or making one public ([Work items](#143-work-items-and-the-backlog)) |
| `work.approve` | The CPUC's approval of work items (CPUC organization only): confirms or turns down a decline or a public item a backlog manager proposed; with `work.manage` too, a person does each in one step |
| `pii.steward` | A data steward (CPUC organization only); approves PII grants, confirms access-policy changes; the last one cannot be revoked |

`has_permission(user, organisation, permission)` is the one check: the user's active, unexpired grants in that organization (plus the
federated-session rule for `claims.pii`). **Role templates** (`RoleTemplate`) are named bundles of module permissions a system
administrator defines and an organization's administrator applies, one grant per permission. An organization's administrators give
access on its Members page, one person at a time with several role templates and single permissions and one reason (`give_access`:
all or nothing, permissions already held left as they are, each permission a template brings recording that template). An **access request**
(`AccessRequest`) asks one organization for one or more of its role templates or for single read and submit permissions; its
administrators decide it, or, while it has none, the CPUC's system administrators (`request_deciders`, `can_decide_request`; until then a
system administrator may grant that organization's permissions), and the request shows in the deciders' My queue. The CPUC and the
statewide (SW) pseudo-PA take no requests. Every permission has a name and a sentence on what it lets a person do
(`permissions.label`, `describe`), used wherever a person chooses or reads one. Organization administrators run
periodic **recertification**, keeping or removing each grant (one at a time, all of one member's or all shown: `certify_all`); when a campaign closes (`close_recertifications`, daily), grants nobody certified are suspended if the
access policy says so (never the last data steward).

How the usual roles map onto grants:

| Role | Organization | Typical grants |
| --- | --- | --- |
| PA filer (IOU, REN or CCA) | The PA | `budgets.submit`, `claims.submit`, `monthly.submit`, `calculations.submit`, the matching `read`s |
| PA confirmer | The PA | `<module>.confirm` (confirming publishes the filing) |
| PA organization administrator | The PA | `org.admin` (members, grants, recertification); `programs.admin` to change the PA's programs and record statewide leads |
| Statewide program lead | The lead PA | No extra permission: `Program.lead` names the PA, and its filers file the program's statewide claims and budgets |
| Funding PA allocation manager | An IOU | `allocation.manage` |
| PII handler | The PA (upload), PA or CPUC (read) | `claims.pii`, approved by a data steward |
| CPUC reviewer | CPUC | `<module>.read` |
| CPUC support desk | CPUC | `support.answer` |
| Backlog manager | The developer's organization (marked by the CPUC), or the CPUC | `work.manage` |
| CPUC approver of work items | CPUC | `work.approve` |
| CPUC approver | CPUC | `<module>.approve`: decides reopen requests and program change and correction requests (a programs approver also corrects a program version directly); names delegates for a module and a period on the delegates page (`/filings/delegates/`; a delegate is CPUC staff with `<module>.read`; a system administrator can name or end one on an approver's behalf, with a reason) |
| CPUC system administrator | CPUC | `system.admin`: set-up (claim years, filing setups, calendar), engine releases, reference packs, rules, value lists, release notes, organizations |
| Data steward | CPUC | `pii.steward` |
| Community account | none | Public pages, its own runs |

### 5.3 Signing in and acting for an organization

```mermaid
flowchart TD
  req["Request"] --> sess["SessionMiddleware, AuthenticationMiddleware,<br/>allauth AccountMiddleware"]
  sess --> act["ActiveOrganisationMiddleware:<br/>request.organisation = the chosen active membership<br/>request.filing_organisation = it, when it files<br/>request.assurance = password, mfa or federated<br/>switching views: act_for(user, it), or none<br/>in the community view"]
  act --> mfa{"RequireMFAMiddleware:<br/>second factor set up?"}
  mfa -- "no" --> setup["Sent to the second-factor<br/>set-up page (Help aside),<br/>then recovery codes and Continue"]
  mfa -- "yes" --> auditctx["AuditContextMiddleware:<br/>who, organization, assurance<br/>for every audit event"]
  auditctx --> pv["PageViewMiddleware:<br/>after the view, a PageView for a<br/>signed-in page (CEDARS_PAGE_VIEWS)"]
  pv --> view["View"]
  view --> perm{"has_permission(user,<br/>organization, module.action)"}
  perm -- "no" --> deny["AccessDenied with the<br/>permission it needs"]
  perm -- "yes" --> svc["Service function<br/>(writes an audit event)"]
```

- **Switching views** (`CEDARS_VIEW_SWITCHING`, on in the sandbox, the demo and developers' machines, never where `ENVIRONMENT` is
  prod): the middleware calls `accounts.service.act_for` for the request, so `effective_permissions` and `organisations_of` count only
  the acting organization (a context variable, reset when the response is done; background jobs and API tokens never act). The
  header's Acting for list adds Community for any member of an organization: acting for none, holding nothing, the header and pages
  of a member of no organization (`request.community_view`). One test account in the CPUC and every PA (`demo_account --super`) so
  steps through the site as the CPUC, each PA and the public. Without the setting every grant counts, whichever organization the
  account acts for.
- **Sign-ins and page views** (Administration, Sign-ins and page views, `/admin/activity/`, CPUC system administrators): every sign-in,
  sign-out and failed sign-in is an audit event on every site (`user.signed_in`, `user.signed_out`, `user.sign_in_failed`; receivers
  on Django's authentication signals in `audit/signals.py`, which allauth sends too; a failed one names the address typed, and the
  account when it is one, never the password). Where `CEDARS_PAGE_VIEWS` is on (the sandbox and demo), `PageViewMiddleware` records
  each GET a browser asked for as a page (Accept: text/html, as `SessionTimeoutMiddleware` counts use) by a signed-in account, with the
  organization it acted for or the community view, the path without its query, the view name and the status. Page views are not audit
  events: they change nothing, live in their own table and are deleted after the `page_view` retention period (90 days by default).
  The page sums both per account and per organization acted for, so the shared test accounts show which groups use them, and
  downloads the pages opened, the sign-in events or the summary by account as CSV with its filters (`/admin/activity/<what>.csv`,
  streamed; a cell that starts like a spreadsheet formula gets a leading apostrophe).
- Sign-in is django-allauth: email and password with a second factor (TOTP, WebAuthn security keys, recovery codes) for every account,
  or a federating organization's directory over OpenID Connect. Email verification is mandatory and failed sign-ins are rate limited,
  per caller address and per account. A sign-in ends after the session_hours limit and after the session_idle_minutes limit
  unused (`SessionTimeoutMiddleware`; a page's background requests do not count as use). There is no Django admin site: every administrative action is a platform page that goes
  through a service and its audit event.
- **Signing in comes back to the page** it started from: the header's and the front page's Sign in link carry the page's own path and
  query as `next` (`core.context_processors.sign_in_url`; the account pages under `/accounts/` carry none), and allauth keeps it through
  the second-factor step and follows it only when it stays on this site. Signing out goes to the front page.
- **A new account's first sign-in** has three steps, shown on its pages as a step line (`core/_set_up_steps.html`): confirm the email,
  set up the second factor, ask an organization for access. The middleware sends a password-only session to the set-up page with the
  address it was heading for (`next`), which the set-up form carries. Adding the account's first authenticator records that address in
  the session (`accounts.signals`, `FIRST_SET_UP`, kept only when it stays on this site); the recovery codes page that follows says what
  the codes are for, offers Download and Print, and Continue (`/account/continue/`, `core.views.after_set_up`), which goes to Ask for
  access for an account in no organization and otherwise to that address.
- A user acts for one organization at a time, switched in the session; runs and uploads made under a membership belong to the
  organization and stay with it when the person leaves.
- The **header** is data (`cedars/core/nav.py`): every item names who sees it (`anon`, `user`, `member`, `guest`, `public`,
  `sysadmin`, `org_admin`, `steward`, `approver`, `delegator`: a CPUC approver of a module that can be delegated, `cpuc`: any member of
  the CPUC's organization); a page's view name
  picks the highlighted menu.
- **API tokens** (`ApiToken`, `Authorization: Bearer cedars_...`, only the SHA-256 stored) act for one organization, reach only their
  scopes and never more than the user's grants there, and never PII or administration.

## 6. The filing workflow

Budgets, claims and monthly reports share one state machine in `cedars.services.submissions`. A **deadline** is a calendar entry of a
module on a reporting period or a filing cycle; an organization's filing for it is a **submission**, whose **versions** carry the
files, findings, the pricing run and the packs it was priced with.

**Which specification.** Filings read their specification version for how they are checked and priced, on any date, corrections and
re-checks included:

1. **The pin.** Each deadline names the version its filings use (`Deadline.specification_version`), pinned when the deadline is put on
   the calendar (the current version of its module's specification, `specifications.for_new_deadline`); a legacy CEDARS year imported as
   published names none, and neither does the 13th-month report, which is generated. Each validated version records the version it was
   checked against (`SubmissionVersion.specification_version`, beside `rule_set`). `specifications.of_filing` gives a filing's version:
   the deadline's, else, for a deadline pinned to none, its module's current one.
2. **Rules.** `rule_set_of` gives the rule set the version names; a version that takes rules but names no rule set, because none of its
   code was published when it was made, as in a new environment, takes the one of that code in force. A rule set published on the rule
   pages reaches filings once a specification version names it.
3. **Pricing.** `engine_release_of` gives the engine release (blank: the default release) and `cost_test_set_of` the cost-test set (blank:
   the filing set's, else the set in force for the program year). The submissions service's `price` hands both to the pricer, so the
   Calculations module prices on a named release only while it is active, offers ReCET's own calculation and has the filing's ACC
   (otherwise the refusal goes to the CPUC's administrators as for the default release), and a release that an in-use version names
   cannot be retired (`specifications.naming_release`).
4. **Tables and fields.** `specifications.layout_for_filing` gives a `VersionLayout`: each table's names an upload may give it, keys, how
   a later upload replaces records, whether it is a vault table, the columns an upload is refused without, and each field's other
   accepted names, requirement, type and length. The claims module reads its tables, columns, keys, the tables replaced by claim and the
   columns CEDARS fills in from it (`claims/spec.py`, `Layout`), so its uploads, compiled tables, field checks, corrections and record
   pages follow the filing's version; the PII vault reads the vault tables of the claims filing's version; budget filings and monthly
   reports read the columns an upload is refused without (their tables are the engine's Measure and ProgramCost inputs, and
   Commitments). The modules hold no layout of their own: a database with no version of a specification (one emptied and not loaded
   again) reads the starting version as the platform ships it (`starting/<code>.json`).
5. **What filers see.** Each module's template link (`/claims/template.xlsx`, `/budgets/...`, `/monthly/...`) leads to the version's own
   template download, the filing's version when the upload form names the filing (`?filing=`). Each filing page links its deadline's
   version from the upload's "Before you upload" line, and its findings name the version they were checked under.

**Rules run by the filing's engine release.** A filing's rules are run by the worker of the engine release its specification version
names, as its pricing is, so upgrading the website's own copy of the engine never changes a filing's findings
(`cedars/services/rules/jobs.py`, `CheckJob`). A module opens an engine run for the release (`rules.engine_run`) around its check;
inside it each `rules.check` of a table becomes a check job: the table, the tables its conditions read (a claims filing's year to date
beside the upload's own records), and a check spec (the table's rules, who files, the programs' records, the day of the upload, the
value lists in force here that the rules name, given whole with each code's claim and filing marks so the worker checks this website's
codes whatever its release ships, the PA list when a rule checks an ID's PA prefix, and for a rule on the PrgID list the registry's
programs among the table's PrgIDs, `jobs.program_list`, which the website gives its own copy of the engine too) go to
the results store under `checks/<id>/`, and the job row is written through the `jobs` database connection so a worker sees it before
the request's transaction ends. Calculations' dispatcher (`register_dispatcher`) queues it for the local worker, which takes check jobs
of its release before runs, or submits it to AWS Batch. A filing's check does not wait: the version is recorded as being checked
(`submissions.record_checking`: a draft whose findings so far carry `checking: {jobs, release, since}`; it cannot be priced), the filing
page shows the check's state and polls `submissions:checking_status` (`/filings/versions/<pk>/checking.json`) through `core/watch.js`, and when the last
job ends the module's finisher (`register_finisher`) locks the version and checks it again with the finished jobs, whose findings it
takes by their key (the SHA-256 of everything they depend on). The finisher first reads, without a lock, whether its job is the last of
the version's check to end (`submissions.finish_ready`), so the others return at once instead of waiting behind a long re-check (a
million-record filing takes minutes); the last one locks the version FOR NO KEY UPDATE (`submissions.lock_for_finish`), which keeps
out another writer of the version but not inserts of rows that only refer to it. When the jobs read more records than the
`queued_check_records` limit, the finish is not run where the last job was seen to end (the Batch sync loop, a worker) but queued as a
queued check of the module's `<module>.finish` kind (`submissions.finish_check`, `finish_queued`), which a queued-check worker runs
like a large upload; while it waits, the filing takes no other upload. A worker can end every job before the request has committed the
version's checking record (the jobs connection commits at once; the check goes on writing its files), and each finisher then finds the
version not yet waiting for it; so `record_checking` also hands the last job to the finisher once its record commits, when all of
them have already ended (`jobs.notify_if_ended`). A correction of a few records waits for its jobs up to the
`check_wait_seconds` limit, and past it the whole version is checked without waiting; the pre-upload checker (the release of the
newest version naming its rule set), example files and the impact test (each the release of the version they check under) wait too,
and a check that could not be had (no worker runs the release, it did not finish in time, the job failed) is a rejecting finding that
says so (`CLM-RULES`, `BUD-RULES`), never a pass. A check whose inputs have not changed takes the findings of the last job with the
same key, or waits on it while it runs. A job the dispatcher could not hand to a worker (AWS Batch refused it) is failed at once, and a
queued job no backend took is never reused, so the next check with those inputs makes a new job instead of waiting on one nobody runs. The rules run in the website's copy of the engine when `RULES_RUN_IN_WORKER` is off (tests), without Calculations, or for a
release older than 0.1.95, whose worker cannot run checks (the check's notes then say which release ran them). Check jobs are kept for
the `check_job` retention period (30 days).

**Large uploads are checked by a worker.** A filing's check reads the whole upload, compiles it over the year to date and writes every
record; for a large filing that takes minutes and gigabytes, past what a web request may take. So before checking, each upload view
measures the upload without reading its tables (`core.uploads.measure`: the lines of its CSV files and what its files unpack to; for
Claims the records of the year to date it is compiled over are added, from the base version's findings) and, over the
`queued_check_records` or `queued_check_mb` limit, queues it instead (`submissions.queued.queue_if_large`): what the module would refuse
at once is refused first (who may file, the order of confirmations), the files go to the uploads area under `queued-checks/<id>/`, a
`QueuedCheck` row records who sent it and how they had signed in, and the page says so. The same applies to Claims' Check again and a
reopened version's first check (the year to date as last compiled) and to a PII upload (`claims.check`, `claims.pii`); the claims
API answers such a call 202 with the queued check and `/api/v1/claims/queued/<id>` reports it. While one of a filing's uploads waits
or runs, another upload or check of that filing is refused. A worker (`run_queued_checks`, or an AWS Batch job of the web image) runs the
function the module registered for the kind (`register_queued_check`) under the sender's audit identity (`audit.acting_as`), the same
code the request runs for a small upload, records the result (`{level, text, version}`) and deletes the kept files; everything after the
module's own check is unchanged (its rules go to the engine release's worker as check jobs, and the version is finished when they end).
The filing page shows the queued check above its outcome (`submissions/_queued_check.html`): its place in the queue (the checks queued
before it), or since when it is being checked, polling `submissions:queued_status` (`/filings/queued/<id>/status.json`) through
`core/watch.js`, which reloads the page when it ends; then what the check found, once, to the person who sent it. No more than the
`queued_checks_at_once` limit run at a time. A local worker runs each check in a child process, so a large check's memory is given back
and one that runs out of memory fails alone ("it ran out of memory"); a check left running by a worker that stopped is put back in the
queue once, then failed, and one running past `QUEUED_CHECKS_MAX_HOURS` is failed. A queued check that waits longer than
`HEALTH_QUEUED_CHECK_MINUTES` fails the `submissions.queued_checks` health check. Ended checks are kept for the `queued_check`
retention period (30 days).

**Who files.** Not every PA files every filing. A deadline's `filers` (many-to-many to `Organisation`; none listed means every PA)
are the PAs expected to file it. A CPUC system administrator ticks them as a budget filing, a claim year or a year of monthly reports
is set up (the module's `add_filing`, `add_year` or `set_up_year` with `filers=`), and adds or removes them later in the set-up page's
Who files section (`submissions.setup.FilersForm`); both go through `submissions.set_filers`, which writes `deadline.filers_changed`
with the PAs before and after, needs a reason and at least one PA, and keeps a PA that has started filing on the deadline. A claim
year's list applies to the PAs' own five claims; its statewide confirmations are filed by the statewide programs' lead PAs
(`register_filers`). `submissions.on_filing(deadline, organisation)` answers from the list; `files_for` adds the module's own rule.
`start` refuses a PA not on the filing; the "Choose a program administrator" list (`filer_statuses`), each module's index ("Nothing to
file: ... is not on this filing") and the Filings page's status (`submissions.status.board`) follow it, and the status table leaves out
a PA on none of the filings it shows.

**Filing sets and canceling one filing.** Each module set-up (a budget filing, a claim year, a year of monthly reports) is a filing
set: the deadlines it put on the calendar. The Filing sets page (`/filings/calendar/sets/`, CPUC system administrators;
`submissions.filing_sets` over `register_setup_groups` and `register_setup_link`) lists each with its filings, how many are canceled,
what is due next and an Edit link to its set-up page. A CPUC system administrator cancels any one filing of a set, from the set-up
page's Filings in this set section (`submissions.setup.CancelForm` / `RestoreForm`) or the deadline's own page, with a reason, while
no organization has started it: `submissions.retire_deadline` sets `Deadline.retired_at` and writes `deadline.retired` (shown as
"Canceled"); `restore_deadline` undoes it (`deadline.restored`). The rest of the set is untouched. A canceled deadline is left off the
calendar (unless asked for), reminders, the Filings page's status and `start`; the modules' index and filing pages mark it Canceled.

```mermaid
stateDiagram-v2
  [*] --> draft : start (version 1)
  draft --> draft : attach files (findings and calculation cleared)
  draft --> checking : module checks done, rules queued for the release's worker
  checking --> draft : the jobs end with rejected records
  checking --> validated : the jobs end, nothing rejected
  draft --> validated : checks find no rejected records
  state "draft (being checked)" as checking
  validated --> draft : files attached, or a corrected record fails its checks
  validated --> validated : priced (record_calculation on the current rows)
  validated --> confirmed : confirm (needs a finished run on exactly these rows)
  confirmed --> published : module publisher, then snapshot listeners
  published --> validated : un-confirm (version 1, before the due date)
  published --> draft_n : reopen after the due date
  draft_n --> [*] : version n+1 follows the same path
  state "draft (version n+1)" as draft_n
  [*] --> imported : legacy import
  state "published (imported, read-only)" as imported
```

- **Priced before confirmed.** `submissions.price` calls the registered pricer (the Calculations module); when the run ends,
  `record_calculation` stores the run, its input hash, and what it was priced with (release, ACC, allocation version, cost-test set,
  packs, keys of the job spec, receipt and group sums). `confirm` refuses unless the stored hash equals the rows' hash now, so a PA
  confirms exactly what it reviewed.
- **Publication is part of confirmation**: the module's publisher runs, the version becomes published, and the listeners (publication
  snapshots) run once the transaction commits.
- **Before the due date** the first version can be un-confirmed and changed as often as needed; nothing superseded before the due date
  is kept. **After it**, a correction is version n+1 under the module's `WorkflowPolicy.reopen_after_due`: `approval` (a request an
  approver or their delegate decides), `open` (at once, with a reason) or `closed`. A late first confirmation is allowed and marked
  unless `late_confirmation` is off. A system administrator changes both on the workflow settings page; a change that tightens the
  rule offers a release note.
- **Imported versions** (legacy CEDARS years) are published on creation, never validated, priced, un-confirmed, reopened or corrected.
- **Legacy corrections** (`request_legacy_correction`): a filer of the filing organization may ask to correct an imported filing when
  its module registered `register_legacy_corrections` and a legacy correction specification version covers its year
  (`specifications.for_legacy`; not for the statewide claims CEDARS publishes unallocated, which are outside every total). The request
  (`ReopenRequest.legacy`) always waits for a CPUC approver or delegate, whatever `reopen_after_due` says; the ordinary reopen refuses an
  imported filing and points to it. Approval starts version n+1 filed on the platform with the imported version's files, pins the
  deadline to the correction version (audit `deadline.specification_set`), so the draft is checked and priced against it, and hands it
  to the module's starter, adding any files the starter stored for the draft. From then on `is_imported` is false: the submission is corrected like any other, and `import_version`
  refuses to load a later legacy download over it. The imported filing's outcome card offers the request (`{% legacy_correction v %}`,
  `/filings/submissions/<id>/legacy-correction/`) and the approvers' page marks it a legacy correction with the version it is checked
  against. Claims registers it (`claims/legacy_corrections.py`): an imported claim year's correction is compiled over the imported
  records, read back from its Parquet files as claim tables (a repeated ClaimID suffixed "#2" as on its claim record), with one
  ProgramCost row per program summing the weighted program costs, so the program administrator uploads only what changes and a filed
  program cost row replaces the program's row. Budgets registers it (`budgets/legacy_corrections.py`): a budget filing's version is the
  whole filing, so the starter stores the draft's job rebuilt from the imported records (Measure, and one ProgramCost row per program and
  program year summing the weighted program costs), checked when first opened for correction like a reopened version; the program
  administrator corrects records in place or uploads the filing again. A legacy budget filing's year is its first program year
  (`LegacyFiling.program_year`).
- **Corrections in place** (`corrections.py`): on an open draft only, a record is changed, added or deleted on a form or by a partial
  upload, previewed, then applied; the module re-checks only the records the change affects and every record change is an audit event.
  Correct records opens on the version's records with findings (`with_findings`, rejected first; findings about a whole table said
  apart). A record's form lays its fields out by section (`field_info`: the field's section in the pinned engine's input field
  reference, read by `core.engine_docs.input_sections`, else its data dictionary group), with the fields that have findings first,
  and offers a value list's codes (the version in force, else the engine's list, leaving out codes retired before the filing's first
  year) as a datalist up to the `CEDARS_CORRECTION_LIST_CODES` limit; a longer list links to its dictionary page.
- **Comments** on versions between the filer and CPUC staff, never public and never edited; **My queue** lists what waits on the user.
- **Checks on a file with missing columns.** Each missing column of the module's specification is a finding of its own (`CLM-COL`,
  `BUD-COL`; both its name and its CET name). The rules service's `needing(rule_set, table, missing)` names the rules that read a
  missing column (its field, a spec rule's columns, condition fields and value operands); only those are skipped (`rules.check(...,
  skip=)`), the other rules still run, and `missing_columns_note` tells the filer that more findings may appear once the columns are there.

**The filing pages** (claims period, budget filing, monthly report) are built from shared parts in the submissions service:
`filing_parts.py` and the `submissions/_filing_*.html` templates. `filing_parts.stage` turns a version's state into one of five steps
(Upload, Check, Price, Confirm, Published) and a sentence (a version whose rules are being checked by its release's worker is at
Check, its card showing the check's state), drawn as the step line with the current step marked `aria-current="step"`;
the outcome card under it carries the one next action as the page's only primary button (Upload and check, Check again, Price,
Confirm and publish). `findings_by_rule` groups a version's findings by rule, using the corrections editor's record keys: the rule ID
links to the rule in the version's rule set, or, for a check written in code (`rules.coded`), to its row on Built-in checks with
that check's own wording and fix; each rule lists its records (up to the `CEDARS_FINDING_RECORDS_SHOWN` limit) with a link
to correct each one, and a column rule lists every missing column. The upload form, the file's details, the statewide card and
earlier confirmations fold below once they are not the next step. While a pricing run is going, the page polls
`submissions:pricing_status` (`/filings/versions/<pk>/pricing.json?run=<id>`, readers of the filing only; it reports only a run
whose `submission.pricing_started` event names this version) through `core/watch.js`, announces the change through
`window.cedarsAnnounce`, and reloads when the run ends unless something has the focus. Each module's version page shows the same
status words (`filing_parts.status_words`) and offers Confirm and publish beside the results it confirms (`filing_parts.version_page`);
the claims version page marks programs whose filed first-year savings differ from the priced ones by more than 1% (`savings_differ`).
- **One name for a filing.** Wherever a person reads a filing (My queue, Requests to correct filings, notices, messages, the audit
  trail's object names) it is `Deadline.plain_name` / `Submission.plain_name`: the organization, the period or cycle in words, the
  filing's title and the due date in the site's time zone ("PGE 2027 Q1 claim, due 2026-11-01"); `submissions.filing_page` finds the
  page that filing is worked on (the module's page for the deadline, else the version's page).
- **A reopened filing in My queue.** A filing reopened for a correction is listed for its filers (`submissions.queue.corrections`)
  until it is priced and moves to the confirmations. Declining a correction request needs a reason, which the filer is told.

The whole path of one filing, with the calculation and publication:

```mermaid
sequenceDiagram
  actor F as PA filer
  participant M as Filing module (Budgets, Claims, Monthly)
  participant S as submissions service
  participant R as rules service and engine rule runner
  participant C as Calculations module
  participant O as Object storage
  participant W as ReCET worker
  participant P as snapshots service
  participant N as notifications
  F->>M: upload .zip or .xlsx (up to 20 files, combined)
  M->>S: start, then attach_files
  M->>M: module checks
  M->>R: the rule set of the filing's specification version, in an engine run for its release
  R->>O: each table, the tables it reads, check.json
  R->>C: dispatcher: queue the check jobs (local worker or AWS Batch)
  M->>S: record_checking (a draft being checked; once committed, jobs already ended go to the finisher)
  W->>O: recet worker check: findings.json, receipt.json
  C->>R: finish the job
  R->>M: finisher, once every job of the check has ended
  M->>R: check again with the finished jobs (their findings, by key)
  M->>S: record_validation (validated when nothing is rejected)
  F->>M: Price
  M->>S: price(version, job zip, ACC, allocation, cost-test set)
  S->>C: registered pricer, with the specification version's engine release and cost-test set
  C->>O: inputs, programs table, factors, job.json
  C->>W: queue (local worker or AWS Batch)
  W->>O: outputs, progress.json, receipt.json
  C->>S: record_calculation(run, input hash, details)
  M->>O: read group sums (pyarrow), keep results by program and PA
  F->>M: Confirm
  M->>S: confirm(version, current hash)
  S->>M: publisher (publish inputs, job, receipt)
  S->>P: listener, after commit
  P->>O: copy the measure-level parquet, scan it, new release
  S->>N: audit events become notifications after commit
```

## 7. Statewide programs and statewide claims

Statewide (SW) programs are funded by several PAs through allocation factors and run by one lead PA. The registry holds them as the
source of truth, and Claims files their claims first so that every funding PA sees what is credited to it before it files its own.

### 7.1 The statewide program as source of truth

- A statewide program is a `Program` with `statewide=True` and no administrator. Its **lead PA** is `Program.lead`: recorded on the
  program page by any PA's administrators while it has none, then changed only by the current lead's (or a CPUC system administrator)
  with a reason (`registry.can_set_lead`, `set_lead`).
- Each PA's ID of it (its code before the statewide PrgID, `PGE_SW_FS` for `SW_FS`: `statewide_part_of`, `allocated_ids`) **follows**
  it (`Program.follows`, `follows_from`). `follow_statewide` (a system administrator, or `manage.py follow_statewide`) fills the
  statewide program's record once from its lead PA's own ID (over the dates either covers, so a statewide record that ends with its
  last legacy year reaches its lead's filed years), then gives every PA's ID the statewide program's attributes from that day. Each
  program keeps the dates it covers, gaps included; only attributes change (`_span`, `_pieces`, `_replace_from`: the version in force
  on the day ends the day before, later ones give way, every replaced version is kept in the audit event, and a version a change
  request started is never replaced). From then on nobody edits a following ID (`can_edit` is false); a change to the statewide
  program reaches every ID that follows it from its date on, across all of that ID's later versions (`_start_version`,
  `_follow_from`). Without `apply`, `follow_statewide` makes every change inside a transaction and rolls it back, so a dry run
  reports exactly what the run would do; the command runs each statewide program on its own and goes on past one it cannot link.
- The statewide program and its IDs share their documents and evaluations on the program page (`family`).
- `registry.filing_problem(program, organisation)` is the one rule every filing module applies: a PA files its own programs and the
  statewide programs it leads; a statewide program with no lead recorded is filed by nobody.

```mermaid
flowchart LR
  sw["SW_FS<br/>statewide program<br/>lead = PGE"] -- "follows" --- p1["PGE_SW_FS"]
  sw -- "follows" --- p2["SCE_SW_FS"]
  sw -- "follows" --- p3["SCG_SW_FS"]
  sw -- "follows" --- p4["SDGE_SW_FS"]
  admin["Lead PA's administrators<br/>change SW_FS"] --> sw
  sw -. "its attributes, over each<br/>ID's own dates" .-> p1
  sw -.-> p2
  sw -.-> p3
  sw -.-> p4
```

### 7.2 Statewide allocation versions

An `AllocationVersion` holds, per year and statewide PrgID (`AllocationEntry`), each funding PA's electric, gas and weighted factor
(`AllocationShare`). A funding PA's allocation manager loads one from a CSV template (each fuel's factors sum to exactly 1.0000 at four
decimals; weighted factors are computed from PercentElectric and rounded so they too sum to 1.0000), checks and confirms it; the other
managing organizations are notified. A run that allocates carries the whole factor table of the version it pins as an input, and the
receipt names its SHA-256. A filing setup or claim year may pin a version; otherwise the most recent confirmed version with factors for
the year is used. A version's page (`/allocations/<pk>/`) shows its factors as a table, one program year at a time (it opens on the
current year, or the nearest year the version has; Every year is a link), paged and searched by program on the server, beside the
same values as a CSV.

### 7.3 Statewide claims are filed first

A claim year (`ClaimYear`, set up by a CPUC system administrator) creates ten `claims` deadlines: the PAs' five (Q1 to Q4 and the
annual final claim) and five statewide ones (`Q1 statewide claim` ... `Annual (final) statewide claim`). Each statewide deadline must be
due before its PAs' counterpart: by default 14 days before a quarter and one month before the annual claim (`default_sw_due`,
`_sw_due` refuses anything later).

- Only lead PAs file the statewide deadlines (`register_filers`); a PA that leads nothing is shown as having nothing to file.
- The statewide confirmations are compiled and confirmed in order as their own run of confirmations (`register_stream` /
  `same_run`), separate from the lead's own claims.
- Check `CLM-SW` keeps them apart: a statewide filing holds only statewide programs, and a PA's own claims hold none. `CLM-ORG`
  applies `filing_problem` (only the lead files a statewide program).
- A statewide filing is priced with statewide allocation (`allocate_statewide`), so the run credits each measure's results to the
  funding PAs (`ClaimResult.pa` is the credited PA).
- Before filing its own quarter, each funding PA sees its share of the confirmed statewide claims (`statewide_share`, page
  `/claims/years/<year>/statewide/` and its CSV). Only confirmed statewide versions count.
- A PA's **first** confirmation of a period (version 1) waits until every lead PA has confirmed its statewide claim for that period
  (`statewide_waiting`, checked in `claims.confirm`; the filing page shows why in place of the Confirm button, and its statewide
  card names the leads not started yet). The leads waited for are those of statewide programs in force in the claim year
  (`leads_in_force`); a year without statewide deadlines does not wait. Uploading, checking and pricing do not wait.
- When a lead PA is late, a CPUC system administrator releases the hold for it on one of the PAs' confirmations, with a reason
  (`release_statewide_hold`, a `StatewideHoldRelease` row, audit event `claims.statewide_hold_released`; form on the year's
  statewide page). The PAs' first confirmations of that period then stop waiting for that lead; its statewide claim still credits
  them once confirmed, and their totals follow.
- Corrections do not wait. A lead corrects its statewide claim by reopening only the statewide filing: the two runs of confirmations
  are compiled apart, so no PA's claim goes stale or is reopened, and each funding PA's `statewide_share` and `year_totals` follow
  the lead's corrected version once it is confirmed. While the correction is open, the lead's published version still counts as
  confirmed. A PA's own correction (version 2 or later) confirms without waiting.
- `year_totals` (the PA's confirmed claims, read by Monthly reports' 13th-month report through `submissions.claims_totals`) adds each
  statewide program's credited share, so the lead never counts the whole program and no funder counts its share twice.
- Publication snapshots keep a lead's statewide claims in a slot of their own beside its own claims.

```mermaid
sequenceDiagram
  actor L as Lead PA (e.g. PGE for SW_FS)
  actor F as Funding PA (e.g. SCE)
  participant CL as Claims module
  participant S as submissions service
  participant C as Calculations and ReCET
  participant D as Dashboards and 13th-month report
  Note over L,CL: Q1 statewide claim, due 14 days before the PAs' Q1 claim
  L->>CL: upload statewide claims (statewide programs only, CLM-SW)
  CL->>S: validate, then price with allocate_statewide
  S->>C: run with the pinned allocation factors
  C-->>CL: results credited to each funding PA
  L->>CL: confirm, publish
  F->>CL: open the statewide shares page
  CL-->>F: its share of each statewide program (statewide_share)
  Note over F,CL: Q1 claim, PA's own programs only
  F->>CL: upload, check, price its own claims
  CL-->>F: confirm waits until every lead has confirmed (statewide_waiting)
  F->>CL: confirm its own claims
  CL->>D: year_totals = own claims + statewide shares
```

Budget filings apply the same `filing_problem` rule (only a statewide program's lead files its budget). Fund shifts follow it too: a
statewide program's budget changes on the statewide PrgID, in a shift made by the lead PA of one of the statewide programs it changes,
and the lead PA of each other one confirms it before it takes effect. The change is split among the funding PAs by the weighted
factors, each of which covers its portion from its own programs (section 8.1). A PA's own ID of a statewide program
(`registry.statewide_parts`) is never on a fund shift line.

## 8. The filing modules

### 8.1 Budgets (`cedars.modules.budgets`)

- A CPUC system administrator sets up each cycle filing (business plan application, TUAL, MCAL) as a `budgets` deadline on a filing
  cycle with a `FilingSetup`: the ACC it is priced on, and optionally its allocation version and cost-test set.
- A PA uploads a job (.zip of Measure and ProgramCost, or a workbook). The module derives `BudgetLine`s (the ten ProgramCost fields and
  the measures' rebates and incentives, per program and year), runs its `BUD-*` checks and CEDARS' budget filing rules year by year,
  prices through the submissions service, and keeps the run's group sums as `BudgetResult`s by program, year and credited PA.
- Confirming publishes the inputs, job spec and receipt and makes the appendix workbook; a corrected version writes a `ChangeLetter`.
- **Fund shifts** (`shifts.py`): a PA moves dollars among its own programs within a cycle, with no calculation. A statewide
  program's budget changes only as a whole, on its own PrgID, in a shift made by a lead PA: the shift's PA must lead at least one of
  the statewide programs it changes (`lead_problem`), so one shift moves money between statewide programs with different leads. The
  lead PA of each other one (`confirming`; recorded on submission in `FundShift.leads`) confirms the shift before it takes effect,
  with or without an amount to cover. A PA's own ID of a
  statewide program is never on a line (`registry.statewide_parts`), for the shift's PA or a funder. The change is split among the
  funding PAs by the weighted factors (`compute_shares`); that portion is what each funder covers from its own programs (`Part`:
  portion, covered, left). The shift's PA covers its own before it submits; each co-funder covers and confirms its portion, and another
  lead with nothing to cover confirms without lines (`FundShiftAcknowledgement`, `FundShift.cofunders`); the shift takes effect
  with the last one. No shift may take a program-year's operating budget
  below zero.
- The shift's pages follow its steps (`shifts.steps`, drawn by `_shift_steps.html`): describe the shift; the statewide program
  changes (`shift_statewide`, offered to a PA that leads a statewide program: the whole program's operating budget now and after,
  what each funding PA would cover and which other lead PA would confirm, from `statewide_entry`); the PA's own programs (`shift_lines`: with a statewide change, the
  amount to cover and what is left of it; without one, lines that add up to zero); review and submit (`shift`: what each funding PA
  covers, how much its lines cover so far, what is left and where that stands); the other funders cover theirs
  and other leads confirm (`shift_acknowledge`). Each kind of line is saved on its own page (`set_lines(step=)`). The entry pages pick programs with a native
  list (the statewide programs with a lead PA, those of another lead named with it, or its own programs without its own IDs of
  statewide programs), show what each
  program-year holds now and after (`shifts.held`, `entry_budget`), take lines pasted from a spreadsheet (`paste_lines`), and their
  script checks each line and keeps the totals and every funder's amount current as it is typed; the save still runs the same checks
  on the server. The fund shifts list shows, for each shift waiting for the acting PA, the amount it covers or that it confirms as a lead.
- **Operating budget**: the standing filing's lines plus the shifts in effect since it was confirmed, by program and year; other modules
  read it through `registry.operating_budget` (`register_operating_budget`).

### 8.2 Claims (`cedars.modules.claims`)

- Claims are filed quarter by quarter. Each upload holds the records new or changed since the last confirmed quarter and is
  **compiled** over the standing version of the year's latest earlier confirmation (records replace earlier ones by primary key); the
  compiled year to date is what is checked, priced and published. Confirmations go in order, and a later confirmed quarter blocks
  un-confirming or reopening an earlier one. A legacy claim year's correction (a version after an imported one, with no earlier
  confirmation) is compiled over the imported records instead (`legacy_corrections.base_tables`). Keys (ClaimID, SiteID, ContactID,
  and the PII file's) start with the PA's code; SW is accepted in their place only in the statewide claims filing.
- Checks: the module's `CLM-*` checks (columns, types, keys, quarters, registry programs, references between tables, NMEC, SEM, deemed,
  fuel substitution, payments, CCA/REN rules, eTRM by Measure Detail ID with blank deemed fields filled from the eTRM pack, and CEDARS'
  2026 data rules on the Claim, ContactClaim and Participant tables: dates within 9 years of the upload, the hard-to-reach criteria, a
  claim's ContactClaim record, SiteID and custom application ID by its measure's program in the registry, at least one participant;
  these four run only when the version lists them) and CEDARS'
  claims rule set (the specification version's: CEDARS' own rules cover Measure and ProgramCost, and a version's rules may test any claim table).
- Pricing: the year to date on the claim year's ACC (default: the ACC of the year's final budget filing, from the engine's table), with
  the year's allocation version and cost-test set; ReCET flags every record whose own ACCVersion is not that ACC.
- Withdrawals keep the records and mark them; they leave pricing and totals. Corrections after the due date write a public
  `ChangeLetter`. `ClaimRecord` links claims (NMEC chains, population sites, SEM phases, projects).
- **True-ups** are priced against the parent's profile as pinned when the parent was priced: the parent's run's profile library is read
  back (`refdata/profiles.py`) and supplied to the engine as `profiles_8760`.
- **PII** goes to the vault on the period page, checked against the version's claims (`claims.pii` to upload or read; every download
  audited). PII tables in a claims upload are refused.
- **Restatements** price a published version's job again as an analysis run (optionally per-record ACCs, with a bridge run) without
  touching the filing (`Restatement`, `RestatementLine`).
- **Legacy reproductions**: when a legacy correction is priced, the imported records alone are priced once on the same CET replica
  (`legacy_corrections.reproduce`, through `submissions.reproduce_legacy` and the restater with its `calculation`; an analysis run for
  the filing's organization, checked against the filer's submit permission rather than Calculations: submit). `compare` reads the run's
  measure-level outputs against the imported Outputs.parquet, record by record within a rounding tolerance, and keeps the counts and up
  to 200 differing values on the `LegacyReproduction`. The correction's version page shows it ("Correcting a legacy CEDARS year": the
  import it corrects, the replica, and the first 20 differing values), and every version page names the replica a run priced it on
  (the run's `calculation` is kept with the version's pricing details).
- The **claims API** (`/api/v1/claims/`) reads claim years, versions, findings, results and change letters, and uploads, checks,
  prices and confirms through the same service functions.

### 8.3 Monthly reports (`cedars.modules.monthly`)

- A `YearSetup` creates thirteen deadlines, the twelve monthly reports (each opening when its month ends) and the 13th-month report
  (due with the annual claim), and fixes the ACC and allocation version the estimates are priced on.
- A PA uploads Commitments and the year-to-date BCA inputs (Measure, ProgramCost). Spend per program is read from the BCA inputs the way
  Budgets counts a budget; the month's spend is the change since the previous confirmed month. `MON-*` checks; the BCA inputs get the
  engine's input check when priced; savings and TSB are labeled as estimates (`ReportLine`, `MonthlyResult`).
- The **13th-month report** is generated, never uploaded: the PA's confirmed claims (`submissions.claims_totals`, which includes
  statewide shares) against the operating budget and December's report.

## 9. The other modules

| Module | What it does | Key mechanics |
| --- | --- | --- |
| Programs | Public catalog and program pages; Add a program; effective-dated change form (attributes and delivery flags); corrections of a version in place; change and correction requests decided by a CPUC approver; program fields guide | Records in the registry; each module adds its rows to a program page through `register_program_records` |
| Calculations | Engine releases, New run, runs, run pages with downloads (the owner renames a run or adds a note; nothing else about it changes), Results and Compare, a walkthrough of any one measure's calculation, output templates, Edit inputs (up to the engine's 500 measures, checked cell by cell with `recet.editor`), parallel runs against CET outputs, the job API (`/api/v1/calculations/`) | Section 10 |
| Impact profiles | Nightly eTRM sync into versioned snapshots; load-shape uploads with four validation stages; generated profiles with CEDARS' formula; custom profiles; identical profiles stored once under several names; the library written in the engine's format and registered as an `impact_profiles` pack | `ProcessingJob` queues per PA; every 8,760 stored once by SHA-256 (`Shape`) |
| Documents and EM&V | One library for PA documents, CPUC guidance, DEER resources, program files and EM&V documents; numbered versions; publication; full-text search over extracted file text; EM&V deliverable stages; study register; work orders; public comment; subscriptions; PDA, PSR and CEDARS imports with old addresses redirected | `FileText` with a PostgreSQL full-text index; triggers keep published versions unchanged |
| Data | Front page, dashboards, record downloads, background downloads, saved views, the open data API (`/api/v1/data/`), parity checks against CEDARS' published totals | Section 11 |
| Administration | Account, organizations, members, grants, access requests, recertification, stewardship, role templates, audit log, jobs and health, Administration landing page | Calls the accounts service; no models |

## 10. ReCET engine integration

The platform uses ReCET, the rebuilt CET (`JRichardson-PGE/ReCET`, public, MIT), unchanged, in two ways: **the worker prices every
run** in its own process from a job spec, and **the web process imports the pinned package** for what it shows and checks.

### 10.1 The pin and how it reaches each place

```mermaid
flowchart LR
  commit["engine/recet-commit<br/>(a ReCET commit SHA)"]
  commit --> ci["CI: uv pip install<br/>recet @ git+...@commit"]
  commit --> wheel["scripts/build_engine_wheel.sh<br/>engine/wheels/recet-*.whl"]
  wheel --> image["Dockerfile installs the wheel<br/>into the web image"]
  image --> localw["Local worker:<br/>CALCULATIONS_WORKER_COMMAND<br/>= recet worker"]
  commit --> dict["scripts/export_recet_dictionary.py<br/>data/dictionary/recet-version.json"]
  dict --> load["manage.py load_dictionary<br/>a new CatalogVersion"]
  commit --> docs["scripts/export_recet_docs.py<br/>data/recet_docs/"]
  docs --> help["Engine documents pages<br/>/calculations/engine-docs/"]
  rel["EngineRelease rows<br/>(release, image, job definition,<br/>calculations, ACCs, default)"] --> batch["AWS Batch job definition<br/>runs the worker image"]
```

- `engine/recet-commit` names the commit the platform is built and tested against. CI installs that commit; the image installs a wheel
  built from it; `tests/test_dictionary.py` and `tests/test_engine_docs.py` check the shipped catalog and documents are the pinned
  engine's.
- Moving the pin means: change the commit, re-export the field catalog and the engine documents, run the tests; on a server, rebuild the
  wheel and the image, then load the new catalog with `load_dictionary`.
- **Engine releases are data** (`EngineRelease`): a CPUC system administrator adds a release by its version number, with an optional
  Batch job definition (blank: the server's), the calculations it offers (`recet` and CET replicas such as `cet-25.1`) and the ACCs each
  has, and makes one the default. Filings are priced with ReCET's own `recet` calculation, on the release their specification version
  names, else the default release; replicas are for analysis runs, except a legacy correction: its specification version names the CET
  replica of the year (`specifications.calculation_of`), and `price_submission` prices it on that replica, without the statewide
  allocation, cost-test set or supplied profiles a replica does not take (`create_run` refuses any other replica for a filing). A release an in-use specification version names cannot be retired. A local worker reports the release it runs (`Worker`), takes only that release's runs, and New run and the health page say when
  a release has no live worker. The page lists the releases offered for new runs and folds retired ones into a closed section;
  `manage.py remove_engine_releases` takes retired ones off a demo or test site's list for good. The `image` and `notes` columns stay
  on the model but the pages no longer ask for them (nothing ran on them).

### 10.2 The field dictionary

`scripts/export_recet_dictionary.py` writes every Measure and ProgramCost input and every measure-level output with its definition,
unit, source, cost-test treatment, time basis, aggregation, rounding and years in use (from ReCET's `field_docs` and
`field_attributes`), its type and length from CEDARS' specification, its CET and legacy names, and the templates using it.
`manage.py load_dictionary data/dictionary/recet-<version>.json` publishes it as a `CatalogVersion` with `Field`, `Alias` and
`Usage` rows, plus the fields the filing specifications define that the export lacks (`dictionary/filed.py`, kind `filed`: every
Claim, Site, Participant, infrastructure cost, claim site, withdrawal and contact field, the vault's fields as confidential and the
monthly Commitments fields, read from each specification's current version, else its starting version; no `Usage` rows, since the
specification's templates are those tables' templates) and the platform's own records (every column of the tables listed in
`dictionary/platform.py`, kind `record`), unless `--engine-only`. A record column that stores an engine or filed field names it in
`same_as` (`platform.SAME_AS`, `SAME_AS_BY_COLUMN` and the program fields guide's dictionary names); the field page shows it as "Same
as", and the stored field's page lists the columns as "Stored in". It is a link, not an alias: the crosswalk keeps legacy names only. The canonical names are ReCET's; CET and legacy CEDARS names are accepted on upload through the aliases.
A field keeps one `identity` in every catalog version. A filing specification version that renames a field renames it here when it
is published (`changes.rename_fields`): a new catalog version with the field under its new name, the old name kept as an alias of
system "Former name" and the rename recorded as a `FieldRename`, so a later catalog that still uses the old name takes the new one
(`service.renamed`, applied by `load_catalog`), the change log matches fields by identity and shows the rename, and the old name's
page redirects to the field.
Value lists and their versions are handed to the engine before the rules or Edit inputs read them (`value_lists.apply_to_engine`). The program registry's own lists (`register_list`) are not.
The engine's `pa` list follows the organizations (`value_lists.follow_organisations`): when a CPUC system administrator adds,
renames, re-codes, retypes, merges, retires or brings back a program administrator (`accounts.service`), the list's draft is opened or
updated with every PA's current and former codes, its name, its type as the list's `pa_group` (REN and CCA are `CCA_REN`) and an end
year for a former, merged or retired code; codes no organization has (SW) stay as they are. The draft is published like any other
version, with its effective date. Changes the platform makes itself (legacy loads, actor none) are not drafted: the PA list's page
shows how the list in force differs from the organizations and a "Draft from the organizations" button.

### 10.3 A run, end to end

```mermaid
sequenceDiagram
  actor U as User or filing module
  participant V as Calculations service (web)
  participant DB as PostgreSQL
  participant O as Object storage
  participant B as Local worker or AWS Batch
  participant W as recet worker run
  U->>V: create_run(release, calculation, ACC, settings, job file)
  V->>V: check request, inspect job (zip or workbook), cap records
  V->>O: job.zip or job.xlsx, optional inputs, sw_factors.csv, programs.csv
  V->>V: pin packs (ACC, impact profiles, cost-test set), input hash
  V->>O: runs/id/job.json (spec version 1)
  V->>DB: Run (queued, lane small or large), audit event
  V-->>B: after commit, submit (Batch) or nothing (local)
  B->>DB: local: claim with SKIP LOCKED
  B->>W: run SPEC_URI
  W->>O: refuses a pinned file that differs, then prices
  W->>O: out/ files, progress.json, receipt.json
  B->>DB: progress copied while it runs
  B->>DB: finish(exit code, receipt)
  DB-->>U: run page, Results; a notice if it failed or took over a minute
```

What every run carries (`calculations/service.py create_run`, `jobspec.py`):

| Input or setting | Source |
| --- | --- |
| `job_zip` (Measure.csv and ProgramCost.csv) or `workbook` | The upload, a draft, or a filing version's compiled tables; optional files in the zip become inputs of their own |
| `programs` | `registry.run_programs(first year)`: the registry's programs as the engine's whole program table (`programs_replace`), so the `Prg_` columns, `Exclude_From_CE` and PrgID checks come from the registry |
| `sw_factors` | The pinned allocation version's whole factor table, when the run allocates statewide programs |
| `run_parameters`, `profiles_8760`, `profiles_gas` | Optional inputs, from the zip, the workbook's sheets or files of their own (`jobfiles.OPTIONAL`); for claims, `profiles_8760` carries the true-ups' parent profiles. A job's own program metadata and statewide factors are noted as not used: the registry's programs and the pinned allocation version are every run's |
| `cost_tests` or `settings.cost_test_set` | A published set by id, or a draft or custom set as the file itself |
| `cet_outputs` | A CET run's outputs, for a parallel run's comparison |
| `packs.files` | The reference-folder files of the pinned ACC and impact-profile packs, by SHA-256: the worker refuses a folder whose files differ |
| `settings` | `acc_version` and the run options (`jobspec.SETTINGS`: filing checks, SCT and emissions (always on from New run), market effects, First Year, output template, ACC comparison, components, the combined 8,760 electric and monthly gas profiles ...) |
| `context` | Platform run id, organization, input hash, pinned packs, cost-test set record, notes; echoed into the receipt |

Every input is stored with its SHA-256 and the run's `input_hash` covers them, the settings, the release, the calculation, the ACC, the
allocation table and the pins, so identical jobs share a hash. A filing run that ends successfully calls `record_calculation`; a run
whose receipt names another cost-test set file fails. Runs up to `CALCULATIONS_SMALL_RUN_RECORDS` measures take the small lane, larger
ones the large lane; more than `CALCULATIONS_MAX_RECORDS` are refused before queueing.

### 10.4 What the web process imports

| Where | Engine code | For |
| --- | --- | --- |
| `calculations/results.py` | `recet.results_view`, `recet.outputs` | Results and Compare over the worker's group sums (copied once into `CALCULATIONS_RESULTS_CACHE`) |
| `calculations/walkthrough.py` | `recet.cost_test_sets`, `recet.pipeline.discount_settings`, the release tables shipped in `recet/data/cet_versions/` | Walk through a measure: one measure's steps from its row of the kept measure-level table, every sum set beside the engine's output (a run that priced a claim, budget filing or monthly report is linked from that version's page and open to the filing's readers, a published one to every signed-in user, through `submissions.versions_priced_by`); a CET replica's run is explained as that release prices it (its column names, its discount rates, CET's own tests, the CET errors the replica keeps named) |
| `calculations/walkchart.py` | `recet.pipeline.engine.price_real_hourly_per_measure`, `recet.pipeline.real_impact_profiles.shift_to_acc`, `recet.pipeline.real_avoided_cost_v2`'s utility and missing-zone tables | The walkthrough's charts of steps 3 to 6: savings, discounted savings and value year by year. The value chart prices one measure quarter by quarter with the engine's per-measure function on its load shape from the run's impact-profile pack (`refdata/profiles.py`) and its utility and zone's hourly avoided costs from the run's electric ACC pack (`refdata/acc.py`, one row group read by its statistics; pack files opened by `refdata/files.py` from default storage, a `file://` folder or `s3://`), and is drawn only when the quarters add up to the row's ElecBen (or ElecSupplyCost for added load); Beside it, the value of a kWh saved in each calendar year on the load shape: the ACC's total avoided cost and, read from the same row group, its transmission and distribution columns, so each year's column splits into generation and T&D, in that year's dollars and not discounted. The numbers are kept as `walkthrough/<ACC>/<measure>.json` beside the run's outputs (`CACHE_VERSION` re-reads older ones). Each chart has one tooltip per year (month, hour): server-rendered bands, each with its values as an SVG `<title>` without scripts, and `static/calculations/walkthrough.js` showing them beside the band under the pointer or picked with the arrow keys, spoken through `cedarsAnnounce` |
| `calculations/drafts.py`, `draft_views.py` | `recet.editor`, `recet.fieldnames`, `recet.versions` | Edit inputs: cell checks and dropdowns |
| `services/rules/service.py`, `precheck.py` | `recet.filing_rules`, `recet.editor`, `recet.fieldnames`, `recet.pipeline.real_impact_profiles` | Running stored rule sets with the engine's own rule runner, so the platform, ReCET runs and the checker never disagree |
| `services/dictionary/value_lists.py` | `recet.editor`, `recet.paths` | Handing the value lists in force to the engine |
| `services/refdata/cost_tests.py`, `builder.py` | `recet.cost_test_sets` | Validating, describing and building cost-test sets; the builder files each validator message under its step and shows it beside the form field it names, in that field's label (`builder_forms.problem`) |
| `calculations/service.py`, `claims/service.py` | `recet.versions` | The ACC tables (the claims ACC of a year, which ACC applies) |
| `budgets/service.py`, `claims/service.py` | `recet.fieldnames` | Reading CET and older names as the canonical ones |
| `calculations/input_templates.py`, `releases/limits.py` | `recet.templates`, `recet.outputs`, `recet.cost_test_sets`, `recet.editor` | New run's blank and example job templates and the Edit inputs row limit |

Without the engine installed those pages say so; the rest of the platform works.

## 11. Publication, snapshots and the query layer

```mermaid
flowchart LR
  conf["Version confirmed<br/>and published"] -- "listener, after commit" --> snap["Snapshot: copy the run's<br/>measure-level parquet<br/>into the snapshots area"]
  snap --> scan{"Personal-information scan<br/>(PIIScan)"}
  scan -- "hit" --> hold["Held: CPUC told,<br/>earlier snapshot stands"]
  scan -- "clean" --> rebuild["rebuild: snapshots in force<br/>per dataset and slot"]
  rebuild -- "set changed" --> release["New numbered Release<br/>(claims, forecast, monthly)"]
  release --> q["Query layer (DuckDB over<br/>the release's Parquet)"]
  q --> dash["Dashboards, front page"]
  q --> dl["Downloads and<br/>record downloads"]
  q --> api["Open data API"]
```

- **Slots**: forecast keeps every filing; claims and monthly keep one slot per PA and year (the latest year-to-date period, so quarters
  never add up twice), with a lead PA's statewide claims in a slot of their own. A release is made only when the set in force changes; an
  un-confirmation before the due date drops the snapshot and releases without it.
- **Query layer** (`data/query.py`): one query over one release gives every number a page, chart, table and download shows. Each query
  opens its own in-memory DuckDB connection over local copies of the snapshots (`DATA_CACHE`, named by SHA-256), with the thread and
  memory limits `DATA_QUERY_THREADS` and `DATA_QUERY_MEMORY`. Its state is GET parameters, so a link reproduces a view.
- Exclusions (pension and benefits, ESA, codes and standards by default) are stated parameters; downloads are stamped with the release,
  as-of time, snapshots, filters and dictionary version; only fields the dictionary marks public are served.
- Imported legacy years are snapshotted from tables their loads built.
- **Dashboard pages** (`data/views.py`, `dashboard.py`, `takeaway.py`) say their result before showing it: a one-line summary of the
  view above the folded controls, a sentence made from the rows the page already queried (no extra query), tiles with units, values
  printed beside the bars, and the metric explained. The chart stays one image whose text alternative is the table below it.

## 12. Background work

Every background task is a management command in the same image. Queued work is claimed from PostgreSQL with `SKIP LOCKED`, so
several workers can share a queue.

| Command | Kind | What it does | Schedule (Terraform) |
| --- | --- | --- | --- |
| `calculations_worker` | Always on (local backend) | Runs queued check jobs of its release with `recet worker check`, then prices queued runs with `recet worker run`, small lane first (`--checks only` keeps a worker free for checks) | In AWS only as the fast lane (`--fast`): check jobs and runs up to the `fast_lane_records` limit; Batch takes the rest |
| `calculations_sync` | Always on | Copies Batch jobs' progress and receipts into runs; submits waiting queued checks and fails those whose job ended unfinished; hands fast-lane work to Batch when no fast worker is ready; fills the workers' reference folder from the data packs | ECS service with the fast lane, every 10 s |
| `run_queued_checks` | Always on (local backend) | Checks uploads too large to check while the page waits, each in a child process (`--loop`; `--check <id>` runs one, as a Batch job does; `--sync` is the Batch pass on its own) | Not used in AWS (a Batch job per check) |
| `run_impact_profile_jobs` | Always on | Impact profiles' per-PA job queues | ECS service, polls every 5 s |
| `run_data_downloads` | Always on | Background record downloads | ECS service, polls every 10 s |
| `purge_expired` | Daily | Deletes what retention says has expired (dry run available), one audit event per class | 02:15 Pacific |
| `close_recertifications` | Daily | Closes due recertification campaigns; uncertified grants are suspended when the access policy says so | 02:30 Pacific |
| `documents_read_text` | Daily | Reads the text of document files stored without it | 03:45 Pacific |
| `send_deadline_reminders` | Daily | Each user's deadline reminders at their chosen lead times | 07:00 Pacific |
| `sync_etrm` | Nightly | eTRM sync, retried after `ETRM_SYNC_RETRY_MINUTES`; alerts administrators if the last try fails | 01:00 Pacific, once the eTRM URL is set |
| `check_health` | Every 10 minutes | Runs every registered health check, alerts system administrators once per new set of failures, prints a JSON line for CloudWatch | `monitoring.tf` |
| `export_sandbox_bundle`, `refresh_sandbox` | Scheduled when configured | Production writes its published, non-PII data; the sandbox loads it | Off unless a bundle place and schedule are set |
| `warm_front_page` | On demand | Reads the front page's claims rows before anyone asks (after start-up, a deploy or a publication) | Not scheduled |

One-off and administrative commands:

| Command | What it does |
| --- | --- |
| `bootstrap_cpuc` | First run only: creates the CPUC organization and its first system administrator, organization administrator and data steward |
| `load_test_scripts` | Loads the test scripts file as a new version for Testing (`--label`); the scripts are data on the site, never in the repository; a version is never replaced |
| `demo_account`, `seed_sandbox` | Test filers, a test CPUC administrator (`--cpuc`), a tester's account in the CPUC and every PA (`--super`) and demo organizations (sandbox and developer databases only) |
| `load_dictionary` | Publishes a field catalog version from the engine's export |
| `remove_engine_releases` | Demo and test sites only (refused when `CEDARS_ENVIRONMENT` is `prod`): takes retired engine releases off the list for good (`--yes`; without it, lists them), keeping any a specification version in use or a run purpose names, or with a run or check job not ended; runs keep naming a removed release by its number, and each removal is audited (`engine_release.removed`) |
| `import_rules`, `check_file` | Imports CEDARS' claims or budget-filing rules from the pinned engine as a draft rule set; checks a file as the pre-upload checker does |
| `import_programs`, `import_allocation`, `import_statewide_leads`, `follow_statewide` | Loads programs from a CEDARS Programs export, allocation factors, and statewide lead PAs from CEDARS' statewide programs download; links statewide programs' IDs to them |
| `register_pack`, `record_tie_out`, `register_cost_tests`, `load_etrm_permutations`, `etrm_lookup_timings` | Registers reference-data packs and their tie-outs; loads eTRM permutations; times the eTRM lookup |
| `load_engine_rates` | Publishes version 1 of each utility's retail rates for each of the engine's ACCs from the engine's own (CET) rate tables; sets that have a version are left alone |
| `import_profile_library`, `export_profile_library` | Loads legacy CEDARS' profile library; writes the platform's |
| `stage_legacy_sources`, `load_legacy_filings`, `load_legacy_claims`, `snapshot_legacy` | Stages legacy CEDARS downloads, loads them as imported versions, snapshots them |
| `specification_historic` | Writes legacy CEDARS' download layouts as historic specification versions' documents (`--write`), or checks the stored ones still match the crosswalk |
| `specification_legacy_corrections` | Writes the legacy correction versions' documents (`--write`), or checks the stored ones still match the generator |
| `specification_align_dictionary` | Opens a draft of each filing specification (claims, budget filing, monthly) that takes the data dictionary's definition for every engine field (a sentence on its role in the table kept as guidance), one type for PrgYear (whole number) and ClaimYearQuarter (year and quarter), and the PII definitions, units and guidance in `specifications/dictionary_alignment.yaml` (`specifications/alignment.py`); `--dry-run` lists the changes. Nothing is published: a CPUC administrator reviews and publishes each draft |
| `dashboard_parity` | Checks the query layer against CEDARS' published totals |
| `documents_import_pda`, `documents_import_psr`, `documents_import_cedars` | Migrates the PDA, PSR and CEDARS' own documents |
| `snapshot_published`, `rescan_publication_holds` | Repairs a failed snapshot copy; scans held snapshots again |
| `clear_filing_calendar` | Empties a sandbox or demo calendar: deletes each set-up nothing was filed for, retires the rest |
| `help_revisions` | Records which release each user guide and the FAQ were revised for |

Work that runs after a response without a worker: notifications (`on_audit_event` defers delivery with `transaction.on_commit`),
snapshots (`register_listener` defers the copy the same way), and the front page's refresh thread (section 13).

## 13. Caching

| Cache | Where | What | Invalidated by |
| --- | --- | --- | --- |
| Django cache | Database table `cedars_cache` (`DatabaseCache`) | The front page's claims rows, the API throttle counts (so every web process sees one count) | Keys and timeouts below |
| Run results | `CALCULATIONS_RESULTS_CACHE` | A run's group sums copied once from object storage for Results and Compare | A run's outputs never change |
| Snapshots | `DATA_CACHE` | Local copies of S3 snapshots named by SHA-256, read by DuckDB | Content-addressed |

### 13.1 Front-page claims rows

The front page ("How the portfolio is doing") charts five metrics from the published claims: total system benefit, electricity saved,
peak demand avoided, gas saved and spending, by year, against spending, by PA and as benefit per dollar. It reads one query over every
claims file of the current release, every metric by year, PA type and PA with the dashboards' default exclusions, and keeps the rows
(`data/front.py`); the visitor's choices (metric, PA type, year) are applied to the kept rows in the request, and the charts are drawn
on the server as SVG with a table of the same values under each. `data/front.js` adds the values on hover and from the keyboard.

- The key is `front<CACHE_VERSION>:<default exclusions>`; `CACHE_VERSION` is bumped whenever the cached shape changes, so a deploy
  never reads an old pickle.
- Each entry keeps a **fingerprint** of what the rows were read from: the current claims release. A different fingerprint (a new
  release) reads them again **in the request**, so nobody sees the previous release's numbers.
- An entry older than `FRESH_SECONDS` (600 s) is still shown, and the rows are reread **after the response** on a daemon thread. A
  lock key (`cache.add`, `REFRESH_LOCK_SECONDS` 300 s) keeps one reread at a time; a failed reread leaves the old rows. Entries are
  kept for `KEEP_SECONDS` (7 days).
- `FRONT_PAGE_REFRESH_IN_BACKGROUND` off (as in the tests) rereads in the request instead; `manage.py warm_front_page` reads them
  ahead.

```mermaid
flowchart TD
  visit["Front page request"] --> fp["Fingerprint: current<br/>claims release"]
  fp --> get{"Cached rows<br/>with this fingerprint?"}
  get -- "no" --> build["Read the rows now,<br/>store them (7 days)"]
  get -- "yes" --> age{"Older than 600 s?"}
  age -- "no" --> show["Apply the visitor's metric,<br/>PA type and year; draw the charts"]
  age -- "yes" --> lock{"cache.add lock<br/>(300 s)"}
  lock -- "taken" --> show
  lock -- "got it" --> thread["Daemon thread rereads<br/>after the response"]
  thread --> show
  build --> show
```

## 14. Cross-cutting services

- **Audit** (`cedars.services.audit`): `audit.record(action, obj, before, after, reason)` stamps the actor, active organization,
  sign-in assurance and request id from the request context. Every service that changes a record writes one; the table is append-only.
- **Notifications**: a `post_save` receiver on `AuditEvent` defers delivery until commit, so a rolled-back change notifies nobody; one
  message per user per event, narrowed by the PAs they follow, widened by the programs they follow; email per subscription; deadline
  reminders; module messages through `notify`. **Requests are told directly** (`tell_about_request`, after commit): a correction request
  (submissions), a program change or correction request (registry) and an access request (accounts) reach the people who may decide it
  (the module's CPUC approvers and their delegates for today, `submissions.deciders`; an organization's administrators, or the CPUC
  system administrators when it has none, `accounts.access_deciders`), its decision reaches the person who asked, and a withdrawal
  reaches those told of the request (`told(key)`). Each person's `Preference.own_requests` / `requests_to_decide` (off, the page, or
  the page and email; email by default) says how, on Notification settings' Requests section. The notice carries
  `request_key(object, pk, step)`, the key the same audit event's subscription delivery uses, so a person who also subscribed is told
  once.
- **Retention**: a period per record class (`RetentionPolicy`), legal holds (`LegalHold`), and the daily purge, which
  calls each registered purger and logs `PurgeRun`s.
- **Reference data**: packs registered as drafts, published once their required tie-outs pass (the checks in force, set on a page;
  a published pack keeps the ones it was published under), withdrawn but never deleted; `pin()` is recorded by every run and filing; a
  filing never uses a draft.
- **Rules and the pre-upload checker**: stored rule sets run by the engine's rule runner; `/rules/check/` and
  `POST /api/v1/rules/check` run a module's rule-set step on a file without keeping it, against the rules of the module's current
  specification version unless another published rule set is chosen (`precheck.current`; each choice names the specification versions
  that use it). The checks each upload runs in code beside the
  rule sets (the BUD-, CLM-, MON-, PII- and LS- rules) stay in code and are listed read only on `/rules/built-in/` from the lists the
  modules register (`register_coded_checks`); a test holds each list to the rule IDs its module's code raises.
- **Filing specifications** (`cedars.services.specifications`): public pages `/specifications/` (each specification and its versions,
  with how many filings use each), `/specifications/<code>/<version>/` (the tables, each field's requirement, type, value list,
  definition and the rules about it in words, the rules about a whole table, the built-in checks, what prices it and the filings that
  use it), `/specifications/<code>/current/` (the newest published version) and `/specifications/compare/?a=<code>/<version>&b=...`
  (tables, fields attribute by attribute, rules, built-in checks and settings added, removed or changed). Each version's downloads are
  made from it on request (`downloads.py`): the upload template as a workbook or a .zip of pipe-delimited files, the PII template for
  the vault tables, a fields-and-rules workbook (with every code of the value lists the fields name, as in force that day, and what
  changed from the version before), the whole version as JSON (format `cedars-filing-specification` 1, with its rules) and a JSON
  Schema (2020-12) per table, and its example sets. The specification document (`printable.py`, `<code>/<version>/specification.pdf`,
  legacy layouts too) is the whole version to read, print or keep: its status, dates and settings, each table's fields with the rules
  about them in words, the built-in checks, the value lists' codes (a list longer than `printable.CODES_SHOWN` is pointed to) and what
  changed from the version it was copied from or the one published before it (`prior_of`, `changes`, from `service.compare`).
  `printable.content` gathers it as JSON data; Typst (the `typst` package, a compiled typesetter with wheels for amd64 and arm64 and
  no system libraries) lays it out with `typst/specification.typ` as a tagged PDF/UA-1 file in under a second, and the layout reads
  the words only as data (`sys.inputs`), never as markup. Nothing is stored: like the other downloads it is made on request. The API (`api.py`, `/api/v1/specifications/`, `<code>/<version>`,
  `<code>/<version>/schema/<table>`, open to everyone) gives the same JSON. The filing pages name the version: the upload's "Before you
  upload" line links it (`before_upload specification=...`) and the findings say which version a file was checked under. The editor's
  pages, for CPUC system administrators, are under `/specifications/<code>/<version>/edit/` (a draft's Tables and fields, and
  `settings/`, `rules/`, `checks/`, `changes/`, `publish/`, `tables/<table>/`, `tables/<table>/add/`, `tables/<table>/fields/<field>/`),
  with `new-draft` on a published version's page. The rule pages send rule changes to the specification: a published rule set of a
  code a specification takes offers no new version of its own, and a draft specification's rule set links back to the draft.
- **Uploads** (`cedars/core/uploads.py`): limits from settings, several files combined into the one zip a module reads. A .zip or
  workbook is refused before anything in it is unpacked when its files, by the sizes its own directory gives, add up to more than
  `CEDARS_UPLOAD_MAX_UNZIPPED_MB` (`too_large_unzipped`, called by every filing reader, the PII upload and corrections).
- **Compact rows** (`cedars/core/rows.py`): the claims, budget, monthly and PII readers read each table's CSV line by line (a .zip member
  is streamed, never decompressed or decoded whole) into `Row`s, mappings that read like dicts but hold a list of values against the
  table's one shared column index, with each repeated value (a code, a blank, an ID across tables) held once. The claims check reads
  its stored upload back instead of keeping a second copy, builds its rule frames from the rows (`rules.frame`, no CSV in between),
  streams the compiled tables and the job into their .zip files, and writes its derived records and the PII records a batch at a time.
  Measured on one-million-record example filings: a million claims check at a 5.5 GB peak (they ran out of memory before), a budget
  filing's million measures at 3.3 GB (9 GB before) and a monthly report's at 1.7 GB (6.9 GB before).
- **Release notes, limits and mandates** (`cedars.services.releases`): notes published at least `CEDARS_RELEASE_NOTICE_DAYS` before
  they take effect, the Limits page read from the settings that enforce them (or the value the CPUC set, for an editable limit), Change
  limits for CPUC system administrators, the register of CPUC-mandated changes, and site notices (`SiteNotice`): a short dated
  notice a CPUC system administrator posts at once (`/releases/notices/`), shown at the top of every page from its start to its end,
  withdrawn with a reason, never edited. Coming changes and site notices share one rule at the top of the page (`releases/banners.py`):
  a bar can be put away once its note has been read (a coming change's once its note has been opened) and comes back with a new note;
  what a visitor opened and put away is kept in one cookie in their browser (`cedars_bars`, note keys only), nothing stored on the server.
- **Health** (`cedars/core/health.py`): checks modules register; `/admin/health/` and `check_health`.
- **My queue and Your work** (`cedars/core/queue.py`, `cedars/core/yourwork.py`): read live from each service's and module's
  records through the providers they register, nothing stored. My queue (`/queue/`) is the full list of what waits on the person.
  Your work is the short version at the top of a page, one card per part, each part's `provider(request, page)` returning a `Part`
  or nothing: on the front page the top three queue items and their count (core's own part), the next filing of each kind for the
  organization the person acts for with its status and one action (`submissions.status.your_work`, over the Filings page's board),
  the last three runs (Calculations) and the person's access requests, waiting or decided in the last two weeks (accounts); on
  Calculations the runs and Edit inputs drafts; on Reference data the cost-test sets being built and draft packs the person
  registered; on Published data their saved views and record downloads. The Filings page starts with the organization's own
  filings (`status.own_filings`, its row of the board, with Start, Continue or Open), then the board with that row marked, then the
  page list; the Claims and Monthly reports lists mark the next one to file and end each row with its action
  (`status.mark_next`). A provider that fails is logged and left out, as in My queue.
- **Pages**: server-rendered and usable without scripts; WCAG 2.2 AA (axe in CI on every page in both color schemes); a page help
  entry and tour for every page (`page_help.yaml`); breadcrumbs and section navigation from `nav.py`; long lists sort, page (the pager
  above and below the table) and show their filters as chips through the shared parts in `cedars/core/tables.py`; site search over pages, guides,
  the glossary, programs, fields, confirmed claims and documents, and a signed-in person's own filings and runs, with what the query
  names exactly (a PrgID, field name, ClaimID, run name or page title) first as the best match. Security headers and a same-origin-only CSP (`SecurityHeadersMiddleware`); vendored scripts with
  their integrity checked.
- **Error pages** (`cedars/core/errors.py`, the `handler404`, `handler403` and `handler500` in `cedars/urls.py`, and
  `CSRF_FAILURE_VIEW`): every error page is in the site's layout, with one sentence, a search box and links to the front page, Help and
  My queue. A page that does not exist and a page the account cannot open show the same page and sentence (the status stays 404 or
  403), so neither says whether the page is there; under `/api/` both answer in JSON. The 500 page renders with no context, so a
  failing database or context processor cannot take it down too; a form refused for its security token says why and how to send it
  again.
- **Links only to pages that open** (`cedars/core/page_access.py`, the `{% page_link %}` tag): a Help guide links to an
  administrators' page only for a reader it opens for; anyone else reads its name and who it is for. Who may open a page comes from the
  header's menus (`nav.Item.who`), or, for a page outside them with a finer check, from the check its owner registers.
  `tests/test_help_links.py` follows every link in every guide as each kind of account and fails on one that ends at an error page.
- **API**: Django REST Framework under `/api/v1` with an OpenAPI schema at `/api/v1/schema`; token or session authentication; per-user
  and per-address throttles. Pages and the API call the same service functions.
- **Accessibility of files** (`cedars.services.accessibility`): stored PDFs and workbooks checked; generated workbooks are accessible by
  construction (`cedars/core/workbooks.py`), and write filed text that starts with "=" as text, never as a formula.
- **Feedback** and **sandbox refresh**: a feedback link on every page, whose requests the CPUC answers ([Requests](#142-requests)); production's published, non-PII data bundled for the sandbox.
- **Work items** (`cedars.services.work`): the backlog of problems to fix and improvements to make, with the requests that asked
  for each. See [Work items and the backlog](#143-work-items-and-the-backlog).
- **Testing** (`cedars.services.testing`): acceptance testing done on the site itself, where `CEDARS_TESTING` is on (the sandbox,
  staging and demo sites and developers' machines; off in production, where its pages are not found). See
  [Testing on the site](#141-testing-on-the-site).

### 14.1 Testing on the site

A test lead (a CPUC system administrator) works at `/admin/testing/`; a tester at `/testing/`. The test scripts are data:
`manage.py load_test_scripts <file> --label <name>` loads the script builder's JSON file as a `ScriptVersion` with its `Script`s and
`TestCase`s (the whole file is checked first, and a version is never replaced), so the scripts' wording never enters this
repository. A `Campaign` is one round of testing over one version. An `Assignment` gives one script of a round to one person's own
account; the person is told (a direct notification) and the assignment is in their My queue (`testing` kind, registered with
`core/queue.py`) until every test has a `Result` or the round closes. A `Result` is one tester's answer to one test: Passed, Failed,
Blocked or Does not apply, what happened (required for Failed and Blocked, at most `CEDARS_COMMENT_MAX_CHARS`), and a note per step.
It is saved when the tester saves the test, so a run can be left and picked up; a change of outcome is an audit event
(`testing.result_recorded`), as are loading scripts, opening, closing and reopening a round, assigning, withdrawing and replacing a
run link. A closed round and a withdrawn assignment take no results; what was recorded is kept.

What a tester types into a test's form is kept as they type: the page's script (`testing/test.js`) sends the form to
`/testing/runs/<id>/<test>/draft` a moment after the last keystroke and again as the page is left, and the service keeps it as a
`Draft` (one per assignment and test). A draft is not a result: it is counted nowhere, shown to nobody but the tester, and not
audited. The test page fills its form from the draft and says so; saving the result removes the draft, and the tester can discard
it. A draft that says what the saved result already says is dropped. Without scripts the page works the same, less the drafts.

A failed or blocked result is a finding: the service sends it to the requests inbox as a request of kind `finding` from the
tester (`feedback.service.submit` with `limited=False`, so the hourly limit on what a person sends from the form neither counts
nor stops it; the form itself never offers the kind) and keeps the pair as a `Finding` (one per result). The request says the
test, the round, the script, the result, what the tester wrote, the notes on steps and what was expected
(`service.finding_text`). From there it is a request like any other: the support desk answers it or asks the tester a question,
the tester follows it on My requests, and it is joined to a work item or one is proposed from it. The finding follows its
result: saved again with other words while still failed or blocked, the new words are added as the tester's reply; saved as
Passed or Does not apply, the request says so and closes; a result that fails again after its finding closed gets a new
request. The results page shows each result's finding and its status, with a link for those who answer requests; the tester's
test page says the finding was sent. Audit event: `testing.finding_sent`.

```mermaid
flowchart LR
  R[Result saved] -->|Failed or Blocked, no open finding| N[New request, kind finding, from the tester]
  R -->|Failed or Blocked again, other words| A[The words are added as the tester's reply]
  R -->|Passed or Does not apply| C[The request says so and closes]
  N --> I[Requests inbox]
  I --> W[Joined to a work item, or one proposed from it]
```

The test lead reads a round's results at `/admin/testing/campaigns/<id>/results/`: the counts by script over every tester it is
assigned to, then the results of one kind (failed and blocked first), by script, with what the tester said and the notes on steps.
The same page downloads the results as a workbook (`service.results_workbook`, written with `core/workbooks.py`): the round, the
counts by script, and a row for every test of every tester, those without a result and withdrawn assignments included. The
download is an audit event (`testing.results_downloaded`).

A release plan's acceptance testing is a round opened from the plan's page by the Work items service, which reads back how the
round's testers answered the tests its work items name (`service.newest_version`, `find_tests`, `outcomes_by_test`). This
service holds nothing about work items or releases.

The scripts have a tester use the site as shared test accounts, and some tests run signed out, so a run does not depend on who is
signed in. A run page opens for the tester's own sign-in or for a browser that holds the run's link. The link is
`/testing/open/<token>/`, the token a signed value of the assignment and its `link_number` (`django.core.signing`, nothing stored);
opening it, or opening the run signed in as the tester, puts the token in the `cedars_testing` cookie (HttpOnly, path `/testing/`,
up to twelve links), and the run pages themselves have plain addresses (`/testing/runs/<id>/`), so a token never reaches a
Feedback message's page address. Every result is recorded under the tester, whoever the site is signed in as. The tester can
replace the link (the number goes up and the old token stops working everywhere).

The two forms a run posts (a test's result and its draft) do not carry the site's usual form token. That token changes with every
sign-in and sign-out, and a tester signs in and out of the site in another tab between opening a test and saving it, so the
token would be refused exactly when the page is used as intended. In its place the views take a form only from this site's own
pages (`views._from_this_site`: the request's `Origin`, or its `Referer` where a browser sends no `Origin`, must name this host;
neither header is a refusal). What lets a browser save is the run's cookie or the tester's own session, both `SameSite=Lax`, which
browsers do not send with a form posted from another site. Every other form of the service keeps the token.

A step's addresses are links that open in a new
tab, and an address on the site the scripts were written with (`ScriptVersion.site`) points at this site.

```mermaid
sequenceDiagram
  actor Lead as Test lead
  actor Tester
  participant Site as CEDARS (test site)
  Lead->>Site: load_test_scripts, open a round, assign a script
  Site-->>Tester: Notification and a My queue item
  Tester->>Site: Opens the run signed in as themselves
  Site-->>Tester: Run page, and the run link kept in a cookie
  Tester->>Site: Signs in as a test account in another tab, does the steps
  Tester->>Site: Types a result (kept as a draft as they type)
  Tester->>Site: Saves the test's result (cookie holds the run link)
  Site-->>Tester: Result recorded under the tester, next test without a result
  Lead->>Site: Reads progress and the results, downloads them, closes the round
```

### 14.2 Requests

The Feedback link in every page's footer sends a request: a question, a problem, an accessibility barrier, a security concern,
an idea or a comment (`Feedback.kind`). The
request keeps what its sender would otherwise be asked for: the page, the sender and the organization they act for (none when
signed out), and the site's version and environment. It moves through five states. A `Reply` is one entry of its conversation:
the CPUC's answer, the CPUC's question, the sender's reply, or a note the staff keep for themselves, which the sender's pages never
show (`service.conversation(staff=False)`).

```mermaid
flowchart LR
  sender["Sender"] -->|sends, replies, settles| request["Request"]
  request -->|every kind| admins["CPUC system administrators"]
  request -->|every kind but a security concern| desk["CPUC support desk<br/>support.answer"]
  admins -->|answer, ask, note, close| request
  desk -->|answer, ask, note, close| request
  request -.->|read only: every kind but a security concern,<br/>with its screenshot| cpucreaders["Every other member<br/>of the CPUC"]
  request -.->|read only: question, problem or barrier,<br/>not kept private| orgadmins["Sender's organization's<br/>administrators"]
```

```mermaid
stateDiagram-v2
  [*] --> Received: sent from a page
  Received --> BeingLookedAt: an administrator takes it
  Received --> WaitingForSender: the CPUC asks a question
  BeingLookedAt --> WaitingForSender: the CPUC asks a question
  Received --> Answered: the CPUC answers
  BeingLookedAt --> Answered: the CPUC answers
  WaitingForSender --> BeingLookedAt: the sender replies
  Answered --> BeingLookedAt: the sender replies
  Answered --> Closed: the sender says it is settled
  Received --> Closed: an administrator closes it with a note
  BeingLookedAt --> Closed
  WaitingForSender --> Closed
  Closed --> Received: an administrator reopens it with a reason
  BeingLookedAt: Being looked at
  WaitingForSender: Waiting for you
```

The form (`/feedback/?from=<page>&help=<the page's help key>`) is reached from every page's footer and from every page's help
("Still stuck? Ask the CPUC about this page"). It shows the help of the page the person came from and that page's user guide.
Before a question is sent, and for any kind when the person chooses Check for answers first, it lists up to five user guides,
pages' help entries and frequently asked questions that share words with the message (`feedback/suggestions.py`: the message's
telling words, an entry needing two of them, a word in its title counting most); a question with matches is held once, and
nothing is sent until the person chooses Send again. It works without scripts.

The CPUC's staff work at `/admin/feedback/`, which opens on the requests waiting on the CPUC (Received and Being looked at),
the urgent ones and then the longest-waiting first, and filters by status and kind. The staff are the system administrators and
the support desk: holders of `support.answer` in the CPUC organization, who read and answer requests, ask, keep notes, close and
reopen without any other administrator's page (`service.can_answer`, `staff_for`, `for_staff`). An accessibility barrier and a
security concern are urgent (`Feedback.URGENT`): said so when the staff are told, marked on the staff's pages, and first in the
list and in My queue. A security concern is read and worked on by the system administrators alone; the support desk is not
told of it, does not see it listed, and the team inbox gets no email of it. A signed-in sender follows theirs at `/feedback/mine/` (My
requests, linked from every page's footer) and `/feedback/<id>/`, where they reply and say it is settled. A request is read by its
sender and the staff who work on it (`service.can_read`); one sent signed out cannot be replied to. The administrators of the
organization the sender acted for also read, and never answer, its questions, problems and accessibility barriers
(`Feedback.FOR_ORGANISATION`), listed at `/feedback/organization/` and opened on the sender's page without its forms, unless the
sender ticked the form's box to keep one from them (`Feedback.private`); ideas, comments and security concerns are never theirs
to read, and the CPUC's own staff's requests are shared with nobody else (`service.shared_with`). The sender's page says who
can read the request. The sender is told of each
answer and question, and the staff who work on it of each reply (direct notifications). Two My queue kinds are registered with
`core/queue.py`: `feedback_question` (the sender's requests waiting on them) and `feedback_inbox` (for the staff, the requests
waiting on the CPUC). Every step is an audit event: `feedback.received`, `started`, `answered`, `question_asked`,
`reply_received`, `note_added`, `settled`, `closed`, `reopened`. Replies share the request's length limit and go with it when its
retention period ends.

Every member of the CPUC's organization reads the log of requests (`service.reads_log`, `for_log`): `/admin/feedback/` and each
request's page, which those who neither administer the system nor hold `support.answer` see without the forms to answer, with a line
saying so. Security concerns stay with the system administrators. The header's Feedback item names the `cpuc` role (`nav.roles_of`:
a member of the CPUC's organization, which where views are switched holds only while acting for the CPUC). A CPUC reader who opens a
sender's page (`/feedback/<id>/`) is sent to the log's page for it.

**Screenshots.** A request may carry one picture (`Screenshot`): the page as the sender saw it, or an image file they chose.

```mermaid
sequenceDiagram
  actor Sender
  participant Page as Any page
  participant Lib as html-to-image (vendored)
  participant Form as Feedback form (annotate.js)
  participant Site as Feedback service
  participant Store as Uploads area
  Sender->>Page: Screenshot feedback (bottom right)
  Page->>Lib: loaded on demand from this site (capture.js)
  Lib-->>Page: the window's part of the page drawn into a canvas
  Page->>Form: PNG kept in the tab's session storage, form opened with ?shot=1
  Sender->>Form: marks: box, arrow, highlight, hide, line, text<br/>(drag, click then click, or arrow keys and Enter)
  Form->>Site: POST: message + marked-up PNG in the file field + marks as JSON
  Site->>Site: checks: PNG or JPEG by its bytes, size, pixels;<br/>text chunks and camera segments removed
  Site->>Store: feedback/<id>/screenshot.png
  Site->>Site: Screenshot row, audit feedback.received with its SHA-256
```

`feedback/capture.js` (on every page but the form; the button is shown only where the browser can take and hand over a picture)
loads `feedback/vendor/html-to-image-1.11.13/html-to-image.js` (MIT, vendored with its SHA-256s, same origin as the CSP requires) when
the button is chosen. It draws the page's own elements into a canvas at the window's width and scroll position, leaving out the
button and whatever lies wholly below the window, and draws a header that stays in view again where the window shows it. Nothing
leaves the browser until the form is sent. The picture goes to the form through the tab's session storage; the form
(`feedback/annotate.js`) opens it in a canvas editor whose marks are listed under it in words with a Remove button each, every step
announced through `window.cedarsAnnounce`. Box, arrow, highlight and hidden area are drawn by dragging, by clicking one point and
then another (no dragging needed), or with the arrow keys and Enter; text is typed in a field and placed the same way. On sending,
the marked-up picture (a PNG, or a JPEG when the PNG is over the limit) replaces the file field's content and the marks go as JSON;
the editor's state survives the form being shown again (Check for answers first, a refusal) and is forgotten on the page the form
returns to. A message with a screenshot is not held for matching help. Without scripts the form takes an image file as it is.

The service (`screenshots.py`) reads the type from the file's first bytes, its size in pixels from its header (at most 16,384 a side
and 40 million in all) and its size against `CEDARS_FEEDBACK_SCREENSHOT_MB`, and removes what a file carries besides the picture
(PNG text, Exif and time chunks; JPEG application segments other than JFIF and the color profile, and comments), so a photo does not
carry where it was taken. The image is kept in the uploads area under `feedback/<id>/`, with its kind (taken from the page or a
file), size, SHA-256, dimensions, the sender's description (its text alternative) and the marks (`clean_marks`: known kinds and
colors, corners inside the image, text cut to 200 characters). It is served from this site by `/feedback/<id>/screenshot` to whoever
may read the request (`service.can_read`), shown under the messages on the request's pages with the marks in words
(`screenshots.describe`), and listed as "With a screenshot" in the log. When the request's retention period ends its file is deleted
with it.

### 14.3 Work items and the backlog

A work item (`work.WorkItem`, shown as W-<id>) is one problem to fix or one improvement to make that the CPUC has decided to
consider. (A "change" is already a line of a release note, `releases.Change`, so this record has its own name.) It holds a
plain-words title; a story (who, on which pages, what they need, why); a size; for a problem a severity (blocks a filing, gives a
wrong result, has a workaround, cosmetic); a workaround; and whether it is public. Requests are joined to the item that would
settle them (`RequestLink`, one work item per request) from the request's page for staff (`{% request_work fb %}`,
`/admin/work/from-request/<id>/`): joined to an item there already is, or a new item proposed from the request, starting with the
request's page and kind and never its words. The joined requests are the item's evidence (`service.evidence`): how many, from how
many organizations, how many urgent.

```mermaid
stateDiagram-v2
  [*] --> Proposed: the support desk or a backlog manager proposes it
  Proposed --> InTheBacklog: a backlog manager accepts it
  Proposed --> NotPlanned: declined with a reason, approved by the CPUC
  InTheBacklog --> NotPlanned: declined with a reason, approved by the CPUC
  InTheBacklog --> Planned: ready, and planned for a release
  Planned --> InTheBacklog: taken out of the release, to the top
  Planned --> Done: the CPUC's go on its built release
  Done --> [*]
  NotPlanned --> Proposed: the CPUC reconsiders it, with a reason
  InTheBacklog: In the backlog
  Planned: Planned for a release
  NotPlanned: Not planned
```

The backlog is the accepted items in one order (`WorkItem.position`, 1 first, no gaps): an accepted item joins at the bottom and
a backlog manager moves it up, down or to a position (`service.move`); each move is an audit event with who moved it from where to
where, and a declined item leaves the list and the rest close up. There is no other priority field.

Two permissions separate managing the backlog from approving what is done in the CPUC's name. The backlog is managed day to day
by the developer's employee, in consultation with the CPUC (Jake, 2026-11-14): `work.manage` is held in an organization the CPUC
marks as managing the backlog on its Details page (`Organisation.manages_backlog`, an organization that is neither a program
administrator nor the CPUC; its administrators grant the permission, and it stops counting when the mark is removed) or in the
CPUC organization. `work.approve` exists only in the CPUC organization, so the party that builds does not also decline work or
publish it in the CPUC's name. The audit trail records the organization each person acted for. A backlog manager who is not on
the support desk reads an item's evidence (kind, organization, page, date), never a request's words:

| Step | Backlog manager (`work.manage`) | CPUC approver (`work.approve`) | Support desk (`support.answer`) |
| --- | --- | --- | --- |
| Propose an item; join a request to one or take it off | Yes | No | Yes |
| Write the story, size, severity and workaround | Yes | No | No |
| Accept into the backlog; order the backlog | Yes | No | No |
| Decline an item, with a reason | Proposes | Confirms or turns down; their own takes effect | No |
| Make an item public | Proposes | Confirms or turns down; their own takes effect | No |
| Take an item out of public view; reconsider a declined item | No | Yes, with a reason | No |
| Write acceptance tests | Yes | No | No |
| Start a release plan; plan an item for it or take one out | Yes | No | No |
| Propose a release plan | Yes | Approves it, or sends it back with a reason | No |
| Change an approved plan's expected date | No | Yes | No |
| Start an item's issue for the developers; keep the issue's address | Yes | No | No |
| Mark an item of an approved plan built | Yes | No | No |
| Decide whether a built release goes (go, or no-go with a reason) | No | Yes | No |

Opening a round of testing for an approved release is the test lead's (a system administrator, where testing is on).

```mermaid
flowchart LR
  manager["Backlog manager"] -->|proposes declining or making public| waiting["Waiting for approval<br/>(the approvers' My queue)"]
  waiting -->|approves| done["Not planned, or public"]
  waiting -->|does not approve, with a reason| asbefore["The item as it was;<br/>the manager is told"]
  approver["CPUC approver"] -->|declines or makes public| done
```

A system administrator holds both. An item joined to a security concern is never made public, only a system administrator joins
a security concern to an item, and its page is shown in the evidence to system administrators alone. The pages are
`/admin/work/` (the backlog; also the proposed items, those waiting for approval and the declined ones), `/admin/work/<id>/`,
`/admin/work/new/` and `/admin/work/<id>/edit/`; one address, `/admin/work/<id>/act`, takes every step. Two My queue kinds:
`work_approval` (proposals for the approvers) and `work_proposed` (proposed items for the backlog managers). Audit events:
`work.proposed`, `changed`, `request_joined`, `request_unjoined`, `accepted`, `moved`, `decline_proposed`, `declined`,
`public_proposed`, `made_public`, `made_internal`, `proposal_turned_down`, `reconsidered`. Work items are kept: they have no
retention class.

**Ready, then planned.** An acceptance test (`AcceptanceTest`) says what done means for an item: a title, steps and an expected
result, written as the test scripts' tests are, and optionally the ID of a test in the loaded scripts. An item is ready for a
release when it has a story (who and what they need), its pages, a size and at least one acceptance test (`service.lacking`
names what is missing; the item's page and the release's page show it). A release plan (`ReleasePlan`: a name, an expected date,
a note) is what a coming release is to hold. A backlog manager plans ready items for it from the backlog (`plan_item`: the item
leaves the backlog and the rest close up; `unplan_item` puts it back at the top) and proposes the plan; a CPUC approver approves
it or sends it back with a reason, and a person holding both permissions approves in the same step. A planned item is not
declined until it is taken out of its release, and keeps at least one acceptance test.

```mermaid
stateDiagram-v2
  [*] --> BeingFilled: a backlog manager starts the plan
  BeingFilled --> WaitingForApproval: the manager proposes it (at least one work item)
  WaitingForApproval --> Approved: a CPUC approver approves it
  WaitingForApproval --> BeingFilled: sent back with a reason
  Approved --> WaitingForApproval: a manager adds or takes out a work item
  Approved --> Approved: every item built, the CPUC says no-go with a reason
  Approved --> Released: every item built, the CPUC says go
  Released --> [*]
  BeingFilled: Being filled
  WaitingForApproval: Waiting for approval
```

The pages are `/admin/work/releases/` and `/admin/work/releases/<id>/` (one address, `.../act`, takes every step);
`/admin/work/<id>/tests` adds and removes acceptance tests. Proposed plans are in the approvers' My queue (`work_approval`).
Audit events: `work.test_added`, `test_removed`, `plan_created`, `plan_changed`, `planned`, `unplanned`, `plan_proposed`,
`plan_approved` (with the work items approved), `plan_sent_back`.

**The issue, built, and the decision on the release.** When the setting `CEDARS_ISSUE_REPOSITORY` names the developers'
tracker (`owner/repository` on GitHub; blank = no link), a ready item's page links to a new issue there, filled from the item
(`service.issue_text`: its number, kind, size, severity, story, pages, acceptance tests and workaround; never the requests
joined to it, which may name people). CEDARS only builds the address: the backlog manager's own browser and GitHub account
create the issue, and the manager keeps its address on the item (`WorkItem.issue_url`, audit `work.issue_recorded`). No link
is offered for an item joined to a security concern. A backlog manager marks each item of an approved plan built
(`mark_built`; audit `work.built`, `work.not_built`); when the last is, the CPUC's approvers are told and the plan is in their
My queue (`service.to_decide`). The decision is the CPUC's alone: **go** (`release_goes`, with the date) makes the plan
Released and its items Done, tells the senders of the joined requests and the followers, and is not undone; **no-go**
(`release_held`, with a reason) leaves the plan approved, shows the reason and tells the backlog managers, and the hold ends
when the release is built again. A released plan and a done item no longer change; a done item leaves Known problems and
Upcoming changes and keeps its public page, which names the release. Audit events: `work.released` (with the items),
`work.release_held`.

**The site posting the issue.** Where a GitHub App is installed on that repository and the site holds its ID, its
installation's ID and its private key (`CEDARS_ISSUE_APP_*`, from the environment), the item's page also shows the issue as
it will be posted (the same `service.issue_text`), and a backlog manager who ticks that they have read it has the site post it
(`service.post_issue`, `work/tracker_client.py`). The site signs a nine-minute token with the App's key (RS256), exchanges it
for an installation token limited to that repository's issues, posts the issue and keeps its address and its state (open);
the tokens are never stored, only `api.github.com` is called (ten seconds a call at most), and nothing is read from the
tracker. An item that already has an issue, a declined or done item, an item that is not ready and an item joined to a
security concern are refused; a call the tracker refuses keeps nothing and says so. It is the site's only call out to the
tracker. Audit event: `work.issue_posted`.

```mermaid
sequenceDiagram
  participant M as Backlog manager
  participant C as CEDARS
  participant T as Developers' tracker
  M->>C: reads the drafted issue, ticks the box, Post the issue
  C->>T: App token (signed with the App's key)
  T-->>C: installation token for the repository's issues
  C->>T: the issue (title, story, pages, acceptance tests)
  T-->>C: the issue's address
  C-->>M: the address is kept on the work item
```

**Events from the developers' tracker.** With `CEDARS_ISSUE_WEBHOOK_SECRET` set as well, the site takes that repository's
signed events at `/hooks/issue-tracker/` (`work/tracker.py`, `views.tracker_event`; a GitHub webhook sending Issues and Pull
requests as JSON). It is the one address that takes a form from outside the site, so it does not use the site's form token:
an event is taken only when the `X-Hub-Signature-256` header is the HMAC-SHA256 of the body under the secret (compared in
constant time), and only for the named repository (another's is acknowledged and dropped); without the secret the address is
not found. Two things are read and nothing else is kept. A pull request whose title or description names a work item, by its
number (`W-12`) or by its issue (`#34`), is kept as a `TrackerPull` (number, address, state: open, merged, closed without
merging), and the item's page shows it. A work item's issue closing as done marks an item of an approved plan built, exactly
as a backlog manager's Mark built does (`service._set_built`, `built_by` empty; the approvers are told when the last item is
built), and reopening the issue takes back a mark the tracker made, never a manager's; an issue that closed before its plan
was approved marks the item built at approval. Each event carries the time the tracker last changed the thing, and one older
than what is kept changes nothing, so a delivery sent twice or out of order does no harm. No words from the tracker are
stored, and taking an event never calls the tracker. Audit events, with the actor named as the developers' tracker:
`work.pull_request`, `work.issue_closed`, `work.issue_reopened`, and `work.built` / `work.not_built` saying which of the two
marked it.

```mermaid
sequenceDiagram
  participant T as Developers' tracker
  participant H as /hooks/issue-tracker/
  participant W as Work items service
  T->>H: signed event (issue closed, pull request opened or merged)
  H->>H: check the signature and the repository
  alt a pull request that names W-12 or the item's issue
    H->>W: pull_seen: open, merged or closed
  else the item's issue closed as done, or reopened
    H->>W: issue_closed: mark built, or take the mark back
    W-->>W: last item built: the CPUC's approvers are told
  end
  H-->>T: what was done, in a few words
```

**Acceptance testing of a release.** Where testing is on ([Testing on the site](#141-testing-on-the-site)), an acceptance test
that names a test of the loaded test scripts by its ID (`AcceptanceTest.library_id`, matched without regard to case) is
joined to that test; one that names none, or an ID the scripts do not hold, is checked by hand, and the item's page says
which. A test lead (`testing.can_manage`: a CPUC system administrator) opens a round of testing for an approved release from
its page (`service.open_round`): a `Campaign` on the scripts as last loaded, kept on the plan (`ReleasePlan.campaign`, the
last round opened), with a note naming the scripts to assign and the release's tests in them; the lead then assigns those
scripts on the round's own page, and the backlog managers are told. A round is refused while the plan is not approved, while
its last round is still open, where no scripts are loaded, or when none of its tests is in the scripts
(`service.round_blocked`). The release's page lists every acceptance test of its work items, the script test it names and how
the round's testers answered it (`service.testing_of`: failed or blocked if any tester said so, else passed if any did, else
no result yet), and the go or no-go section repeats the count. The decision stays the CPUC's: a failed test does not stop a
go. The Work items service asks the Testing service for all of this (`newest_version`, `find_tests`, `outcomes_by_test`,
`create_campaign`); the Testing service knows nothing of work items. Audit event: `work.round_opened`.

```mermaid
flowchart LR
  T["Acceptance test<br/>with a test ID"] -->|ID is in the loaded scripts| S[Script test]
  T -->|no ID, or not in the scripts| H[Checked by hand]
  P[Approved release plan] -->|a test lead opens a round| C[Round of testing]
  C -->|scripts assigned, testers answer| R[Results]
  S --> R
  R -->|per acceptance test| G["Release page:<br/>passed, failed or blocked, no result yet"]
  G --> D["The CPUC's go or no-go"]
```

**Measures.** `/admin/work/measures/` (`work/measures.py`), for everyone who works on the backlog, shows how the loop is
running, read from the records as they stand: nothing is kept for it and nobody fills anything in. Over a chosen period
(30, 90 or 365 days): the requests sent and still kept, by kind, with test findings apart; how many had a reply and an answer
from the CPUC and the median time to each (from the request's `Reply` rows); how many wait on the CPUC now and how long the
oldest has waited; the pages most asked about (without their query); the work items released, and the days each took from
its last `work.accepted` audit event to its release's date, by size. As things stand now: the items by status and the backlog
by size; the problems and accessibility barriers reported since the last release on the pages its work items changed; and,
where testing is on, each recent round's outcomes over every tester's tests and the tests of the scripts as last loaded that
no round has answered. A closed request is deleted when its retention period ends, so a long period counts fewer requests
than were sent, and the page says so. It shows counts only.

```mermaid
flowchart LR
  F["Requests and replies<br/>(Feedback service)"] --> M[Measures page]
  A["work.accepted events<br/>(audit trail)"] --> M
  W["Work items and<br/>released plans"] --> M
  T["Rounds and results<br/>(Testing service)"] --> M
  M --> R["Requests: volume, time to reply and answer, pages"]
  M --> D["Delivery: days from accepted to released, by size"]
  M --> E["After the last release: problems on the pages it changed"]
  M --> C["Testing: outcomes by round, tests never run"]
```

**What people outside see.** Three pages anyone may read, signed in or not (`work/public_urls.py`, namespace `known`, in no
menu; linked from the foot of every page, Help and the getting-started guide), show only public items that are not declined
(`service.public_items`), in plain words (`service.progress`): Known problems (`/known-problems/`: the public problems, the
most severe first, each with its workaround), Upcoming changes (`/upcoming-changes/`: the public items by release, then the
public improvements with no release) and one item's page (`/work-items/<id>/`: its title, kind, pages, workaround and
status, never its story, evidence or tests). A release and "Planned for release" are shown only once the CPUC has approved
that release's plan (`service.scheduled`); until then a planned item reads "To be done, not yet scheduled".

```mermaid
flowchart LR
  P[Proposed] -->|public| C["Being considered"]
  A[In the backlog] -->|public| L["To be done, not yet scheduled"]
  PL[Planned, plan not approved] -->|public| L
  PA[Planned, plan approved] -->|public| S["Planned for release N, expected on a date"]
  D[Declined] --> N["Not listed; senders read the reason"]
  DN[Done] -->|public| R["Released in release N on a date; off the lists"]
```

A signed-in person says a public item affects them too (`Follow`, one per person and item, with the organization they act
for; `/work-items/<id>/follow`); the count is shown on the public page and is part of the item's evidence, and the names are
the CPUC's staff's to see. The sender of a request joined to an item reads where that work stands on the request's own page
(`{% request_progress %}`), with the item's title, link and workaround only when the item is public; a declined item shows
its reason. The form people report a problem on lists the public problems that name the page they came from
(`{% known_for %}`, `service.known_for`). When the CPUC approves a release plan, and when an item is declined, the senders
of its joined requests (by a link to their own request, naming no work item) and its followers (by the item's title) are
notified once each (`service._tell_people`). Audit events: `work.followed`, `work.unfollowed`.

## 15. Tests and CI

- `uv run pytest` on PostgreSQL (pytest-django; the transactional tests and triggers need PostgreSQL); tests that need the engine skip
  without it. `uv run pytest -m a11y` runs axe-core in Chromium on every page listed in `tests/a11y/pages.py`, in both color schemes
  and at 320 px; the header's menus, each opened on its own, are checked on one page for each kind of user.
- CI (`.github/workflows/ci.yml`) on every pull request, on main and weekly: ruff (lint and format), migrations match the models,
  Django's deployment checks on the production settings, the tests with the pinned engine (on four workers), axe (split across four
  parallel jobs, each taking every fourth check through `PYTEST_SHARD` in `tests/conftest.py`, reported together as the accessibility
  check; Playwright's Chromium cached between runs; its extra apt fonts are skipped when the Ubuntu mirrors cannot be reached, and a
  launch check fails the job if Chromium cannot start), the Docker image built with the pinned engine and scanned by grype, pip-audit over `uv.lock`, gitleaks over the whole
  history with the noreply-author check, and Terraform fmt and validate. CI's PostgreSQL runs without disk syncing (a throwaway
  database), and a new push to a pull request cancels that pull request's run still in progress (main and the weekly run are never
  canceled).
- Tests hold the documentation to the code: `test_dictionary.py` and `test_engine_docs.py` (the engine's catalog and documents),
  `test_us_spelling.py` (the docs too), `test_navigation.py` (every page in the header or listed), and `test_architecture_doc.py` (this
  file).

## 16. Keeping this document current

A pull request that changes the platform's structure, models, flows, roles and permissions, engine integration, background work,
caching or deployment updates this document and its diagrams in the same pull request (CLAUDE.md, and the checkbox in
`.github/pull_request_template.md`).

`tests/test_architecture_doc.py` fails when:

- an app in `INSTALLED_APPS` under `cedars.` is not named here;
- a model of those apps is not named here (section 4.4, and the ERDs where it has relationships worth drawing);
- a management command is not named here (section 12);
- an extension hook (`register_*` in the services, `register` in `core/queue.py`, `core/health.py`, `core/search.py` and `core/page_access.py`) is not
  named here (section 3.2);
- a Mermaid block does not start with a diagram type.

What the test cannot see, the author keeps true: a changed flow (a new state, a new check, a new step in pricing or publication), a new
role or permission, a new setting that changes behavior, a new process or schedule, a changed cache rule.

## 17. Each part in detail

Where each part lives, the build phase it belongs to and what of it is built, and the choices made in code that the sections above
summarize. A pull request that builds part of a service or module updates its subsection here.

### 17.1 Layout

| Path | What |
| --- | --- |
| `cedars/settings/` | `base` (shared), `dev`, `test`, `sandbox`, `prod`; everything machine-specific from environment variables |
| `cedars/core/` | The site shell (the list below the table) |
| `cedars/services/` | One app per shared service |
| `cedars/modules/` | One app per module |
| `tests/` | pytest-django; `tests/a11y/` drives Chromium with axe-core 4.10.2 |
| `engine/recet-commit` | The pinned ReCET engine commit (see `engine/README.md`) |
| `data/dictionary/` | Field catalogs exported from the pinned engine |
| `infra/terraform/` | The AWS stack per environment (sandbox, staging, production): written and validated in CI, applied only by the CPUC's cloud team (`infra/terraform/README.md`) |
| `scripts/` | One-off tools (the catalog export) |

`cedars/core/` holds:

- Base templates, the page-wide announcer, security headers, health check, the About page.
- Help (`help.py`: user guides under `templates/core/help/`, support and feedback from `CEDARS_SUPPORT_EMAIL` / `CEDARS_FEEDBACK_URL`, the
  guided tour's steps and `static/core/tour.js`).
- ReCET's own documents (`engine_docs.py`: `/calculations/engine-docs/` and `/calculations/engine-docs/<document>/`, public, under the
  Calculations menu; the old `/help/recet/` addresses redirect; the pinned engine's `recet/docs/*.md` copied unchanged into
  `data/recet_docs/` by `scripts/export_recet_docs.py` with a manifest of the engine version, commit and SHA-256s, rendered with ReCET's
  own Python-Markdown extensions so the anchors match; its Mermaid diagrams drawn as SVG by the export (the engine's own Mermaid in
  Chromium) and shown as images with their text; links between them stay here and other links go to GitHub at the pin;
  `tests/test_engine_docs.py` checks the copies are the pinned engine's).
- Help for each page (`page_help.py`, a (?) beside every page's heading, `{% page_help %}`, opens a guide to the page and a tour of it;
  the content is data in each app's `page_help.yaml`, keyed by template; `/help/pages/` lists every page's help and `/help/pages/<key>/`
  is the same help written out, for use without scripts; tests check every heading has its help and every tour step not marked optional
  finds its part of each page, and walk every page's tour as each kind of user: signed out, CPUC system administrator and approver, IOU,
  REN and CCA filers made with `manage.py demo_account`, an organization administrator, an analyst and a member of no organization,
  measuring what each step shows (its spotlight, one box laid over the page that outlines the part and dims the rest, covers the part, a
  heading's with what it heads, in the window below the sticky header and clear of the tour dialog); a step whose part is folded in a
  closed disclosure opens it while it is shown; a page's tour does not point at its own (?), which the front page's tour teaches once).
- `/` is the front page, `cedars.modules.data.front`.
- Site search (`search.py`, `/search/`): the box in the header's identity bar on every page (role=search, labeled "Search CEDARS") finds,
  in one server-rendered list, the header's pages (`search.PAGES`, listed only to the visitors the header shows them to; a test checks
  every header and footer link is there and every public one opens signed out), the user guides, each page's help and the FAQ, glossary
  terms (read from the glossary template) and PA codes, programs (the catalog's search), data dictionary fields (the dictionary's search,
  retired fields left out) and documents (the library's search, so unpublished ones only for those who may read them).
- Nothing is indexed, each part shows its best `PER_PART` matches and links to its own page's search for the rest.

### 17.2 Shared services

| Service | App | Phase |
| --- | --- | --- |
| [Identity and access (organizations, memberships, grants, recertification)](#1721-identity-and-access) | `cedars.services.accounts` | 1 |
| [Audit and change log](#1722-audit-and-change-log) | `cedars.services.audit` | 1 |
| [Program registry (programs, effective-dated versions, allocation versions, filing cycles, periods)](#1723-program-registry) | `cedars.services.registry` | 1 |
| [Dictionary and templates](#1724-dictionary-and-templates) | `cedars.services.dictionary` | 1 |
| [Validation rule library](#1725-validation-rule-library) | `cedars.services.rules` | 1 |
| [Filing specifications](#1726-filing-specifications) | `cedars.services.specifications` | 1 |
| [Submissions and workflow](#1727-submissions-and-workflow) | `cedars.services.submissions` | 1 |
| [Notifications](#1728-notifications) | `cedars.services.notifications` | 1 |
| [Release notes and limits](#1729-release-notes-and-limits) | `cedars.services.releases` | 1 |
| [Reference data (pack registry)](#17210-reference-data-pack-registry) | `cedars.services.refdata` | 1 |
| [Retention](#17211-retention) | `cedars.services.retention` | 1 |
| [PII vault](#17212-pii-vault) | `cedars.services.vault` | 4 |
| [Legacy CEDARS years (phase 7)](#17213-legacy-cedars-years-phase-7) | `cedars.services.legacy` | 7 |
| [Publication snapshots](#17214-publication-snapshots) | `cedars.services.snapshots` | 3 |
| [Feedback](#17215-feedback) | `cedars.services.feedback` | 1 |
| [Work items](#17216-work-items) | `cedars.services.work` | 1 |
| [Testing](#17217-testing) | `cedars.services.testing` | 1 |
| [Sandbox refresh](#17218-sandbox-refresh) | `cedars.services.sandbox` | 1 |
| [Document accessibility](#17219-document-accessibility) | `cedars.services.accessibility` | 1 |

#### 17.2.1 Identity and access

`cedars.services.accounts`, phase 1.

- Built: rules (`service.py`), sign-in with MFA for everyone and OIDC federation (django-allauth), session assurance, recertification job,
  API tokens (`tokens.py`, `api_auth.TokenAuthentication`).
- Each program administrator typed IOU, REN or CCA (CEDARS' codes typed on creation from `KNOWN_PA_TYPES`, others by a system
  administrator on the organization page, audited), which the Data module's `pa_type` dimension reads so dashboards and record downloads
  select a whole group of PAs, or view by PA type.
- `pa_picker` builds the one PA filter those pages and the Programs catalog share (`core/_pa_picker.html`: All PAs > IOUs / RENs / CCAs >
  their PAs, statewide programs beside it, tri-state boxes with a script, plain ones without).
- Organization codes with their history (`OrganisationCode`, migration 0004): a rename keeps the organization's identity and closes its
  old code on a date (EBCE until 2023, AVA from 2024, from CEDARS' changelog, applied by the migration and kept in `KNOWN_RENAMES`), a
  code stays with one organization for good (PostgreSQL exclusion constraints), a former code can be recorded, and the same party added
  twice is merged (`successor`: the old organization keeps its own records and counts under the new).
- Data keeps codes as filed.
- `code_map` / `by_code` read any code as its party's current one, so the dashboards' PA dimension, PA filters, goal counting rules, the
  Spending view, record downloads (`CountedPA` beside the filed `CreditedPA`), legacy loads (`organisation_for_filed_code`), load-shape
  leads and old page links all count a former code under the PA.
- Rename, former code and merge are a CPUC system administrator's, with a reason, on the organization page, each audited.

#### 17.2.2 Audit and change log

`cedars.services.audit`, phase 1.

- Built: append-only in the database (migration 0002).
- Log page in Administration.
- Sign-ins, sign-outs and failed sign-ins audited; page views of signed-in accounts where `CEDARS_PAGE_VIEWS` is on (migration 0004,
  which seeds retention class `page_view`, 90 days); Sign-ins and page views page in Administration.

#### 17.2.3 Program registry

`cedars.services.registry`, phase 1.

- Built:
  - Programs with effective-dated versions (no overlaps, enforced in PostgreSQL), filing cycles, reporting periods.
  - Statewide allocation versions (import from a blank template with no weighted columns (PercentElectric required; electric and gas
    factors at most 4 decimal places, each fuel adding up to exactly 1.0000, a one-fuel program's other fuel equal to it (copied when
    blank), else the file is refused; weighted factors computed at 4 decimal places adding up to exactly 1.0000, the PA closest to
    rounding the other way moving first, `registry.weighted_factors`), check, confirm, ReCET CSV export, most recent for a year; page
    `/allocations/` read by everyone signed in; the funding PAs manage them: permission `allocation.manage`, grantable only in an
    organization marked `manages_allocation` (PG&E, SCE, SoCalGas, SDG&E by default; the CPUC changes it on the organization page), loads
    drafts and confirms or discards them alone, each version records the organization it was loaded and confirmed for, the audit history
    is on its page, and the other managing organizations are notified on confirmation).
- `import_programs`, `import_allocation` commands.
- `catalog()` reads every program in two queries.
- Energy efficiency goal sets (`registry/goals.py`, each CPUC goals decision's cycle goals and annual targets per IOU, and optionally its
  counting rules for which PAs' claims count toward a territory, loaded from CSV as a draft, checked, and confirmed by a second CPUC
  system administrator; the newest confirmed set replaces earlier goals year by year and older sets stay for the record; `goals(kind, year)`, `counting_rules()`; pages `/admin/goals/`).
- Statewide programs as the source of truth (`follow_statewide`, `manage.py follow_statewide`): each PA's ID of a statewide program (its
  code in front of the statewide PrgID, `statewide_part_of` / `allocated_ids`) follows it (`Program.follows` / `follows_from`, migration
  0008): from that day its attributes are the statewide program's over the dates its own versions cover, written by the registry when the
  statewide program changes (`_start_version` / `_follow_from`; a dry run makes the changes and rolls them back), and nobody changes it
  otherwise (`can_edit`).
- The statewide program's record is filled once from its lead PA's ID, then its lead PA's administrators change it.
- A new ID of a followed program follows it from its first version.
- The statewide program and its IDs share their documents and evaluations on the program page (`family`, `program_records`).
- `register_document_filing` / `add_document` give every program page its Add a document link without Programs importing Documents.
- Programs added on the catalog's Add a program page (`create_program`, `can_add_program`, `prg_id_problem`: a PA's administrators for
  their PA, CPUC system administrators for any PA and statewide programs; a PrgID starts with the PA's code and is never reused), a
  version's values corrected in place with its dates kept (`correct_version`, `corrected_at` / `corrected_by`, migration 0009; by CPUC
  system administrators and programs approvers, or requested by the program's administrators through a change request that `corrects` it;
  a statewide correction reaches the IDs that follow), and the delivery flags changed on the change form.
- A program's status, segment, primary sector, implementer and category values are value lists kept on the dictionary's Value lists pages
  (`field_guide.VALUE_LISTS`, registered with `value_lists.register_list`; the program fields guide's values are their first version).

#### 17.2.4 Dictionary and templates

`cedars.services.dictionary`, phase 1.

- Built: catalog versions loaded from ReCET's export (`scripts/export_recet_dictionary.py`, `data/dictionary/`) plus the platform's own
  records (`dictionary/platform.py`, added by `load_dictionary` unless `--engine-only`: every column of the 91 tables in `platform.TABLES`
  as kind "record", named `<app>.<Model>.<column>`, its type, length and allowed values (choices) from the model, its definition from
  `dictionary/data/platform_fields.yaml`, the help text, the program fields guide or a rule for a common column, its audience from the
  table's, restricted for a column naming a person; every other model is in `NOT_DESCRIBED` with why, and a test fails on a new model in
  neither or a column with no definition; the field page shows the table and its allowed values, the index filters by platform table),
  the filing specifications' own fields as kind "filed" (`dictionary/filed.py`), "same as" links from a record column to the engine or
  filed field it stores (`Field.same_as`, a test fails on a name the catalog lacks),
  aliases (CET names) and header mapping, CSV / Excel templates and JSON schemas per module table, public dictionary pages and downloads.
- Claims, budget and monthly tables join the catalog with their modules.
- Value lists (code sets) kept by CPUC system administrators without a code change (`dictionary/value_lists.py`, `/dictionary/lists/`):
  each list the engine ships is versioned here, a draft copied from the newest version (the shipped list for the first), changed code by
  code or from a CSV (add, describe, retire with the last claim year accepted, reinstate; a code from an earlier version is never deleted,
  a draft drops only codes it added) and published with its effective date and reason.
- Published versions and their codes never change (database triggers, migration 0002).
- Every change is an audit event.
- The version in force is handed to the engine before the rules check a file or Edit inputs offers dropdowns
  (`value_lists.apply_to_engine` over `recet.editor.set_value_list_changes`; an engine code the version lacks is not accepted).
- The ReCET worker's own filing checks still read the engine's shipped lists.
- The PA list follows the organizations: a program administrator's change drafts the list (`value_lists.follow_organisations`, called
  from `accounts.service`), and the list's page shows any difference with a button to draft it.
- Fields are retired, never dropped (`dictionary/changes.py`): a CPUC system administrator retires a field from a date (today or later)
  after a usage, audience and regulatory review, which makes a new catalog version (a copy of the current one, `based_on`, labeled
  "<label> rev N") with the field's `state` retired, `retired_from`, reason and the three reviews (database check: a retired field has a
  date).
- Reinstating makes another.
- Both audited (`dictionary.field_retired` / `.field_reinstated`).
- A field a published, in-force entry of the register of CPUC-mandated changes links to is refused until that entry is superseded or
  withdrawn.
- A retired field stays in the catalog and resolves, leaves `table_fields` (templates, schemas, `map_headers`' wanted columns, where it is
  reported as `retired` and ignored) from its date, and a later `load_catalog` keeps the retirement and carries forward a retired field
  the export leaves out.
- The specification change log (`/dictionary/changes/`, `/dictionary/changes/<id>/`, `/dictionary/changes.csv`, public): each catalog
  version against the one before it, field by field (added, retired with its reason, reinstated, changed attribute by attribute with other
  names and uses, dropped), beside every published value-list and rule-set version.
- Each field's page has its history.
- The dictionary lists retired fields on request (`?state=retired` / `all`).

#### 17.2.5 Validation rule library

`cedars.services.rules`, phase 1.

- Built: rule sets as data (CEDARS' claims and budget-filing rules imported from the pinned engine, 212 / 218 rules: the engine leaves out CEDARS' rules about ProgramCost.ClaimYearQuarter, a field it does not take), published versions
  never change, the version in force by date (what a specification version without a rule set of its own takes), suggested fixes, set
  comparison, the engine's runner (`recet.filing_rules.check_frame`) over the stored rules, findings in one format.
- The pre-upload checker (`rules/precheck.py`): each filing module registers the rule-set step its own validation runs (Claims: the table
  read as its upload reads it, the claim year as the filing year; Budgets: year by year), and the page `/rules/check/`, the API
  `POST /api/v1/rules/check` (file, module, table, optionally a published rule set's id, or the draft rule set of a specification version
  proposed for comment (`precheck.proposed_version`), and the filing year; JSON or CSV findings; a session or a token with the module's
  scope; nothing kept) and the `check_file` command run that step, so a table gets the same findings there as on upload, against the
  version in force or any other published one.
- The published rule sets as data (`GET /api/v1/rules/sets`, `sets/<id>`, and each rule set page's JSON download; signed in, as the rule
  library pages are since 2026-11-02, with drafts shown only to system administrators): every rule's test, the specification's columns,
  the value lists in force that its rules read, and how each kind of rule is checked, for systems that check files without sending them.
- Administrators change the rules without a code change: a new version of a published set is a draft copy with a later effective date and
  a reason, in which a CPUC system administrator adds rules (a test on a record with up to five conditions, or a field constraint: filled
  in, number, length, value list, range; a set named by a specification version may test any of its tables, and a condition may read the
  linked record of another of its tables by their keys, the program's registry record (`PROGRAM_FIELDS`) or who files (`FILER_FIELDS`),
  alone or in up to two groups joined by all or any; tests include contains, true or not, date comparisons with a date, a date field or
  the upload date, a date within a number of years of the upload and a code in effect on a date), changes a rule's test or wording, or
  takes a rule out, from `/rules/<set>/add/` and each rule's page.
- One finding per problem (`rules/repeats.py`): `rules.check` leaves out the findings that only repeat another on the same record, and
  says so in its notes (`repeats.NOTE`): a rule testing a field that already fails its own field constraint (a blank RUL_Yrs is "should
  not be empty", not that and the rules that fail on the blank), and the other half of a rule CEDARS states both ways (`repeats.pairs`:
  each condition of one is the other's test turned round; the half kept is the one with fewer conditions). A module's own check of the
  same thing keeps its finding and the rule set's is left out (`rules.without_module_repeats`; Budgets: its number, PrgID and duplicate
  checks). A finding is left out only beside one at least as severe, so which records are rejected never changes; the rule set itself
  is unchanged.
- A rule is run once on a blank record by the engine before it is saved, its ID is the engine's content hash of its test, and a changed
  test takes the new ID and records the one it `replaces`, which the set comparison lists as changed.
- Published sets and their rules never change (database triggers, migration 0002).
- Every change is an audit event with its reason.
- A filing's rules run as check jobs by the worker of the engine release its specification version names (`jobs.py`, `CheckJob`,
  migrations 0003 and 0004 with the `check_job` retention class; the filing workflow's "Rules run by the filing's engine release").

#### 17.2.6 Filing specifications

`cedars.services.specifications`, phase 1.

- Built so far: `Specification` (claims, budget and application filings, monthly reports; one per filing module) and its
  `SpecificationVersion`s, each with a name the CPUC gives it and no number, a status (draft, proposed, published, withdrawn, historic),
  the rule set it takes, the engine release and cost-test set that price it (blank: today's default release, and the set the filing set
  names or the one in force for the program year), its file format, a fingerprint of its content, and its `SpecTable`s (names, keys, how a
  later upload replaces records, vault tables, columns an upload is refused without), `SpecField`s (requirement, type from a fixed list,
  length, decimals, value list by name, default, example, other accepted names, definition), `CheckSetting`s (the built-in checks that
  apply, with the settings the CPUC may change) and `ExampleSet`s.
- Database triggers freeze every version that is not a draft (migration 0001).
- The starting version of each was generated from the filing modules' code as it stood before filings read their version (claims: CEDARS'
  2026 Claims specification plus the vault's two PII tables; budgets and monthly: their required columns and the engine's input tables in
  the shipped field catalog), each field's value list from the value-list rules of the rule set the pinned engine ships, and the built-in
  check lists, kept as JSON documents (`starting/<code>.json`, the same format `as_document` gives) and published by migration 0002 with
  the rule set in force.
- That code is gone, and the documents are what a database with no version reads.
- Every deadline already on the calendar was pinned to its module's starting version (submissions migration 0011; not a legacy year
  imported as published, nor the 13th-month report).
- A deadline put on the calendar is pinned to the current version (`for_new_deadline`).
- A legacy import clears the pin of a deadline nobody filed on the platform.
- A validated version records the version it was checked against.
- Filings read their version: they are checked against the rule set it names and priced with the engine release and cost-test set it names
  (blank: the default release, and the filing set's set or the one in force; tests/test_specification_filings.py), and take their tables,
  keys, fields and the columns an upload is refused without from it (`layout_for_filing`), and run the built-in checks it lists with the
  severities it gives (`apply_checks`: CEDARS' own processing always runs; an optional check only when the version lists it).
- The editor (`editor.py`, `editor_views.py`, `forms.py`):
  - Drafts copied from a published version with a draft copy of its rule set (or, for a version that names none, of the one of its
    code in force).
  - Fields and the rule set's field constraints kept in step on the tables the rules check field by field (`rule_differences`,
    `align_rules`; tests/test_specification_rules_in_step.py, which also pins where the starting versions and CEDARS' rules differ).
    A rule that still reads a field the draft removes (comparing it with another field, or in a condition) stops publishing until a
    person changes or removes it (`rules.reads_field`).
  - Settings (name, summary, engine release, cost-test set).
  - Fields added from the dictionary or new, changed, moved and removed, table names and guidance.
  - Locked fields (`locks`: keys, refused-without columns, the fields each module's code reads by `register_locked_fields`, and the
    installed engine's pricing inputs). ProgramCost.ClaimYearQuarter is not locked: a program cost's year is its PrgYear (the engine
    discounts from it and the claims module reads no quarter from ProgramCost), so a new version may remove the field.
  - What changes.
  - Which optional built-in checks run and their severity (`set_checks`).
  - Renaming a field with its rules and the data dictionary following (`rename_field`).
  - New value lists for new codes, published with the version and checked by the filing modules (`new_value_list`).
  - Sets of value lists kept as data, added to a draft in one step (`list_packs.py`, `add_value_list_pack`).
  - Example files generated from the fields and checked as a filing with a report of what needs a person (`examples.py`).
  - The impact test on the latest confirmed filings (`impact.py`).
  - Choosing a version when a filing set is set up and moving a set to a later version (`moving.py`).
  - Editing the draft in a workbook loaded back after a preview of every difference (`workbook.py`).
  - Export and import between environments (`transfer.py`).
  - Proposing a draft for comment with filers' comments and the CPUC's answers, a comment period that can be moved or ended,
    returning it to draft and publishing it as proposed (`propose`, `comments.py`, `SpecComment`, migration 0008).
  - Legacy CEDARS' download layouts as read-only historic versions linked from the imported years (`historic.py`, `legacy_layouts`,
    migration 0009).
  - Versions for correcting legacy CEDARS filings of recent years, each naming the CET replica that prices them, never offered for a new
    filing set (`legacy_corrections.py`, `legacy_first_year`, `legacy_last_year`, `calculation`, migration 0010).
  - The checks before publishing (`problems`).
  - Publishing with the release notes' notice or a reason, a release note and the draft rule set published the same day.
- `effective_on` decides when new filing sets take a version (migration 0003).
- An imported version keeps where it came from (`imported`, migration 0007).
- Public pages (the specifications and their versions, a version's tables, fields, rules in words and built-in checks, comparing two
  versions), downloads made from the version (upload and PII templates as a workbook or .zip, the fields-and-rules workbook with the value
  lists' codes and the changes, the specification document as an accessible tagged PDF/UA-1 file typeset by Typst (`printable.py`), JSON,
  a JSON Schema per table, example sets) and the API `/api/v1/specifications/` (published and withdrawn versions; `current` follows the
  newest published one).
- Proposed versions are shown to anyone signed in, drafts to CPUC system administrators.
- The filing pages link the version.

#### 17.2.7 Submissions and workflow

`cedars.services.submissions`, phase 1.

- Built:
  - One state machine for every module's filings (draft, validated, confirmed, published; a version is never edited once confirmed).
  - The filing calendar (deadlines per period or cycle; each deadline's page `/filings/calendar/<id>/`, public, shows its dates, notes and
    audit history, and there a CPUC system administrator changes its due date, opening date or notes with a reason (`change_deadline`:
    `deadline.moved` for a new due date, so reminders are sent again, else `deadline.changed`) and cancels any one filing, a set-up's or
    one added by hand, that no organization has started, or restores it (`retire_deadline` / `restore_deadline`, migration 0005; also from
    the set-up page's Filings in this set); canceled deadlines leave the calendar, reminders and new filings, the modules' pages mark them
    Canceled, and administrators list them with `?retired=1`; the Filing sets page (`/filings/calendar/sets/`) lists every set-up with an
    Edit link to its set-up page (`register_setup_link`); every change notifies the calendar's subscribers).
  - Confirm only on a finished run over the current rows (`record_calculation` + the rows' hash).
  - Publication through hooks modules register (`register_publisher`).
  - Un-confirm before the due date on the same version; after it, a reopen as version n+1 under the module's policy (approval, open, closed) decided by an approver or their delegate.
- The workflow settings page (`/filings/workflow-settings/`, system administrators, a reason each change, a release note offered when it
  tightens the rule) and the delegates page (`/filings/delegates/`: an approver names CPUC staff with read on the module as a delegate for
  a date range and can end it early; a system administrator can act for an approver).
- Calendar and reopen-request pages.
- Comments on filing versions (`comments.py`, migration 0004): the filing organization and CPUC staff discuss a filing on each Budgets,
  Claims and Monthly version page (`{% filing_comments v %}`), the whole submission's thread on every version, with files checked and
  stored as the document library's are (`cedars.core.files`: accepted types, `DOCUMENTS_MAX_FILE_MB`, the uploads area under the version),
  never public and never edited (a database trigger), at most `CEDARS_COMMENT_MAX_CHARS` characters and `CEDARS_UPLOAD_MAX_FILES` files.
- Posting and each file download are audit events on the version, and subscribers hear of a comment (`submission.commented`), while a
  filing organization's comment goes straight to the module's CPUC reviewers (holders of `<module>.approve` in the CPUC and today's
  delegates; `comments.tell_reviewers`, a direct message, one per user with a subscriber's by `notice_key`).
- My queue (`/queue/`, `cedars.core.queue`): the work waiting on the signed-in user, read live from providers each service or module
  registers (correction requests and program changes to decide, data steward and access decisions, versions priced and ready to confirm,
  fund shifts to cover or confirm, comments whose reply is the user's side's, documents to publish, responses to recommendations, unanswered
  questions).
- Records corrected in place (`corrections.py`, the architecture's "a cell corrected in place: that row re-validated"): on an open draft
  only (never a confirmed version), a submitter finds a record by key or any value (also the records filed before the version that a
  module offers, e.g. Claims' year so far: correcting one adds the corrected record to the version; a table whose rows for a claim are one
  set carries the set in whole), changes, adds or deletes it on a server-rendered form, or uploads a partial correction (only the changed
  and new records, a Delete table naming those to remove; a column left out keeps its values), previewed field by field before it is
  applied and applied only to the records it was previewed against (`state`), at most `CEDARS_CORRECTION_MAX_ROWS` records.
- Each record changed is an audit event `submission.record_corrected` (table, key, fields, before and after, how: record editor or the
  file's name and SHA-256), the version's file is rewritten as a new file set (`attach_files`, so its pricing is void) and the module
  re-checks only the changed records and those whose checks they affect (`Scope`: each old line's new line and the changed lines),
  carrying every other record's findings over.
- Each module registers an `Editor` (tables, keys, fields, rows, earlier rows, save), or for a module whose records are CSV tables kept
  whole with each version (Budgets, Monthly reports) a `FileTables` editor (its tables, keys, required and number columns, how it reads
  its files; the fields are the file's own columns, described from the data dictionary in force).
- Pages `/filings/versions/<id>/records/...`.
- Change letters and refile notices say how many records were corrected in place (`summary`).
- Queued checks (`queued.py`, `QueuedCheck`, migration 0012): an upload, Check again or PII upload over the `queued_check_records` or
  `queued_check_mb` limit is checked by a worker instead of in the request (`run_queued_checks`, or AWS Batch); the filing page shows its
  place in the queue, then what it found ([the filing workflow](#6-the-filing-workflow)).

#### 17.2.8 Notifications

`cedars.services.notifications`, phase 1.

- Built: subscriptions per event type (a filing published is offered per module: budget filings, monthly reports, claims; optionally per
  organization) fed from the audit trail after commit, so a rolled-back change notifies nobody.
- What a user follows: the PAs (every PA, the ones they choose, or none), which narrow every subscribed event about a PA (approvers' work
  is never narrowed), and programs by PrgID (settings page, or Follow on the program's page), whose followers hear whatever their PA
  choice of the events they keep ticked: a filing or its correction that includes the program, a fund shift moving its funds, a change to
  its record, a document about it.
- What an event concerns (its PAs, programs, a summary and the page to open) comes from hooks a module registers (`register_filing(module, describe)`, `register_concerns(object_type, describe)`), so the service never imports a module.
- Publications are public, events about filings in progress (un-confirmed, reopened, declined) go only to the organization's members and
  CPUC staff.
- A published correction (a refile) reaches every subscriber of its PA and every follower of a program it changed, with a summary of what
  changed and a link to its change letter.
- One message per user per event.
- Every notification on the user's page, email per subscription through Django's mail backend (SES SMTP in production) with failures kept
  on the notification.
- `notify(user, ...)` for modules (a run failed or was refused, or finished after more than the run notice limit, 60 seconds by default,
  counted from when it was queued; honoring the user's preference).
- Deadline reminders at the lead times each user chooses (`DeadlineReminder`: days before, 0 to 365, per module or every module, several
  per user; `send_deadline_reminders` daily sends the shortest lead time still ahead of each deadline once per due date, so a moved
  deadline is reminded of again; migration 0002 turned the old fixed 7-day and 1-day subscriptions into reminders).
- Notifications page, settings page and an unread count in the navigation.

#### 17.2.9 Release notes and limits

`cedars.services.releases`, phase 1.

- Built: release notes as data (`ReleaseNote` with its `Change`s: kind specification / rule / limit / system, the part of CEDARS, what
  changes, what to do, and for a limit change the limit and its new value).
- Drafted and published by CPUC system administrators (/releases/manage/), published only before the date they take effect and at least
  `CEDARS_RELEASE_NOTICE_DAYS` (14) days before unless a reason is given and shown.
- A published note never changes and is never deleted (database trigger), only withdrawn with a reason.
- `release.published` / `release.withdrawn` are notification events (any user may subscribe, Send me each release note on /releases/).
- Public pages /releases/ (coming, this release with the guides revised for it, in effect and withdrawn), a note's page,
  /releases/feed.xml (RSS).
- Every page announces notes taking effect within the notice period.
- The Limits page (/limits/, also ?format=json) lists each limit from the setting that enforces it (`releases/limits.py`: upload size
  `CEDARS_UPLOAD_MAX_MB` and files per upload `CEDARS_UPLOAD_MAX_FILES`, enforced in `core/uploads.py` for filings and calculation jobs on
  pages and API, and stated beside every upload field; document, load-shape and custom-profile sizes; run records; Edit inputs rows;
  download rows and jobs; API rates and token life) with the announced changes to it.
- User guides and the FAQ carry the release they were revised for (`core/revisions.py`, `core/help_revisions.json`;
  `manage.py help_revisions --update`, a test fails on a guide changed without it).
- The `releases.notes` health check flags a running release without notes, a limit change in effect that the setting does not match, and a
  guide not revised for a release that changed its part of CEDARS.
- The FAQ (`core/faq.yaml`, /help/faq/: search by words and topic without scripts, worked examples, limits filled in as they stand).
- The register of CPUC-mandated data and calculation changes (`releases/mandates.py`, `Mandate` and `MandateLink`, migration 0002; public
  `/mandates/`, `/mandates/<id>/`, `?format=csv`; CPUC system administrators `/mandates/manage/`): each entry names the decision or
  resolution, what it requires, what it changes (data, calculations or both), when it takes effect, its implementation status (not
  started, in progress, implemented with its date, superseded, withdrawn) and the published records that carry it (a rule set, catalog
  version, value list version, field, reference-data pack or release note, each checked to exist and be published when linked).
- A draft is seen only by administrators.
- A published entry is never deleted (database trigger; withdrawn instead), each later change and link needs a reason and is audited
  (`mandate.changed`, `mandate.link_added`, `mandate.link_removed`), and the entry's page shows that history without who made it.
- Only public CPUC information (a document link must be https on a ca.gov site).
- Published with the specification change log (linked both ways, and from the release notes).

#### 17.2.10 Reference data (pack registry)

`cedars.services.refdata`, phase 1.

- Built: eTRM's published permutations as a pack of their own (`etrm_permutations`, `refdata/etrm.py`: eTRM permutations downloads loaded
  with `manage.py load_etrm_permutations`, every row indexed by Measure Detail ID with the deemed values the platform reads, its offering
  keys as columns under one index for the input editor's narrowing lookup and a summary per measure package (`EtrmPackage`), and the field
  maps from eTRM's columns to the claims-template fields; a lookup on the pack's page) until the eTRM database replica carries them.
- Pack versions by kind (ACC electric / gas, impact profiles, eTRM, DEER, value lists, run parameters, engine releases) with a SHA-256
  manifest, a fingerprint (the manifest's SHA-256) and a storage URI.
- Registered as drafts (analysis runs only), published once the tie-outs their kind requires pass (`TieOutRequirement`, data; a difference
  over the stated precision fails).
- Published packs never change and are withdrawn, never deleted (database trigger).
- `in_force`, `usable(pack, purpose)`, `pin()` for runs and submissions.
- `register_pack` / `record_tie_out` commands.
- Pages to view, publish, withdraw.
- Cost-test definition sets are packs of their own (kind `cost_tests`, `refdata/cost_tests.py`, ReCET's COST_TESTS.md): one ReCET
  `definition.yaml` each, registered on the Cost-test sets page or with `manage.py register_cost_tests`, published once its `engine_check`
  tie-out passes (the engine loads it, and a set ReCET ships is byte for byte the engine's file; a file marked `draft: true` is never
  published), in force by program year (`cost_tests.for_year`: the newest published set whose first program year is not after the job's).
- Its page shows the set in words as the engine installed here writes it out (`cost_tests.in_words`: ReCET's `describe`, or what the
  engine says is wrong with it) and anyone signed in downloads its file (`/reference-data/<pack>/definition.yaml`, checked against the
  pack's SHA-256 on the way out).
- The set builder (`refdata/builder.py`, `CostTestBuild`; every signed-in user builds sets for their own analysis runs, only the CPUC's
  cost-test pack managers register them) keeps a set being built as its YAML mapping (in the set's own order: kept as JSON text, since
  jsonb reorders keys), started from a registered set, one of the user's own, a set the engine ships, an uploaded file (keys the format
  does not have set aside) or nothing, private or shared with the organization the user may start runs for.
- Its pages edit the header, pricings, the engine's streams (from ReCET 0.1.92's `engine_streams()` catalog: include, pricings, unit and
  definition only), input streams (their Measure columns and 2nd-baseline columns each chosen with the core two-list column picker, sent
  as `columns_picked` / `columns_2nd_picked`), aggregates and tests (added, changed, renamed with the shares that name them, ordered,
  removed), check every save with the engine's validator and file each message under its step, and Review shows the set in words, what
  changed since the set it was copied from (`builder.changes`), its file and Register (a draft pack, `cost_tests.register_set`).
- Every change is audited (`cost_test_build.*`).
- Registering a set records its `engine_check` tie-out at once with the engine installed in the web process (`cost_tests.engine_check`:
  its validator finds nothing and a set the engine ships is the engine's own file), and the pack page checks it again on request.
- A builder offers a set to the CPUC with a note (`builder.offer`; withdrawn with `withdraw_offer`): the cost-test pack managers see every
  offered set (Offered to the CPUC on the Cost-test sets page) and register it or decline it with a reason (`builder.decline`), and its
  builder is notified either way.
- New run's "Or one of my cost-test sets" prices an analysis run on one of the user's sets as its own file (`RunRequest.cost_test_build`,
  down the custom-set path; the run's context records the build).
- Every ReCET run is pinned to one (`calculations.service.cost_test_pack`): the set the request or the filing's setup names
  (`FilingSetup.cost_test_set`, `ClaimYear.cost_test_set`; published only), else the one in force for the job's first program year.
- A published set goes to the worker by its id (`settings.cost_test_set`), a draft (analysis runs only, never with filing checks or a
  filing purpose) as the file itself (`inputs.cost_tests`).
- The run's context and filing record carry the set's id, version and file SHA-256, and a receipt naming another file fails the run.
- A ReCET run is pinned to its ACC year's electric pack and the impact-profile library in force (`calculations.service.packs_for`:
  published, or for analysis runs a draft when none is; a filing refuses a draft): the files under the engine's reference-folder paths
  (`acc/<year>/`, `impact_profiles/`) become the job spec's `packs.files`, so the worker refuses a folder whose files differ, and `pin()`
  goes into the spec's context, the receipt and the input hash, and a filing's calculation keeps it (`calculation.packs`).
- `refdata/profiles.py` reads one profile's 8,760s back out of a library pack (its catalog's `profile_version` and `shape_id`, the hourly
  row group) and writes them as ReCET's supplied 8,760 file, for a true-up priced against its parent's pinned profile.
- Retail rates (`refdata/rates.py`, `rate_views.py`; Reference data, Retail rates, `/reference-data/rates/`): each utility (PG&E, SCE,
  SoCalGas, SDG&E) keeps one `RateSet` per ACC, its `RateSetVersion`s holding the four CET tables (electric and gas rates by schedule
  and year, the electric and gas sector-to-schedule mappings) as JSON rows with a SHA-256. People with `rates.manage` in the utility
  upload a draft (the set's workbook, CET's CSV exports in a zip or one table, read with the engine's `recet.overrides.load_rates`;
  a table left out is kept from the version in force); the upload's checks stop another utility's or ACC's rows, a fuel the utility
  does not sell (SCE gas, SoCalGas electric: the engine prices those bills on the other utility's rates), year gaps and mapped schedules
  without rates, and warn on large moves from the version in force. `rates.publish` publishes it, from that day or a later
  `in_force_from`; CPUC system administrators withdraw one with a reason. Drafts are seen only by the utility's members. Version 1 of
  each set is the engine's own rates for that ACC (`load_engine_rates`; the 2026 ACC's are CET Version 2028's, published with it).
  Every upload, publication, discard and withdrawal is an audit event (`rates.*`). `rates.for_run` / `run_file` / `pin` give a run the
  versions in force (or the utility's own newest draft for its analysis runs) as the engine's `rates_file`; an ACC with no published
  version uses the engine's built-in rates. `calculations.service.run_rates` sends them as the run's `rates` input (`rates.xlsx`,
  pinned by SHA-256) for ReCET's own calculation on ReCET 0.1.114 or later (a CET replica prices on its release's tables), records
  `rates.pin` in the spec's context (`Run.retail_rates`, shown on the run page and kept with a filing's calculation), and takes the
  starter's draft only with `rates_draft` (New run's Advanced "Price bills on my utility's draft retail rates", offered to the
  utility's rate keepers while it has a draft; the API's `rates_draft`), never with filing checks or a filing.

#### 17.2.11 Retention

`cedars.services.retention`, phase 1.

- Built: a period per record class (the design's default periods seeded, each changed on the Retention page with a reason), legal holds on
  one record or a whole class, the daily `purge_expired` job (dry run, one audit event per class, a purge log).
- Notifications and idle unconfirmed filing drafts register their deletion step, Calculations adds scratch runs.

#### 17.2.12 PII vault

`cedars.services.vault`, phase 4.

- Built: PII_Contact and PII_Site (CEDARS' PII data rules; their fields, types and lengths the vault tables of the claims filing's
  specification version) in their own database, the `vault` alias from `VAULT_DATABASE_URL` (its own RDS instance and KMS key in
  Terraform; `VaultRouter` keeps every other table off it and it off the core database; tests use `<name>_vault`; the sandbox has none and
  refuses PII).
- A file is attached to a submission version and checked at once (`PII-*`: key filled in, PA prefix, once, named by the claim's
  ContactClaim / Site / Claim / ClaimSite records, lengths, digits-only phones, an @ in emails, an electric or gas account per site).
- Only a file with no findings is stored, superseding the version's earlier one (its rows deleted), a rejected one keeps its findings
  only.
- Uploading needs claims.pii in the organization, reading it there or in the CPUC organization (a data steward approves every grant; the
  federated-session policy applies).
- Uploads, rejections and every download are audited with counts, keys and the reason, never values.
- No other part of the platform reads its tables.

#### 17.2.13 Legacy CEDARS years (phase 7)

`cedars.services.legacy`, phase 7.

- Built: the crosswalk from the public record-level downloads' labels to canonical names (`dictionary/legacy.py`,
  `dictionary/data/legacy_crosswalk.csv` and `legacy_layouts.json`: all six published layouts, 1,083 columns, each mapped to a Measure,
  Claim, Participant, program (Prg_) or output field, or kept as `Legacy_*`; none dropped; listed in the dictionary's crosswalk download).
- Imported versions in the submissions service (`origin` "imported", always published, `submissions.import_version`; every change,
  pricing, un-confirm, reopen and correction path refuses a submission that holds only imported versions).
- Legacy corrections: a request (`ReopenRequest.legacy`, migration submissions 0013) a CPUC approver decides, starting a version filed
  on the platform from the imported files on the year's correction version (`request_legacy_correction`, `register_legacy_corrections`).
  Claims registers it: a claim year's correction compiles over the imported records and program costs
  (`claims/legacy_corrections.py`) and is priced whole on the year's CET replica; the imported records are priced once on the same
  replica and compared with what legacy CEDARS published (`LegacyReproduction`, migration claims 0006). Budget filings register it too
  (`budgets/legacy_corrections.py`: the draft's job rebuilt from the imported records, priced on the claims replica of the filing's
  first program year; migration specifications 0011); their import is not yet reproduced on the replica.
- `manage.py stage_legacy_sources MANIFEST FOLDER` (each download checked against the manifest's size and SHA-256 and the published
  layouts, copied to the uploads area under `legacy/cedars/`, re-runs skip what is staged; `LegacySource`).
- `legacy.record_import` (a loaded year becomes a published imported version and a `LegacyImport` with its sources, counts and
  reconciliation; refused while a hard check fails).
- Budget filings load built: `manage.py load_legacy_filings [--filing KEY] [--pa CODE]` (`modules/budgets/legacy.py`) loads each staged
  filing (the 2017-2023 ABALs, the 2024-2027 application, the 2024-2025 true-up, the archived 2026-2027 TUAL, the 2026-2027 mid-cycle, the
  2028-2031 application's archived snapshot then its current files) as one imported version per PA under a Budgets deadline with the
  filing's ACC.
- Each version keeps the records as Measure / Outputs / Programs parquet, budget lines (the ten weighted cost fields summed by program and
  year) and CEDARS' CET outputs as results (run `legacy-cedars`, not re-priced).
- The registry gains the program years it lacked (`registry.add_history`, the registry's own versions kept).
- Hard checks (rows against the per-PA file, numbers readable, rows written, additive outputs exact, weighted costs = Weighted Program
  Cost) refuse a PA.
- Soft checks (benefits = ratio x cost, budget lines = Budget) and ratios without a cost are recorded in the reconciliation.
- Claims load built: `manage.py load_legacy_claims [--year YEAR] [--pa CODE]` (`modules/claims/legacy.py`) streams each staged claim year
  (2016-2026) and splits it by PA (`legacy.tables`), then loads each PA as one imported version on the year's annual (final) claim (the
  Q1-Q4 deadlines stay empty; ClaimYearQuarter is kept on every record; the ClaimYear takes the claims ACC from the engine's table): the
  records as Measure / Claim / Outputs / Programs (and, 2026, Participant) parquet, a claim record per claim (a repeated ClaimID gets #2,
  #3), program lines and CEDARS' CET outputs as results (run `legacy-cedars`).
- From 2023 the statewide unallocated claims (PA SW) load as the SW version, outside every total (`year_totals` gives none; the totals
  come from the PA files, which hold the statewide claims allocated).
- Pages built: Claims and Budgets list legacy years and filings as "Imported from legacy CEDARS".
- An imported version's page names its source download at CEDARS, links the historic specification version of its layout and shows its
  reconciliation (`legacy/_imported.html`, from `legacy.imported`), lists its loaded tables and report for download, marks the statewide
  version as outside every total, and offers no un-confirm, reopen or correction.
- Dashboard snapshots built (`legacy/snapshot.py`): each import but the statewide unallocated claims gets one measure-level file joined
  from its stored Measure / Outputs / Programs tables (TRCBen, PACBen, RIMBen where the layout lacks them as the loads build them,
  `legacy.tables.benefits`: TRCBen = ElecBen + GasBen + OtherBen, PACBen = RIMBen = ElecBen + GasBen (on a filed PAC Benefits column,
  claims from 2023, which already holds Other Benefits: TRCBen = RIMBen = PACBen), ratio x cost only for a record with no benefit values,
  since CEDARS' published ratios are the benefit columns over the costs and the files' ratios are rounded; TotalExpenditures =
  WeightedProgramCost + the four incentive outputs and RebatesandIncents = those outputs where the file lacks them), frozen as its
  snapshot with one release per load.
- `manage.py snapshot_legacy` gives imports loaded earlier theirs (`--replace` builds them all again).
- Years loaded when the missing benefits were ratio x cost are corrected by `load_legacy_claims --rebuild-benefits` and
  `load_legacy_filings --rebuild-benefits` (results rebuilt from the stored Outputs table, audited).
- Level 3 of the reconciliation (the published dashboard totals) is checked by `manage.py dashboard_parity` (`data/parity.py`) on an
  instance with the years loaded.
- The totals are not in this repository.
- Not done: the pages.

#### 17.2.14 Publication snapshots

`cedars.services.snapshots`, phase 3.

- Built: a published, priced version's measure-level results frozen in the snapshots area (`Snapshot`: dataset claims / forecast /
  monthly, organization, year, run, SHA-256, rows), copied once the confirming transaction commits (a submissions listener,
  `register_listener`).
- Numbered, never-changed `Release`s of the snapshots in force per dataset (every filing for forecast; for claims and monthly the latest
  year-to-date period per PA and year, so quarters never add up twice), made only when that set changes.
- An un-confirmation before the due date deletes the snapshot and releases without it.
- `as_of` and `release_files` for the Data module.
- `snapshot_published` command repairs a failed copy.
- Imported legacy versions are snapshotted from a file their load builds (`publish(area=, key=, release=False)`, then one `rebuild`).
- Every new snapshot is scanned for personal information before it can join a release (`snapshots/pii.py`, `PIIScan`): a hit holds it out
  of the releases (the filing's earlier version, or for claims and monthly the PA's previous period, stands), the filing's confirmers and
  the CPUC system administrators are told, and a system administrator releases it with a reason or scans it again after changing the
  settings (pages `/publication/`).

#### 17.2.15 Feedback

`cedars.services.feedback`, phase 1.

- Built: a "Feedback on this page" link in every page's footer (signed in or not) opens `/feedback/?from=<page>`.
- A message is kept with the page it came from, the sender and the organization they act for (none when signed out: only a keyed hash of
  the address, to limit how often one sends), audited (`feedback.received`), and every CPUC system administrator is told (Notifications
  page, and email unless they turned direct emails off), as is the team inbox `CEDARS_FEEDBACK_EMAIL` when set.
- The message is a request with a kind and a conversation: administrators answer it, ask its sender a question, keep a note, close it with
  a note and reopen it with a reason at `/admin/feedback/`, and a signed-in sender follows it on My requests, replies and says it is
  settled.
- The support desk (`support.answer`) works on requests beside the system administrators, a sender's organization's administrators read
  its questions, problems and accessibility barriers unless kept private, and accessibility barriers and security concerns are urgent, a
  security concern for system administrators only ([Requests](#142-requests)).
- The form shows the page's help and, before a question is sent, the parts of Help that match it.
- Screenshot feedback: a button at the bottom right of every page takes a picture of what the window shows in the browser and opens the
  form with it, to mark up (box, arrow, highlight, hidden area, freehand line, text; by pointer or keyboard) and send; or an image file.
  Kept with the request (`Screenshot`), and the log of requests is read by every member of the CPUC ([Requests](#142-requests)).
- Limits `CEDARS_FEEDBACK_MAX_CHARS`, `CEDARS_FEEDBACK_PER_HOUR` and `CEDARS_FEEDBACK_SCREENSHOT_MB` on the Limits page.
- Retention class `feedback` (730 days, closed messages only; a screenshot's file goes with its request).

#### 17.2.16 Work items

`cedars.services.work`, phase 1.

- Built (the record and the backlog): work items with a story, size, severity and workaround.
- Requests joined to an item as its evidence, from the request's page.
- The one ordered backlog (accept, move up, down or to a position).
- Declining an item and making one public proposed by a backlog manager (`work.manage`) and approved by the CPUC (`work.approve`).
- My queue for both acceptance tests on an item and the check that it is ready for a release.
- Release plans filled from the backlog, proposed by a backlog manager and approved by the CPUC ([Work items and the
  backlog](#143-work-items-and-the-backlog)).
- What people outside see is built too: Known problems, Upcoming changes and a public item's page, following a public item, where a
  request's work stands on the sender's page, known problems on the form people report from, and telling senders and followers when an
  item is planned in an approved release or declined.
- Built too: the pre-filled issue for the developers with its address kept on the item, items marked built, and the CPUC's go or no-go on
  a built release.
- Built too: acceptance tests joined to the test scripts by test ID, a round of testing opened for an approved release from its page, and
  each test's results shown with the release and beside the go or no-go.
- Built too: signed events from the developers' tracker (pull requests that name an item shown on it; an item marked built when its issue
  closes).
- Built too: the site posting an item's issue to the tracker itself, as a GitHub App, after the backlog manager has read it.
- And the measures page (requests, delivery, what came back after the last release, testing).

#### 17.2.17 Testing

`cedars.services.testing`, phase 1.

- Built (run and record): the test scripts loaded as versions (`load_test_scripts`), rounds of testing, scripts assigned to testers' own
  accounts and shown in My queue, the run page with one test at a time and a result saved per test, what the tester types kept as a draft,
  the test lead's results page and its Excel download, and the run link that keeps a run open while the site is signed in as a test
  account or signed out.
- On only where `CEDARS_TESTING` is set ([Testing on the site](#141-testing-on-the-site)).
- A failed or blocked result is sent to the requests inbox as a finding and follows its result.
- A round of testing is opened for a release from its plan's page, and the plan shows how its acceptance tests were answered ([Work items
  and the backlog](#143-work-items-and-the-backlog)).
- Not built yet: screenshots.

#### 17.2.18 Sandbox refresh

`cedars.services.sandbox`, phase 1.

- Built: `manage.py export_sandbox_bundle --to <folder or s3://...>` in production writes a bundle (manifest with each file's SHA-256, the
  rows, the snapshot files) of its published, non-PII data, as listed in `sandbox/bundle.py` SPECS: PA and other organizations with their
  codes, programs and versions, cycles, periods, confirmed allocation factors and goal sets, published and withdrawn reference packs
  (files read in place), dictionary versions, published value list versions and rule sets, published and withdrawn filing specification
  versions with their tables, fields, checks and examples, and the publication snapshots in force with their published filing versions
  (without uploaded files).
- Never a person (every "by" field blank), never the vault (the export runs in the jobs task, which has no vault URL; a test checks no
  spec names one).
- `manage.py refresh_sandbox --from <same>` (sandbox or a developer database only) matches each row by its natural key, adds what the
  sandbox lacks with its children in a savepoint, leaves what it has (bringing a few fields up to date: a version's end date, a pack's
  withdrawal), lists clashes with the sandbox's own records (a tester's filing for the same deadline, a draft under the same key) instead
  of overwriting them, records the rows it added (`CopiedRecord`, so the sandbox_data clean-up keeps copied filings) and the run
  (`Refresh`, audited `sandbox.refreshed`), then rebuilds the releases.
- Terraform schedules both (`sandbox_bundle_uri`, `sandbox_refresh_schedule`), off by default.

#### 17.2.19 Document accessibility

`cedars.services.accessibility`, phase 1.

- Built: every PDF and workbook stored as a document's file or attached to a comment on a document or a filing is checked as it is stored
  (`checks.py`: untagged or image-only PDFs, PDFs with no title or language; sheets with no marked header row, merged cells, pictures or
  charts with no alternative text, default sheet names; pure functions, no database), the check kept per file (`FileCheck`, audited), the
  uploader warned, the document page offers an accessible copy on request, and Administration, Document accessibility
  (`/admin/document-accessibility/`, system administrators) lists flagged files to mark reviewed with a note.
- Nothing is refused unless `CheckSettings.block` is on (settings page, reason, audited), for the findings it names.
- Legacy imports are never refused.
- Every generated workbook (budget appendix, record and dashboard downloads, upload templates) is written by `cedars/core/workbooks.py`:
  title, subject and language, named sheets, the rows as an Excel table with a marked header row, print titles, frozen header, no merges
  or pictures.
- The tests hold each to no findings.
- Conformance report: `docs/ACCESSIBILITY_CONFORMANCE.md`.

### 17.3 Modules

| Module | App | Phase |
| --- | --- | --- |
| [Programs](#1731-programs) | `cedars.modules.programs` | 2 |
| [Calculations (ReCET)](#1732-calculations-recet) | `cedars.modules.calculations` | 2 |
| [Impact profiles](#1733-impact-profiles) | `cedars.modules.impact_profiles` | 2 |
| [Budgets (filings, fund shifts)](#1734-budgets-filings-fund-shifts) | `cedars.modules.budgets` | 3 |
| [Claims](#1735-claims) | `cedars.modules.claims` | 4 |
| [Monthly reports](#1736-monthly-reports) | `cedars.modules.monthly` | 5 |
| [Data, dashboards, downloads](#1737-data-dashboards-downloads) | `cedars.modules.data` | 6 |
| [Documents & EM&V (replacing Reports & Documents, DEER Resources, the PDA and the PSR)](#1738-documents--emv) | `cedars.modules.documents` | 6 (any time after 1) |
| [Admin and configuration](#1739-admin-and-configuration) | `cedars.modules.administration` | 1-2 |

#### 17.3.1 Programs

`cedars.modules.programs`, phase 2.

- Built: catalog and program pages public, signed in or not (signed out, a page leaves out who entered each version and pending change
  requests; changes and requests need an account).
- Catalog (search by name or PrgID, PA, open or closed, segment, program year; an Other filters panel for any other attribute
  (`programs/filters.py`: status, sectors, category, implementer, contractor, direct install, financing, statewide and parent program,
  start and end year ranges, the CEDARS flags and exclusions), each a GET parameter so a filtered catalog is a link, applied filters shown
  as chips that each remove themselves; works without scripts; CSV download of the filtered list), program page (definition in force,
  versions with field-level changes, statewide allocation history, and every record about the program, each linked to its record: budget
  filing lines by version and program year with the priced TSB and TRC, fund shifts, claims by confirmation, monthly reports, evaluations
  and documents; one program year at a time with `?year=`, which carries to a filing's page. The modules supply the rows through
  `registry.register_program_records` / `program_records(program, user, year)`, each applying its own read rules: published filings,
  claims, reports and documents are shown signed out, unpublished versions and fund shifts only to their PA's readers and CPUC staff),
  effective-dated change form for the program's administrators and the CPUC.
- Change requests for locked attributes (the registry's dated `ProgramChangePolicy` names them, a CPUC programs approver or their delegate
  decides, approval starts the version; pages `/programs/requests/` and `/programs/locked/`).
- Program fields guide (`/programs/fields/`, public): every field's definition (the data dictionary's Prg_ field where it has one), how to
  fill it in and its valid values with how many programs carry each, from `registry/program_fields.yaml` (`registry.field_guide`; a value
  is retired from a date, never deleted).
- The change form shows each field's guidance under it and offers only the listed values for status, segment, primary sector, implementer
  and category (a program keeps a retired value it already has), and each label on the program page links to its entry).

#### 17.3.2 Calculations (ReCET)

`cedars.modules.calculations`, phase 2.

- Built:
  - Engine releases as data (CPUC page: release, calculations and their ACCs, each one closed line that opens to its ticks, the Batch
    job definition under Advanced, default, retire, return to service, retired releases folded away; demo-only removal by command). A release is named by its version number only and a new ReCET version is a release of its own, added with the
    default's calculations filled in and optionally retiring the old default in the same step, so each run keeps naming the release it
    ran on (`Run.engine_release`). Change edits a release's calculations, ACCs and job definition with a reason, never its number;
    the Calculations box takes the codes `recet` / `cet-25.1` or the names the table shows.
  - Run purposes as data (Reference data, Run purposes, `purposes.py`): CPUC system administrators add and change the standard runs
    (none to start: migration 0014 removes the five migration 0010 added, keeping one a run used, no longer offered, and one an
    administrator changed), each change to a
    purpose's settings a new `RunPurposeVersion` with a reason and an audit event. The API's `run_purpose` fills in what a call leaves out;
    a run records the version and the settings it changed, and its page says "Custom (from ...)" when it changed any. A purpose may
    name its filing (`RunPurpose.deadline`, a filing calendar entry, migration 0012): its engine release is pinned then (`purposes._pinned`).
    It never locks hard (a filing can be corrected and filed again): a change after the filing is due is a correction, explained, the
    version marked `after_due` and audited `run_purpose.corrected`, shown as one on the purpose page (migration 0013).
  - New run in two modes (Jake, 2026-12-12): Basic asks for the run purpose, the job file and a name; Advanced shows every setting,
    filled in from the purpose (`NewRunForm.purposes_json`, `static/calculations/new_run.js`), and "This run will use" (`NewRunForm.uses`)
    names the purpose or "Custom (from ...)" and what changed. Without scripts the switch is a submit button that shows the page again,
    and a purpose chosen is applied to every setting still as the page showed it (`purpose_shown`). The page always opens in Basic
    (Jake, 2026-12-14; `?mode=advanced` opens Advanced; the per-person `NewRunMode` was removed, migration 0015). New run opens on the person's last purpose, else the
    first claims purpose. The filing checks fit the purpose's kind (`forms.checks_for`: a claims or budget filing purpose its own
    rules or none, Custom and an analysis purpose any); the page's script lists only those and the form refuses the rest. Price what
    passes (under Advanced, the API and RunOptions) has the engine leave out the records with a format problem, listed in its
    left_out_records file, and price the rest; a setting an older release lacks is refused before the run is queued
    (`service.SETTING_SINCE`, `release_at_least`). Every run started on New run, from a draft or as a rerun, and through the job API is its starter's own (no
    "Run for"; the API's `personal` is accepted and ignored), and a new draft is its maker's own: an organization sees only what goes
    through the filing modules. Runs and drafts made for an organization before then keep their organization. The page (Jake,
    2026-12-12) opens with a short intro linking the engine's input formats, input fields and the runs guide; Templates, right below the
    job file, offers the job workbook and the job zip, each blank or as an example with made-up rows in every file
    (`input_templates.py`: the engine's own templates, `recet.templates.write_template(..., example=...)`, plus the platform's RunOptions
    and CETOutputs; one ACC, the newest ReCET offers); Start the run follows the basic settings, then "This run will use", then Advanced.
  - New run's settings simplified (Jake, 2026-12-13): Output files sits beside the job file (`JOB_FIELDS`), starting as the person's
    newest run's choice; Excel past `CALCULATIONS_EXCEL_MAX_MEASURES` (a listed limit) is written as CSV in zip files, switched by the
    page's script when the zip or workbook it reads is larger and again by `create_run`, which notes it on the run. The societal test
    and emissions are always on (no fields; the API's flags are accepted and ignored; a purpose no longer sets the societal test).
    Advanced is two fieldsets: `#method` (engine, ACC, First Year, market effects, cost-test set, statewide allocation, price
    what passes) and `#outputs` (ACC comparison, filing checks, output template, the two combined profiles, components last). Statewide allocation is one field (`statewide`: "" not allocated, `recent`, or an allocation version's id) and the
    cost-test set one grouped field (`cost_test`: "" the set in force, `job` the job zip's own CostTests.yaml, `pack:<id>`,
    `build:<id>`), split back into the run's settings by `NewRunForm._split_choices`. A job zip with its own CostTests.yaml has it
    chosen (`service.job_cost_tests`), which clears the filing checks; another set chosen over it leaves the file out
    (`RunRequest.use_job_cost_tests`) with a note. A filing purpose's page lists only published sets (`purposes_json["cost_tests"]`).
  - Combined profiles and retired settings (Jake, 2026-12-13; ReCET 0.1.115): `portfolio_8760` is "" / `kwh` / `costs` and the new
    `portfolio_gas_monthly` "" / `therms` / `costs` (forms `PROFILE_8760_CHOICES`, `PROFILE_GAS_CHOICES`; the API's `ProfileChoice`
    takes true for the first kind). `service._check` normalizes them (`PROFILE_KINDS`); before `PROFILES_SINCE` (0.1.115) the 8,760 is
    kWh only and sent as true, and the gas profile is refused (`SETTING_SINCE`); a replica takes neither. Priced for (`acc_purpose`),
    Exclude_From_CE in the summary (`apply_exclude_from_ce`) and the profile's years (`profile_years`) are `RETIRED_SETTINGS`: a call,
    RunOptions or rerun that sends them is accepted and they are dropped for one release (`IGNORED_OPTIONS` for RunOptions); a run
    purpose's older `acc_purpose` is kept with its version and not used. ReCET now flags every record whose own ACCVersion is not the
    run's ACC, and a filing's run is on the filing's ACC. Results' "Leave out Exclude_From_CE programs" (`results.excluded_programs`
    from the run's own `programs.csv` input, `without_excluded` over the group sums and the measure rows; IOU-prefixed statewide IDs
    included) applies to the tables, tiles, chart and CSV.
  - Run records (organization or own, settings, inputs by key and SHA-256, input hash, lane, job spec, progress, receipt). The job is a
    .zip of Measure.csv and ProgramCost.csv or ReCET's job workbook, told apart by its contents and handed to the worker as its `job_zip`
    or `workbook` input, a CET replica refusing a workbook's RunParameters, SWAllocation, GasProfilesMonthly and ElectricProfiles8760 sheets (their names before ReCET 0.1.111, GasProfiles and Profiles8760, still read: `jobfiles.SHEET_ALIASES`)
    (`jobfiles.py`). ReCET's optional input files (run parameters, 8,760 electric profiles, gas monthly profiles) come in the zip, as
    workbook sheets or (the job API only) uploaded on their own (`jobfiles.OPTIONAL`), each its own worker input, the zip handed on with
    only Measure.csv and ProgramCost.csv. New run takes every optional file in the zip (Jake, 2026-12-12; `jobfiles.EXTRA`): its own
    avoided costs (ReCET's `acc_electric` / `acc_gas` inputs, analysis runs only), a cost-test set file, CET outputs and RunOptions
    (Setting,Value rows by the job API's names, `service.RUN_OPTIONS`, also a workbook sheet), which New run and the API apply before
    the request is made (a setting changed on the page or sent by the call wins, then RunOptions, then the purpose) and the run notes.
    `service.create_run` takes the zip's CET outputs, cost-test set and avoided costs out first (`_zip_extras`). A name the zip does
    not take is refused with the nearest one it does (`jobfiles.suggestion`). On choosing a zip, New run's script lists its files as
    the platform will read them before anything is sent (`jobfiles.preview_names`, the zip's central directory read in the browser,
    RunOptions unzipped when the browser can), marking a name it does not take with the nearest one. A job's own program metadata and statewide factors are noted as not used, since the program registry and the
    allocation version are every run's; a replica takes none.
  - The job spec for ReCET's `recet worker run` (`jobspec.py`).
  - Local and AWS Batch dispatch (`dispatch.py`, `calculations_worker`, `calculations_sync`). A local worker records the release it runs
    and its lanes as a `Worker` heartbeat and takes only that release's runs, New run says when no live worker serves a release, and the
    `calculations.workers` health check fails for a release that is the default or has queued runs with no worker.
  - The fast lane, with AWS Batch (`CALCULATIONS_FAST_LANE`): a run or check job of up to the editable `fast_lane_records` limit is
    recorded with the local backend and taken by the always-on fast worker when one of its release is ready (`dispatch.backend_for`,
    a `Worker` naming the `fast` lane seen in the last 2 minutes); otherwise, and for larger work, it goes to Batch. The fast worker warms
    up on each ACC of the reference folder before it says it is ready; `calculations_sync` hands queued fast-lane work to Batch when no
    fast worker is ready (`service.hand_over`, `jobs.hand_over`) and fails work a stopped worker left running; the
    `calculations.fast_lane` health check says when no fast worker is ready.
  - The workers' shared reference folder (`reference_folder.py`, `CALCULATIONS_REFERENCE_FOLDER`): filled by `calculations_sync` from
    the registered packs with ReCET's `manifest.json`, mounted read-only by Batch jobs and the fast lane; the
    `calculations.reference_folder` health check reads what the last pass found.
  - Statewide allocation versions pinned per run, and the registry's programs for the program year in every run.
  - Queue position and estimates (`service.estimate_seconds`, from timing runs on the demo's Batch workers of 2026-12-14: a
    worker's start-up, about 20 s, then 740 s per million records, longer for ACC components and comparisons, shorter as Parquet;
    a Batch run's start counted as about 30 s; scaled by the median error over the last ten finished runs); New run / runs / run
    pages with downloads. The run page shows the engine's input check from
    preflight.json, unpriced measures and the ACC check first, and the run's log.txt, which the worker sends while it runs from ReCET
    0.1.90 and the page updates in place; every output file and every input download as one zip written as it is sent
    (`core/zipstream.py`).
  - Owner notices and scratch-run retention.
  - A finished filing run priced into its submission version, and a published filing's job priced again as an analysis run for a
    restatement (`restate_version`, registered with the submissions service; never linked to the version; an ACC per record pins each
    named ACC's pack too, `RunRequest.record_accs`).
- The output template page's two-list field picker (the core `field_picker.js` and `_field_picker.html` over the field catalog, also
  Results' and Compare's Choose columns, `template_views.picker_fields`: fields by kind and output group with search and definitions on
  the left, the template in file order with add, remove and reorder on the right, the Columns box kept in step; without scripts the box
  and tick boxes).
- New run's engine options (an ACC comparison, whose second ACC's pack is pinned too and whose Results get a tab per ACC and one for the
  engine's `comparison_summary` table; First Year, market effects, ACC components, the combined 8,760 electric and monthly gas profiles,
  and the "Which ACC applies" table from the engine's `recet.versions`).
- Job API, Results, Compare, templates, Edit inputs and parallel runs follow.
- Edit inputs offers and checks end uses from the impact-profile library pack in force (its catalog, as ReCET's editor does from its own
  library; `drafts.choices`), runs "Check with the engine" as a check-only run of the draft whose `preflight.json` cells are mapped back
  onto the draft's rows (`drafts.check_findings`, while the tables' hash is the one checked; `InputDraft.check_run`, migration 0006), and
  downloads a draft as an accessible job workbook (`drafts.workbook_bytes`).
- Rerun with different settings (`/calculations/new/?from=<run>`) fills New run from a run and uses its stored job file and optional
  inputs again unless others are uploaded (`service.reused_inputs`).
- An owner deletes their own ended run (`service.delete_run`, audited `calculation_run.deleted`; never an organization's, a filing's or a
  held run).
- The run page's tile help and the day retention deletes a run (`service.deletion_dates`: the scratch_run period from its end, kept with a
  filing or under a hold), each run's settings line, run time and input-check tag on the runs list, New run's table of what each cost-test
  set prices, upload progress (`new_run.js`, the plain post without scripts), a default name (the job file's and the ACC,
  `service.run_name`), Walk through a measure (`walkthrough.py`, `/calculations/runs/<id>/walkthrough/`): any measure of a finished run
  followed in ten steps from its inputs to its cost-test ratios in plain words, read from the kept measure-level table, run_settings.json
  and the run's cost-test set, each sum, product and ratio set beside the engine's output.
- On a CET replica's run the steps follow that release (its column names and discount rates, quarterly tables, CET's own tests) and a
  difference caused by a CET error the replica keeps is named as that error.
- Check jobs for the rules service (`dispatch.submit_check`, `check_one`, `run_check_local`, `BatchBackend.submit_check` and
  `sync_checks`; the local worker takes its release's check jobs before runs).
- And an analysis run's own cost-test set file (`RunRequest.cost_tests_file`: `inputs.cost_tests` with its SHA-256, the context's set
  marked custom; refused for a replica, a filing, filing checks or beside a named set).

#### 17.3.3 Impact profiles

`cedars.modules.impact_profiles`, phase 2.

- Built: nightly eTRM sync into a versioned snapshot with sync history and exclusions.
- A nightly sync that fails is tried again after each wait in `ETRM_SYNC_RETRY_MINUTES` (10 and 30 minutes) and, if its last attempt
  fails, every CPUC system administrator and `impact_profiles.admin` holder is alerted by notification and email (`etrm.nightly`,
  `alert_failure`) (against a fixture schema until we have database access).
- Load-shape upload with the four validation stages as rules LS-F/T/S/E.
- Generation with CEDARS' formula and ID formula, 2nd-baseline profiles, NR/NC mapping rows.
- Custom profiles (upload, replace, retire).
- DEER/TOU/legacy import (a consolidated ReCET library too).
- Identical profiles (only a 100% match, every zone's 8,760 and the calendar, `identical.py`, `ProfileVersion.content_sha256`) are one
  profile under several names: each name keeps its own versions, the profile page lists every name, an identical upload or generated
  profile is reported as another name of it.
- The library written in the engine's format (ReCET 0.1.87: one catalog row per name with `shape_id`, each stored profile's 8,760s written
  once), numbered and registered as a reference-data pack.
- Per-PA job queues.

#### 17.3.4 Budgets (filings, fund shifts)

`cedars.modules.budgets`, phase 3.

- Budget filings built: a CPUC system administrator sets up each cycle filing (business plan application, TUAL, MCAL: a `budgets` deadline
  on a filing cycle) with the ACC it is priced on and, optionally, its allocation version (`FilingSetup`).
- A PA uploads a .zip of Measure and ProgramCost or an Excel workbook, which gives the version's budget lines (each program and year: the
  ten ProgramCost fields CET adds up, plus its measures' rebates and incentives), the module's checks (years in the cycle, PrgIDs in the
  registry and the PA's own, numbers) and the budget filing rule set run year by year.
- Pricing goes through the submissions service to Calculations, and the run's group sums become the version's results by program, year and
  credited PA.
- Confirm publishes.
- Any two versions compare by program.
- Programs excluded from the budget or from C/E are filtered, never zeroed, with a reconciliation of every line.
- A confirmed version publishes its inputs, job spec and receipt, and generates the appendix workbook.
- Fund shifts built (`budgets/shifts.py`): a PA moves dollars between its own programs across the cycle's years, with no
  calculation run; a statewide program's budget is changed on the statewide PrgID, in a shift made by the lead PA of one of the statewide
  programs it changes and confirmed by the lead PA of each other one, and no line names a PA's own ID of a statewide program.
- A statewide change moves every funding PA's portion of that program by its weighted allocation factor (the standing filing's pinned
  allocation version, else the most recent), recorded on submission.
- Each PA's own lines must cover its portion exactly (add up to zero with no statewide change), and an unbalanced shift is rejected and
  stays a draft.
- Each other funding PA is notified with the amount it covers, covers it from its own programs and confirms; another statewide
  program's lead PA confirms even with nothing to cover; the shift takes effect with the last one. The pages follow the shift's steps and show every funder's amount to cover, covered and left.
- One in effect is undone by another shift, never withdrawn.
- Operating budget: the standing filing's lines plus the PA's part of the shifts in effect since it was confirmed (its own lines, and its
  portion on each statewide program's row), by program and year, page and CSV.
- Each program year stands on the latest filing whose lines hold it (`service.standing_by_year`: a TUAL or MCAL that re-files only some of
  the cycle's years leaves the others on the earlier filing, as legacy CEDARS' 2024-2025 TUAL and 2026-2027 MCAL do), and a shift counts
  for a year when it took effect after that year's filing was confirmed.
- Change letters: a corrected version's publication writes an append-only `ChangeLetter` (migration 0004) with each program whose budget
  or priced results changed, before and after, and the totals.
- Public change log at `/budgets/changes/`.
- Records corrected in place (`corrections.py`, a `FileTables` editor): a draft's Measure and ProgramCost records (keys CEInputID; PrgID +
  PrgYear), kept as the version's new job and checked again by `_store_and_check(scope=...)`: the module's checks on every record (they
  are file-wide and quick: years, PrgIDs, duplicates, program-year lines) and the budget filing rules only on the changed records and
  those with the same key, every other rule finding carried to its new line, a whole check when the rule set in force or a table's columns
  changed.
- A reopened version's inherited job is checked when its records are first opened (`ensure_checked`).
- The change letter has an "in_place" count.
- A fund shift that takes effect is announced to the followers of its PAs and programs (`shifts.notice`).

#### 17.3.5 Claims

`cedars.modules.claims`, phase 4.

- Claim years, uploads, checks, pricing and confirmation built: a CPUC system administrator sets up each claim year (`ClaimYear`: five
  `claims` deadlines on its quarters and the year, Q1 to Q4 and the annual (final) confirmation, and five statewide confirmations due
  before them (by default two weeks before a quarter's, a month before the annual claim; each must come first), in which each statewide
  program's lead PA (`Program.lead`, recorded on the program page by any PA's administrators while it has none, then only by the lead's,
  `registry.can_set_lead` / `set_lead`; `registry.filing_problem` refuses another PA's program or a statewide one by any PA but its lead,
  in claims and budgets) files its statewide claims, compiled on their own (`service.same_run`), priced with allocation, never in a PA's
  own claims (CLM-SW); each funding PA sees its share of the confirmed statewide claims before it files (`statewide_share`, page
  `/claims/years/<year>/statewide/` and CSV) and `year_totals` counts it, so the 13th-month report has it and the lead never counts the
  whole program; the Filings page shows a PA that leads nothing as having nothing to file (`submissions.register_filers`) and the
  snapshots keep a lead's statewide claims in a slot beside its own (`submissions.register_stream`); the ACC, default the year's claims
  ACC, and optionally its allocation version).
- A PA uploads a .zip or workbook of the claims template (CEDARS' 2026 Claims specification under the canonical field names, CET and
  CEDARS names accepted, plus the fuel-substitution infrastructure cost table; PII tables refuse the upload).
- Each upload is compiled over the year's earlier confirmations.
- Module checks `CLM-*` (columns, required fields, types, keys, ClaimIDs, quarters, programs in the registry and the PA's own, references
  between tables, NMEC, SEM, deemed, fuel substitution, payments, CCA/REN rules) and CEDARS' claims rule set on Measure and ProgramCost.
- Pricing the year to date through the submissions service.
- Results by program and credited PA beside what was filed.
- Confirm publishes the compiled non-PII inputs, the version's own upload, the job, spec and receipt.
- Un-confirm before the due date and reopen after, in quarter order.
- The year's confirmed totals for Monthly reports (`submissions.claims_totals`).
- Withdrawals (the template's Withdrawal table, `CLM-WD` checks, the records kept and marked, not priced or counted) and a public change
  letter for each correction (`ChangeLetter`, append-only; pages `/claims/changes/`).
- Links between claims (`ClaimRecord`, per version: NMEC chains with `CLM-CHAIN` checks across years; a population claim's sites in the
  ClaimSite table; SEM participants across phases; ProjectID as the project key; page `/claims/links/` and each version's links CSV).
- A NMEC true-up priced against its parent's profile (ReCET 0.1.89): the check names each true-up's parent profile in ReCET's
  `AC_Elec_Impact_Profile_Parent` columns, pinned to the version the parent's standing confirmed version was priced on (its run's
  impact-profile library, `calculation.packs`, read back with `refdata/profiles.py`) as "<profile> (v<N>)", and keeps those 8,760s as the
  job's supplied profile file (`parent_profiles.parquet`, Parquet so every impact reads back exactly; the run's `profiles_8760` input, and
  a restatement's), so the true-up is priced on them whatever the library holds then.
- A parent filed in the same claims is named as it is (same run, same library).
- The version page shows the incremental benefits by program and each true-up's pinned parent profile, the chain page each true-up's
  change in total system benefit (from the run's measure-level results).
- Reported only, never in the totals or ratios.
- Personal information through the PII vault (`cedars.services.vault`, a PII file uploaded on the period page with the claims it belongs
  to, checked against them, a reopened version using its predecessor's until it has its own, an audited download for PII readers).
- Deemed claims checked against eTRM by MeasDetailID (`CLM-ETRM`: the published eTRM permutations pack in force; blank Claim and Measure
  fields filled from it in the compiled tables, the stored upload unchanged; a filed value that differs rejects the record, except the NTG
  fields, which warn; eTRM's "Any" is the PA's to supply, never filled or compared; an unknown permutation of a loaded measure version
  rejects, an unloaded version warns, a permutation not in effect in the claim's quarter warns).
- The claims submissions API (`/api/v1/claims/`, `api.py`): reads first, claim years and their confirmations, a confirmation's versions
  for one organization, a version's check summary, totals, files, its run being priced and whether it is stale, its findings (the
  organization and CPUC readers only), its results by program (the version CSV's rows), its published files, change letters and NMEC
  chains.
- Then the period page's writes for the organization the call acts for, through the same service functions: upload a confirmation's claims
  (`periods/<id>/upload`, checked at once, 201), check again, price (202, refused when already priced or a run was started since the
  records changed unless `again`) and confirm (`versions/<id>/check`, `/price`, `/confirm`; only on the confirmation's latest version, so
  a client confirms what it reviewed; claims.submit, confirm needs claims.confirm; a refusal is 409 with the service's message, an
  unreadable file 400).
- A token needs the claims scope, reads its own organization's versions and every published one, and never reaches the PII vault (PII
  files, un-confirming and reopening stay on the period page).
- Restated results (`restatements.py`, `Restatement` / `RestatementLine`): a confirmed version's published job priced again as an analysis
  that never changes the filed record (pages `/claims/versions/<id>/restate`, `/claims/restatements/`), on a chosen release and ACC, with
  an optional ClaimID / ACC file that prices those claims on their own ACC through ReCET's ACCVersion column.
- When any record's ACC differs from the filed one a second "bridge" run prices the filed job on the filed ACC, so the change splits into
  the program and engine effect (bridge less filed: the release, today's program registry, the claim year's allocation version and
  cost-test set) and the ACC effect (restated less bridge), by program and in total, with a CSV.
- A restatement can be set beside the PA's confirmed claims of another year (on that year's ACC the difference is what the programs did).
- The runs go through `submissions.restate` and belong to the requester's organization (or are their own), like any run.
- Records corrected in place (`corrections.py`, the submissions service's corrections): a draft's own records (its upload) and the year so
  far (the confirmation it is compiled on; a claim filed earlier is withdrawn, never deleted), checked again by `check(scope=...)`: the
  module's checks on the changed records and those related to them (same key; the claim's other records and true-ups naming it; a
  ProgramCost record's measures; a Site's records), the claims rule set on the changed Measure and ProgramCost records only, every other
  finding carried to its new line, and a whole check instead when the rule set in force or a table's columns changed since.
- The change letter has an "in_place" count.

#### 17.3.6 Monthly reports

`cedars.modules.monthly`, phase 5.

- Built: a CPUC system administrator sets up a program year (`YearSetup`: twelve `monthly` deadlines on the year's months, each opening
  when its month ends and due on a set day of the next, and the ACC and allocation version the estimates are priced on).
- A PA uploads a .zip or workbook of Commitments (the separate commitments file, with CEDARS' committed columns as reported today) and the
  year-to-date BCA inputs (Measure, ProgramCost).
- Each program's spend is read from the BCA inputs as Budgets counts a budget (the ten ProgramCost cost fields plus NumUnits times the
  measures' four unit incentive fields; OnBillFinancing apart), and the month's spend is the change in the year-to-date spend since the
  previous confirmed month.
- Module checks `MON-*` (PA, programs, month, numbers, duplicates, BCA years up to the month's quarter; warnings for year-to-date spend
  below the previous confirmed month's and measures without program costs).
- The BCA inputs get BCA-level validation only, the engine's input check when priced through the submissions service, and their savings
  and TSB are shown as preliminary estimates.
- A report with no measures has nothing to price and confirms without a run.
- Un-confirm before the due date, reopen after.
- The report by program against the approved and operating budgets, with paid incentives (the measures' rebates and incentives, part of
  spend) and committed incentives (Commitments' YTDCommittedFunds, to be paid in the future) as separate figures that are never set
  against each other (no difference or ratio: they are not comparable), in the pages, CSVs, change letters and the program page and the
  year in one view with each month's spend and a flag where the year-to-date spend falls.
- CEDARS' monthly expenditure, MonthFundShifts and savings columns are named and not read.
- The 13th-month report is generated, never uploaded: each program's totals from the PA's confirmed claims through
  `submissions.claims_totals` (final once the annual claim is confirmed, provisional on the confirmed quarters before), against the
  operating budget, with December's confirmed report beside it and the programs whose claimed expenditures differ from December's
  year-to-date spend flagged.
- Change letters: a corrected report's publication writes an append-only `ChangeLetter` (migration 0003) with each program whose
  year-to-date spend, commitments or estimates changed, before and after.
- Public change log at `/monthly/changes/`.
- Records corrected in place (`corrections.py`, a `FileTables` editor): a draft's Commitments, Measure and ProgramCost records (keys
  PrgID; CEInputID; PrgID + PrgYear), kept as the report's new files and checked again whole (every MON check is file-wide: one row per
  program, spend against the previous month's).
- The change letter has an "in_place" count.

#### 17.3.7 Data, dashboards, downloads

`cedars.modules.data`, phase 6.

- Query layer built: `query.run` sums the metric catalog's fields by dimension (PA, segment, sector, implementer type, use category, year,
  program, measure, measure type, filing) over one release of the claims, forecast or monthly snapshots with DuckDB over Parquet
  (snapshots in S3 read from a local copy named by SHA-256, `DATA_CACHE`).
- Filters, year range and the default exclusions (Pension and Benefits, Energy Savings Assistance and codes and standards on every page;
  programs flagged Exclude_From_CE on the cost-effectiveness page) are GET parameters (`from_params`, `Query.query_string`), so a link
  reproduces a view.
- Forecast reads, for each PA and program year, the latest filing that holds that year (a true-up or mid-cycle filing covering some of its
  cycle's years stands for those, the rest keep the earlier filing; `pick_files`, `file_years`), or the filing asked for whole.
- An earlier release can be read by number.
- Metric catalog (`metrics.py`): each metric's canonical fields, unit, display scale and rounding.
- Ratios from summed benefits and costs, blank over a zero cost.
- `/data/metrics.csv`.
- Stamped downloads (`downloads.py`): CSV, XLSX, Parquet at `/data/download.<fmt>?<query>`, public, carrying the release, as-of time,
  snapshots, filters, exclusions and fields.
- Up to `DATA_DOWNLOAD_MAX_ROWS` rows.
- Record-level downloads (`records.py`): `/data/records/` filters the published measure-level records by dataset, filing, years, PA,
  program, measure and the other dashboard filters, leaves nothing out unless asked (each exclusion is a choice), shows the first hundred
  with the columns chosen, and downloads every matching record as one file for all PAs (CSV, XLSX, Parquet, streamed through DuckDB in
  batches, stamped with the release, as-of time, snapshots, the records each PA holds, filters, exclusions, columns and dictionary
  version).
- The column picker (the core two-list picker, in the file's order, sending the chosen columns as one comma field `cols` that the post
  reads as `col`; without scripts tick boxes by group) offers the release's columns under their canonical names in the data dictionary's
  groups and never a field the dictionary does not mark public.
- Column choices are short GET parameters (`columns` key / all / none, `colgroup`, `col`, `drop`; the form posts and redirects to the
  shortest), so every choice has a link.
- With no parameters the page opens on the current year.
- Up to `DATA_DOWNLOAD_MAX_ROWS` records are made in the request.
- Larger ones are background downloads (`jobs.py`, model `DownloadJob`): a signed-in person asks for one on the records page (CSV,
  Parquet, or XLSX up to a worksheet's rows; at most `DATA_DOWNLOAD_JOBS_PER_USER` waiting), pinned to the release they saw.
- `manage.py run_data_downloads` makes it (workers share the queue with SKIP LOCKED; an always-on ECS service in
  `infra/terraform/modules/platform/jobs.tf`; in the request with `DATA_DOWNLOAD_INLINE_JOBS`, on by default in development) into the
  results storage area under `downloads/<id>/` with its size and SHA-256, and the notification service tells the person (page and email)
  when it is ready or failed.
- `/data/downloads/` lists a person's own, each with a status page and its file (a pre-signed URL on S3).
- Audited (`data_download.requested`, `.made`, `.failed`).
- Retention class `data_download`, 7 days from the file being made.
- Dashboard framework built (`dashboard.py`): each page is one server-rendered GET form (series forecast / claimed, filing, years
  defaulting to the current cycle, or to the newest cycle the forecast release holds when the current one has no filing yet, view by,
  metric, gross or net, first year or lifecycle, each exclusion, filters whose values come from the registry), runs one query per series
  and shows them side by side (claimed less forecast, and % of forecast over the years both series have data for, stated when they
  differ), an SVG bar chart with no script (forecast hatched, claims solid, so they differ by pattern as well as color) above the table
  that is its text alternative.
- With scripts (`static/data/dashboard.js`) each chart is one tab stop whose rows the arrow keys move through, and the row under the
  pointer or with the focus shows its values (the same text a screen reader reads; Escape hides them), and each chart and each table fold
  away (native `<details>`), remembered in the browser for its own page.
- The controls sit folded under Change view below a one-line summary of the view (years, series, metric, grouping, basis, the forecast's
  filing, what is left out), open only when the view could not be shown.
- Each page opens with one sentence saying what its first section shows (`takeaway.py`: the claimed total, the share of the forecast, how
  many rows reached it and which is lowest; the goals and budget pages their own), later sections under their headings.
- The tiles show their units and a line saying what each number is.
- Each chart row prints its values short (`takeaway.compact`, `dashboard.label_values`) and the share claimed beside its bars.
- "What is ...?" explains the metric in plain words above its catalog definition, and pages showing claims say they are as filed, before
  evaluation, drill links one level down (PA > sector > program > measure), the applied filters with a link that removes each, and each
  series' download with the records behind its rows beside it (`records.behind`: the same query with every exclusion stated and the key
  columns, as files up to `DATA_DOWNLOAD_MAX_ROWS` records and a background download beyond, and a link to the records page to choose
  columns).
- Pages at `/data/<page>/`, public.
- Pages built: Overview.
- Goals (`goal_view.py`: each IOU territory's annual targets or cycle goals from the goal set in force against forecast and claimed, CCA
  and REN results counted by the set's counting rules and shares, TSB without codes and standards, the C&S metrics on C&S programs only, a
  goal marker on the chart, drill to the overview by the PAs counted).
- Total system benefit (by sector, by year, a share matrix of each PA's total by sector, and by program).
- Cost effectiveness (each test's ratio with or without admin, from summed benefits and costs, by sector, year and program; no % of
  forecast for a ratio).
- Energy savings (kWh, therms, kW, gross or net, first year or lifecycle).
- Environmental impact (CO2, NOx, PM10 in metric tons).
- Program detail (programs ranked, each linked to its program page and drilling to its measures by use category; the chart shows the first
  20).
- Measure detail (by use category and by measure, each measure linked to the records behind it for each series).
- The records page (`/data/records/`, `records.page`: the measure-level records a query keeps, 100 a page, with their total, which equals
  the row they came from).
- Budget and spending (`budget_view.py`, the operating budget from `registry.operating_budget` against the forecast budget, the
  monthly-reported year-to-date spending from `registry.reported_spend` (Monthly reports registers it; labeled preliminary) and claimed
  expenditure, by year with cumulative totals and the budget as the chart's marker, cost elements by sector, and by program).
- All nine pages built.
- Front page (`front.py`, `/`, redesigned 2026-11-11): what CEDARS is, then how the portfolio is doing from the published claims: five
  figures (total system benefit, electricity saved, peak demand avoided, gas saved, spending) for the chosen year, each with its change
  from the year before in words and a sparkline, and four server-drawn SVG charts of the chosen metric (by year with each year's change,
  the average and the current cycle shaded; against spending, each as a share of its first year; the largest PAs from the first published
  year to the chosen one; total system benefit per dollar spent), each with a table of its values and a link to the dashboard page that
  breaks it down.
- Every choice (metric, PA type, year) is a link or a GET form, years before a metric was published are said in words, never drawn as zero.
- `static/data/front.js` adds values on hover and from the keyboard (one tab stop per chart, arrow keys, announced through the page-wide
  live region).
- One query (every metric by year, PA type and PA, with the dashboards' default exclusions) is kept, reread after the response once older
  than `front.FRESH_SECONDS` and in the request only for a new claims release.
- `manage.py warm_front_page` reads it ahead.
- Then Help and the guided tour (a modal dialog, one step per part of the page, with steps for the parts only signed-in users and
  administrators see; `/help/tour/` without scripts).
- Saved views (`saved.py`, `saved_pages.py`, models `SavedView` and `RecordColumnDefault`): a signed-in person saves a dashboard page's or
  the records page's query string (its GET parameters, columns included, the release and page number dropped so it reruns on current data,
  checked by the page's own parser) under a name, from the Saved views part at the foot of each of those pages (or over one of their own
  views of the page).
- `/data/views/` lists their own, those shared with them and the published ones, and `/data/views/<id>/` opens one with its choices in
  words.
- The owner shares a view with named people (any active account, by email, told by notification; at most `DATA_SAVED_VIEW_SHARES`) and
  with the active members of one organization they belong to, renames it, asks the CPUC to publish it (the system administrators are
  told), or deletes it.
- A CPUC system administrator publishes, declines or unpublishes it with a reason.
- A published view is open to everyone, signed in or not, without its owner's name, and does not change until unpublished.
- Others save a copy of their own.
- Each person may keep their own default columns for the records page, used when a link names none
  (`records.from_params(default_columns=)`).
- At most `DATA_SAVED_VIEWS_PER_USER` views each.
- Both limits on /limits/.
- Every change is an audit event (`data_view.saved`, `.changed`, `.shared`, `.unshared`, `.deleted`, `.publication_requested`,
  `.publication_declined`, `.published`, `.unpublished`, `.default_columns_set`, `.default_columns_cleared`).
- The owner and administrators see a view's history on its page.
- Parity (`parity.py`, `manage.py dashboard_parity --expected CSV [--known CSV] [--report CSV]`): each published total (dataset, year, PA
  or ALL, filing, metric, value, scope) against the query layer, with the exclusions the page's scope implies and ALL limited to the IOUs
  unless it names CCAs and RENs.
- Sums within 0.5% or half a unit, ratios within 0.005 (a published 0 agrees with a ratio left blank over a zero cost).
- Pension and Benefits always counted (CEDARS has no switch).
- A known-differences file marks explained gaps.
- Fails on any other difference or missing number.

#### 17.3.8 Documents & EM&V

`cedars.modules.documents`, phase 6 (any time after 1).

- Document library built: one record type for five collections (PA documents, CPUC staff guidance, DEER resources, program files, EM&V
  documents).
- Each document at a permanent link (`/documents/<id>/`) with its PAs (a joint document names several, and each can see and manage it),
  programs, program years and attributes from value lists CPUC ED keeps (`/documents/lists/`: each collection's document types and the
  PDA's eight categories with its 82 options, PDA ids kept; options retired, never deleted).
- Files in numbered versions (a replacement is a new version with its reason; a published version and its files never change, enforced in
  PostgreSQL by migration 0003).
- An implementation plan's version can be filed as a placeholder (migration 0016: the full plan comes as a later version; the flag of a
  published version never changes; the program page, the document page and the library mark it until a full plan is published).
- Publication per version (documents.confirm), public read of published documents without an account.
- Search by words, collection, type, PA, program, year, dates and attributes, with the result list as CSV.
- Every download or view an audit event, listed per document.
- Evaluation study register built (replacing the PSR): one record per study with its PSR fields (`StudyID` `<year>_<sector>_<number>`,
  never changed), public at `/documents/studies/` with filters and a CSV of every public field, an activity report (next activities due,
  recently updated), each study's page with its documents and its history (every change audited with the reason; status and budget marked;
  contacts hidden from the public), the programs and program years it evaluates in whole or in part, shown on each program's page through
  `registry.evaluations` so Programs never imports Documents, and the EM&V plan's study and budget tables per funding cycle
  (`/documents/studies/budgets/`, planned against completed, CSV).
- CPUC ED keeps the work orders and their tasks (`/documents/work-orders/`), and an EM&V document may name its study, work order and task.
- EM&V deliverables built: an EM&V document marked as a study's deliverable keeps every stage on its one record (draft workplan, final
  workplan, draft study results, final study results, PA responses, CPUC ED reply; a version never goes back a stage; drafts numbered,
  finals revised with a reason), its page shows the revision history in order and search lists it once at its current stage.
- CPUC ED asks PAs to respond by a due date and each PA files and publishes its own response without managing the rest.
- Public comment built: any version may have a comment period (changed only with a reason).
- Registered users post comments and questions with a section and an optional file while it is open, the author withdraws one until it is
  answered, CPUC ED, the document's PAs and the study manager respond, all public with name and organization (never an email), and the
  comment-and-response report downloads per document, study or work order.
- Comments and responses never change (migration 0007).
- The aging review (`/documents/studies/aging/`, CPUC staff) lists what each study manager and PA owes and for how long.
- Drafts are never purged.
- Search reads the files too: each file's text is read when it is stored (`documents/textract.py`: PDF through pypdf, Word / PowerPoint /
  Excel text runs, text and CSV; scanned PDFs, images, zips and the pre-2007 Office formats are found by title and file name only, with
  the reason kept) into `FileText` with a PostgreSQL full-text index.
- A search matches the details or the text (web-search syntax: phrases, or, -word) and shows a few words around each match, and only
  published versions' text is searched for those who do not see the unpublished work.
- `manage.py documents_read_text` reads files stored before.
- Subscriptions built: a signed-in user follows collections and any value documents carry (`/documents/subscriptions/`) and studies and
  work orders from their pages, and hears through the notification service (`notifications.send`, page only or also email) when a matching
  version is published, when a published version's comment period opens or moves, and when a followed study's status changes.
- One message per user per event, none for unpublished work.
- CPUC staff see who follows what (`/documents/subscribers/`, CSV).
- Key dates: CPUC ED posts and removes them (audited) on the library's home page beside the list of what is open for comment now.
- The PDA migration: `manage.py documents_import_pda` (`documents/pda_import.py`) files every published PDA document in the EM&V
  collection with its attributes (by the PDA option ids the value lists keep), work order and task, main file and attachments (a refused
  type such as .exe kept inside a zip), comment window, and comments and responses, with their original dates and the authors' names as
  the PDA shows them (no accounts: `author` is empty on migrated comments), from saved API responses and a folder of files or from the
  site itself.
- `--dry-run` reports what would be imported and what does not map, and a run can be repeated.
- Each migrated record keeps its PDA id, and the PDA's and PSR's old addresses redirect under `/documents/pda/` and `/documents/psr/`
  (docs/LEGACY_LINKS.md, with the rules for the old domains).
- The PSR migration: `manage.py documents_import_psr` (`documents/psr_import.py`) adds every PSR project to the study register under its
  project number and study ID, with its dates, from a saved `/api/projects` response or the site.
- Its free-text lists (lead, status, study type, group, sectors, funding cycles, study manager) are matched to the register's lists and
  organizations, a CSV map (`--map`, written with every value by `--write-map`) settles the rest without a code change, and what maps to
  nothing is kept as the PSR had it on the study (`Study.psr`, seen only with the contacts; an unmatched manager leaves the study with the
  CPUC).
- CEDARS' own documents: `manage.py documents_import_cedars` (`documents/cedars_import.py`) files Reports & Documents (PA reports, CPUC
  staff guidance), DEER Resources and the program documents (implementation plans with their redlines and change summaries) from a
  manifest, one row per file of a version, with every version, its original date and its in-effect dates and notes, and each record's and
  file's old CEDARS addresses (`LegacyLink`), which then redirect to them (`/deer-resources/...`, `/documents/guidance-document/...`,
  `/documents/standalone/...`, `/documents/history/...`, `/documents/download/...`).
- The 2006-2013 EM&V site (energydataweb.com/cpuc, the PDA's predecessor): its document pages and files carry the PDA's deliverable ids,
  so its addresses redirect under `/documents/edw/` to the PDA's migrated documents (`views.edw_archive`), and the home-page files that
  never reached the PDA (quarterly meeting materials, project status spreadsheets, program information) come through the same manifest as
  EM&V records keyed `edw/...`, their old addresses kept under `/edw`.

#### 17.3.9 Admin and configuration

`cedars.modules.administration`, phase 1-2.

- Access pages built: account, organizations, members and grants, access requests, recertification, stewardship, access settings, audit
  log, statewide allocation versions.
- Role templates (`accounts.RoleTemplate`, named bundles of module permissions a CPUC system administrator defines at
  `/admin/role-templates/`, offered by kind of organization, retired never deleted; an organization's administrators grant one on its
  page, `accounts.service.apply_role_template`: one grant per permission recording the template, all or nothing, audited
  `role_template.applied`; four starters, CPUC reviewer, Evaluator, Implementer and Consultant, to edit).
- People (`/admin/people/`, system administrators: find an account, correct its name, deactivate or reactivate it with a reason;
  deactivation revokes its API tokens and ends its sessions, never the last system administrator or data steward).
- People set their own name and change their email address (verified by link; the old address is told and other sessions end), and a
  community account may close itself.
- An organization's sign-in is switched on its page (a data steward confirms when its members hold PII access) and an organization is
  retired or brought back without merging.

### 17.4 Choices made in code

- Rules are stored as rows but run by ReCET's own rule runner (`recet.filing_rules.check_frame`, given a RuleSet built from the rows), so
  the platform, ReCET runs and the checker can never disagree. A rule's test (`definition`) is never edited; new CEDARS rule files are a
  new rule set version. The engine is needed to import and run rules; the pages work without it.
- What a rule reads beyond its own record is handed to the runner as a `rules.CheckContext`: the filing's tables (Claims: the compiled
  year to date, so a correction's claim links to its measure from an earlier quarter), each table's key columns from the specification
  version, who files (the organization's code and kind) and the program records (`program_records`, fetched only when a rule reads
  Program), and the day of the upload. A rule reading something not given is noted on the version, never failed. A correction in place
  is checked whole, not just the records changed, when the rule set has rules beyond CEDARS' reach (a table other than Measure and
  ProgramCost, or a condition on another record), since a change to one record can then change another's findings.
- The rules of a filing run in its engine release's worker through a context variable (`rules.engine_run`), not a parameter threaded
  through every module function: the module's existing rule-set step (`_rule_findings`) is unchanged and each `rules.check` inside the
  run becomes a check job. A filing's check is re-entrant rather than split in two: when its jobs end, the module runs the whole check
  again and each table's job is found by its key, so the module's own checks and the rules' findings are always merged by the same code
  as a check run here. Check jobs are written through a second connection (`jobs`), so a page that waits inside a transaction (a
  correction, the impact test, examples) is not waiting for a job its own transaction hides from the worker.

- Built-in checks move into data one check at a time, by the CPUC, not by a release: a check that can be written as rules carries
  them in code (`coded.AsRule`; claims: CLM-NMEC, CLM-SEM, CLM-DEEMED, CLM-FUELSUB, CLM-PAYMENT and CLM-CCAREN, whose rules read the
  claim's Measure record and who files), tests prove they give the check's findings record for record and field for field
  (`tests/test_coded_as_rules.py`), and a draft's Built-in checks page replaces the check with them
  (`specifications:write_check_as_rules`, audited `specification.check_written_as_rules`). Filings on earlier versions keep the check.
  CLM-SITE stays in code until a rule test can match a ZIP code's pattern.
- A limit people meet is a setting, never a number written into a page: `releases/limits.py` reads it for the Limits page, the
  upload fields' help text reads it when the form is shown (`uploads.limit_text`), and the checks read it when they run. A change to
  one is announced as a release note's limit change before the setting changes; the health check says when the two disagree.

- Sign-in is django-allauth: email and password with a second factor (TOTP, WebAuthn security keys, recovery codes) required of every
  account (`RequireMFAMiddleware`), and each federating organization's directory as an OpenID Connect app
  (`SOCIALACCOUNT_PROVIDERS["openid_connect"]["APPS"]`). Cognito or the CPUC's provider plugs in the same way. A session's assurance
  (password, mfa, federated) comes from allauth's sign-in records and is stamped on every audit event. The sign-in, sign-up,
  password-reset and second-factor pages and emails are the platform's own templates over allauth's forms (`cedars/core/templates/account`,
  `mfa`; `ACCOUNT_FORMS` for the field labels, `CEDARS_SUPPORT_EMAIL` for the help address). Setting up the second factor takes one
  password: `accounts/signals.py` marks a fresh password sign-in as a recent reauthentication (allauth asks for one before an
  authenticator is added) and records an activated authenticator as the session's second factor; a password-only session is sent to the
  set-up page from every other page (public ones too, Help aside) and sees no module navigation until then: straight after signing in without a
  word, after that with an error alert ("Set up your second factor first."). The middleware and the header ask the same question
  (`accounts.middleware.mfa_pending`), so a laptop demo that turns the requirement off (`CEDARS_REQUIRE_MFA=0`, dev settings only) gets
  in with the whole header.
- Run `manage.py bootstrap_cpuc EMAIL --steward` once per environment, and `manage.py close_recertifications` daily.
- Impact profiles: `manage.py sync_etrm` nightly (scheduled in Terraform once `etrm_database` is set) and `manage.py run_impact_profile_jobs
  --loop` as an always-on service (upload checks, generation, syncs
  and library writes, one at a time per PA queue). `import_profile_library FOLDER` loads legacy CEDARS' library (the engine's
  catalog.parquet and hourly.parquet). Every 8,760 is one float64 array in default storage under its SHA-256, stored once. The profile
  catalog lives in the module; each library write registers as a draft `impact_profiles` pack in the reference-data service.
  The eTRM database layout is `cedars/modules/impact_profiles/etrm_fixture_schema.sql`: only `etrm.PACKAGES_SQL` and `PERMUTATIONS_SQL`
  change when the real schema is known.

- The API is Django REST Framework under `/api/v1` (JSON only), described by drf-spectacular at `/api/v1/schema`. Calls are rate limited
  (`CEDARS_API_RATE_USER`, default 120 a minute per user across their tokens and sessions; `CEDARS_API_RATE_ANON`, 30 a minute per
  address without one; 429 with Retry-After), counted in the shared database cache (`cedars_cache`, migration core 0001) so every web
  process sees one count; the WAF also blocks any address over `waf_requests_per_5min`. A call authenticates
  with an API token (`Authorization: Bearer cedars_...`; only its SHA-256 is stored) or the session. A token acts for one organization and
  reaches only its scopes (modules), never more than its user's grants there, and never PII or admin permissions; API views check
  `cedars.core.api.allowed(request, "<module>.<action>")` or use `ModulePermission.of(...)`. `CEDARS_API_TOKEN_MAX_DAYS` (365) caps a
  token's life.
- The open data API (`cedars/modules/data/api.py`, `/api/v1/data`) is public, needs no account and is throttled like
  every call. It serves the published snapshots through the dashboards' and record downloads' own code, so an answer equals the page
  and the file for the same query string: `metrics` (the metric catalog), `dimensions` (dimensions, their values from the registry, the
  PAs by type, the exclusions and their defaults, the forecast filings), `query` (`query.run`: metrics summed by dimension, the
  dashboards' default exclusions), `columns` and `records` (`records.py`'s query and column choice, read a page at a time in CEInputID
  order, nothing excluded unless asked). Pages hold up to `DATA_API_MAX_ROWS` (1,000; default `DATA_API_DEFAULT_ROWS`, 100) rows with
  `next` / `previous` links. Every data answer carries the downloads' stamp (release, as-of time, snapshots and filings read, filters,
  exclusions, the records each PA holds) and the dictionary version. A column, metric, dimension or exclusion is served only when every
  field it reads is marked public in the data dictionary in force (a field the dictionary does not have, such as a `Legacy_` column, is
  not), besides the platform's FiledBy, Filing and CountedPA; anything else is refused with 400, as is an unknown parameter.
- Pages and the API call one service layer; the API (`/api/v1`, OpenAPI) has its own tests. This keeps the design's aim (the API is never a
  less-tested path) without pages making HTTP calls to their own server.
- Edit inputs (`calculations/drafts.py`, pages under `/calculations/drafts/`) keeps a small job's tables (up to the engine's 500
  measures) as text in Postgres and checks them cell by cell with the pinned engine's `recet.editor` (the web app
  installs ReCET); impact profiles are not matched there (no profile library on the web servers), the run checks them. The page is a
  spreadsheet with scripts (`calculations/edit_grid.js` on Tabulator 6.3.1, vendored with its SHA-256s in
  `static/calculations/vendor/tabulator-6.3.1/`, as ReCET's own Edit inputs page with its NVDA-tested fixes: one tab stop with the
  focus on the active cell, Tab leaves the grid, a help line that follows the cell, the ARIA tabs pattern): paste from Excel, add,
  copy and delete rows, undo; every change saves both tables whole (`PUT drafts/<id>/grid.json`, `drafts.save_tables`: refused with
  409 when the tables' SHA-256 `drafts.revision` changed since the page loaded them, one `calculation_draft.tables_saved` audit
  event with the rows and cells changed) and answers with the cell checks and the dropdown values. Without scripts, or with
  `?view=rows`, the page is server-rendered forms, one row at a time. A draft downloads as a job zip, or starts from a run's inputs
  (Edit inputs and rerun).
  Add a measure from eTRM (prototype; `draft_views.draft_etrm`, `drafts.add_from_etrm`) fills a new measure row from the
  eTRM permutations pack (`refdata.etrm.editor_pack`: the published one in force, else the newest draft): find the measure package
  (`EtrmPackage`, written at load), then narrow its offering one key at a time in the Measure Detail ID's order (`etrm.OFFERING_KEYS`);
  each choice's values are a loose index scan of `refdata_perm_offering` (`etrm.choices`: one index probe per distinct value, so the
  cost follows the values, not the pack's size), a key with one value is chosen for you, and each step is a plain GET form. The row
  takes the claims maps' Measure fields (`etrm.measure_row`), MeasureID = the Measure Detail ID and the climate zone from the building
  location; eTRM's "Any" is left for the person. `manage.py etrm_lookup_timings [--synthetic N]` times the lookup on a pack.
  At eTRM's size (2026-11-01, `--synthetic 2100000`: 600 packages, the largest 250,000 permutations, local PostgreSQL 16): one
  choice 0.6 ms median (1.1 ms 95th percentile), a page view 3 ms (11 ms), package to permutation in 24 ms (42 ms) over 6 to 12
  page views; a plain SELECT DISTINCT on the largest package takes 340 ms. Loading the 2.1 million rows takes 6 minutes; the
  offering-key index is 335 MB.
  "Run these inputs" opens New run on the draft (`?draft=`): its job zip is the run's upload. New run's "Check the inputs only" button
  queues a preflight-only run (setting `preflight_only`), from a file or a draft. Drafts are scratch data, purged with scratch runs from their last change.
- A filing module prices a version through the submissions service (`submissions.price`), which calls the pricer the Calculations
  module registers (`register_pricer`), so modules never import each other. The run's end records, with the version's calculation,
  the job's SHA-256, the release, the ACC, the allocation version and the storage keys of the run's group sums, job spec and receipt
  (`record_calculation(details=)`); Budgets reads its results from those keys with pyarrow and needs no engine for its tables.
  Confirming a budget version checks that the priced job is the version's current upload.
- Budget filings run CEDARS' budget filing rules per program year: CEDARS' rules take one filing year (PrgYear and CEInputID must
  name it), and a cycle filing spans four. A file without the specification's columns is rejected on those columns before the rules
  run. The module's own checks (`BUD-*`) are in `budgets/service.derive`; they include one measure per CEInputID (`BUD-DUP`), since the
  rule set checks only keys of two or more columns and pricing refuses a job with a CEInputID twice. A CEInputID starts with the
  filer's PA code (or SW), which the rules read from who files. The claims module checks a one-column key (Measure's ClaimID) itself
  for the same reason (`CLM-KEY`), with or without a rule set.
- Claims are uploaded quarter by quarter, as in CEDARS: each confirmation's upload holds its new and changed records, and is compiled
  over the standing version of the year's latest earlier confirmation (records replace the earlier ones by primary key; a claim's
  ContactClaim and infrastructure cost rows replace its earlier rows as a set). The compiled year to date is what is checked against
  the specification, priced (ProgramCost is a year-to-date row per program and year) and published. Confirmations go in order: an
  earlier quarter's open draft blocks a later upload, and a later confirmation blocks un-confirming or reopening an earlier one; a
  version compiled on a base that has since changed must be checked again before it confirms. Monthly reports reads a PA's year from
  the latest confirmation through `submissions.claims_totals`, which Claims fills (`register_claims_totals`).
- A claim is withdrawn, not zeroed out: an upload names it in the Withdrawal table with the reason, CEDARS marks it with the
  confirmation that withdrew it (WithdrawnIn), and its records stay in the compiled year as filed but leave the job priced and the
  programs' counts and filed totals. Only a claim confirmed earlier (or filed by the version a correction replaces) can be withdrawn,
  once, and its ClaimID is never filed again. A correction after the due date is a new version of the most recently confirmed
  confirmation (the annual one once it is confirmed); its publication writes a change letter against the version it replaces: the
  claims added, changed, removed, withdrawn and reinstated, each table's records, and each program's year to date before and after.
  The letter is append-only in the database, as the audit trail is. The change log, each letter and the linked-claims lookup are
  public pages, as the filing calendar is; version pages stay behind sign-in.
- Claims link up through fields CEDARS already has: ParentClaimID (a NMEC true-up's parent), ParticipantID and SEM_Phase (a SEM
  engagement) and ProjectID, which serves as the project key rather than a new field: it is "the unique and persistent
  project identifier", stays on a claim when it is reclassified, and groups a multi-meter project or a population cohort. A true-up's
  parent must be a claim the PA filed this year so far or confirmed in an earlier year, not withdrawn and not in a cycle. Each checked
  version keeps a `ClaimRecord` per claim; the links read the standing versions only, so they show confirmed claims. A chain's
  "true-up records" are each true-up's filed totals less its parent's, shown with the chain; no record is generated or filed for the
  PA. The ACC lock for a chain and claiming NMEC/SEM savings once actuals are in wait on those decisions.
- A true-up's revised 8,760 is priced against "the original profile" read as the profile version its parent was priced on,
  not the parent's profile ID as the library holds it now: the usual true-up replaces the PA's own custom profile with the metered one,
  so the same ID would price no difference. The version comes from the parent's standing confirmed version (its run's pinned library),
  and its 8,760s go to the engine as a supplied file under a versioned name, so a later run or a restatement prices the same shapes.
  The engine prices the difference with the true-up's own quantities on both profiles (the effect of the shape alone; ReCET C21).
- A statewide fund shift changes every funding PA's operating budget: a lead PA enters the change to the
  whole statewide budget on the statewide PrgID (its shift names at least one statewide program it leads; the lead PA of each other one
  confirms it before it takes effect, so one shift moves money between statewide programs with different leads; a PA's own ID of the
  program is never on a line), Budgets
  splits it by the weighted allocation factors of the version the PA's standing filing pins (else the newest confirmed one), rounding's
  cents going to the shift's PA, and each funder covers its portion from its own portfolio. Two statewide lines move money between statewide programs; with different rates each funder's portions
  net to its gap, and a funder whose portions cancel out is informed and does not hold the shift. No fund shift may take a
  program-year's operating budget below zero: `shifts.shortfalls` rejects a line or portion that would, at
  submission for every PA's part and again when a co-funder places its lines, counting the lines of shifts still waiting as spent. A
  statewide program's operating-budget row is each PA's portion (its factor of the whole budget the lead PA filed), so Monthly
  reports and dashboards compare a PA's statewide spend with what it funds. A filing confirmed after a shift took effect is taken to carry it in its own numbers, so the
  operating budget adds only the shifts in effect since the standing filing was confirmed; the shift, operating budget and filing pages
  say so. Monthly reports, Claims and dashboards read the operating budget through the registry service
  (`registry.service.operating_budget(organisation, cycle)`), which Budgets fills (`register_operating_budget`), so they never import it.
- The calculation job API, run records and S3 orchestration live in the Calculations module; ReCET supplies the worker and the job contract.
  Runs are priced only by the worker, never inside the platform's own processes (the web image carries the engine for Results, Compare, Edit
  inputs, Walk through a measure and its lookup tables: `engine/README.md`). The platform writes a job spec (spec version 1) to the results bucket with every input pinned by SHA-256,
  and the worker (`recet worker run <spec>`, locally through `CALCULATIONS_WORKER_COMMAND` or on Batch through the job definition's
  `Ref::job_spec`) writes outputs, `progress.json` and `receipt.json` beside it. Runs of up to `CALCULATIONS_SMALL_RUN_RECORDS` (10,000)
  measures take the small-runs queue; `CALCULATIONS_MAX_RECORDS` (2,000,000) is refused before queueing. A run that allocates statewide
  programs carries its allocation version's whole factor table as an input, and the spec names its SHA-256. Every run also carries
  the registry's programs (`registry.run_programs`) as the engine's whole program table (`inputs.programs`, ReCET's
  `programs_file` with `programs_replace`, 0.1.82; the engine has no program set of its own in the platform): every
  program with its version for the job's earliest program year (its latest version when it has none that year), so the Prg_ columns,
  Exclude_From_CE and the PrgID checks come from the registry; a PrgID the registry does not hold is unknown to the run, and an empty
  registry sends the header alone. ReCET releases before 0.1.82 refuse such a spec (unknown setting). Every ReCET run also names its
  cost-test set (ReCET 0.1.83): a published set by its id in `settings.cost_test_set`, a draft (analysis runs only) as its file in
  `inputs.cost_tests`; the receipt's `cost_tests.sha256` must be the pinned pack's. The job API
  (`calculations/api.py`, `/api/v1/calculations`: engines, start, list, follow, stop, download) takes New run's fields as multipart form data and answers with the same run record the run page shows; a call
  sees its organization's runs (calculations.read or .submit) and the caller's own. A call names an output template by id (`templates`
  lists those it sees), `default` for the caller's default, or gives `output_columns`; one that names none writes every column.
- Parallel runs (the engine beside CET, phase 2): New run and the job API take a CET run's outputs CSV for the same job
  (`cet_outputs`, ReCET's own calculation only); it is an input of the run, so the worker compares each measure on CET_ID and writes
  `cet_comparison_measures_*` and `cet_comparison_summary_*`, and the run page shows the summary's totals and ratios.
- Several files per filing upload (the engine keeps its one job .zip, the filing modules consolidate):
  Budgets, Claims and Monthly reports take up to 20 files at once on their upload pages (and Claims through its API, the `file` field
  repeated). `cedars.core.uploads.combine` joins them into the one .zip each module's reader takes, before any check or pricing: each
  file a .zip, a workbook or one table's CSV, a table in parts named after it (`Measure_1.csv`, `Measure (2).csv`) with the same
  columns, rows joined in the order chosen; the module names its tables and may refuse a name (Claims' PII tables). One .zip
  or workbook alone is kept exactly as sent; a combined upload's file entry lists its source files with their SHA-256 (`sources`).
- Object storage is `cedars.core.storage`: four areas (uploads, results, refdata, snapshots), one bucket each in AWS, folders under
  `CEDARS_STORAGE_ROOT` locally. Downloads from S3 are pre-signed URLs; nothing large passes through a page.
- A run's Results and Compare pages (`calculations/results.py`) call the pinned engine's `recet.results_view` unchanged (
  the web app installs ReCET) over the group sums the worker keeps in `out/_results/`, copied once into `CALCULATIONS_RESULTS_CACHE`; the
  measure level reads the kept measure-level parquet for runs of up to 50,000 measures. Without the engine the pages say so. Both pages
  share one column picker (`_column_picker.html`, `views._picker`: the output template page's two lists, the core `_field_picker.html` and
  `field_picker.js`, sending the columns in the order chosen; without scripts Find over names and definitions, tick boxes, Clear; Default) and a person's saved
  views (`ResultView`, `calculations/result_views.py`: named lists of Results column keys, their owner's own, offered for every run,
  audited as `result_view.added` / `.changed` / `.deleted`); Compare also filters rows and lists the column definitions.
- Documents: a document's files live in the uploads area under `documents/<id>/v<n>/<position>/<name>`, at the permanent
  address `/documents/files/<file id>/<name>`; PDFs, text and images open in the browser with `?view=1` (served with their stored type
  and `nosniff`), everything else downloads, and executables and web pages are refused at upload. Who may do what is in
  `documents/service.py`'s docstring: documents.read, .submit, .confirm, .admin held in the owning organization or a PA named on the
  document, or in the CPUC; guidance and DEER resources are the CPUC's to file. Search reads titles, summaries, file names and the files' own
  text (read when a file is stored; the nightly `documents_read_text` job catches up on files stored without it).
- Hosting: ECS Fargate (web, behind an HTTPS load balancer with AWS WAF; three always-on services, the Impact profiles job worker, the
  calculations sync with the fast lane's worker (`fast_lane.tf`) and the record download worker; scheduled jobs on EventBridge Scheduler, `infra/terraform/modules/platform/jobs.tf`), AWS Batch on Fargate
  (workers; a large-run queue and a small-run queue with its own capacity, submitted to directly by the Calculations module), EFS (the
  workers' shared reference folder, `efs.tf`), RDS
  PostgreSQL 16 (core, and the vault as its own instance and KMS key; workers reach neither), S3 (uploads, results, data packs,
  snapshots), the CPUC's OIDC provider or the platform's own MFA sign-in. `infra/terraform/` describes it; nothing is applied until
  the CPUC's cloud team reviews it in their account.
- Job and system health: `cedars/core/health.py` holds checks that services and modules register in their `ready()` (so the
  Administration page never imports a module): Calculations (runs queued or running too long, failed runs), Impact profiles (jobs
  queued or running too long, failed jobs, the eTRM sync: failed, or no success for 36 hours), Documents (files not yet searchable by
  their text), Notifications (emails that failed). Thresholds are `HEALTH_*` settings. `/admin/health/` (CPUC system administrators,
  "Jobs and health" in the menu) shows them failing first; `manage.py check_health`, every 10 minutes in Terraform, alerts every system
  administrator once for each new set of things failing and prints the JSON line CloudWatch's alarms read (`monitoring.tf`, which also alarms when
  a background job service in `jobs.tf` has no task running).
- Output templates (`calculations/output_templates.py`, page `/calculations/templates/`) name fields of the published field
  catalog (Measure inputs and outputs; CET and older names saved as the canonical name). Templates with no owner are offered to everyone
  and kept by CPUC system administrators (ReCET's two shipped ones added by migration); the rest are their owner's. A run carries the
  chosen template's columns in its settings (`output_template`, `output_template_name`), so a later change never alters what it asked for.
- The publication scan searches every text column of a snapshot (leaving out the settings' columns, by default CEInputID,
  PrgID and ClaimID, the PAs' claim record key) for what look like email addresses, phone numbers, street addresses, Social Security
  numbers and account numbers of 9 or more digits. A pattern may add a stricter check that RE2's candidates must also pass (Python's
  `re`, for lookaheads; `pii.Pattern.confirm`): a street address needs a street name after the house number, not a unit or connector
  ("28 Watt Street Light", "75 HP Variable Speed Drive" are measure descriptions), and a phone number needs its area code set
  off by parentheses or a separator (so a measure code such as "430123-0001" is not one). The patterns are code; which run and which columns are left out are the CPUC's settings (`ScanSettings`, page
  `/publication/scan-settings/`, a reason and an audit event for every change). It matches each row group's distinct values with
  pyarrow's RE2 matcher, so the cost grows with the distinct text, not the rows. A file it cannot read is held. Nothing it finds is
  stored: a finding keeps the column, the pattern, the record count, up to five CEInputIDs and up to three examples masked to their
  shape ("4**-***-****"), so the core database never holds personal information. Numeric columns kept as text (the fields the
  dictionary in force types as numbers, under any of their names, and the legacy amounts such as `Legacy_Budget`,
  `dictionary.legacy.NUMERIC_LEGACY`; `snapshots.numeric_columns`) have their plain-number values left out (`pii.NUMBER`), so a
  budget such as "234567.8901" is not a phone number; anything else in them is still searched, and the scan records them
  (`PIIScan.numeric`). The hold page offers the records behind the findings as CSV (`/publication/holds/<id>/records.csv`: filing,
  organization, CEInputID, PrgID, column, what the value looks like; never the value), to the filing's organization and the CPUC
  system administrators, read again from the snapshot and audited. Snapshots made before the scan have no scan and
  stand. Audit actions: `snapshot.held`, `snapshot.hold_released`, `snapshot.rescanned`, `snapshot.scan_settings_changed`,
  `snapshot.hold_records_downloaded`.
- The sandbox is the production stack with `cedars.settings.sandbox`: no PII vault, a banner on every page, [SANDBOX] in every email
  subject, test filings deleted after the sandbox_data period, `seed_sandbox` to fill it, `demo_account` for a test filer for one or more
  program administrators (`--org`, `--pa-type`, or every active one with `--all-pas`, never the statewide pseudo-PA; `--org-admin` adds each one's organization administrator) (read, submit and confirm in every module) or, with `--cpuc`, a CPUC administrator (system administrator, data steward and every permission in the CPUC organization), a filer for the PAs named as well when `--org`, `--pa-type` or `--all-pas` is given; `--super` is a tester's account (`--cpuc --all-pas --org-admin`) that switches between the CPUC, each PA and the community view (sandbox and developer databases only), and `refresh_sandbox` to add production's
  published, non-PII data from the bundle `export_sandbox_bundle` writes (copied filings are kept past that period).
- CI (`.github/workflows/ci.yml`) on every pull request, on main and weekly on Mondays: ruff, the tests on PostgreSQL, axe on every page,
  the Docker image (built with the pinned engine, then scanned by grype for High or Critical vulnerabilities that have a fix), pip-audit
  over every package in `uv.lock`, gitleaks over the whole history with the noreply check, and Terraform fmt and validate.

# MOZA Market Intelligence Hub

A single Flask/Gunicorn service consolidates the three original projects under
independent namespaces. Source commit provenance is recorded in SOURCE_COMMITS.json.

| Module | UI | API prefix |
|---|---|---|
| US channel prices | /price/ | /price/api/ |
| Competitor prices | /competitor/ | /competitor/api/ |
| Brand sentiment | /sentiment/ | /sentiment/api/ |

The homepage calls the three local status handlers through the WSGI application;
no reverse proxy, CORS credentials or requests to legacy deployments are required.
Each module retains its existing database, frontend, collection logic, test suites
and API semantics. Original repositories remain unchanged.

## Deployment

Single Render Free Python web service. Build: `pip install -r requirements.txt`.
Start: `gunicorn hub:application --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120`.
Health: `/healthz`. Default `HUB_MODE=standby` disables both original schedulers and
chooses checkpoint-only restoration; all non-read requests are rejected. Legacy
services remain authoritative during parallel migration. `HUB_REQUIRE_CHECKPOINTS=1`
requires private, checksummed price ZIP and sentiment gzip checkpoints supplied
through the original service-compatible numbered env vars. Never publish credentials
or private checkpoint contents in Git. The unified repository excludes the
sentiment history ledger; production reports are restored from the private
checkpoint, not from a tracked data file.

For controlled collection, set `HUB_MODE=managed` and both separately managed write credentials.
This mode disables internal schedulers and allows only authenticated price-crawl
and sentiment-refresh requests; catalog and history mutation endpoints are locked.
A successful collection must be checkpointed before redeployment or retirement of the source.
For an internally scheduled deployment only after evaluating durability, configure separate write credentials
(`PRICE_MONITOR_WRITE_TOKEN`, `SENTIMENT_INGEST_TOKEN`) and `HUB_MODE=active`.
Carry forward newly verified histories, test rollback and update the existing
automated backup URLs before retiring any old service. Free instances have
ephemeral storage, spin down on idle, and share workspace quotas; use independent
private backups and do not keep them awake artificially.

## Tests

Run `python -m unittest discover -s tests -v` for hub tests and each original
test suite from its own application directory. In local tests inject fixture
checkpoints and isolated DB paths; never hit or modify the production services.

### Free external collection (managed mode)

The unified Render service remains on Free. GitHub Actions provides the daily
price/sentiment schedule at 21:17 China time and a monthly public competitor
price check at 10:17 China time on the first day. GitHub schedule execution can
be delayed; these are target times, not availability guarantees.

Set a workspace-scoped, least-privilege Render API key as the repository Actions
secret `RENDER_API_KEY` (never in source, issues, logs or public variables).
Run the daily workflow with **preflight** first; it is read-only. After it
succeeds, set the Actions repository variable `HUB_SCHEDULE_ENABLED` to
`true` to enable both scheduled workflows. Remove that variable to stop the
schedules without removing any data. The workflows use standard GitHub-hosted
runners only. Never publish private historical checkpoints as artifacts.

Daily runs preserve the exact price history and original sentiment provenance,
avoid duplicate completed daily tasks, validate a candidate on a temporary
database, save only private Render environment variables, and verify after a
restart. A failed or uncertain mutation stops rather than blindly replaying.
This uses bounded private checkpoint capacity; warnings begin at 110 chunks
and the hard limit is 128 per checkpoint. Inspect any failed workflow promptly
because Free service restarts may discard not-yet-checkpointed observations.
Existing independent backups remain separate. Monthly public prices retain
unverified/conflicting values rather than invent observations.

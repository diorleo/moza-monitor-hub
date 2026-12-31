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

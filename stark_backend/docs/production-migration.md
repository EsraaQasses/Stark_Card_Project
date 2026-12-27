# Backend v2 production migration runbook

This runbook covers application installation and migration preparation. It does not deploy the release or change DNS.

## Build and install

Use Python 3.12 and PostgreSQL 16. The prepared VPS layout is `/opt/stark-card/current/.venv` for the runtime and `/opt/stark-card/current/stark_backend` for Django:

```sh
sudo -u stark-card python3.12 -m venv /opt/stark-card/current/.venv
sudo -u stark-card /opt/stark-card/current/.venv/bin/python -m pip install --requirement /opt/stark-card/current/stark_backend/requirements-runtime.txt
sudo -u stark-card /opt/stark-card/current/.venv/bin/python -m pip check
```

Keep the release tree and virtual environment readable and non-writable during serving. The application account does not need write access to source code or the virtual environment.

## Configuration

Set secrets through the deployment secret manager or protected environment file. Do not put secret values in the release tree or command history. Production settings require a strong `SECRET_KEY`, `THIRD_PARTY_API_FERNET_KEY`, PostgreSQL `DB_ENGINE`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, and `DB_PORT`, plus explicit `ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, `CSRF_TRUSTED_ORIGINS`, `USE_HTTPS`, `USE_SECURE_PROXY_HEADER`, `SECURE_SSL_REDIRECT`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`, `EMAIL_HOST_USER`, and `EMAIL_HOST_PASSWORD`.

Configure writable runtime paths separately from the release:

```text
MEDIA_ROOT=/var/lib/stark-card/media
STATIC_ROOT=/var/www/stark-card/static
PENDING_PURCHASE_LOG_FILE=/var/lib/stark-card/logs/pending_purchases.log
```

Create and assign ownership of media and log directories to the service account before starting the application. Django settings import does not create these directories. `collectstatic` needs write access to `STATIC_ROOT` only during release collection; afterward make that directory root-owned and read-only to the application account. Normal startup does not need static-directory write access.

HSTS is disabled by default. Its environment controls are `SECURE_HSTS_SECONDS` (default `0`), `SECURE_HSTS_INCLUDE_SUBDOMAINS` (default `false`), and `SECURE_HSTS_PRELOAD` (default `false`). After verifying HTTPS end to end on every public path and confirming the proxy sets `X-Forwarded-Proto: https`, enable it in stages: use `SECURE_HSTS_SECONDS=300` on a canary, monitor redirects and browser behavior, then raise to one day and later to one year after the full hostname inventory has been verified. Keep include-subdomains and preload false until a separate review confirms every subdomain is HTTPS-only and the organization intentionally accepts preload-list behavior. Preload configuration is rejected unless include-subdomains is true and max-age is at least one year.

## Preflight and schema

Run checks with the same configuration intended for the release:

```sh
python manage.py check
python manage.py check --deploy
python manage.py makemigrations --check --dry-run
python manage.py migrate --plan
```

Review the migration plan and require it to be empty for the rehearsed baseline before activating the release. Then run `python manage.py migrate` as the designated migration operator. The application service should not run migrations at startup.

Collect static assets into the configured external target in the build/release preparation step:

```sh
python manage.py collectstatic --noinput
```

Verify admin, django-otp, otp_totp, and application assets in that target before making it available to the web server.

The 161 currently tracked files under `staticfiles/` are generated Django Admin (125) and Django REST Framework (36) assets; there are no custom Stark Card source assets in that tree. They can be excluded from a production release archive because the tested runtime's `collectstatic` generated the required assets from installed packages into the external `STATIC_ROOT` (157 files, including 127 admin, one `django_otp`, and two `otp_totp` files). Keep application-owned source assets in their source `static/` directories and let `collectstatic` gather them. No tracked static files are deleted by this release.

## Web and background processes

Run Gunicorn against the WSGI application using the versioned virtual environment and a Unix socket or an explicitly configured private bind address. Keep the application process under the process supervisor; do not make Django `AppConfig.ready()` own periodic work.

Pending purchase reconciliation is a one-shot command. Schedule it from one deployment timer at the desired cadence (the existing operational cadence is about five minutes):

```sh
/opt/stark-card/current/.venv/bin/python manage.py reconcile_pending_purchases
```

The command uses a PostgreSQL session advisory lock. If another run is still active, the overlapping invocation reports that it skipped and exits without polling. Run it with the same database configuration as the web service. Do not start a copy in every Gunicorn worker or in management commands that are unrelated to reconciliation.

## Rollback

Keep the previous versioned release, virtual environment, and static asset directory until the new release is verified. For an application rollback, point the supervisor and static server back to the previous release and its static directory, then restart the application processes. This release adds no schema migration, so no reverse migration is required. If a later release introduces schema changes, follow its separately reviewed forward/backward compatibility plan before rollback.

## VPS handoff for Ubuntu 24.04

The tested runtime manifest is `requirements-runtime.txt`. The candidate targets Python 3.12, PostgreSQL 16, Django 5.2.20, and Gunicorn 27.0.1. Install the system packages once as root; keep application processes under `stark-card`:

```sh
sudo apt-get update
sudo apt-get install -y python3.12 python3.12-venv python3.12-dev build-essential libpq5 postgresql-16 postgresql-client-16 nginx
sudo -u stark-card python3.12 -m venv /opt/stark-card/current/.venv
sudo -u stark-card /opt/stark-card/current/.venv/bin/python -m pip install --upgrade pip
sudo -u stark-card /opt/stark-card/current/.venv/bin/python -m pip install -r /opt/stark-card/current/stark_backend/requirements-runtime.txt
sudo -u stark-card /opt/stark-card/current/.venv/bin/python -m pip check
```

The runtime manifest is fully pinned. Do not install `requirements-dev.txt` on the VPS. `libpq5` is for PostgreSQL client runtime support; `python3.12-dev`, `build-essential`, and the venv tools support clean Python package installation. PostgreSQL packages are needed only when PostgreSQL is hosted on this VPS; for a managed database, use only its client/network requirements.

Set these variable names in `/etc/stark-card/production.env`; supply values through the protected deployment process, never the release tree:

```text
DJANGO_ENV=production
DEBUG=False
USE_SQLITE=0
SECRET_KEY
THIRD_PARTY_API_FERNET_KEY
DB_ENGINE=django.db.backends.postgresql
DB_NAME
DB_USER
DB_PASSWORD
DB_HOST
DB_PORT=5432
DB_CONN_MAX_AGE=60
DB_SSLMODE=verify-full
ALLOWED_HOSTS
CORS_ALLOWED_ORIGINS
CSRF_TRUSTED_ORIGINS
USE_HTTPS=True
USE_SECURE_PROXY_HEADER=True
SECURE_SSL_REDIRECT=True
SESSION_COOKIE_SECURE=True
SESSION_COOKIE_HTTPONLY=True
SESSION_COOKIE_SAMESITE=None
CSRF_COOKIE_SECURE=True
CSRF_COOKIE_HTTPONLY=False
CSRF_COOKIE_SAMESITE=None
SECURE_HSTS_SECONDS=0
SECURE_HSTS_INCLUDE_SUBDOMAINS=False
SECURE_HSTS_PRELOAD=False
EMAIL_HOST
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_HOST_USER
EMAIL_HOST_PASSWORD
DEFAULT_FROM_EMAIL
SERVER_EMAIL
MEDIA_ROOT=/var/lib/stark-card/media
STATIC_ROOT=/var/www/stark-card/static
PENDING_PURCHASE_LOG_FILE=/var/lib/stark-card/logs/pending_purchases.log
MEDIA_BASE_URL
FRONTEND_URL
EXPO_ACCESS_TOKEN
API_CONNECTOR_TIMEOUT=30
ALAAEDDIN_TIMEOUT=45
API_CONNECTOR_RETRIES=3
API_CONNECTOR_BACKOFF=1.0
```

The application database role needs `CONNECT` on the database, `USAGE` on the application schema, `SELECT/INSERT/UPDATE/DELETE` on application tables, and `USAGE/SELECT` on sequences. It does not need schema creation or DDL rights. Use a separate migration role with schema/table/sequence DDL rights for `migrate`; do not run the app as that role. The runtime role can execute PostgreSQL's built-in advisory-lock functions.

Example grants when the migration role owns the `public` schema objects (replace the database and role identifiers with the deployment's chosen names):

```sql
GRANT CONNECT ON DATABASE stark_card TO stark_card_app;
GRANT USAGE ON SCHEMA public TO stark_card_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO stark_card_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO stark_card_app;
ALTER DEFAULT PRIVILEGES FOR ROLE stark_card_migrate IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO stark_card_app;
ALTER DEFAULT PRIVILEGES FOR ROLE stark_card_migrate IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO stark_card_app;
```

Grant `CREATE` on the schema only to `stark_card_migrate`; keep that role out of the web and timer services. Ensure migration-created objects are owned by `stark_card_migrate`, so the default privileges above apply.

Create only runtime writable paths for the service user. The release tree, Python environment, configuration file, and collected static directory must be readable but can remain read-only during serving:

```sh
sudo install -d -o stark-card -g stark-card /var/lib/stark-card/media /var/lib/stark-card/logs
sudo install -d -o root -g stark-card -m 0755 /run/stark-card
sudo install -d -o root -g stark-card -m 0750 /var/www/stark-card/static
sudo chown root:root /etc/stark-card/production.env
sudo chmod 0600 /etc/stark-card/production.env
```

Keep the environment file root-owned with mode `0600`. Systemd reads it as PID 1 and passes the configured variables to the service; the `stark-card` application account must not read or source the file. Do not put secret values in release files or command arguments. `ALAAEDDIN_TIMEOUT` is the exact implementation spelling: all characters are ASCII, and the variable is read by `third_party_apis/utils/connectors.py`.

For a release, first use the migration operator and then collect static files into the external target:

```sh
sudo systemd-run --wait --collect --unit=stark-card-check --property=User=stark-card --property=WorkingDirectory=/opt/stark-card/current/stark_backend --property=EnvironmentFile=/etc/stark-card/production.env /opt/stark-card/current/.venv/bin/python manage.py check
sudo systemd-run --wait --collect --unit=stark-card-check-deploy --property=User=stark-card --property=WorkingDirectory=/opt/stark-card/current/stark_backend --property=EnvironmentFile=/etc/stark-card/production.env /opt/stark-card/current/.venv/bin/python manage.py check --deploy
sudo systemd-run --wait --collect --unit=stark-card-makemigrations-check --property=User=stark-card --property=WorkingDirectory=/opt/stark-card/current/stark_backend --property=EnvironmentFile=/etc/stark-card/production.env /opt/stark-card/current/.venv/bin/python manage.py makemigrations --check --dry-run
sudo systemd-run --wait --collect --unit=stark-card-migrate-plan --property=User=stark-card --property=WorkingDirectory=/opt/stark-card/current/stark_backend --property=EnvironmentFile=/etc/stark-card/production.env /opt/stark-card/current/.venv/bin/python manage.py migrate --plan
sudo systemd-run --wait --collect --unit=stark-card-migrate --property=User=stark-card --property=WorkingDirectory=/opt/stark-card/current/stark_backend --property=EnvironmentFile=/etc/stark-card/production.env /opt/stark-card/current/.venv/bin/python manage.py migrate
sudo chown -R stark-card:stark-card /var/www/stark-card/static
sudo systemd-run --wait --collect --unit=stark-card-collectstatic --property=User=stark-card --property=WorkingDirectory=/opt/stark-card/current/stark_backend --property=EnvironmentFile=/etc/stark-card/production.env /opt/stark-card/current/.venv/bin/python manage.py collectstatic --noinput
sudo chown -R root:stark-card /var/www/stark-card/static
sudo chmod -R u=rwX,g=rX,o= /var/www/stark-card/static
```

The deployment health endpoint is `GET /api/system/healthz/`; it returns `200 {"status":"ok"}` only after a database `SELECT 1` succeeds, otherwise `503 {"status":"unavailable"}`. It accepts GET only. Point the HTTP proxy health check at the HTTPS virtual host so Django sees the trusted forwarded-protocol header.

Verify the public HTTPS path after the proxy and Gunicorn are started:

```sh
curl --fail --silent --show-error https://YOUR_CONFIGURED_HOST/api/system/healthz/
```

Prepared VPS Gunicorn command (two workers, 60-second timeout, private loopback HTTP; TLS terminates at the reverse proxy):

```sh
sudo systemd-run --wait --collect --unit=stark-card-gunicorn-check --property=User=stark-card --property=WorkingDirectory=/opt/stark-card/current/stark_backend --property=EnvironmentFile=/etc/stark-card/production.env /opt/stark-card/current/.venv/bin/gunicorn --workers 2 --timeout 60 --bind 127.0.0.1:8002 --access-logfile - --error-logfile - stark_backend.wsgi:application
```

For the persistent web service, use `ExecStart=/opt/stark-card/current/.venv/bin/gunicorn --workers 2 --timeout 60 --bind 127.0.0.1:8002 --access-logfile - --error-logfile - stark_backend.wsgi:application`, with `User=stark-card`, `WorkingDirectory=/opt/stark-card/current/stark_backend`, and `EnvironmentFile=/etc/stark-card/production.env`. The system manager reads the root-only environment file; Gunicorn workers run as `stark-card` and do not need access to it.

Run the catalog one-shot command from the release directory and an environment that can reach PostgreSQL and the required providers:

```sh
sudo systemd-run --wait --collect --unit=stark-card-catalog-once --property=User=stark-card --property=WorkingDirectory=/opt/stark-card/current/stark_backend --property=EnvironmentFile=/etc/stark-card/production.env /opt/stark-card/current/.venv/bin/python manage.py sync_catalog_safe --sync-existing --max-lines 0
```

`--max-lines 0` suppresses detail rows and preserves the summary. Provider IDs 2 and 3 must still identify `alaaeddin` and `stark-card`; ID 4 remains excluded. Provider identity validation runs before any provider contact or catalog mutation. `--stage-new` is a separate manual review workflow and drafts are disabled; it must not be added to the periodic sync invocation.

The deployed catalog timer can run this one-shot command every five minutes. `ProductSynchronizationService` takes a PostgreSQL session advisory lock per provider before contact, so overlapping executions against the same database skip the provider already being synchronized. Keep the 4-minute unit timeout below the 5-minute timer interval and use the exact legacy-safe invocation; never add `--stage-new` to the timer:

```ini
# /etc/systemd/system/stark-card-catalog-sync.service
[Unit]
Description=Synchronize existing Stark Card provider catalog records
After=network-online.target postgresql.service

[Service]
Type=oneshot
User=stark-card
Group=stark-card
WorkingDirectory=/opt/stark-card/current/stark_backend
EnvironmentFile=/etc/stark-card/production.env
ExecStart=/opt/stark-card/current/.venv/bin/python manage.py sync_catalog_safe --sync-existing --max-lines 0
TimeoutStartSec=4min
PrivateTmp=true
ProtectSystem=strict
```

```ini
# /etc/systemd/system/stark-card-catalog-sync.timer
[Unit]
Description=Run Stark Card catalog sync every five minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec=5min
AccuracySec=15s
Unit=stark-card-catalog-sync.service

[Install]
WantedBy=timers.target
```

Pending purchase reconciliation is a one-shot command with no positional arguments or options:

```sh
sudo systemd-run --wait --collect --unit=stark-card-reconcile-once --property=User=stark-card --property=WorkingDirectory=/opt/stark-card/current/stark_backend --property=EnvironmentFile=/etc/stark-card/production.env /opt/stark-card/current/.venv/bin/python manage.py reconcile_pending_purchases
```

It requires the production environment file, PostgreSQL, and write access to `PENDING_PURCHASE_LOG_FILE` and its parent directory. Provider calls use the connector timeout configuration (`API_CONNECTOR_TIMEOUT` defaults to 30 seconds; `ALAAEDDIN_TIMEOUT` defaults to 45 seconds; `API_CONNECTOR_RETRIES` defaults to 3). Schedule every five minutes and use a four-minute service timeout. PostgreSQL session advisory lock `(0x53544152, 0x4B505552)` lets only one process poll at a time; an overlapping invocation prints a skip and exits successfully. If the owner exits or loses its DB session, PostgreSQL releases its session lock.

Example systemd unit and timer (the system manager reads the root-owned mode-`0600` environment file; the app account does not):

```ini
# /etc/systemd/system/stark-card-reconcile.service
[Unit]
Description=Reconcile pending Stark Card purchases
After=network-online.target postgresql.service

[Service]
Type=oneshot
User=stark-card
Group=stark-card
WorkingDirectory=/opt/stark-card/current/stark_backend
EnvironmentFile=/etc/stark-card/production.env
ExecStart=/opt/stark-card/current/.venv/bin/python manage.py reconcile_pending_purchases
TimeoutStartSec=4min
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/stark-card/logs
```

```ini
# /etc/systemd/system/stark-card-reconcile.timer
[Unit]
Description=Run Stark Card pending purchase reconciliation every five minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
AccuracySec=15s
Unit=stark-card-reconcile.service

[Install]
WantedBy=timers.target
```

For the old-to-new transition, first validate the new release with reconciliation disabled. Confirm both hosts use the same PostgreSQL database before relying on the shared advisory lock. Stop and disable the old timer, confirm its last process exited, then enable and start the new timer. If the hosts temporarily use separate databases, the advisory locks are independent: stop the old timer before allowing the new host to reconcile. Never run both on separate databases during cutover.

For application rollback, atomically repoint `/opt/stark-card/current` to the previous release, switch the static web root to the previous collected asset directory, and restart Gunicorn. Keep the prior venv and media/log directories. This candidate has no schema changes; if that changes, do not roll back code until the migration is confirmed backward-compatible.

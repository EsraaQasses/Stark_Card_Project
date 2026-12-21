# Backend v2 production migration runbook

This runbook covers application installation and migration preparation. It does not deploy the release or change DNS.

## Build and install

Use Python 3.12 and PostgreSQL 16. Install the pinned production runtime into a versioned virtual environment:

```sh
python3.12 -m venv /opt/stark-card/venvs/RELEASE
/opt/stark-card/venvs/RELEASE/bin/python -m pip install --requirement requirements-runtime.txt
/opt/stark-card/venvs/RELEASE/bin/python -m pip check
```

Keep the release tree, virtual environment, and collected static files readable by the service account and non-writable. Install into a new versioned environment rather than modifying the active environment.

## Configuration

Set secrets through the deployment secret manager or protected environment file. Do not put secret values in the release tree or command history. Production settings require a strong `SECRET_KEY`, `THIRD_PARTY_API_FERNET_KEY`, PostgreSQL `DB_ENGINE`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, and `DB_PORT`, plus explicit `ALLOWED_HOSTS`, `CORS_ALLOWED_ORIGINS`, `CSRF_TRUSTED_ORIGINS`, `USE_HTTPS`, `USE_SECURE_PROXY_HEADER`, `SECURE_SSL_REDIRECT`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS`, `EMAIL_HOST_USER`, and `EMAIL_HOST_PASSWORD`.

Configure writable runtime paths separately from the release:

```text
MEDIA_ROOT=/var/lib/stark-card/media
STATIC_ROOT=/var/www/stark-card/static
PENDING_PURCHASE_LOG_FILE=/var/lib/stark-card/logs/pending_purchases.log
```

Create and assign ownership of media and log directories to the service account before starting the application. Django settings import does not create these directories. `collectstatic` needs write access to `STATIC_ROOT` only during the release build or static collection step; normal application startup does not need it.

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

## Web and background processes

Run Gunicorn against the WSGI application using the versioned virtual environment and a Unix socket or an explicitly configured private bind address. Keep the application process under the process supervisor; do not make Django `AppConfig.ready()` own periodic work.

Pending purchase reconciliation is a one-shot command. Schedule it from one deployment timer at the desired cadence (the existing operational cadence is about five minutes):

```sh
/opt/stark-card/venvs/RELEASE/bin/python /opt/stark-card/current/manage.py reconcile_pending_purchases
```

The command uses a PostgreSQL session advisory lock. If another run is still active, the overlapping invocation reports that it skipped and exits without polling. Run it with the same database configuration as the web service. Do not start a copy in every Gunicorn worker or in management commands that are unrelated to reconciliation.

## Rollback

Keep the previous versioned release, virtual environment, and static asset directory until the new release is verified. For an application rollback, point the supervisor and static server back to the previous release and its static directory, then restart the application processes. This release adds no schema migration, so no reverse migration is required. If a later release introduces schema changes, follow its separately reviewed forward/backward compatibility plan before rollback.

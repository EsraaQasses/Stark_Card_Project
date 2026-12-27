"""Place beside manage.py. Run with python -m unittest -v test_filesystem_settings.

Exercise the real settings file in fresh interpreters. No django.setup(), database,
provider, local dotenv file or inherited application credentials are needed.
"""
import base64
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest


PATH_KEYS = ("MEDIA_ROOT", "STATIC_ROOT", "PENDING_PURCHASE_LOG_FILE")
PROBE = r"""
import contextlib, io, json, os, runpy, sys
from django.core.exceptions import ImproperlyConfigured

out, err = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
    try:
        config = runpy.run_path(sys.argv[1])
    except ImproperlyConfigured:
        result = {"rejected": True}
    else:
        result = {"rejected": False, "paths": {
            name: str(config[name]) for name in sys.argv[2:]
        }, "hsts": {
            "seconds": config["SECURE_HSTS_SECONDS"],
            "include_subdomains": config["SECURE_HSTS_INCLUDE_SUBDOMAINS"],
            "preload": config["SECURE_HSTS_PRELOAD"],
        }}
text = out.getvalue() + err.getvalue()
result["printed"] = [name for name in (
    "SECRET_KEY", "THIRD_PARTY_API_FERNET_KEY", "DB_PASSWORD",
    "EMAIL_HOST_PASSWORD", "EMAIL_HOST_USER", "EMAIL_HOST", "ALLOWED_HOSTS",
    "EMAIL_BACKEND",
) if os.environ[name] in text]
result["printed"] += [label for label in (
    "DJANGO_ENV:", "SMTP Server:", "Allowed Hosts:", "Email configured for:",
    "Email Backend:", "Stark Backend Settings Loaded",
) if label in text]
print(json.dumps(result))
"""


class FilesystemSettingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        source = Path(__file__).resolve().parent / "stark_backend" / "settings.py"
        self.settings = self.root / "stark_backend" / "settings.py"
        self.settings.parent.mkdir()
        shutil.copyfile(source, self.settings)
        self.paths = dict(zip(PATH_KEYS, map(str, (
            self.root / "uploads", self.root / "assets", self.root / "logs" / "pending.log",
        ))))
        self.env = {k: os.environ[k] for k in ("PATH", "SystemRoot", "WINDIR") if k in os.environ}
        self.env.update(
            HOME=str(self.root), TMPDIR=str(self.root), DEBUG="False",
            SECRET_KEY=secrets.token_hex(48),
            THIRD_PARTY_API_FERNET_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode(),
            USE_SQLITE="False", DB_ENGINE="django.db.backends.postgresql",
            DB_NAME="fs_probe", DB_USER="fs_probe", DB_PASSWORD=secrets.token_hex(24),
            DB_HOST="127.0.0.1", DB_PORT="1", DB_SSLMODE="prefer",
            ALLOWED_HOSTS="fs-probe.invalid", FRONTEND_URL="https://fs-probe.invalid",
            CORS_ALLOWED_ORIGINS="https://fs-probe.invalid",
            CSRF_TRUSTED_ORIGINS="https://fs-probe.invalid",
            EMAIL_HOST="smtp.fs-probe.invalid", EMAIL_PORT="587", EMAIL_USE_TLS="True",
            EMAIL_HOST_USER="probe@fs-probe.invalid", EMAIL_HOST_PASSWORD=secrets.token_hex(24),
            DEFAULT_FROM_EMAIL="probe@fs-probe.invalid", SERVER_EMAIL="probe@fs-probe.invalid",
            EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
            USE_HTTPS="True", USE_SECURE_PROXY_HEADER="True", SECURE_SSL_REDIRECT="True",
            SESSION_COOKIE_SECURE="True", SESSION_COOKIE_HTTPONLY="True",
            SESSION_COOKIE_SAMESITE="None", CSRF_COOKIE_SECURE="True",
            CSRF_COOKIE_HTTPONLY="False", CSRF_COOKIE_SAMESITE="None",
            PENDING_PURCHASE_POLL_ENABLED="false",
        )

    def probe(self, mode, paths):
        env = dict(self.env, DJANGO_ENV=mode, **paths)
        if mode in ("development", "test"):
            env["USE_SQLITE"] = "True"
        child = subprocess.run(
            [sys.executable, "-B", "-c", PROBE, str(self.settings), *PATH_KEYS],
            env=env, cwd=self.root, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(child.returncode, 0, child.stderr[-1500:])
        return json.loads(child.stdout)

    def test_absolute_overrides(self):
        for mode in ("production", "staging"):
            with self.subTest(mode=mode):
                result = self.probe(mode, self.paths)
                self.assertFalse(result["rejected"])
                self.assertEqual(result["paths"], self.paths)

    def test_import_does_not_create_storage(self):
        before = set(self.root.rglob("*"))
        self.assertFalse(self.probe("production", self.paths)["rejected"])
        self.assertEqual(set(self.root.rglob("*")), before)

    def test_development_and_test_defaults(self):
        for mode in ("development", "test"):
            with self.subTest(mode=mode):
                result = self.probe(mode, {})
                self.assertFalse(result["rejected"])
                self.assertEqual(result["paths"], {
                    "MEDIA_ROOT": str(self.root / "media"),
                    "STATIC_ROOT": str(self.root / "staticfiles"),
                    "PENDING_PURCHASE_LOG_FILE": str(self.root / "pending_purchases.log"),
                })

    def assert_rejected_paths(self, value):
        for mode in ("production", "staging"):
            # A valid control prevents unrelated configuration errors from passing this test.
            self.assertFalse(self.probe(mode, self.paths)["rejected"])
            for key in PATH_KEYS:
                with self.subTest(mode=mode, key=key, value=value):
                    result = self.probe(mode, {**self.paths, key: value})
                    self.assertTrue(result["rejected"], f"{mode} accepted invalid {key}")

    def test_empty_paths_rejected(self):
        self.assert_rejected_paths("")

    def test_relative_paths_rejected(self):
        self.assert_rejected_paths("relative/path")

    def test_startup_output_omits_configuration(self):
        result = self.probe("production", self.paths)
        self.assertFalse(result["rejected"])
        self.assertEqual(result["printed"], [])

    def test_hsts_is_disabled_by_default_for_production(self):
        result = self.probe("production", self.paths)
        self.assertEqual(result["hsts"], {
            "seconds": 0, "include_subdomains": False, "preload": False,
        })

    def test_hsts_can_be_staged_with_environment_values(self):
        env = dict(self.env, DJANGO_ENV="production", **self.paths)
        env.update(
            SECURE_HSTS_SECONDS="86400",
            SECURE_HSTS_INCLUDE_SUBDOMAINS="false",
            SECURE_HSTS_PRELOAD="false",
        )
        child = subprocess.run(
            [sys.executable, "-B", "-c", PROBE, str(self.settings), *PATH_KEYS],
            env=env, cwd=self.root, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(child.returncode, 0, child.stderr[-1500:])
        self.assertEqual(json.loads(child.stdout)["hsts"], {
            "seconds": 86400, "include_subdomains": False, "preload": False,
        })

    def test_hsts_preload_requires_safe_prerequisites(self):
        env = dict(self.env, DJANGO_ENV="production", **self.paths)
        env.update(
            SECURE_HSTS_SECONDS="86400",
            SECURE_HSTS_INCLUDE_SUBDOMAINS="false",
            SECURE_HSTS_PRELOAD="true",
        )
        child = subprocess.run(
            [sys.executable, "-B", "-c", PROBE, str(self.settings), *PATH_KEYS],
            env=env, cwd=self.root, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(child.returncode, 0, child.stderr[-1500:])
        self.assertTrue(json.loads(child.stdout)["rejected"])


if __name__ == "__main__":
    unittest.main()

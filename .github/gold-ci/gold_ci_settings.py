"""Disposable configuration exclusively for GitHub-hosted CI."""

import os
from pathlib import Path
from secrets import token_urlsafe

if os.environ.get("GITHUB_ACTIONS") != "true":
    raise RuntimeError("This configuration is for GitHub Actions only.")

ROOT = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
TEMP = Path(os.environ["RUNNER_TEMP"]).resolve() / "janeway-gold"
TEMP.mkdir(parents=True, exist_ok=True)
if Path.cwd().resolve() != ROOT:
    raise RuntimeError("Run from the checked-out repository root.")

PROJECT_DIR = str(ROOT)
BASE_DIR = str(ROOT / "src")
SECRET_KEY = token_urlsafe(64)
DEBUG = False
TEST_RUNNER = "django.test.runner.DiscoverRunner"
ALLOWED_HOSTS = [
    "testserver", "localhost", ".localhost", "journal.org", "press.org",
    "ojwithdomain.org", "ojwithpath.org", "repo.domain.com", "sitetest.org",
    "sitetestpress.org",
]
MEDIA_ROOT = str(TEMP / "media")
STATIC_ROOT = str(TEMP / "static")
FILE_UPLOAD_TEMP_DIR = str(TEMP / "uploads")
for directory in (MEDIA_ROOT, STATIC_ROOT, FILE_UPLOAD_TEMP_DIR):
    Path(directory).mkdir(parents=True, exist_ok=True)
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
LOGGING = {
    "version": 1, "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
}
ENABLE_OIDC = False

if os.environ.get("DB_VENDOR") == "postgres":
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "gold_ci", "USER": "gold_ci", "PASSWORD": "gold_ci_disposable",
        "HOST": "127.0.0.1", "PORT": "5432",
        "TEST": {"NAME": "gold_ci_test"},
    }}
else:
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": str(TEMP / "gold_ci.sqlite3"),
        "TEST": {"NAME": ":memory:"},
    }}

"""Run audited suites or real migration checks on a disposable runner."""
import os
import re
import socket
import sys
from pathlib import Path

from suites import SUITES

if len(sys.argv) == 4 and sys.argv[1] == "--verify-count":
    minimum = SUITES[sys.argv[2]][0]
    log = Path(sys.argv[3]).read_text(errors="replace")
    found = re.findall(r"^Found (\d+) test(?:\(s\)|s)?\.", log, re.M)
    ran = re.findall(r"^Ran (\d+) tests? in ", log, re.M)
    if len(found) != 1 or len(ran) != 1:
        raise SystemExit("Missing expected test-count output")
    if int(ran[0]) < minimum or ran[0] != found[0]:
        raise SystemExit(f"Expected at least {minimum}; found={found}; ran={ran}")
    if not re.search(r"^OK\s*$", log, re.M):
        raise SystemExit("Expected successful suite with no skips or expected failures")
    print(f"Verified {ran[0]} tests (baseline minimum {minimum}).")
    raise SystemExit(0)

assert os.environ.get("GITHUB_ACTIONS") == "true"
root = Path(os.environ["GITHUB_WORKSPACE"]).resolve()
runner = Path(os.environ["RUNNER_TEMP"]).resolve()
assert root == Path.cwd().resolve()
assert os.environ["JANEWAY_SETTINGS_MODULE"] == "gold_ci_settings"
sys.path[:0] = [str(root / ".github" / "gold-ci"), str(root / "src")]

assert len(sys.argv) == 2
mode = sys.argv[1]
db_vendor = os.environ["DB_VENDOR"]
assert db_vendor in {"postgres", "sqlite"}
if db_vendor == "postgres":
    # Python socket guard. libpq is additionally restricted by validated DB
    # settings; this is not a full OS-level network sandbox.
    def local_only(real):
        def connect(sock, address):
            if address != ("127.0.0.1", 5432):
                raise OSError("Outside CI database connection blocked")
            return real(sock, address)
        return connect
    socket.socket.connect = local_only(socket.socket.connect)
    socket.socket.connect_ex = local_only(socket.socket.connect_ex)
else:
    def blocked(*args, **kwargs):
        raise OSError("External network blocked in CI test runner")
    socket.socket.connect = blocked
    socket.socket.connect_ex = blocked
    socket.create_connection = blocked

if mode == "migrations":
    assert db_vendor == "postgres"
    sys.argv = [str(root / "src/manage.py"), "migrate", "--noinput"]
else:
    sys.argv = [str(root / "src/manage.py"), "test", *SUITES[mode][1],
                "--noinput", "--verbosity", "2"]

from utils import load_janeway_settings
load_janeway_settings()

from django.conf import settings
from django.core.management import call_command, execute_from_command_line

db = settings.DATABASES["default"]
assert set(settings.DATABASES) == {"default"}
assert settings.EMAIL_BACKEND == "django.core.mail.backends.locmem.EmailBackend"
assert settings.CACHES["default"]["BACKEND"] == "django.core.cache.backends.locmem.LocMemCache"
assert Path(settings.MEDIA_ROOT).resolve().is_relative_to(runner)
if db_vendor == "postgres":
    assert db["ENGINE"] == "django.db.backends.postgresql"
    assert (db["HOST"], db["PORT"], db["NAME"], db["USER"]) == (
        "127.0.0.1", "5432", "gold_ci", "gold_ci",
    )
    assert db["TEST"]["NAME"] == "gold_ci_test"
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_database(), current_user")
        assert cursor.fetchone() == ("gold_ci", "gold_ci")
    connection.close()
else:
    assert db["ENGINE"] == "django.db.backends.sqlite3"
    assert Path(db["NAME"]).resolve().is_relative_to(runner)
    assert db["TEST"]["NAME"] == ":memory:"

if mode == "migrations":
    assert not getattr(settings, "MIGRATION_MODULES", {})
    call_command("check")
    call_command("makemigrations", check=True, dry_run=True)
    call_command("migrate", interactive=False)
    call_command("migrate", check_unapplied=True, interactive=False)
else:
    execute_from_command_line(sys.argv)

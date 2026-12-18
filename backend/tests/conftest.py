"""Session guard: backend tests open their PostgreSQL connections straight from
DATABASE_URL / DATABASE_URL_SYNC, which inside the compose stack (and in the
repo .env) name the live database."""

import os
import re

import pytest

TEST_DB = {"host": "127.0.0.1", "port": "5434", "dbname": "cloudaitrading_test"}


def _test_db_refusal(dsn: str) -> str | None:
    """None when ``dsn`` targets the throwaway postgres-test DB, else the refusal
    message. Judged on libpq's parsed fields, so a query parameter cannot fake the
    target; the message names only host:port/dbname, never credentials."""
    from psycopg.conninfo import conninfo_to_dict

    want = "{host}:{port}/{dbname}".format(**TEST_DB)
    try:
        parts = conninfo_to_dict(re.sub(r"^(postgres(?:ql)?)\+\w+://", r"\1://", dsn))
    except Exception:
        return f"refusing an unparseable DSN — backend tests run only on {want}: use `make test-backend`"
    if (all(parts.get(k) == v for k, v in TEST_DB.items())
            and parts.get("hostaddr", TEST_DB["host"]) == TEST_DB["host"]):
        return None
    got = f"{parts.get('hostaddr') or parts.get('host')}:{parts.get('port')}/{parts.get('dbname')}"
    return f"refusing DB '{got}' — backend tests run only on {want}: use `make test-backend`"


def pytest_configure(config) -> None:
    """Refuse before collection, so no test module is imported and nothing connects.
    The app engines read the same URLs through Settings, which also loads ``.env``
    from the cwd (the repo-root one names live), so the values Settings resolves
    are judged too. A URL nobody set — env or ``.env`` — is left to the per-test
    fail/skip (CAT_NO_PG)."""
    for var in ("DATABASE_URL", "DATABASE_URL_SYNC"):
        dsn = os.environ.get(var)
        refusal = dsn and _test_db_refusal(dsn)
        if refusal:
            pytest.exit(f"{var}: {refusal}", returncode=pytest.ExitCode.USAGE_ERROR)

    from app.config import get_settings

    settings = get_settings()
    for var in ("DATABASE_URL", "DATABASE_URL_SYNC"):
        dsn = getattr(settings, var)
        refusal = var in settings.model_fields_set and dsn and _test_db_refusal(dsn)
        if refusal:
            pytest.exit(f"app settings {var} (env or {os.path.abspath('.env')}): {refusal}",
                        returncode=pytest.ExitCode.USAGE_ERROR)

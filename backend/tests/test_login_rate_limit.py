"""POST /api/v1/auth/login allows 5 attempts per minute per client; the
OpenAPI schema, Swagger UI and ReDoc exist only when DEBUG is on.

No DB: AuthService.authenticate is stubbed to reject every attempt, so each
counted request is a 401 until the app-wide limiter answers 429. The limiter
keeps its counters in memory, so it is reset around every test. The docs
URLs are fixed when app.main is imported, so those cases run in a fresh
interpreter.
"""

from pathlib import Path
import os
import subprocess
import sys

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings
from app.core.exceptions import CredentialsException
from app.core.middleware import limiter, setup_middleware
from app.database import get_db
from app.modules.auth import router as auth_router_module
from app.modules.auth.router import router as auth_router

_LOGIN = "/api/v1/auth/login"
_REGISTER = "/api/v1/auth/register"
_LOGIN_BODY = {"email": "zztest@example.com", "password": "wrong-password"}
_REGISTER_BODY = {"name": "ZZTest", "email": "zztest@example.com", "password": "sup3rsecret!"}


@pytest.fixture
def client(monkeypatch):
    async def _reject(db, email, password):
        raise CredentialsException(detail="Invalid email or password")

    monkeypatch.setattr(
        auth_router_module.AuthService, "authenticate", staticmethod(_reject)
    )
    app = FastAPI()
    setup_middleware(app)
    app.include_router(auth_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: None
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def _reset_limiter_and_settings():
    limiter.reset()
    get_settings.cache_clear()
    yield
    limiter.reset()
    get_settings.cache_clear()


def test_sixth_login_in_a_minute_is_rate_limited(client):
    for _ in range(5):
        assert client.post(_LOGIN, json=_LOGIN_BODY).status_code == 401
    resp = client.post(_LOGIN, json=_LOGIN_BODY)
    assert resp.status_code == 429
    assert "5 per 1 minute" in resp.json()["error"]


def test_invalid_body_does_not_use_up_the_limit(client):
    for _ in range(6):
        bad = client.post(_LOGIN, json={"email": "not-an-email", "password": "x"})
        assert bad.status_code == 422
    assert client.post(_LOGIN, json=_LOGIN_BODY).status_code == 401


def test_register_is_not_limited_by_login(client, monkeypatch):
    monkeypatch.setenv("ALLOW_REGISTER", "false")
    for _ in range(5):
        client.post(_LOGIN, json=_LOGIN_BODY)
    assert client.post(_LOGIN, json=_LOGIN_BODY).status_code == 429
    resp = client.post(_REGISTER, json=_REGISTER_BODY)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "Registration is disabled"


def _docs_urls(debug: str) -> list[str]:
    probe = ("import app.main as m; "
             "print(m.app.openapi_url, m.app.docs_url, m.app.redoc_url)")
    env = {**os.environ, "DEBUG": debug}
    return subprocess.run([sys.executable, "-c", probe], env=env,
                          cwd=Path(__file__).resolve().parents[1],
                          capture_output=True, text=True, check=True).stdout.split()


def test_docs_and_schema_are_off_without_debug():
    assert _docs_urls("false") == ["None", "None", "None"]


def test_docs_and_schema_are_served_with_debug():
    assert _docs_urls("true") == ["/openapi.json", "/api/docs", "/api/redoc"]

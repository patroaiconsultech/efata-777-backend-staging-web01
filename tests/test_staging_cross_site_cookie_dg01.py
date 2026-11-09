"""AO-01: staging-only cross-site cookie profile and CSRF guard regression.

No login, tenant writes, paid calls or remote services.
"""
from pathlib import Path
from fastapi.testclient import TestClient
import orkio_v2.main as main_module

def test_staging_template_proposes_cross_site_secure_cookie():
    config = Path(".env.railway.staging.example").read_text(encoding="utf-8")
    assert "PLATFORM_NATIVE_SESSION_COOKIE_SECURE=true" in config
    assert "PLATFORM_NATIVE_SESSION_COOKIE_SAMESITE=none" in config
    assert "PLATFORM_AUTH_MODE=native_session" in config
    assert "PLATFORM_DEMO_IDENTITY_HEADERS_ENABLED=false" in config

def test_cross_site_cookie_requires_csrf_and_exact_origin(monkeypatch):
    if not main_module._allowed_origins:
        raise AssertionError("must configure at least one test origin")
    allowed = main_module._allowed_origins[0]
    monkeypatch.setattr(main_module.settings, "environment", "staging")
    monkeypatch.setattr(main_module.settings, "native_session_cookie_samesite", "none")
    monkeypatch.setattr(main_module.settings, "native_session_cookie_secure", True)

    with TestClient(main_module.app, base_url="https://testserver") as client:
        health = client.get("/api/v2/health", headers={"Origin": allowed})
        cookie = health.headers.get("set-cookie", "").lower()
        assert "patroai_csrf=" in cookie
        assert "samesite=none" in cookie
        assert "secure" in cookie

        # Even from an allowed origin, a state-changing call without a
        # correctly paired CSRF header must fail before reaching auth logic.
        no_csrf = client.post(
            "/api/v2/auth/login", headers={"Origin": allowed},
            json={"email": "synthetic@example.invalid", "password": "not-a-secret"},
        )
        assert no_csrf.status_code == 403
        assert no_csrf.json() == {"detail": "CSRF_TOKEN_INVALID"}
        assert no_csrf.headers["access-control-allow-origin"] == allowed

        untrusted = client.post(
            "/api/v2/auth/login",
            headers={
                "Origin": "https://not-allowlisted.invalid",
                "X-ORKIO-CSRF": "synthetic",
            },
            json={"email": "synthetic@example.invalid", "password": "not-a-secret"},
        )
        assert untrusted.status_code == 403
        assert untrusted.json() == {"detail": "CSRF_ORIGIN_INVALID"}
        assert "access-control-allow-origin" not in untrusted.headers

def test_production_cookie_profile_is_not_changed_by_this_delta():
    # The patch changes only the explicit staging example, not Settings defaults.
    from orkio_v2.config import Settings
    field = Settings.model_fields["native_session_cookie_samesite"]
    assert field.default == "lax"

"""Verrou du switcher de comptes de démo par code (DEV_SWITCH_KEY)."""

import pytest
from pydantic import SecretStr

from config import settings

CODE = "code-de-test-staging"
SWITCHER_MARK = b"Switcher compte (DEV)"
# Les comptes ne sont listés qu'une fois le navigateur déverrouillé.
ACCOUNTS_MARK = b"alice@acme-solutions.fr"
CODE_FIELD = b'name="code"'


@pytest.fixture
def demo_client(app, monkeypatch):
    # `app` migre et remplit la base ; on construit une seconde app avec le
    # mode démo, lu par create_app() au démarrage.
    monkeypatch.setenv("ENABLE_DEMO_SEED", "1")
    monkeypatch.setattr(settings, "dev_switch_key", SecretStr(CODE))
    from app import create_app

    demo_app = create_app()
    demo_app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    return demo_app.test_client()


def _unlock(client, code=CODE):
    return client.post("/dev/unlock", data={"code": code})


def test_locked_switcher_asks_for_the_code_on_every_page(demo_client):
    page = demo_client.get("/login").data
    assert SWITCHER_MARK in page
    assert CODE_FIELD in page
    assert ACCOUNTS_MARK not in page


def test_switch_refused_while_locked(demo_client):
    resp = demo_client.post(
        "/dev/switch-account", data={"email": "alice@acme-solutions.fr"}
    )
    assert resp.status_code == 404


def test_wrong_code_keeps_switcher_locked(demo_client):
    resp = _unlock(demo_client, code="mauvais-code")
    assert resp.status_code == 403
    assert demo_client.get_cookie("dev_switch_unlock") is None
    assert ACCOUNTS_MARK not in demo_client.get("/login").data


def test_right_code_unlocks_switcher(demo_client):
    resp = _unlock(demo_client)
    assert resp.status_code == 302
    assert demo_client.get_cookie("dev_switch_unlock") is not None
    assert ACCOUNTS_MARK in demo_client.get("/login").data
    resp = demo_client.post(
        "/dev/switch-account", data={"email": "alice@acme-solutions.fr"}
    )
    assert resp.status_code == 302


def test_cookie_does_not_carry_the_code(demo_client):
    _unlock(demo_client)
    assert CODE not in demo_client.get_cookie("dev_switch_unlock").value


def test_changing_the_code_revokes_unlocked_browsers(demo_client, monkeypatch):
    _unlock(demo_client)
    monkeypatch.setattr(settings, "dev_switch_key", SecretStr("nouveau-code"))
    assert ACCOUNTS_MARK not in demo_client.get("/login").data
    resp = demo_client.post(
        "/dev/switch-account", data={"email": "alice@acme-solutions.fr"}
    )
    assert resp.status_code == 404


def test_forged_cookie_is_refused(demo_client):
    demo_client.set_cookie("dev_switch_unlock", "forged.value.sig")
    assert ACCOUNTS_MARK not in demo_client.get("/login").data


def test_lock_hides_switcher_again(demo_client):
    _unlock(demo_client)
    demo_client.post("/dev/lock")
    assert ACCOUNTS_MARK not in demo_client.get("/login").data


def test_without_code_switcher_stays_open_for_local_dev(demo_client, monkeypatch):
    monkeypatch.setattr(settings, "dev_switch_key", None)
    assert ACCOUNTS_MARK in demo_client.get("/login").data
    assert demo_client.get("/dev/unlock").status_code == 404


def test_unlock_form_shown_to_signed_in_user(demo_client):
    # base.html renders another block for a signed-in user.
    resp = demo_client.post(
        "/login", data={"email": "alice@test.local", "password": "testpass"}
    )
    assert resp.status_code == 302
    page = demo_client.get("/dev/unlock")
    assert page.status_code == 200
    assert b'name="code"' in page.data


def test_code_from_the_switcher_returns_to_the_same_page(demo_client):
    resp = demo_client.post("/dev/unlock", data={"code": CODE, "next": "/login"})
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/login")
    assert ACCOUNTS_MARK in demo_client.get("/login").data


def test_wrong_code_from_the_switcher_returns_to_the_same_page(demo_client):
    resp = demo_client.post(
        "/dev/unlock", data={"code": "mauvais-code", "next": "/login"}
    )
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/login")
    assert demo_client.get_cookie("dev_switch_unlock") is None


@pytest.mark.parametrize(
    "target", ["//evil.example.com/x", "https://evil.example.com", "/\\evil"]
)
def test_unlock_never_redirects_off_site(demo_client, target):
    resp = demo_client.post("/dev/unlock", data={"code": CODE, "next": target})
    assert "evil" not in resp.headers["Location"]

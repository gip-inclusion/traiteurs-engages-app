"""Verrou du switcher de comptes de démo par code (DEV_SWITCH_KEY)."""

import pytest
from pydantic import SecretStr

from config import settings

CODE = "code-de-test-staging"
SWITCHER_MARK = b"Switcher compte (DEV)"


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


def test_switcher_hidden_and_switch_refused_while_locked(demo_client):
    assert SWITCHER_MARK not in demo_client.get("/login").data
    resp = demo_client.post(
        "/dev/switch-account", data={"email": "alice@acme-solutions.fr"}
    )
    assert resp.status_code == 404


def test_wrong_code_keeps_switcher_locked(demo_client):
    resp = _unlock(demo_client, code="mauvais-code")
    assert resp.status_code == 403
    assert demo_client.get_cookie("dev_switch_unlock") is None
    assert SWITCHER_MARK not in demo_client.get("/login").data


def test_right_code_unlocks_switcher(demo_client):
    resp = _unlock(demo_client)
    assert resp.status_code == 302
    assert demo_client.get_cookie("dev_switch_unlock") is not None
    assert SWITCHER_MARK in demo_client.get("/login").data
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
    assert SWITCHER_MARK not in demo_client.get("/login").data
    resp = demo_client.post(
        "/dev/switch-account", data={"email": "alice@acme-solutions.fr"}
    )
    assert resp.status_code == 404


def test_forged_cookie_is_refused(demo_client):
    demo_client.set_cookie("dev_switch_unlock", "forged.value.sig")
    assert SWITCHER_MARK not in demo_client.get("/login").data


def test_lock_hides_switcher_again(demo_client):
    _unlock(demo_client)
    demo_client.post("/dev/lock")
    assert SWITCHER_MARK not in demo_client.get("/login").data


def test_without_code_switcher_stays_open_for_local_dev(demo_client, monkeypatch):
    monkeypatch.setattr(settings, "dev_switch_key", None)
    assert SWITCHER_MARK in demo_client.get("/login").data
    assert demo_client.get("/dev/unlock").status_code == 404

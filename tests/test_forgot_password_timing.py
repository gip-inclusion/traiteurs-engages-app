"""La durée de POST /forgot-password ne doit pas
révéler si l'adresse correspond à un compte actif."""

import time
import types

import bcrypt
import pytest
from sqlalchemy.orm import Session

ACTIVE_EMAIL = "alice@test.local"
UNKNOWN_EMAIL = "nobody-forgot-timing@example.invalid"


@pytest.fixture
def virtual_clock(monkeypatch):
    """Horloge de la route qui n'avance que par `sleep` et par un coût simulé :
    `kick_off_reset` et le commit pour toutes les adresses, l'envoi du courriel
    en plus pour un compte actif. Mesure déterministe, sans attente réelle."""
    from blueprints import auth
    from services import password_reset

    clock = types.SimpleNamespace(now=0.0, mail_error=None)

    def sleep(seconds):
        assert seconds >= 0
        clock.now += seconds

    clock.monotonic = lambda: clock.now
    clock.sleep = sleep
    monkeypatch.setattr(auth, "time", clock)

    real_kick_off_reset = password_reset.kick_off_reset
    real_send = password_reset.render_and_send_async
    real_commit = Session.commit

    def slow_kick_off_reset(db, *, email):
        clock.now += 0.1
        return real_kick_off_reset(db, email=email)

    def slow_send(**kwargs):
        clock.now += 0.15
        if clock.mail_error is not None:
            raise clock.mail_error
        return real_send(**kwargs)

    def slow_commit(self):
        clock.now += 0.2
        return real_commit(self)

    monkeypatch.setattr(password_reset, "kick_off_reset", slow_kick_off_reset)
    monkeypatch.setattr(password_reset, "render_and_send_async", slow_send)
    monkeypatch.setattr(Session, "commit", slow_commit)
    return clock


@pytest.mark.parametrize("email", [ACTIVE_EMAIL, UNKNOWN_EMAIL, ""])
def test_forgot_password_response_lasts_the_floor_duration(
    client, virtual_clock, email
):
    from blueprints.auth import FORGOT_MIN_DURATION_S

    resp = client.post("/forgot-password", data={"email": email})

    assert resp.status_code == 200
    assert virtual_clock.now == pytest.approx(FORGOT_MIN_DURATION_S)


def test_forgot_password_error_still_lasts_the_floor_duration(client, virtual_clock):
    from blueprints.auth import FORGOT_MIN_DURATION_S

    virtual_clock.mail_error = ConnectionError("broker unavailable")
    with pytest.raises(ConnectionError):
        client.post("/forgot-password", data={"email": ACTIVE_EMAIL})

    assert virtual_clock.now == pytest.approx(FORGOT_MIN_DURATION_S)


@pytest.mark.parametrize("email", [ACTIVE_EMAIL, UNKNOWN_EMAIL])
def test_forgot_password_response_waits_the_floor_in_real_time(client, email):
    from blueprints.auth import FORGOT_MIN_DURATION_S

    started = time.perf_counter()
    resp = client.post("/forgot-password", data={"email": email})
    elapsed = time.perf_counter() - started

    assert resp.status_code == 200
    assert elapsed >= FORGOT_MIN_DURATION_S


def test_kick_off_reset_hashes_for_every_branch(app, monkeypatch):
    from database import session_factory
    from services import password_reset

    calls = []
    real_hashpw = bcrypt.hashpw

    def _counting_hashpw(*args, **kwargs):
        calls.append(args)
        return real_hashpw(*args, **kwargs)

    monkeypatch.setattr(password_reset.bcrypt, "hashpw", _counting_hashpw)

    s = session_factory()
    try:
        with app.test_request_context():
            password_reset.kick_off_reset(s, email=ACTIVE_EMAIL)
            active_calls = len(calls)
            password_reset.kick_off_reset(s, email=UNKNOWN_EMAIL)
            unknown_calls = len(calls) - active_calls
        s.rollback()
    finally:
        s.close()

    assert active_calls == unknown_calls == 1

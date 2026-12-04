"""La durée de POST /forgot-password ne doit pas
révéler si l'adresse correspond à un compte actif."""

import bcrypt

ACTIVE_EMAIL = "alice@test.local"
UNKNOWN_EMAIL = "nobody-forgot-timing@example.invalid"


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

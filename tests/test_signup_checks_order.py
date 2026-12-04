"""Un formulaire d'inscription invalide reçoit le même message, que
l'adresse ait déjà un compte ou non."""

import re

import pytest

EXISTING = "alice@test.local"
UNKNOWN = "signup-order-new@test.local"


def _payload(email, **overrides):
    return {
        "role": "client_admin",
        "email": email,
        "password": "Sup3r-Secret-Passw0rd",
        "first_name": "Jeanne",
        "last_name": "Martin",
        "siret": "99990000000001",
        "accept_terms": "on",
        **overrides,
    }


def _body(resp):
    return re.sub(r"\s+", " ", resp.get_data(as_text=True))


def _user_count(email):
    from sqlalchemy import func, select

    from database import session_factory
    from models import User

    s = session_factory()
    try:
        return s.scalar(select(func.count(User.id)).where(User.email == email))
    finally:
        s.close()


@pytest.mark.parametrize(
    "overrides,message",
    [
        ({"role": "inconnu"}, "Type de compte invalide."),
        ({"role": "caterer"}, "Le nom du traiteur et le type de structure"),
        (
            {"role": "caterer", "caterer_name": "Traiteur", "structure_type": ""},
            "Le nom du traiteur et le type de structure",
        ),
        (
            {"role": "caterer", "caterer_name": "Traiteur", "structure_type": "X" * 12},
            "Type de structure invalide.",
        ),
    ],
    ids=[
        "invalid-role",
        "caterer-without-fields",
        "caterer-without-structure",
        "caterer-unknown-structure",
    ],
)
def test_invalid_signup_same_response_for_known_and_unknown_email(
    client, overrides, message
):
    known = client.post("/signup", data=_payload(EXISTING, **overrides))
    unknown = client.post("/signup", data=_payload(UNKNOWN, **overrides))

    assert known.status_code == unknown.status_code == 200
    assert message in _body(known)
    assert _body(known) == _body(unknown)
    assert _user_count(UNKNOWN) == 0

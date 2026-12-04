"""Un SIRET ne
contient que des chiffres ASCII."""

import uuid

import pytest
from sqlalchemy import select

FULLWIDTH_SIX = "６"
LOOKALIKE = "9368427038099" + FULLWIDTH_SIX


@pytest.mark.parametrize(
    "value,expected",
    [
        ("93684270380996", True),
        (LOOKALIKE, False),
        ("٩٣٦٨٤٢٧٠٣٨٠٩٩٦", False),
        ("9368427038099", False),
        ("936842703809966", False),
        (" 9368427038099", False),
        ("", False),
        (None, False),
    ],
)
def test_is_valid_siret(value, expected):
    from services.siret import is_valid_siret

    assert is_valid_siret(value) is expected


def test_signup_refuses_a_siret_with_non_ascii_digits(client):
    from database import session_factory
    from models import Company, User

    email = f"twin-{uuid.uuid4().hex[:8]}@test.local"
    resp = client.post(
        "/signup",
        data={
            "role": "client_admin",
            "email": email,
            "password": "VeryStrongPw1!",
            "first_name": "Twin",
            "last_name": "Test",
            "siret": LOOKALIKE,
            "accept_terms": "on",
        },
    )
    assert resp.status_code == 200
    s = session_factory()
    try:
        assert s.scalar(select(User).where(User.email == email)) is None
        assert s.scalar(select(Company).where(Company.siret == LOOKALIKE)) is None
    finally:
        s.close()


def test_company_settings_refuse_a_siret_with_non_ascii_digits(client, login):
    from database import session_factory
    from models import Company, User

    login("alice@test.local")
    resp = client.post("/client/settings", data={"siret": LOOKALIKE})
    assert resp.status_code == 400
    s = session_factory()
    try:
        alice = s.scalar(select(User).where(User.email == "alice@test.local"))
        assert s.get(Company, alice.company_id).siret == "12345678901234"
    finally:
        s.close()


def test_admin_caterer_form_refuses_a_siret_with_non_ascii_digits(app):
    from forms.caterer import AdminCatererForm

    with app.test_request_context(method="POST", data={"siret": LOOKALIKE}):
        form = AdminCatererForm()
        assert not form.validate()
        assert "siret" in form.errors


def test_cli_lists_structures_with_an_invalid_siret(app):
    from cli import list_invalid_sirets
    from database import session_factory
    from models import Company

    s = session_factory()
    try:
        twin = Company(name="Twin Co", siret=LOOKALIKE)
        s.add(twin)
        s.commit()
        twin_id = twin.id
    finally:
        s.close()
    try:
        result = app.test_cli_runner().invoke(list_invalid_sirets)
        assert result.exit_code == 0
        assert str(twin_id) in result.output
        assert "ACME Test" not in result.output
    finally:
        s = session_factory()
        try:
            s.execute(Company.__table__.delete().where(Company.id == twin_id))
            s.commit()
        finally:
            s.close()

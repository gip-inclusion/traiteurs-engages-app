"""Prénom et nom limités à des noms plausibles."""

import uuid

import pytest

from services.person_names import normalize_person_name, person_name_error


@pytest.mark.parametrize(
    "name",
    ["Élodie", "Jean-Marc", "O'Connor", "d’Arc", "Marie Claire", "Ngô", "Le Gall"],
)
def test_plausible_names_are_accepted(name):
    assert person_name_error(normalize_person_name(name)) is None


@pytest.mark.parametrize(
    "name",
    [
        "bbtest Appelez le 01 23 45 67 89 pour valider votre compte .",
        "Avis compte 0102030405",
        "https://example.com",
        "example.com",
        "contact@example",
        "St. John",
        "-Jean",
        "Jean-",
        "{{7*7}}",
        "Jean_Marc",
        "A" * 51,
    ],
)
def test_implausible_names_are_refused(name):
    assert person_name_error(normalize_person_name(name)) is not None


def test_signup_refuses_phone_number_in_first_name(client):
    from sqlalchemy import select

    from database import session_factory
    from models import User

    email = f"name-{uuid.uuid4().hex[:8]}@test.local"
    resp = client.post(
        "/signup",
        data={
            "role": "client_admin",
            "email": email,
            "password": "VeryStrongPw1!",
            "first_name": "Appelez le 01 23 45 67 89",
            "last_name": "Test",
            "siret": "99980000000042",
            "accept_terms": "on",
        },
    )
    assert resp.status_code == 200
    s = session_factory()
    try:
        assert s.scalar(select(User).where(User.email == email)) is None
    finally:
        s.close()


def test_membership_notification_does_not_embed_the_free_name(client):
    from sqlalchemy import delete, select

    from database import session_factory
    from models import (
        Company,
        CompanyEmployee,
        MembershipStatus,
        Notification,
        User,
        UserRole,
    )

    siret = "99960000000007"
    email = f"name-notif-{uuid.uuid4().hex[:8]}@test.local"
    s = session_factory()
    try:
        company = Company(name="Notif Co", siret=siret)
        s.add(company)
        s.flush()
        admin = User(
            email=f"notif-admin-{uuid.uuid4().hex[:8]}@test.local",
            password_hash="x",
            first_name="Ad",
            last_name="Min",
            role=UserRole.client_admin,
            company_id=company.id,
            membership_status=MembershipStatus.active,
        )
        s.add(admin)
        s.commit()
        company_id, admin_id = company.id, admin.id
    finally:
        s.close()

    resp = client.post(
        "/signup",
        data={
            "role": "client_admin",
            "email": email,
            "password": "VeryStrongPw1!",
            "first_name": "Appelez Vite Le Support",
            "last_name": "Test",
            "siret": siret,
            "accept_terms": "on",
        },
    )
    assert resp.status_code == 302
    s = session_factory()
    try:
        notes = s.scalars(
            select(Notification).where(Notification.user_id == admin_id)
        ).all()
        assert notes, "the company admin must be notified"
        for note in notes:
            assert "Appelez" not in note.body
            assert email in note.body
        s.execute(delete(Notification).where(Notification.user_id == admin_id))
        s.execute(
            delete(CompanyEmployee).where(CompanyEmployee.company_id == company_id)
        )
        s.execute(delete(User).where(User.company_id == company_id))
        s.execute(delete(Company).where(Company.id == company_id))
        s.commit()
    finally:
        s.close()

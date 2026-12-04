import datetime as _dt

import pytest
from sqlalchemy import func


def _seed_request_with_quote(status_literal: str, valid_until=None):
    from decimal import Decimal
    from sqlalchemy import select

    from database import session_factory
    from models import (
        Caterer,
        Company,
        Quote,
        QuoteRequest,
        QuoteRequestStatus,
        QuoteStatus,
        User,
    )

    status = QuoteStatus(status_literal)

    s = session_factory()
    try:
        acme = s.scalar(select(Company).where(Company.siret == "12345678901234"))
        caterer = s.scalar(select(Caterer).where(Caterer.siret == "98765432109876"))
        alice = s.scalar(select(User).where(User.email == "alice@test.local"))

        qr = QuoteRequest(
            company_id=acme.id,
            user_id=alice.id,
            guest_count=10,
            status=QuoteRequestStatus.sent_to_caterers,
            event_address="1 rue Test",
            event_city="Paris",
            event_zip_code="75001",
            event_date=_dt.date.today() + _dt.timedelta(days=30),
        )
        s.add(qr)
        s.flush()

        quote = Quote(
            quote_request_id=qr.id,
            caterer_id=caterer.id,
            reference=f"DEVIS-TST-{qr.id.hex[:6].upper()}",
            total_amount_ht=Decimal("100"),
            status=status,
            valid_until=valid_until,
        )
        s.add(quote)
        s.commit()
        return qr.id, quote.id
    finally:
        s.close()


def _order_exists_for_quote(quote_id) -> bool:
    from sqlalchemy import select

    from database import session_factory
    from models import Order

    s = session_factory()
    try:
        return s.scalar(select(Order).where(Order.quote_id == quote_id)) is not None
    finally:
        s.close()


def test_accepting_draft_quote_does_not_create_order(client, login):
    qr_id, quote_id = _seed_request_with_quote("draft")
    login("alice@test.local")
    resp = client.post(
        f"/client/requests/{qr_id}/accept-quote",
        data={"quote_id": str(quote_id)},
    )
    assert resp.status_code in (302, 400, 404), resp.status_code
    assert not _order_exists_for_quote(quote_id), (
        "draft quote should never be acceptable — no Order should exist"
    )


def test_accepting_refused_quote_does_not_create_order(client, login):
    qr_id, quote_id = _seed_request_with_quote("refused")
    login("alice@test.local")
    resp = client.post(
        f"/client/requests/{qr_id}/accept-quote",
        data={"quote_id": str(quote_id)},
    )
    assert resp.status_code in (302, 400, 404)
    assert not _order_exists_for_quote(quote_id)


def test_accepting_expired_quote_does_not_create_order(client, login):
    yesterday = _dt.date.today() - _dt.timedelta(days=1)
    qr_id, quote_id = _seed_request_with_quote("sent", valid_until=yesterday)
    login("alice@test.local")
    resp = client.post(
        f"/client/requests/{qr_id}/accept-quote",
        data={"quote_id": str(quote_id)},
    )
    assert resp.status_code in (302, 400, 404)
    assert not _order_exists_for_quote(quote_id), "expired quote must not be acceptable"


def test_accepting_sent_quote_creates_order(client, login):
    tomorrow = _dt.date.today() + _dt.timedelta(days=7)
    qr_id, quote_id = _seed_request_with_quote("sent", valid_until=tomorrow)
    login("alice@test.local")
    resp = client.post(
        f"/client/requests/{qr_id}/accept-quote",
        data={"quote_id": str(quote_id)},
    )
    assert resp.status_code in (200, 302), resp.status_code
    assert _order_exists_for_quote(quote_id)


def test_client_user_can_accept_quote(client, login):
    tomorrow = _dt.date.today() + _dt.timedelta(days=7)
    qr_id, quote_id = _seed_request_with_quote("sent", valid_until=tomorrow)
    login("bob@test.local")
    resp = client.post(
        f"/client/requests/{qr_id}/accept-quote",
        data={"quote_id": str(quote_id)},
    )
    assert resp.status_code in (200, 302), resp.status_code
    assert _order_exists_for_quote(quote_id)


def test_client_user_can_refuse_quote(client, login):
    tomorrow = _dt.date.today() + _dt.timedelta(days=7)
    qr_id, quote_id = _seed_request_with_quote("sent", valid_until=tomorrow)
    login("bob@test.local")
    resp = client.post(
        f"/client/requests/{qr_id}/refuse-quote",
        data={"quote_id": str(quote_id), "reason": "trop cher"},
    )
    assert resp.status_code in (200, 302), resp.status_code


def _states(qr_id, quote_id):
    from sqlalchemy import select

    from database import session_factory
    from models import Notification, Order, Quote, QuoteRequest

    s = session_factory()
    try:
        order = s.scalar(select(Order).where(Order.quote_id == quote_id))
        refused_notifications = s.scalar(
            select(func.count(Notification.id)).where(
                Notification.type == "quote_refused",
                Notification.related_entity_id == qr_id,
            )
        )
        return (
            s.get(Quote, quote_id).status,
            s.get(QuoteRequest, qr_id).status,
            order.status if order else None,
            refused_notifications,
        )
    finally:
        s.close()


def test_accepted_quote_cannot_be_refused(client, login):
    tomorrow = _dt.date.today() + _dt.timedelta(days=7)
    qr_id, quote_id = _seed_request_with_quote("sent", valid_until=tomorrow)
    login("alice@test.local")
    resp = client.post(
        f"/client/requests/{qr_id}/accept-quote",
        data={"quote_id": str(quote_id)},
    )
    assert resp.status_code == 302, resp.status_code

    resp = client.post(
        f"/client/requests/{qr_id}/refuse-quote",
        data={"quote_id": str(quote_id), "refusal_reason": "finalement non"},
    )
    assert resp.status_code == 302, resp.status_code
    assert _states(qr_id, quote_id) == ("accepted", "completed", "confirmed", 0)


@pytest.mark.parametrize("status", ["refused", "expired", "superseded"])
def test_closed_quote_cannot_be_refused(client, login, status):
    qr_id, quote_id = _seed_request_with_quote(status)
    login("alice@test.local")
    resp = client.post(
        f"/client/requests/{qr_id}/refuse-quote",
        data={"quote_id": str(quote_id), "refusal_reason": "non"},
    )
    assert resp.status_code == 302, resp.status_code
    assert _states(qr_id, quote_id) == (status, "sent_to_caterers", None, 0)

"""Modification d'une commande « à venir ».

Le traiteur crée une version v+1 du devis accepté (`revises_order_id`),
l'envoie ; la commande garde son devis jusqu'à ce que le client accepte la
nouvelle version. Refus, livraison ou date de prestation passée : la
commande initiale s'applique.
"""

from __future__ import annotations

import datetime as _dt
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from models import (
    Caterer,
    Company,
    Notification,
    Order,
    OrderStatus,
    QRCStatus,
    Quote,
    QuoteLine,
    QuoteRequest,
    QuoteRequestCaterer,
    QuoteRequestStatus,
    QuoteStatus,
    User,
)
from services import workflow

_CATERER_SIRET = "98765432109876"


@pytest.fixture
def session(app):
    from database import session_factory

    s = session_factory()
    try:
        yield s
    finally:
        s.rollback()
        s.close()


def _seed_order(s, *, delivery_in_days=10) -> uuid.UUID:
    """Commande « à venir » sur un devis accepté de deux lignes."""
    acme = s.scalar(select(Company).where(Company.siret == "12345678901234"))
    alice = s.scalar(select(User).where(User.email == "alice@test.local"))
    caterer = s.scalar(select(Caterer).where(Caterer.siret == _CATERER_SIRET))
    delivery = _dt.date.today() + _dt.timedelta(days=delivery_in_days)

    qr = QuoteRequest(
        company_id=acme.id,
        user_id=alice.id,
        guest_count=20,
        status=QuoteRequestStatus.completed,
        is_compare_mode=False,
        event_date=delivery,
        event_address="1 rue Test",
        event_city="Paris",
        event_zip_code="75001",
    )
    s.add(qr)
    s.flush()
    s.add(
        QuoteRequestCaterer(
            quote_request_id=qr.id,
            caterer_id=caterer.id,
            status=QRCStatus.transmitted_to_client,
        )
    )
    quote = Quote(
        quote_request_id=qr.id,
        caterer_id=caterer.id,
        reference=f"DEVIS-REV-{qr.id.hex[:8]}",
        total_amount_ht=Decimal("300.00"),
        extra_info="Bon de commande 42",
        valid_until=_dt.date.today() - _dt.timedelta(days=5),
        status=QuoteStatus.accepted,
    )
    s.add(quote)
    s.flush()
    s.add_all(
        [
            QuoteLine(
                quote_id=quote.id,
                position=0,
                description="Plateau repas",
                quantity=Decimal("20"),
                unit_price_ht=Decimal("12.50"),
            ),
            QuoteLine(
                quote_id=quote.id,
                position=1,
                description="Boissons",
                quantity=Decimal("1"),
                unit_price_ht=Decimal("50.00"),
            ),
        ]
    )
    order = Order(
        quote_id=quote.id,
        client_admin_id=alice.id,
        status=OrderStatus.confirmed,
        delivery_date=delivery,
        delivery_address="1 rue Test, 75001 Paris",
    )
    s.add(order)
    s.flush()
    return order.id


def _caterer(s) -> Caterer:
    return s.scalar(select(Caterer).where(Caterer.siret == _CATERER_SIRET))


def _alice(s) -> User:
    return s.scalar(select(User).where(User.email == "alice@test.local"))


def _start_and_send(s, order_id) -> Quote:
    caterer = _caterer(s)
    revision = workflow.start_order_revision(s, order_id=order_id, caterer=caterer)
    revision.lines[0].quantity = Decimal("25")
    s.flush()
    workflow.submit_quote(
        s,
        request_id=revision.quote_request_id,
        quote_id=revision.id,
        caterer=caterer,
    )
    s.flush()
    return revision


def _delete_seeded_order(order_id):
    from database import session_factory

    s = session_factory()
    try:
        order = s.get(Order, order_id)
        if order is None:
            return
        qr_id = order.quote.quote_request_id
        quote_ids = s.scalars(
            select(Quote.id).where(Quote.quote_request_id == qr_id)
        ).all()
        s.execute(
            Notification.__table__.delete().where(
                Notification.related_entity_id.in_([order_id, *quote_ids])
            )
        )
        s.execute(
            update(Quote).where(Quote.id.in_(quote_ids)).values(revises_order_id=None)
        )
        s.execute(Order.__table__.delete().where(Order.id == order_id))
        s.execute(QuoteLine.__table__.delete().where(QuoteLine.quote_id.in_(quote_ids)))
        s.execute(Quote.__table__.delete().where(Quote.id.in_(quote_ids)))
        s.execute(
            QuoteRequestCaterer.__table__.delete().where(
                QuoteRequestCaterer.quote_request_id == qr_id
            )
        )
        s.execute(QuoteRequest.__table__.delete().where(QuoteRequest.id == qr_id))
        s.commit()
    finally:
        s.close()


# --- workflow ---------------------------------------------------------------


def test_start_copies_accepted_quote_into_a_draft(session):
    order_id = _seed_order(session)
    order = session.get(Order, order_id)
    source = order.quote

    revision = workflow.start_order_revision(
        session, order_id=order_id, caterer=_caterer(session)
    )

    assert revision.status == QuoteStatus.draft
    assert revision.revises_order_id == order_id
    assert revision.supersedes_id == source.id
    assert revision.version == source.version + 1
    assert revision.extra_info == "Bon de commande 42"
    assert [(ln.description, ln.quantity) for ln in revision.lines] == [
        ("Plateau repas", Decimal("20")),
        ("Boissons", Decimal("1")),
    ]
    # Validité échue : vidée pour ne pas bloquer l'acceptation.
    assert revision.valid_until is None
    # Rejouer le bouton reprend le même brouillon.
    again = workflow.start_order_revision(
        session, order_id=order_id, caterer=_caterer(session)
    )
    assert again.id == revision.id


def test_sent_revision_leaves_the_order_untouched(session):
    order_id = _seed_order(session)
    original_quote_id = session.get(Order, order_id).quote_id

    revision = _start_and_send(session, order_id)

    assert revision.status == QuoteStatus.sent
    order = session.get(Order, order_id)
    assert order.quote_id == original_quote_id
    assert order.quote.status == QuoteStatus.accepted
    notified = session.scalars(
        select(Notification.user_id).where(
            Notification.related_entity_id == order_id,
            Notification.type == "order_revision_received",
        )
    ).all()
    assert notified == [_alice(session).id]


def test_accept_switches_the_order_to_the_new_version(session):
    order_id = _seed_order(session)
    original = session.get(Order, order_id).quote
    revision = _start_and_send(session, order_id)

    order = workflow.accept_order_revision(
        session, order_id=order_id, user=_alice(session)
    )

    assert order.quote_id == revision.id
    assert order.status == OrderStatus.confirmed
    assert revision.status == QuoteStatus.accepted
    assert original.status == QuoteStatus.superseded
    assert order.quote.lines[0].quantity == Decimal("25")


def test_revised_order_can_be_delivered_and_invoiced(session, monkeypatch):
    """Après une modification acceptée, la commande porte le nouveau devis,
    accepté : livraison et facturation restent possibles."""
    from services import stripe_service

    order_id = _seed_order(session)
    revision = _start_and_send(session, order_id)
    workflow.accept_order_revision(session, order_id=order_id, user=_alice(session))

    order = workflow.mark_delivered(
        session, order_id=order_id, caterer=_caterer(session)
    )
    assert order.status == OrderStatus.delivered
    assert order.quote_id == revision.id

    class _ReachedStripe(Exception):
        pass

    def _stop(*a, **kw):
        raise _ReachedStripe

    monkeypatch.setattr(stripe_service, "get_or_create_customer", _stop)
    with pytest.raises(_ReachedStripe):
        stripe_service.create_invoice_for_order(session, order)


def test_refuse_keeps_the_original_order(session):
    order_id = _seed_order(session)
    original_quote_id = session.get(Order, order_id).quote_id
    revision = _start_and_send(session, order_id)

    workflow.refuse_order_revision(
        session, order_id=order_id, user=_alice(session), reason="Trop cher"
    )

    assert revision.status == QuoteStatus.refused
    assert revision.refusal_reason == "Trop cher"
    assert session.get(Order, order_id).quote_id == original_quote_id
    # Le traiteur peut proposer une autre modification ensuite.
    nxt = workflow.start_order_revision(
        session, order_id=order_id, caterer=_caterer(session)
    )
    assert nxt.status == QuoteStatus.draft
    assert nxt.reference != revision.reference


def test_sent_revision_cannot_be_refused_as_a_request_quote(session):
    """La modification se refuse sur la commande, pas comme un devis de la
    demande, close depuis l'acceptation."""
    order_id = _seed_order(session)
    revision = _start_and_send(session, order_id)

    with pytest.raises(workflow.QuoteNotAvailable):
        workflow.refuse_quote(
            session,
            request_id=revision.quote_request_id,
            quote_id=revision.id,
            user=_alice(session),
            reason=None,
        )
    assert revision.status == QuoteStatus.sent

    workflow.refuse_order_revision(
        session, order_id=order_id, user=_alice(session), reason=None
    )
    assert revision.status == QuoteStatus.refused


def test_accept_after_delivery_date_is_refused(session):
    order_id = _seed_order(session)
    original_quote_id = session.get(Order, order_id).quote_id
    _start_and_send(session, order_id)
    session.get(Order, order_id).delivery_date = _dt.date.today() - _dt.timedelta(
        days=1
    )
    session.flush()

    with pytest.raises(workflow.OrderRevisionExpired):
        workflow.accept_order_revision(session, order_id=order_id, user=_alice(session))
    assert session.get(Order, order_id).quote_id == original_quote_id


def test_no_revision_once_delivery_date_passed(session):
    order_id = _seed_order(session, delivery_in_days=-1)
    with pytest.raises(workflow.OrderRevisionNotAllowed):
        workflow.start_order_revision(
            session, order_id=order_id, caterer=_caterer(session)
        )


def test_no_second_revision_while_one_awaits_the_client(session):
    order_id = _seed_order(session)
    _start_and_send(session, order_id)
    with pytest.raises(workflow.OrderRevisionNotAllowed):
        workflow.start_order_revision(
            session, order_id=order_id, caterer=_caterer(session)
        )


def test_send_after_delivery_date_is_refused(session):
    order_id = _seed_order(session)
    caterer = _caterer(session)
    revision = workflow.start_order_revision(
        session, order_id=order_id, caterer=caterer
    )
    session.get(Order, order_id).delivery_date = _dt.date.today() - _dt.timedelta(
        days=1
    )
    session.flush()

    with pytest.raises(workflow.OrderRevisionNotAllowed):
        workflow.submit_quote(
            session,
            request_id=revision.quote_request_id,
            quote_id=revision.id,
            caterer=caterer,
        )
    assert revision.status == QuoteStatus.draft


def test_delivery_expires_the_pending_revision(session):
    order_id = _seed_order(session)
    original_quote_id = session.get(Order, order_id).quote_id
    revision = _start_and_send(session, order_id)

    workflow.mark_delivered(session, order_id=order_id, caterer=_caterer(session))
    session.flush()

    assert revision.status == QuoteStatus.expired
    assert session.get(Order, order_id).quote_id == original_quote_id
    assert session.scalar(
        select(Notification.id).where(
            Notification.related_entity_id == order_id,
            Notification.type == "order_revision_expired",
        )
    )


def test_pre_acceptance_revision_now_keeps_extra_info(session):
    order_id = _seed_order(session)
    order = session.get(Order, order_id)
    source = order.quote
    source.status = QuoteStatus.sent
    session.delete(order)
    order.quote.quote_request.status = QuoteRequestStatus.sent_to_caterers
    session.flush()

    revision = workflow.start_quote_revision(
        session,
        request_id=source.quote_request_id,
        quote_id=source.id,
        caterer=_caterer(session),
    )

    assert revision.extra_info == "Bon de commande 42"
    assert revision.revises_order_id is None


# --- écrans -----------------------------------------------------------------


def test_caterer_can_open_a_revision_from_the_order(client, login):
    from database import session_factory

    s = session_factory()
    try:
        order_id = _seed_order(s)
        s.commit()
    finally:
        s.close()

    try:
        login("cook@test.local")
        r = client.get(f"/caterer/orders/{order_id}")
        assert r.status_code == 200
        assert "Modifier la commande" in r.get_data(as_text=True)

        r = client.post(f"/caterer/orders/{order_id}/revise", follow_redirects=False)
        assert r.status_code == 302
        assert "/quote/" in r.headers["Location"]
        assert r.headers["Location"].endswith("/edit")

        r = client.get(r.headers["Location"])
        assert r.status_code == 200

        r = client.get(f"/caterer/orders/{order_id}")
        body = r.get_data(as_text=True)
        assert "Modification en cours de rédaction" in body
        assert "Modifier la commande" not in body
    finally:
        _delete_seeded_order(order_id)


def test_client_accepts_a_revision_from_the_order_page(client, login):
    from database import session_factory

    s = session_factory()
    try:
        order_id = _seed_order(s)
        revision = _start_and_send(s, order_id)
        revision_id = revision.id
        qr_id = revision.quote_request_id
        s.commit()
    finally:
        s.close()

    try:
        login("alice@test.local")
        r = client.get(f"/client/orders/{order_id}")
        body = r.get_data(as_text=True)
        assert r.status_code == 200
        assert "propose une modification de la commande" in body
        assert "/revision/accept" in body

        # La page de la demande ne la propose pas comme un devis ordinaire.
        r = client.get(f"/client/requests/{qr_id}")
        assert r.status_code == 200
        assert str(revision_id) not in r.get_data(as_text=True)

        r = client.post(
            f"/client/orders/{order_id}/revision/accept", follow_redirects=False
        )
        assert r.status_code == 302

        s = session_factory()
        try:
            assert s.get(Order, order_id).quote_id == revision_id
        finally:
            s.close()
    finally:
        _delete_seeded_order(order_id)

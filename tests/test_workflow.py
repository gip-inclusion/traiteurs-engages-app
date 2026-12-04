import datetime as _dt
import uuid
from decimal import Decimal

import pytest

from models import (
    Caterer,
    CatererStructureType,
    Company,
    MealType,
    Order,
    OrderStatus,
    QRCStatus,
    Quote,
    QuoteRequest,
    QuoteRequestCaterer,
    QuoteRequestStatus,
    QuoteStatus,
    User,
    UserRole,
)
from services import workflow


@pytest.fixture
def session(app):
    from database import session_factory

    s = session_factory()
    try:
        yield s
    finally:
        s.rollback()
        s.close()


def _seed_qr_with_quotes(
    s, *, statuses: list[QuoteStatus]
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    from sqlalchemy import select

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

    quote_ids = []
    for i, st in enumerate(statuses):
        q = Quote(
            quote_request_id=qr.id,
            caterer_id=caterer.id,
            reference=f"DEVIS-TST-{qr.id.hex[:8]}-{i}",
            total_amount_ht=Decimal("100"),
            status=st,
        )
        s.add(q)
        s.flush()
        quote_ids.append(q.id)
    return qr.id, quote_ids


def test_refuse_quote_marks_refused_and_keeps_request_open(session):
    from sqlalchemy import select

    qr_id, qids = _seed_qr_with_quotes(
        session, statuses=[QuoteStatus.sent, QuoteStatus.sent]
    )
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))

    workflow.refuse_quote(
        session,
        request_id=qr_id,
        quote_id=qids[0],
        user=alice,
        reason="trop cher",
    )
    session.flush()

    refused = session.scalar(select(Quote).where(Quote.id == qids[0]))
    qr = session.scalar(select(QuoteRequest).where(QuoteRequest.id == qr_id))
    assert refused.status == QuoteStatus.refused
    assert refused.refusal_reason == "trop cher"
    assert qr.status == QuoteRequestStatus.sent_to_caterers


def test_refuse_last_sent_quote_closes_request(session):
    from sqlalchemy import select

    qr_id, qids = _seed_qr_with_quotes(session, statuses=[QuoteStatus.sent])
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))

    workflow.refuse_quote(
        session,
        request_id=qr_id,
        quote_id=qids[0],
        user=alice,
        reason=None,
    )
    session.flush()

    qr = session.scalar(select(QuoteRequest).where(QuoteRequest.id == qr_id))
    assert qr.status == QuoteRequestStatus.quotes_refused


def test_refuse_quote_for_other_company_raises_request_not_found(session):
    qr_id, qids = _seed_qr_with_quotes(session, statuses=[QuoteStatus.sent])

    other_co = Company(name="Other Co Test", siret=f"99{uuid.uuid4().hex[:12]}")
    session.add(other_co)
    session.flush()
    intruder = User(
        email=f"intruder-{uuid.uuid4()}@test.local",
        password_hash="x",
        first_name="I",
        last_name="N",
        role=UserRole.client_admin,
        company_id=other_co.id,
    )
    session.add(intruder)
    session.flush()

    with pytest.raises(workflow.RequestNotFound):
        workflow.refuse_quote(
            session,
            request_id=qr_id,
            quote_id=qids[0],
            user=intruder,
            reason=None,
        )


def test_refuse_unknown_quote_raises_quote_not_available(session):
    from sqlalchemy import select

    qr_id, _ = _seed_qr_with_quotes(session, statuses=[QuoteStatus.sent])
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))

    with pytest.raises(workflow.QuoteNotAvailable):
        workflow.refuse_quote(
            session,
            request_id=qr_id,
            quote_id=uuid.uuid4(),
            user=alice,
            reason=None,
        )


def _set_valid_until(s, quote_id: uuid.UUID, valid_until: _dt.date | None) -> None:
    from sqlalchemy import select

    quote = s.scalar(select(Quote).where(Quote.id == quote_id))
    quote.valid_until = valid_until
    s.flush()


def test_accept_quote_creates_order_and_refuses_peers(session):
    from sqlalchemy import select

    qr_id, qids = _seed_qr_with_quotes(
        session, statuses=[QuoteStatus.sent, QuoteStatus.sent]
    )
    _set_valid_until(session, qids[0], _dt.date.today() + _dt.timedelta(days=7))
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))

    order = workflow.accept_quote(
        session,
        request_id=qr_id,
        quote_id=qids[0],
        user=alice,
    )
    session.flush()

    accepted = session.scalar(select(Quote).where(Quote.id == qids[0]))
    peer = session.scalar(select(Quote).where(Quote.id == qids[1]))
    qr = session.scalar(select(QuoteRequest).where(QuoteRequest.id == qr_id))
    assert accepted.status == QuoteStatus.accepted
    assert peer.status == QuoteStatus.refused
    assert peer.refusal_reason == "Un autre devis a ete accepte."
    assert qr.status == QuoteRequestStatus.completed
    assert order.status == OrderStatus.confirmed
    assert order.quote_id == qids[0]


def test_accept_draft_quote_raises_not_available(session):
    from sqlalchemy import select

    qr_id, qids = _seed_qr_with_quotes(session, statuses=[QuoteStatus.draft])
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))

    with pytest.raises(workflow.QuoteNotAvailable):
        workflow.accept_quote(session, request_id=qr_id, quote_id=qids[0], user=alice)
    assert session.scalar(select(Order).where(Order.quote_id == qids[0])) is None


@pytest.mark.parametrize(
    "status",
    [
        QuoteStatus.draft,
        QuoteStatus.accepted,
        QuoteStatus.refused,
        QuoteStatus.expired,
        QuoteStatus.superseded,
    ],
)
def test_refuse_quote_rejects_quotes_that_are_not_open(session, status):
    from sqlalchemy import select

    qr_id, qids = _seed_qr_with_quotes(session, statuses=[status])
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))

    with pytest.raises(workflow.QuoteNotAvailable):
        workflow.refuse_quote(
            session, request_id=qr_id, quote_id=qids[0], user=alice, reason=None
        )
    assert session.get(Quote, qids[0]).status == status
    assert session.get(QuoteRequest, qr_id).status == (
        QuoteRequestStatus.sent_to_caterers
    )


@pytest.mark.parametrize("refused_index", [0, 1])
def test_refuse_quote_rejected_once_a_quote_was_accepted(session, refused_index):
    """Ni le devis accepté ni celui écarté par l'acceptation ne se refusent :
    la demande est close et la commande reste la référence."""
    from sqlalchemy import select

    qr_id, qids = _seed_qr_with_quotes(
        session, statuses=[QuoteStatus.sent, QuoteStatus.sent]
    )
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))
    order = workflow.accept_quote(
        session, request_id=qr_id, quote_id=qids[0], user=alice
    )
    session.flush()

    with pytest.raises(workflow.QuoteNotAvailable):
        workflow.refuse_quote(
            session,
            request_id=qr_id,
            quote_id=qids[refused_index],
            user=alice,
            reason=None,
        )
    assert session.get(Quote, qids[0]).status == QuoteStatus.accepted
    assert session.get(QuoteRequest, qr_id).status == QuoteRequestStatus.completed
    assert order.status == OrderStatus.confirmed


def test_accept_refused_quote_raises_not_available(session):
    from sqlalchemy import select

    qr_id, qids = _seed_qr_with_quotes(session, statuses=[QuoteStatus.refused])
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))

    with pytest.raises(workflow.QuoteNotAvailable):
        workflow.accept_quote(session, request_id=qr_id, quote_id=qids[0], user=alice)


def test_accept_expired_quote_raises_expired(session):
    from sqlalchemy import select

    qr_id, qids = _seed_qr_with_quotes(session, statuses=[QuoteStatus.sent])
    _set_valid_until(session, qids[0], _dt.date.today() - _dt.timedelta(days=1))
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))

    with pytest.raises(workflow.QuoteExpired):
        workflow.accept_quote(session, request_id=qr_id, quote_id=qids[0], user=alice)
    assert session.scalar(select(Order).where(Order.quote_id == qids[0])) is None


def test_accept_quote_for_other_company_raises_request_not_found(session):
    qr_id, qids = _seed_qr_with_quotes(session, statuses=[QuoteStatus.sent])

    other_co = Company(name="Other Co Test 2", siret=f"88{uuid.uuid4().hex[:12]}")
    session.add(other_co)
    session.flush()
    intruder = User(
        email=f"intruder2-{uuid.uuid4()}@test.local",
        password_hash="x",
        first_name="I",
        last_name="N",
        role=UserRole.client_admin,
        company_id=other_co.id,
    )
    session.add(intruder)
    session.flush()

    with pytest.raises(workflow.RequestNotFound):
        workflow.accept_quote(
            session, request_id=qr_id, quote_id=qids[0], user=intruder
        )


def test_accept_quote_closes_losing_caterers_qrc(session):
    from sqlalchemy import select

    qr_id, caterers, quote_ids = _seed_qr_with_qrcs_and_drafts(
        session, n_caterers=3, prior_transmitted=1
    )
    winning_quote = session.scalar(select(Quote).where(Quote.id == quote_ids[0]))
    winning_quote.status = QuoteStatus.sent
    winning_quote.valid_until = _dt.date.today() + _dt.timedelta(days=7)
    session.flush()
    alice = session.scalar(select(User).where(User.email == "alice@test.local"))

    workflow.accept_quote(session, request_id=qr_id, quote_id=quote_ids[0], user=alice)
    session.flush()

    qrcs = {
        qrc.caterer_id: qrc
        for qrc in session.scalars(
            select(QuoteRequestCaterer).where(
                QuoteRequestCaterer.quote_request_id == qr_id
            )
        )
    }
    assert qrcs[caterers[0].id].status == QRCStatus.transmitted_to_client, (
        "the winning caterer's QRC must not be closed"
    )
    assert qrcs[caterers[1].id].status == QRCStatus.closed
    assert qrcs[caterers[2].id].status == QRCStatus.closed


def _seed_pending_review_qr(s) -> uuid.UUID:
    from sqlalchemy import select

    acme = s.scalar(select(Company).where(Company.siret == "12345678901234"))
    alice = s.scalar(select(User).where(User.email == "alice@test.local"))
    qr = QuoteRequest(
        company_id=acme.id,
        user_id=alice.id,
        guest_count=10,
        status=QuoteRequestStatus.pending_review,
        event_address="1 rue Test",
        event_city="Paris",
        event_zip_code="75001",
        event_date=_dt.date.today() + _dt.timedelta(days=30),
    )
    s.add(qr)
    s.flush()
    return qr.id


def test_approve_quote_request_dispatches_to_all_validated_caterers(session):
    from sqlalchemy import select

    qr_id = _seed_pending_review_qr(session)

    validated_caterers = session.scalars(
        select(Caterer).where(Caterer.is_validated.is_(True))
    ).all()
    assert len(validated_caterers) >= 1, "fixture should seed >=1 validated caterer"

    qrcs = workflow.approve_quote_request(session, request_id=qr_id)
    session.flush()

    assert len(qrcs) == len(validated_caterers)
    qr = session.scalar(select(QuoteRequest).where(QuoteRequest.id == qr_id))
    assert qr.status == QuoteRequestStatus.sent_to_caterers
    persisted_ids = {
        q.caterer_id
        for q in session.scalars(
            select(QuoteRequestCaterer).where(
                QuoteRequestCaterer.quote_request_id == qr_id
            )
        ).all()
    }
    assert persisted_ids == {c.id for c in validated_caterers}
    assert all(q.status == QRCStatus.selected for q in qrcs)


def test_approve_unknown_request_raises_not_found(session):
    with pytest.raises(workflow.RequestNotFound):
        workflow.approve_quote_request(session, request_id=uuid.uuid4())


def test_reject_quote_request_marks_cancelled_with_reason(session):
    from sqlalchemy import select

    qr_id = _seed_pending_review_qr(session)

    workflow.reject_quote_request(session, request_id=qr_id, reason="hors zone")
    session.flush()

    qr = session.scalar(select(QuoteRequest).where(QuoteRequest.id == qr_id))
    assert qr.status == QuoteRequestStatus.cancelled
    assert qr.cancellation_reason == "hors zone"


def test_reject_unknown_request_raises_not_found(session):
    with pytest.raises(workflow.RequestNotFound):
        workflow.reject_quote_request(session, request_id=uuid.uuid4(), reason=None)


def _seed_qr_with_qrcs_and_drafts(
    s, *, n_caterers: int, prior_transmitted: int = 0
) -> tuple[uuid.UUID, list[Caterer], list[uuid.UUID]]:
    from sqlalchemy import select

    acme = s.scalar(select(Company).where(Company.siret == "12345678901234"))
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

    caterers: list[Caterer] = []
    quote_ids: list[uuid.UUID] = []
    for i in range(n_caterers):
        c = Caterer(
            name=f"Caterer {i} {uuid.uuid4().hex[:6]}",
            siret=f"77{uuid.uuid4().hex[:12]}",
            structure_type=CatererStructureType.ESAT,
            invoice_prefix=f"C{i}{uuid.uuid4().hex[:4]}",
            is_validated=True,
        )
        s.add(c)
        s.flush()
        caterers.append(c)

        if i < prior_transmitted:
            qrc_status = QRCStatus.transmitted_to_client
            rank = i + 1
        else:
            qrc_status = QRCStatus.selected
            rank = None
        qrc = QuoteRequestCaterer(
            quote_request_id=qr.id,
            caterer_id=c.id,
            status=qrc_status,
            response_rank=rank,
        )
        s.add(qrc)

        q = Quote(
            quote_request_id=qr.id,
            caterer_id=c.id,
            reference=f"DEVIS-C{i}-{uuid.uuid4().hex[:8]}",
            total_amount_ht=Decimal("100"),
            status=QuoteStatus.draft,
        )
        s.add(q)
        s.flush()
        quote_ids.append(q.id)
    return qr.id, caterers, quote_ids


def test_submit_quote_first_responder_becomes_rank_1(session):
    from sqlalchemy import select

    qr_id, caterers, qids = _seed_qr_with_qrcs_and_drafts(session, n_caterers=3)

    workflow.submit_quote(
        session, request_id=qr_id, quote_id=qids[0], caterer=caterers[0]
    )

    quote = session.scalar(select(Quote).where(Quote.id == qids[0]))
    qrc = session.scalar(
        select(QuoteRequestCaterer)
        .where(QuoteRequestCaterer.quote_request_id == qr_id)
        .where(QuoteRequestCaterer.caterer_id == caterers[0].id)
    )
    assert quote.status == QuoteStatus.sent
    assert qrc.status == QRCStatus.transmitted_to_client
    assert qrc.response_rank == 1


def test_submit_quote_third_responder_closes_others(session):
    from sqlalchemy import select

    qr_id, caterers, qids = _seed_qr_with_qrcs_and_drafts(
        session,
        n_caterers=4,
        prior_transmitted=2,
    )
    workflow.submit_quote(
        session, request_id=qr_id, quote_id=qids[2], caterer=caterers[2]
    )

    qrc_third = session.scalar(
        select(QuoteRequestCaterer)
        .where(QuoteRequestCaterer.caterer_id == caterers[2].id)
        .where(QuoteRequestCaterer.quote_request_id == qr_id)
    )
    qrc_fourth = session.scalar(
        select(QuoteRequestCaterer)
        .where(QuoteRequestCaterer.caterer_id == caterers[3].id)
        .where(QuoteRequestCaterer.quote_request_id == qr_id)
    )
    assert qrc_third.status == QRCStatus.transmitted_to_client
    assert qrc_third.response_rank == 3
    assert qrc_fourth.status == QRCStatus.closed


def test_submit_quote_after_third_responder_raises_closed(session):
    from sqlalchemy import select

    qr_id, caterers, qids = _seed_qr_with_qrcs_and_drafts(
        session,
        n_caterers=4,
        prior_transmitted=3,
    )

    with pytest.raises(workflow.QuoteRequestClosed):
        workflow.submit_quote(
            session, request_id=qr_id, quote_id=qids[3], caterer=caterers[3]
        )

    quote4 = session.scalar(select(Quote).where(Quote.id == qids[3]))
    assert quote4.status == QuoteStatus.draft


def test_submit_quote_when_qrc_closed_raises(session):
    qr_id, caterers, qids = _seed_qr_with_qrcs_and_drafts(
        session, n_caterers=4, prior_transmitted=2
    )
    workflow.submit_quote(
        session, request_id=qr_id, quote_id=qids[2], caterer=caterers[2]
    )

    with pytest.raises(workflow.QuoteRequestClosed):
        workflow.submit_quote(
            session, request_id=qr_id, quote_id=qids[3], caterer=caterers[3]
        )


def test_submit_quote_on_completed_request_raises_not_open(session):
    from sqlalchemy import select

    qr_id, caterers, qids = _seed_qr_with_qrcs_and_drafts(session, n_caterers=1)
    qr = session.scalar(select(QuoteRequest).where(QuoteRequest.id == qr_id))
    qr.status = QuoteRequestStatus.completed
    session.flush()

    with pytest.raises(workflow.QuoteRequestNotOpen):
        workflow.submit_quote(
            session, request_id=qr_id, quote_id=qids[0], caterer=caterers[0]
        )


def test_submit_unknown_quote_raises(session):
    qr_id, caterers, _ = _seed_qr_with_qrcs_and_drafts(session, n_caterers=1)

    with pytest.raises(workflow.QuoteNotFound):
        workflow.submit_quote(
            session,
            request_id=qr_id,
            quote_id=uuid.uuid4(),
            caterer=caterers[0],
        )


# ---------------------------------------------------------------------------
# approve_quote_request — filtres matching (offering + rayon)
# ---------------------------------------------------------------------------


def _isolate_fixture_caterers(s) -> None:
    """Désactive le caterer fixture pour les tests de matching pour ne
    raisonner que sur les traiteurs créés par le test. Sera annulé par
    le rollback de la fixture session.
    """
    from sqlalchemy import select

    fixture_caterer = s.scalar(select(Caterer).where(Caterer.siret == "98765432109876"))
    if fixture_caterer is not None:
        fixture_caterer.is_validated = False
        s.flush()


def _seed_matching_qr(
    s,
    *,
    meal_type: MealType | None = None,
    event_latitude: float | None = None,
    event_longitude: float | None = None,
) -> uuid.UUID:
    from sqlalchemy import select

    acme = s.scalar(select(Company).where(Company.siret == "12345678901234"))
    alice = s.scalar(select(User).where(User.email == "alice@test.local"))
    qr = QuoteRequest(
        company_id=acme.id,
        user_id=alice.id,
        guest_count=18,
        status=QuoteRequestStatus.pending_review,
        meal_type=meal_type,
        event_address="1 rue Test",
        event_city="Paris",
        event_zip_code="75001",
        event_latitude=event_latitude,
        event_longitude=event_longitude,
        event_date=_dt.date.today() + _dt.timedelta(days=21),
    )
    s.add(qr)
    s.flush()
    return qr.id


def _make_matching_caterer(
    s,
    *,
    offerings: list[str] | None = None,
    delivery_radius_km: int | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
) -> Caterer:
    c = Caterer(
        name=f"M-{uuid.uuid4().hex[:6]}",
        siret=f"55{uuid.uuid4().hex[:12]}",
        structure_type=CatererStructureType.ESAT,
        invoice_prefix=f"M{uuid.uuid4().hex[:4]}",
        is_validated=True,
        service_offerings=offerings,
        delivery_radius_km=delivery_radius_km,
        latitude=latitude,
        longitude=longitude,
    )
    s.add(c)
    s.flush()
    return c


def test_approve_excludes_caterer_without_matching_offering(session):
    """Bug 1 reproduit : Bonne Table ne propose que plateaux_repas, la
    demande cible un cocktail déjeunatoire — elle ne doit pas recevoir
    la demande.
    """
    from sqlalchemy import select

    _isolate_fixture_caterers(session)
    qr_id = _seed_matching_qr(session, meal_type=MealType.cocktail_dejeunatoire)
    caterer_yes = _make_matching_caterer(
        session, offerings=["cocktail_dejeunatoire", "plateaux_repas"]
    )
    caterer_no = _make_matching_caterer(session, offerings=["plateaux_repas"])

    workflow.approve_quote_request(session, request_id=qr_id)
    session.flush()

    qrc_ids = {
        q.caterer_id
        for q in session.scalars(
            select(QuoteRequestCaterer).where(
                QuoteRequestCaterer.quote_request_id == qr_id
            )
        ).all()
    }
    assert caterer_yes.id in qrc_ids
    assert caterer_no.id not in qrc_ids


def test_approve_includes_caterer_when_offerings_empty(session):
    """Tolérance : si le traiteur n'a rien renseigné, on lui envoie
    quand même la demande (le filtre offering n'est jamais déclenché).
    """
    from sqlalchemy import select

    _isolate_fixture_caterers(session)
    qr_id = _seed_matching_qr(session, meal_type=MealType.cocktail_dejeunatoire)
    caterer_blank = _make_matching_caterer(session, offerings=None)

    workflow.approve_quote_request(session, request_id=qr_id)
    session.flush()

    qrc_ids = {
        q.caterer_id
        for q in session.scalars(
            select(QuoteRequestCaterer).where(
                QuoteRequestCaterer.quote_request_id == qr_id
            )
        ).all()
    }
    assert caterer_blank.id in qrc_ids


def test_approve_excludes_caterer_beyond_delivery_radius(session):
    """Bug 2 reproduit : Bonne Table rayon 7 km, demande à 24 km — elle
    ne doit pas recevoir la demande.
    """
    from sqlalchemy import select

    _isolate_fixture_caterers(session)
    # Saclay ~ (48.731, 2.171), Paris centre ~ (48.8566, 2.3522), ~20 km
    qr_id = _seed_matching_qr(
        session,
        event_latitude=48.8566,
        event_longitude=2.3522,
    )
    caterer_close = _make_matching_caterer(
        session,
        delivery_radius_km=50,
        latitude=48.8600,
        longitude=2.3500,
    )
    caterer_far = _make_matching_caterer(
        session,
        delivery_radius_km=7,
        latitude=48.731,
        longitude=2.171,
    )

    workflow.approve_quote_request(session, request_id=qr_id)
    session.flush()

    qrc_ids = {
        q.caterer_id
        for q in session.scalars(
            select(QuoteRequestCaterer).where(
                QuoteRequestCaterer.quote_request_id == qr_id
            )
        ).all()
    }
    assert caterer_close.id in qrc_ids
    assert caterer_far.id not in qrc_ids


def test_approve_geocodes_missing_coords_on_the_fly(session, monkeypatch):
    """Si un traiteur n'a pas de coords mais a une adresse, on géocode
    pendant approve et le filtre rayon peut alors s'appliquer.
    """
    from sqlalchemy import select

    from services import geocoding

    _isolate_fixture_caterers(session)
    qr_id = _seed_matching_qr(
        session,
        event_latitude=48.8566,
        event_longitude=2.3522,
    )

    # Caterer sans coords mais avec adresse Saclay.
    caterer_far = _make_matching_caterer(session, delivery_radius_km=7)
    caterer_far.address = "1 rue de la Mairie"
    caterer_far.city = "Saclay"
    caterer_far.zip_code = "91400"
    session.flush()

    def _fake_geocode(address, city=None, zip_code=None):
        if city == "Saclay":
            return (48.731, 2.171)
        return None

    monkeypatch.setattr(geocoding, "geocode_address", _fake_geocode)

    workflow.approve_quote_request(session, request_id=qr_id)
    session.flush()

    # Le géocodage à la volée a peuplé les coords...
    refreshed = session.scalar(select(Caterer).where(Caterer.id == caterer_far.id))
    assert refreshed.latitude == pytest.approx(48.731)
    assert refreshed.longitude == pytest.approx(2.171)
    # ...puis le filtre rayon a exclu le traiteur (24 km > 7 km).
    qrc_ids = {
        q.caterer_id
        for q in session.scalars(
            select(QuoteRequestCaterer).where(
                QuoteRequestCaterer.quote_request_id == qr_id
            )
        ).all()
    }
    assert caterer_far.id not in qrc_ids


def test_submit_quote_for_other_caterer_raises(session):
    qr_id, caterers, qids = _seed_qr_with_qrcs_and_drafts(session, n_caterers=2)

    with pytest.raises(workflow.QuoteNotFound):
        workflow.submit_quote(
            session,
            request_id=qr_id,
            quote_id=qids[0],
            caterer=caterers[1],
        )


def test_concurrent_submit_only_one_becomes_rank_3(app):
    import concurrent.futures
    import threading

    from sqlalchemy import delete, select

    from database import session_factory

    setup = session_factory()
    qr_id, caterers, qids = _seed_qr_with_qrcs_and_drafts(
        setup,
        n_caterers=4,
        prior_transmitted=2,
    )
    setup.commit()
    caterer_ids = [c.id for c in caterers]
    submit_pairs = [(qids[2], caterer_ids[2]), (qids[3], caterer_ids[3])]
    setup.close()

    barrier = threading.Barrier(2)

    def _submit(quote_id, caterer_id):
        s = session_factory()
        try:
            cat = s.scalar(select(Caterer).where(Caterer.id == caterer_id))
            barrier.wait(timeout=5)
            try:
                workflow.submit_quote(
                    s,
                    request_id=qr_id,
                    quote_id=quote_id,
                    caterer=cat,
                )
                s.commit()
                return "ok"
            except workflow.QuoteRequestClosed:
                s.rollback()
                return "closed"
        finally:
            s.close()

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            futures = [ex.submit(_submit, q, c) for q, c in submit_pairs]
            outcomes = sorted(f.result(timeout=10) for f in futures)
        assert outcomes == ["closed", "ok"], (
            f"expected exactly one ok + one closed, got {outcomes}"
        )

        check = session_factory()
        try:
            from sqlalchemy import func

            rank3_count = check.scalar(
                select(func.count(QuoteRequestCaterer.id))
                .where(QuoteRequestCaterer.quote_request_id == qr_id)
                .where(QuoteRequestCaterer.response_rank == 3)
            )
            assert rank3_count == 1, f"expected exactly one rank=3, got {rank3_count}"
        finally:
            check.close()
    finally:
        cleanup = session_factory()
        try:
            cleanup.execute(delete(Quote).where(Quote.quote_request_id == qr_id))
            cleanup.execute(
                delete(QuoteRequestCaterer).where(
                    QuoteRequestCaterer.quote_request_id == qr_id,
                )
            )
            cleanup.execute(delete(QuoteRequest).where(QuoteRequest.id == qr_id))
            for cid in caterer_ids:
                cleanup.execute(delete(Caterer).where(Caterer.id == cid))
            cleanup.commit()
        finally:
            cleanup.close()


def _seed_confirmed_order(s) -> tuple[uuid.UUID, Caterer]:
    from sqlalchemy import select

    acme = s.scalar(select(Company).where(Company.siret == "12345678901234"))
    alice = s.scalar(select(User).where(User.email == "alice@test.local"))

    caterer = Caterer(
        name=f"Caterer Deliver {uuid.uuid4().hex[:6]}",
        siret=f"66{uuid.uuid4().hex[:12]}",
        structure_type=CatererStructureType.ESAT,
        invoice_prefix=f"D{uuid.uuid4().hex[:5]}",
        is_validated=True,
    )
    s.add(caterer)
    s.flush()

    qr = QuoteRequest(
        company_id=acme.id,
        user_id=alice.id,
        guest_count=10,
        status=QuoteRequestStatus.completed,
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
        reference=f"DEVIS-DLV-{uuid.uuid4().hex[:8]}",
        total_amount_ht=Decimal("100"),
        status=QuoteStatus.accepted,
    )
    s.add(quote)
    s.flush()

    order = Order(
        quote_id=quote.id,
        client_admin_id=alice.id,
        status=OrderStatus.confirmed,
        delivery_date=_dt.date.today() + _dt.timedelta(days=14),
        delivery_address="1 rue Test, 75001 Paris",
    )
    s.add(order)
    s.flush()
    return order.id, caterer


def test_mark_delivered_flips_status(session):
    from sqlalchemy import select

    order_id, caterer = _seed_confirmed_order(session)
    workflow.mark_delivered(session, order_id=order_id, caterer=caterer)
    session.flush()

    order = session.scalar(select(Order).where(Order.id == order_id))
    assert order.status == OrderStatus.delivered


def test_mark_delivered_already_delivered_raises(session):
    from sqlalchemy import select

    order_id, caterer = _seed_confirmed_order(session)
    order = session.scalar(select(Order).where(Order.id == order_id))
    order.status = OrderStatus.delivered
    session.flush()

    with pytest.raises(workflow.OrderNotFound):
        workflow.mark_delivered(session, order_id=order_id, caterer=caterer)


def test_mark_delivered_for_other_caterer_raises(session):

    order_id, _ = _seed_confirmed_order(session)
    intruder = Caterer(
        name=f"Intruder {uuid.uuid4().hex[:6]}",
        siret=f"55{uuid.uuid4().hex[:12]}",
        structure_type=CatererStructureType.EA,
        invoice_prefix=f"I{uuid.uuid4().hex[:5]}",
        is_validated=True,
    )
    session.add(intruder)
    session.flush()

    with pytest.raises(workflow.OrderNotFound):
        workflow.mark_delivered(session, order_id=order_id, caterer=intruder)


def test_mark_delivered_unknown_order_raises(session):

    _, caterer = _seed_confirmed_order(session)

    with pytest.raises(workflow.OrderNotFound):
        workflow.mark_delivered(session, order_id=uuid.uuid4(), caterer=caterer)


class _StopBeforeStripe(Exception):
    pass


def _leaver_and_admin(session, company_id):
    from models import MembershipStatus

    def _user(role, cid, status):
        u = User(
            email=f"v13-{uuid.uuid4().hex[:8]}@test.local",
            password_hash="x",
            first_name="V",
            last_name="Treize",
            role=role,
            company_id=cid,
            membership_status=status,
        )
        session.add(u)
        session.flush()
        return u

    leaver = _user(UserRole.client_user, None, MembershipStatus.rejected)
    admin = _user(UserRole.client_admin, company_id, MembershipStatus.active)
    return leaver, admin


def test_invoice_goes_to_an_active_admin_once_the_acceptor_has_left(
    session, monkeypatch
):
    """La facture n'est plus adressée à un membre
    retiré de la structure."""
    from sqlalchemy import select

    from services import stripe_service

    order_id, _ = _seed_confirmed_order(session)
    order = session.scalar(select(Order).where(Order.id == order_id))
    leaver, admin = _leaver_and_admin(session, order.quote.quote_request.company_id)
    order.client_admin_id = leaver.id
    session.flush()
    session.refresh(order)

    billed = []

    def _capture(_session, user):
        billed.append(user)
        raise _StopBeforeStripe

    monkeypatch.setattr(stripe_service, "get_or_create_customer", _capture)
    with pytest.raises(_StopBeforeStripe):
        stripe_service.create_invoice_for_order(session, order)
    assert billed and billed[0].id == admin.id


@pytest.mark.parametrize("status", [QuoteStatus.refused, QuoteStatus.superseded])
def test_mark_delivered_requires_an_accepted_quote(session, status):
    order_id, caterer = _seed_confirmed_order(session)
    order = session.get(Order, order_id)
    order.quote.status = status
    session.flush()

    with pytest.raises(workflow.OrderNotFound):
        workflow.mark_delivered(session, order_id=order_id, caterer=caterer)
    assert order.status == OrderStatus.confirmed


def _forbid_stripe(monkeypatch):
    from services import stripe_service

    def _no_stripe(*a, **kw):
        raise AssertionError("Stripe must not be called")

    monkeypatch.setattr(stripe_service, "get_or_create_customer", _no_stripe)


def test_invoice_requires_an_accepted_quote(session, monkeypatch):
    from services import stripe_service

    _forbid_stripe(monkeypatch)
    order_id, _ = _seed_confirmed_order(session)
    order = session.get(Order, order_id)
    order.status = OrderStatus.delivered
    order.quote.status = QuoteStatus.refused
    session.flush()

    with pytest.raises(stripe_service.InvoiceQuoteNotAccepted):
        stripe_service.create_invoice_for_order(session, order)


def test_invoice_task_gives_up_when_the_quote_is_not_accepted(session, monkeypatch):
    """Pas de nouvel essai : la tâche se termine sans lever."""
    import contextlib

    import database
    from services.billing_tasks import send_invoice_for_order

    _forbid_stripe(monkeypatch)
    order_id, _ = _seed_confirmed_order(session)
    order = session.get(Order, order_id)
    order.status = OrderStatus.invoicing
    order.quote.status = QuoteStatus.refused
    session.flush()
    monkeypatch.setattr(
        database, "get_session", contextlib.contextmanager(lambda: (yield session))
    )

    send_invoice_for_order(str(order_id))
    assert order.status == OrderStatus.invoicing

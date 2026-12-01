from __future__ import annotations

import datetime
import logging
import uuid

from sqlalchemy import func, select

from models import (
    Caterer,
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
from services.notifications import (
    caterer_user_ids,
    company_admin_user_ids,
    notify,
    notify_users,
)

_workflow_logger = logging.getLogger("app.workflow")


class WorkflowError(Exception):
    pass


class RequestNotFound(WorkflowError):
    pass


class QuoteNotFound(WorkflowError):
    pass


class QuoteNotAvailable(WorkflowError):
    pass


class QuoteExpired(WorkflowError):
    pass


class QuoteRequestClosed(WorkflowError):
    pass


class QuoteRequestNotOpen(WorkflowError):
    pass


class QuoteAlreadySent(WorkflowError):
    pass


class OrderNotFound(WorkflowError):
    pass


class OrderRevisionNotAllowed(WorkflowError):
    """La commande n'est plus modifiable : livrée, date de prestation
    passée, ou une modification attend déjà la réponse du client."""


class OrderRevisionExpired(WorkflowError):
    """La date de prestation est passée : la commande initiale s'applique."""


def _ensure_quote_request_coords(qr: QuoteRequest) -> None:
    """Géocode l'adresse événement si lat/lon manquantes mais adresse présente.

    Silencieux : si geocode_address renvoie None (timeout, hors-réseau, adresse
    introuvable), on laisse les coordonnées à None — le filtre matching tombe
    alors en mode tolérant. On modifie l'instance ORM directement ; le commit
    appelant persistera le résultat.
    """
    if qr.event_latitude is not None and qr.event_longitude is not None:
        return
    if not (qr.event_address or qr.event_city):
        return
    from services.geocoding import geocode_address

    coords = geocode_address(qr.event_address, qr.event_city, qr.event_zip_code)
    if coords is None:
        return
    qr.event_latitude, qr.event_longitude = coords


def _ensure_caterer_coords(caterer: Caterer) -> None:
    """Pendant de _ensure_quote_request_coords pour un traiteur."""
    if caterer.latitude is not None and caterer.longitude is not None:
        return
    if not (caterer.address or caterer.city):
        return
    from services.geocoding import geocode_address

    coords = geocode_address(caterer.address, caterer.city, caterer.zip_code)
    if coords is None:
        return
    caterer.latitude, caterer.longitude = coords


def refuse_quote(
    db,
    *,
    request_id: uuid.UUID,
    quote_id: uuid.UUID,
    user: User,
    reason: str | None,
) -> None:
    qr = db.execute(
        select(QuoteRequest).where(
            QuoteRequest.id == request_id,
            QuoteRequest.company_id == user.company_id,
        )
    ).scalar_one_or_none()
    if not qr:
        raise RequestNotFound

    quote = db.execute(
        select(Quote).where(
            Quote.id == quote_id,
            Quote.quote_request_id == request_id,
        )
    ).scalar_one_or_none()
    if not quote:
        raise QuoteNotFound

    quote.status = QuoteStatus.refused
    quote.refusal_reason = reason or None

    body = "Votre devis a été refusé."
    if reason:
        body += f" Motif : {reason}"
    notify_users(
        db,
        caterer_user_ids(db, quote.caterer_id),
        type="quote_refused",
        title="Devis refusé",
        body=body,
        related_entity_type="quote_request",
        related_entity_id=request_id,
    )

    remaining = db.execute(
        select(func.count(Quote.id)).where(
            Quote.quote_request_id == request_id,
            Quote.status == QuoteStatus.sent,
        )
    ).scalar_one()

    if remaining == 0:
        qr.status = QuoteRequestStatus.quotes_refused

    _workflow_logger.info(
        "quote_refused",
        extra={
            "event": "quote_refused",
            "quote_request_id": str(request_id),
            "quote_id": str(quote_id),
            "caterer_id": str(quote.caterer_id),
            "company_id": str(qr.company_id),
            "remaining_open_quotes": remaining,
        },
    )


def accept_quote(
    db,
    *,
    request_id: uuid.UUID,
    quote_id: uuid.UUID,
    user: User,
) -> Order:
    qr = db.execute(
        select(QuoteRequest)
        .where(
            QuoteRequest.id == request_id,
            QuoteRequest.company_id == user.company_id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if not qr:
        raise RequestNotFound

    if qr.status != QuoteRequestStatus.sent_to_caterers:
        raise QuoteNotAvailable

    accepted = db.execute(
        select(Quote).where(
            Quote.id == quote_id,
            Quote.quote_request_id == request_id,
            Quote.status == QuoteStatus.sent,
        )
    ).scalar_one_or_none()
    if not accepted:
        raise QuoteNotAvailable

    if accepted.valid_until and accepted.valid_until < datetime.date.today():
        raise QuoteExpired

    # Un traiteur suspendu ne reçoit plus de commande, même sur un devis
    # envoyé avant sa suspension.
    caterer = db.get(Caterer, accepted.caterer_id)
    if caterer is None or not caterer.is_validated:
        raise QuoteNotAvailable

    accepted.status = QuoteStatus.accepted

    others = (
        db.execute(
            select(Quote).where(
                Quote.quote_request_id == request_id,
                Quote.id != accepted.id,
                Quote.status == QuoteStatus.sent,
            )
        )
        .scalars()
        .all()
    )
    for q in others:
        q.status = QuoteStatus.refused
        q.refusal_reason = "Un autre devis a ete accepte."

    order = Order(
        quote_id=accepted.id,
        client_admin_id=user.id,
        status=OrderStatus.confirmed,
        delivery_date=qr.event_date,
        delivery_address=f"{qr.event_address}, {qr.event_zip_code} {qr.event_city}",
    )
    db.add(order)
    db.flush()

    qr.status = QuoteRequestStatus.completed

    losing_qrcs = (
        db.execute(
            select(QuoteRequestCaterer).where(
                QuoteRequestCaterer.quote_request_id == request_id,
                QuoteRequestCaterer.caterer_id != accepted.caterer_id,
                QuoteRequestCaterer.status.not_in(
                    (QRCStatus.rejected, QRCStatus.closed)
                ),
            )
        )
        .scalars()
        .all()
    )
    for losing_qrc in losing_qrcs:
        losing_qrc.status = QRCStatus.closed

    notify_users(
        db,
        caterer_user_ids(db, accepted.caterer_id),
        type="quote_accepted",
        title="Devis accepté !",
        body="Votre devis a été retenu. Une commande a été créée.",
        related_entity_type="order",
        related_entity_id=order.id,
    )
    _workflow_logger.info(
        "quote_accepted",
        extra={
            "event": "quote_accepted",
            "quote_request_id": str(request_id),
            "quote_id": str(quote_id),
            "order_id": str(order.id),
            "caterer_id": str(accepted.caterer_id),
            "company_id": str(qr.company_id),
            "losing_caterers": len(losing_qrcs),
        },
    )
    return order


def withdraw_caterer_quotes(db, *, caterer: Caterer) -> int:
    """À la suspension d'un traiteur, ses devis encore ouverts deviennent
    indisponibles et les clients concernés en sont prévenus.
    Retourne le nombre de devis retirés."""
    open_quotes = db.scalars(
        select(Quote)
        .join(QuoteRequest, Quote.quote_request_id == QuoteRequest.id)
        .where(
            Quote.caterer_id == caterer.id,
            Quote.status == QuoteStatus.sent,
            QuoteRequest.status == QuoteRequestStatus.sent_to_caterers,
        )
    ).all()
    for quote in open_quotes:
        quote.status = QuoteStatus.expired
        quote.refusal_reason = "Traiteur retiré de la plateforme."
        qr = quote.quote_request
        notify_users(
            db,
            [qr.user_id, *company_admin_user_ids(db, qr.company_id)],
            type="quote_withdrawn",
            title="Devis retiré",
            body=f"Le devis de {caterer.name} n'est plus disponible : ce "
            "traiteur a été retiré de la plateforme.",
            related_entity_type="quote_request",
            related_entity_id=qr.id,
        )

    active_qrcs = db.scalars(
        select(QuoteRequestCaterer)
        .join(QuoteRequest, QuoteRequestCaterer.quote_request_id == QuoteRequest.id)
        .where(
            QuoteRequestCaterer.caterer_id == caterer.id,
            QuoteRequestCaterer.status.in_(
                (QRCStatus.selected, QRCStatus.transmitted_to_client)
            ),
            QuoteRequest.status == QuoteRequestStatus.sent_to_caterers,
        )
    ).all()
    for qrc in active_qrcs:
        qrc.status = QRCStatus.closed

    _workflow_logger.info(
        "caterer_quotes_withdrawn",
        extra={
            "event": "caterer_quotes_withdrawn",
            "caterer_id": str(caterer.id),
            "quotes_withdrawn": len(open_quotes),
            "requests_closed": len(active_qrcs),
        },
    )
    return len(open_quotes)


def approve_quote_request(
    db,
    *,
    request_id: uuid.UUID,
) -> list[QuoteRequestCaterer]:
    qr = db.get(QuoteRequest, request_id)
    if not qr:
        raise RequestNotFound

    if qr.target_caterer_id is not None:
        # Demande directe : le client a choisi son traiteur, le matching
        # (offres, rayon) ne s'applique pas. Seul un traiteur dévalidé
        # entre-temps bloque l'envoi.
        target = qr.target_caterer
        all_validated = [target] if target.is_validated else []
        targets = all_validated
    else:
        all_validated = list(
            db.scalars(select(Caterer).where(Caterer.is_validated.is_(True))).all()
        )

        # Géocodage paresseux : si la demande ou un traiteur n'a pas encore
        # de coordonnées mais que l'adresse est renseignée, on tente
        # geocode_address à la volée et on persiste le résultat. Cela
        # absorbe les profils créés avant le déploiement de ce code, sans
        # nécessiter un script de backfill séparé.
        _ensure_quote_request_coords(qr)
        for caterer in all_validated:
            _ensure_caterer_coords(caterer)

        from services.matching import is_caterer_eligible

        targets = [c for c in all_validated if is_caterer_eligible(c, qr)]

    qrcs: list[QuoteRequestCaterer] = []
    for caterer in targets:
        qrc = QuoteRequestCaterer(
            quote_request_id=qr.id,
            caterer_id=caterer.id,
            status=QRCStatus.selected,
        )
        db.add(qrc)
        qrcs.append(qrc)

    if targets:
        qr.status = QuoteRequestStatus.sent_to_caterers

        target_ids = [c.id for c in targets]
        users_by_caterer: dict = {}
        for uid, cid in db.execute(
            select(User.id, User.caterer_id).where(
                User.caterer_id.in_(target_ids),
                User.is_active.is_(True),
            )
        ).all():
            users_by_caterer.setdefault(cid, []).append(uid)

        for caterer in targets:
            notify_users(
                db,
                users_by_caterer.get(caterer.id, []),
                type="quote_request_received",
                title="Nouvelle demande de devis",
                body=f"Une demande pour {qr.guest_count or '?'} convives "
                f"({qr.event_city or 'lieu non renseigné'}) vous a été transmise.",
                related_entity_type="quote_request",
                related_entity_id=qr.id,
            )
        # Email parallèle à la notif in-app (P0 du funnel : sans cet
        # email, un traiteur ignore qu'il a une demande à traiter).
        # Import tardif pour éviter le cycle workflow ↔ email_triggers.
        from services import email_triggers

        for caterer in targets:
            email_triggers.quote_request_received(db, quote_request=qr, caterer=caterer)
        if qr.user_id is not None:
            notify(
                db,
                user_id=qr.user_id,
                type="quote_request_approved",
                title="Votre demande a été transmise",
                body=f"Votre demande a été envoyée à {len(targets)} traiteur(s).",
                related_entity_type="quote_request",
                related_entity_id=qr.id,
            )
    db.flush()
    _workflow_logger.info(
        "quote_request_approved",
        extra={
            "event": "quote_request_approved",
            "quote_request_id": str(request_id),
            "company_id": str(qr.company_id),
            "caterers_total": len(all_validated),
            "caterers_targeted": len(targets),
        },
    )
    return qrcs


def reject_quote_request(
    db,
    *,
    request_id: uuid.UUID,
    reason: str | None,
) -> None:
    qr = db.get(QuoteRequest, request_id)
    if not qr:
        raise RequestNotFound
    qr.status = QuoteRequestStatus.cancelled
    qr.cancellation_reason = reason or None

    body = "Votre demande de devis a été refusée par notre équipe."
    if reason:
        body += f" Motif : {reason}"
    notify_users(
        db,
        [qr.user_id, *company_admin_user_ids(db, qr.company_id)],
        type="quote_request_rejected",
        title="Demande refusée",
        body=body,
        related_entity_type="quote_request",
        related_entity_id=qr.id,
    )
    _workflow_logger.info(
        "quote_request_rejected",
        extra={
            "event": "quote_request_rejected",
            "quote_request_id": str(request_id),
            "company_id": str(qr.company_id),
            "has_reason": bool(reason),
        },
    )


def notify_request_updated(db, *, request_id: uuid.UUID) -> int:
    """Re-notifie les traiteurs encore en lice qu'une demande qui leur a
    été transmise vient d'être modifiée (in-app + email). On ne prévient
    que les QRC actifs (selected / transmitted_to_client) : un traiteur
    déjà clôturé ou écarté n'a plus à répondre. Retourne le nombre de
    traiteurs notifiés."""
    qr = db.get(QuoteRequest, request_id)
    if qr is None:
        raise RequestNotFound

    active_qrcs = db.scalars(
        select(QuoteRequestCaterer).where(
            QuoteRequestCaterer.quote_request_id == request_id,
            QuoteRequestCaterer.status.in_(
                (QRCStatus.selected, QRCStatus.transmitted_to_client)
            ),
        )
    ).all()
    if not active_qrcs:
        return 0

    from services import email_triggers

    caterer_ids = [q.caterer_id for q in active_qrcs]
    caterers = {
        c.id: c
        for c in db.scalars(select(Caterer).where(Caterer.id.in_(caterer_ids))).all()
    }
    city = qr.event_city or "lieu non renseigné"
    notified = 0
    for cid in caterer_ids:
        caterer = caterers.get(cid)
        if caterer is None:
            continue
        notify_users(
            db,
            caterer_user_ids(db, cid),
            type="quote_request_updated",
            title="Demande modifiée",
            body=f"Une demande qui vous a été transmise ({city}) a été "
            "modifiée par notre équipe.",
            related_entity_type="quote_request",
            related_entity_id=qr.id,
        )
        email_triggers.quote_request_updated(db, quote_request=qr, caterer=caterer)
        notified += 1

    _workflow_logger.info(
        "quote_request_updated_notified",
        extra={
            "event": "quote_request_updated_notified",
            "quote_request_id": str(request_id),
            "caterers_notified": notified,
        },
    )
    return notified


def cancel_quote_request(db, *, request_id: uuid.UUID, reason: str | None) -> int:
    """Annule une demande déjà envoyée aux traiteurs. Passe la demande en
    `cancelled`, clôture les QRC encore actifs, refuse les devis déjà
    envoyés, et notifie les traiteurs concernés (in-app + email) ainsi que
    le client (in-app). Retourne le nombre de traiteurs notifiés."""
    qr = db.get(QuoteRequest, request_id)
    if qr is None:
        raise RequestNotFound

    qr.status = QuoteRequestStatus.cancelled
    qr.cancellation_reason = reason or None

    active_qrcs = db.scalars(
        select(QuoteRequestCaterer).where(
            QuoteRequestCaterer.quote_request_id == request_id,
            QuoteRequestCaterer.status.in_(
                (QRCStatus.selected, QRCStatus.transmitted_to_client)
            ),
        )
    ).all()

    # Les devis déjà transmis au client deviennent caducs.
    sent_quotes = db.scalars(
        select(Quote).where(
            Quote.quote_request_id == request_id,
            Quote.status == QuoteStatus.sent,
        )
    ).all()
    for q in sent_quotes:
        q.status = QuoteStatus.refused
        q.refusal_reason = "Demande annulée par l'équipe."

    from services import email_triggers

    caterer_ids = [q.caterer_id for q in active_qrcs]
    caterers = {
        c.id: c
        for c in db.scalars(select(Caterer).where(Caterer.id.in_(caterer_ids))).all()
    }
    body = "Une demande qui vous a été transmise a été annulée par notre équipe."
    if reason:
        body += f" Motif : {reason}"

    notified = 0
    for qrc in active_qrcs:
        qrc.status = QRCStatus.closed
        caterer = caterers.get(qrc.caterer_id)
        if caterer is None:
            continue
        notify_users(
            db,
            caterer_user_ids(db, qrc.caterer_id),
            type="quote_request_cancelled",
            title="Demande annulée",
            body=body,
            related_entity_type="quote_request",
            related_entity_id=qr.id,
        )
        email_triggers.quote_request_cancelled(
            db, quote_request=qr, caterer=caterer, reason=reason
        )
        notified += 1

    # Côté client : on prévient le créateur ET les admins de la société,
    # pas seulement l'auteur de la demande (notify_users déduplique et
    # ignore les None).
    client_body = "Votre demande de devis a été annulée par notre équipe."
    if reason:
        client_body += f" Motif : {reason}"
    notify_users(
        db,
        [qr.user_id, *company_admin_user_ids(db, qr.company_id)],
        type="quote_request_cancelled",
        title="Demande annulée",
        body=client_body,
        related_entity_type="quote_request",
        related_entity_id=qr.id,
    )

    _workflow_logger.info(
        "quote_request_cancelled",
        extra={
            "event": "quote_request_cancelled",
            "quote_request_id": str(request_id),
            "company_id": str(qr.company_id),
            "caterers_notified": notified,
            "quotes_refused": len(sent_quotes),
            "has_reason": bool(reason),
        },
    )
    return notified


def submit_quote(
    db,
    *,
    request_id: uuid.UUID,
    quote_id: uuid.UUID,
    caterer: Caterer,
) -> Quote:
    qr = db.scalar(
        select(QuoteRequest).where(QuoteRequest.id == request_id).with_for_update()
    )
    if qr is None:
        raise QuoteNotFound

    quote = db.scalar(
        select(Quote).where(
            Quote.id == quote_id,
            Quote.caterer_id == caterer.id,
            Quote.quote_request_id == request_id,
            Quote.status == QuoteStatus.draft,
        )
    )
    if quote is not None and quote.revises_order_id is not None:
        return _submit_order_revision(db, quote=quote, caterer=caterer)

    if qr.status != QuoteRequestStatus.sent_to_caterers:
        raise QuoteRequestNotOpen
    if not quote:
        raise QuoteNotFound

    qrc = db.scalar(
        select(QuoteRequestCaterer).where(
            QuoteRequestCaterer.quote_request_id == request_id,
            QuoteRequestCaterer.caterer_id == caterer.id,
        )
    )
    if not qrc:
        raise QuoteNotFound

    if quote.supersedes_id is not None:
        old = db.get(Quote, quote.supersedes_id)

        if old is None or old.status != QuoteStatus.sent:
            raise QuoteNotAvailable
        old.status = QuoteStatus.superseded
        quote.status = QuoteStatus.sent
        qrc.responded_at = datetime.datetime.utcnow()
        if qr.user_id is not None:
            notify(
                db,
                user_id=qr.user_id,
                type="quote_received",
                title="Devis révisé reçu",
                body=f"{caterer.name} vient de vous envoyer un devis révisé.",
                related_entity_type="quote",
                related_entity_id=quote.id,
            )
        db.flush()
        return quote

    if qrc.status == QRCStatus.closed:
        raise QuoteRequestClosed

    # Un traiteur qui a déjà répondu ne remplace son devis que par une
    # révision : un second envoi occuperait une autre des trois places et
    # pourrait fermer la demande aux autres traiteurs.
    if qrc.status == QRCStatus.transmitted_to_client:
        raise QuoteAlreadySent

    transmitted = db.scalar(
        select(func.count(QuoteRequestCaterer.id))
        .where(QuoteRequestCaterer.quote_request_id == request_id)
        .where(QuoteRequestCaterer.status == QRCStatus.transmitted_to_client)
    )
    if transmitted >= 3:
        qrc.status = QRCStatus.closed
        raise QuoteRequestClosed

    quote.status = QuoteStatus.sent
    qrc.responded_at = datetime.datetime.utcnow()
    qrc.status = QRCStatus.transmitted_to_client
    qrc.response_rank = transmitted + 1
    if transmitted + 1 == 3:
        remaining = db.scalars(
            select(QuoteRequestCaterer)
            .where(QuoteRequestCaterer.quote_request_id == request_id)
            .where(QuoteRequestCaterer.status == QRCStatus.selected)
            .where(QuoteRequestCaterer.caterer_id != caterer.id)
        ).all()
        for r in remaining:
            r.status = QRCStatus.closed

    if qr.user_id is not None:
        notify(
            db,
            user_id=qr.user_id,
            type="quote_received",
            title="Nouveau devis reçu",
            body=f"{caterer.name} vient de vous envoyer un devis.",
            related_entity_type="quote",
            related_entity_id=quote.id,
        )

    db.flush()
    _workflow_logger.info(
        "quote_submitted",
        extra={
            "event": "quote_submitted",
            "quote_request_id": str(request_id),
            "quote_id": str(quote_id),
            "caterer_id": str(caterer.id),
            "company_id": str(qr.company_id),
            "response_rank": qrc.response_rank,
            "closes_request": qrc.response_rank == 3,
        },
    )
    return quote


def start_quote_revision(
    db,
    *,
    request_id: uuid.UUID,
    quote_id: uuid.UUID,
    caterer: Caterer,
) -> Quote:
    qr = db.scalar(
        select(QuoteRequest).where(QuoteRequest.id == request_id).with_for_update()
    )
    if qr is None:
        raise RequestNotFound
    if qr.status != QuoteRequestStatus.sent_to_caterers:
        raise QuoteRequestNotOpen

    source = db.scalar(
        select(Quote).where(
            Quote.id == quote_id,
            Quote.caterer_id == caterer.id,
            Quote.quote_request_id == request_id,
            Quote.status == QuoteStatus.sent,
        )
    )
    if source is None:
        raise QuoteNotFound

    existing = db.scalar(
        select(Quote).where(
            Quote.supersedes_id == source.id,
            Quote.status == QuoteStatus.draft,
        )
    )
    if existing is not None:
        return existing

    return _copy_as_revision(db, source, valid_until=source.valid_until)


def _copy_as_revision(
    db, source: Quote, *, valid_until, revises_order_id=None
) -> Quote:
    """Brouillon de la version suivante de `source`, lignes comprises."""
    from services.quotes import revision_reference

    # Version suivante de toute la lignée, pas seulement de `source` : après
    # une modification refusée, la suivante repart du même devis accepté et
    # ne doit pas reprendre la référence de celle qui a été refusée.
    version = (
        db.scalar(
            select(func.max(Quote.version)).where(
                Quote.quote_request_id == source.quote_request_id,
                Quote.caterer_id == source.caterer_id,
            )
        )
        or source.version
    ) + 1
    revision = Quote(
        quote_request_id=source.quote_request_id,
        caterer_id=source.caterer_id,
        reference=revision_reference(source.reference, version),
        total_amount_ht=source.total_amount_ht,
        amount_per_person=source.amount_per_person,
        notes=source.notes,
        extra_info=source.extra_info,
        valid_until=valid_until,
        status=QuoteStatus.draft,
        version=version,
        supersedes_id=source.id,
        revises_order_id=revises_order_id,
    )
    db.add(revision)
    db.flush()
    for line in source.lines:
        db.add(
            QuoteLine(
                quote_id=revision.id,
                position=line.position,
                section=line.section,
                description=line.description,
                quantity=line.quantity,
                unit_price_ht=line.unit_price_ht,
                tva_rate=line.tva_rate,
            )
        )
    db.flush()
    return revision


# ---------------------------------------------------------------------------
# Modification d'une commande « à venir »
#
# Le traiteur part du devis accepté : une version v+1 est créée en brouillon
# (`revises_order_id` = la commande), il l'édite puis l'envoie au client. La
# commande garde son devis tant que le client n'a pas accepté la nouvelle
# version ; à l'acceptation, elle bascule dessus et l'ancien devis passe
# `superseded`. Une modification non acceptée avant la livraison ou la date
# de prestation est caduque : la commande initiale s'applique.
# ---------------------------------------------------------------------------


def _delivery_date_passed(order: Order) -> bool:
    return order.delivery_date is not None and order.delivery_date < (
        datetime.date.today()
    )


def pending_order_revision(db, order: Order) -> Quote | None:
    """Version en cours (brouillon ou envoyée) qui modifie `order`."""
    return db.scalar(
        select(Quote)
        .where(Quote.revises_order_id == order.id)
        .where(Quote.status.in_((QuoteStatus.draft, QuoteStatus.sent)))
        .order_by(Quote.created_at.desc())
    )


def can_revise_order(order: Order) -> bool:
    return order.status == OrderStatus.confirmed and not _delivery_date_passed(order)


def start_order_revision(db, *, order_id: uuid.UUID, caterer: Caterer) -> Quote:
    order = db.scalar(
        select(Order)
        .join(Quote, Order.quote_id == Quote.id)
        .where(Order.id == order_id, Quote.caterer_id == caterer.id)
        .with_for_update(of=Order)
    )
    if order is None:
        raise OrderNotFound
    if not can_revise_order(order):
        raise OrderRevisionNotAllowed

    pending = pending_order_revision(db, order)
    if pending is not None:
        if pending.status == QuoteStatus.draft:
            return pending
        raise OrderRevisionNotAllowed

    source = order.quote
    # Une validité déjà échue bloquerait l'acceptation de la modification :
    # on la vide plutôt que de la recopier, le traiteur peut en saisir une.
    valid_until = source.valid_until
    if valid_until is not None and valid_until < datetime.date.today():
        valid_until = None
    revision = _copy_as_revision(
        db, source, valid_until=valid_until, revises_order_id=order.id
    )
    _workflow_logger.info(
        "order_revision_started",
        extra={
            "event": "order_revision_started",
            "order_id": str(order.id),
            "quote_id": str(revision.id),
            "caterer_id": str(caterer.id),
        },
    )
    return revision


def _submit_order_revision(db, *, quote: Quote, caterer: Caterer) -> Quote:
    order = db.scalar(
        select(Order).where(Order.id == quote.revises_order_id).with_for_update()
    )
    if order is None or not can_revise_order(order):
        raise OrderRevisionNotAllowed

    quote.status = QuoteStatus.sent
    qr = order.quote.quote_request
    notify_users(
        db,
        [order.client_admin_id, qr.user_id],
        type="order_revision_received",
        title="Modification de commande à valider",
        body=f"{caterer.name} propose une modification de votre commande. "
        "Elle ne s'appliquera qu'une fois acceptée.",
        related_entity_type="order",
        related_entity_id=order.id,
    )
    db.flush()
    _workflow_logger.info(
        "order_revision_sent",
        extra={
            "event": "order_revision_sent",
            "order_id": str(order.id),
            "quote_id": str(quote.id),
            "caterer_id": str(caterer.id),
        },
    )
    return quote


def _sent_order_revision(db, order: Order) -> Quote | None:
    return db.scalar(
        select(Quote)
        .where(Quote.revises_order_id == order.id)
        .where(Quote.status == QuoteStatus.sent)
        .with_for_update()
    )


def accept_order_revision(db, *, order_id: uuid.UUID, user: User) -> Order:
    order = db.scalar(
        select(Order)
        .join(Quote, Order.quote_id == Quote.id)
        .join(QuoteRequest, Quote.quote_request_id == QuoteRequest.id)
        .where(Order.id == order_id, QuoteRequest.company_id == user.company_id)
        .with_for_update(of=Order)
    )
    if order is None:
        raise OrderNotFound
    if order.status != OrderStatus.confirmed:
        raise OrderRevisionNotAllowed
    revision = _sent_order_revision(db, order)
    if revision is None:
        raise QuoteNotAvailable
    if _delivery_date_passed(order):
        raise OrderRevisionExpired
    if revision.valid_until and revision.valid_until < datetime.date.today():
        raise QuoteExpired

    previous = order.quote
    previous.status = QuoteStatus.superseded
    revision.status = QuoteStatus.accepted
    order.quote_id = revision.id
    db.flush()
    db.refresh(order, attribute_names=["quote"])

    notify_users(
        db,
        caterer_user_ids(db, revision.caterer_id),
        type="order_revision_accepted",
        title="Modification de commande acceptée",
        body="Le client a accepté votre modification : la commande est à jour.",
        related_entity_type="order",
        related_entity_id=order.id,
    )
    _workflow_logger.info(
        "order_revision_accepted",
        extra={
            "event": "order_revision_accepted",
            "order_id": str(order.id),
            "quote_id": str(revision.id),
            "previous_quote_id": str(previous.id),
        },
    )
    return order


def refuse_order_revision(
    db, *, order_id: uuid.UUID, user: User, reason: str | None
) -> Quote:
    order = db.scalar(
        select(Order)
        .join(Quote, Order.quote_id == Quote.id)
        .join(QuoteRequest, Quote.quote_request_id == QuoteRequest.id)
        .where(Order.id == order_id, QuoteRequest.company_id == user.company_id)
        .with_for_update(of=Order)
    )
    if order is None:
        raise OrderNotFound
    revision = _sent_order_revision(db, order)
    if revision is None:
        raise QuoteNotAvailable

    revision.status = QuoteStatus.refused
    revision.refusal_reason = reason or None
    body = "Le client a refusé votre modification : la commande reste inchangée."
    if reason:
        body += f" Motif : {reason}"
    notify_users(
        db,
        caterer_user_ids(db, revision.caterer_id),
        type="order_revision_refused",
        title="Modification de commande refusée",
        body=body,
        related_entity_type="order",
        related_entity_id=order.id,
    )
    db.flush()
    _workflow_logger.info(
        "order_revision_refused",
        extra={
            "event": "order_revision_refused",
            "order_id": str(order.id),
            "quote_id": str(revision.id),
            "has_reason": bool(reason),
        },
    )
    return revision


def _expire_order_revisions(db, order: Order) -> None:
    """La commande est livrée : toute modification en cours est caduque."""
    pending = db.scalars(
        select(Quote)
        .where(Quote.revises_order_id == order.id)
        .where(Quote.status.in_((QuoteStatus.draft, QuoteStatus.sent)))
    ).all()
    was_sent = any(q.status == QuoteStatus.sent for q in pending)
    for q in pending:
        q.status = QuoteStatus.expired
    if was_sent:
        qr = order.quote.quote_request
        notify_users(
            db,
            [order.client_admin_id, qr.user_id],
            type="order_revision_expired",
            title="Modification de commande caduque",
            body="La commande a été livrée avant que la modification proposée "
            "soit acceptée : la commande initiale s'applique.",
            related_entity_type="order",
            related_entity_id=order.id,
        )


def mark_delivered(
    db,
    *,
    order_id: uuid.UUID,
    caterer: Caterer,
) -> Order:
    order = db.scalar(
        select(Order)
        .join(Quote, Order.quote_id == Quote.id)
        .where(Order.id == order_id)
        .where(Quote.caterer_id == caterer.id)
        .where(Order.status == OrderStatus.confirmed)
        .with_for_update()
    )
    if not order:
        raise OrderNotFound
    order.status = OrderStatus.delivered
    _expire_order_revisions(db, order)

    qr = order.quote.quote_request
    notify_users(
        db,
        company_admin_user_ids(db, qr.company_id),
        type="order_delivered",
        title="Commande marquée comme livrée",
        body=f"{caterer.name} a marqué la commande comme livrée.",
        related_entity_type="order",
        related_entity_id=order.id,
    )
    _workflow_logger.info(
        "order_delivered",
        extra={
            "event": "order_delivered",
            "order_id": str(order_id),
            "caterer_id": str(caterer.id),
            "company_id": str(qr.company_id),
        },
    )
    return order

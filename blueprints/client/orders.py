from flask import abort, flash, g, redirect, render_template, request, url_for
from sqlalchemy import select
from sqlalchemy.orm import joinedload, selectinload

from blueprints.client._helpers import ORDER_STATUS_LABELS
from blueprints.middleware import login_required, role_required
from blueprints.scoping import get_company_order, own_requests_filter
from database import get_db
from extensions import limiter
from models import (
    MEAL_TYPE_LABELS,
    Caterer,
    CatererReview,
    Order,
    OrderStatus,
    Quote,
    QuoteRequest,
    QuoteStatus,
)
from forms.client import OrderRevisionForm
from services import reviews as reviews_service
from services import workflow
from services.quotes import build_pdf_preview


ORDER_STATUS_TABS = {
    "all": "Toutes",
    "upcoming": "À venir",
    "to_pay": "À payer",
    "paid": "Payées",
}


def _derive_order_display_status(order):
    if order.status == OrderStatus.paid:
        return "paid"
    if order.status == OrderStatus.invoiced:
        return "to_pay"
    return "upcoming"


def register(bp):
    @bp.route("/orders")
    @login_required
    @role_required("client_admin", "client_user")
    def orders_list():
        user = g.current_user
        db = get_db()
        status_filter = request.args.get("status") or "all"
        if status_filter not in ORDER_STATUS_TABS:
            status_filter = "all"

        stmt = (
            select(Order)
            .join(Quote, Order.quote_id == Quote.id)
            .join(QuoteRequest, Quote.quote_request_id == QuoteRequest.id)
            .where(QuoteRequest.company_id == user.company_id)
            .order_by(Order.created_at.desc())
        )
        own_only = own_requests_filter(user)
        if own_only is not None:
            stmt = stmt.where(own_only)
        orders = db.execute(stmt).scalars().all()

        for order in orders:
            order.display_status = _derive_order_display_status(order)

        if status_filter != "all":
            orders = [o for o in orders if o.display_status == status_filter]

        return render_template(
            "client/orders/list.html",
            user=user,
            orders=orders,
            order_status_labels=ORDER_STATUS_LABELS,
            meal_type_labels=MEAL_TYPE_LABELS,
            status_tabs=ORDER_STATUS_TABS,
            current_tab=status_filter,
        )

    @bp.route("/orders/<uuid:order_id>")
    @login_required
    @role_required("client_admin", "client_user")
    def order_detail(order_id):
        user = g.current_user
        db = get_db()
        order = get_company_order(
            order_id,
            user,
            options=[
                joinedload(Order.quote).options(
                    selectinload(Quote.lines),
                    joinedload(Quote.caterer).selectinload(Caterer.users),
                    joinedload(Quote.quote_request),
                ),
            ],
        )

        caterer = order.quote.caterer
        caterer_user = caterer.users[0] if caterer.users else None

        existing_review = db.scalar(
            select(CatererReview).where(CatererReview.order_id == order.id)
        )
        review_form_visible = existing_review is None and reviews_service.can_review(
            db, order=order, viewer=user
        )

        pdf_preview = (
            build_pdf_preview(order.quote, order.quote.quote_request, caterer)
            if order.quote.lines
            else None
        )

        # Seule une version envoyée concerne le client ; un brouillon reste
        # chez le traiteur.
        revision = workflow.pending_order_revision(db, order)
        if revision is not None and revision.status != QuoteStatus.sent:
            revision = None

        return render_template(
            "client/orders/detail.html",
            user=user,
            order=order,
            order_status_labels=ORDER_STATUS_LABELS,
            caterer_user=caterer_user,
            existing_review=existing_review,
            review_form_visible=review_form_visible,
            pdf_preview=pdf_preview,
            meal_type_labels=MEAL_TYPE_LABELS,
            revision=revision,
            revision_acceptable=revision is not None
            and workflow.can_revise_order(order),
        )

    @bp.route("/orders/<uuid:order_id>/revision/accept", methods=["POST"])
    @limiter.limit("10 per minute")
    @login_required
    @role_required("client_admin", "client_user")
    def order_revision_accept(order_id):
        get_company_order(order_id, g.current_user)
        if not OrderRevisionForm().validate_on_submit():
            abort(400)
        db = get_db()
        try:
            order = workflow.accept_order_revision(
                db, order_id=order_id, user=g.current_user
            )
        except workflow.OrderNotFound:
            abort(404)
        except (workflow.QuoteNotAvailable, workflow.OrderRevisionNotAllowed):
            flash("Cette modification n'est plus disponible.", "error")
            return redirect(url_for("client.order_detail", order_id=order_id))
        except workflow.OrderRevisionExpired:
            flash(
                "La date de prestation est passee : la commande initiale s'applique.",
                "error",
            )
            return redirect(url_for("client.order_detail", order_id=order_id))
        except workflow.QuoteExpired:
            flash("Cette modification a expire.", "error")
            return redirect(url_for("client.order_detail", order_id=order_id))
        db.commit()

        from services import email_triggers

        email_triggers.order_confirmed(db, order=order)
        flash("Modification acceptee : la commande est a jour.", "success")
        return redirect(url_for("client.order_detail", order_id=order_id))

    @bp.route("/orders/<uuid:order_id>/revision/refuse", methods=["POST"])
    @limiter.limit("10 per minute")
    @login_required
    @role_required("client_admin", "client_user")
    def order_revision_refuse(order_id):
        get_company_order(order_id, g.current_user)
        form = OrderRevisionForm()
        if not form.validate_on_submit():
            abort(400)
        db = get_db()
        try:
            workflow.refuse_order_revision(
                db,
                order_id=order_id,
                user=g.current_user,
                reason=(form.refusal_reason.data or "").strip() or None,
            )
        except workflow.OrderNotFound:
            abort(404)
        except workflow.QuoteNotAvailable:
            flash("Cette modification n'est plus disponible.", "error")
            return redirect(url_for("client.order_detail", order_id=order_id))
        db.commit()
        flash("Modification refusee : la commande reste inchangee.", "info")
        return redirect(url_for("client.order_detail", order_id=order_id))

    @bp.route("/orders/<uuid:order_id>/review", methods=["POST"])
    @limiter.limit("10 per minute")
    @login_required
    @role_required("client_admin", "client_user")
    def order_review(order_id):
        user = g.current_user
        db = get_db()
        try:
            reviews_service.submit_review(
                db,
                order_id=order_id,
                viewer=user,
                rating_raw=request.form.get("rating"),
                comment_raw=request.form.get("comment"),
            )
        except reviews_service.InvalidRating:
            flash("Merci de selectionner une note entre 1 et 5 etoiles.", "error")
            return redirect(url_for("client.order_detail", order_id=order_id))
        except reviews_service.OrderNotReviewable:
            abort(404)
        db.commit()
        flash("Merci, votre avis a bien ete enregistre.", "success")
        return redirect(url_for("client.order_detail", order_id=order_id))

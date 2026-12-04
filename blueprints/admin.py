import datetime
import logging
from io import BytesIO

from flask import (
    Blueprint,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from sqlalchemy import case, func, select
from sqlalchemy.orm import joinedload, selectinload

from blueprints.middleware import login_required, role_required
from database import get_db
from extensions import limiter
from forms.caterer import AdminCatererForm, RejectionForm
from forms.client import AdminQuoteRequestForm, CompanySettingsForm, UserProfileForm
from models import (
    MEAL_TYPE_LABELS,
    Caterer,
    CatererStructureType,
    Company,
    CompanyEmployee,
    CompanyService,
    Order,
    OrderStatus,
    Payment,
    PaymentStatus,
    QRCStatus,
    Quote,
    QuoteRequest,
    QuoteRequestCaterer,
    QuoteRequestStatus,
    QuoteStatus,
    User,
    UserRole,
)
from services import geocoding
from services import messagerie as messagerie_service
from services import workflow
from blueprints.auth import _stamp_session
from services.account import apply_profile_form
from services.audit import log_admin_action
from services.notifications import (
    caterer_user_ids,
    company_admin_user_ids,
    notify_users,
)
from services.password_reset import revoke_all_sessions
from services.quotes import build_pdf_preview
from services.siret import is_valid_siret
from blueprints._notifications import register as _register_notifications

logger = logging.getLogger(__name__)

_MAX_PDF_LINES = 500

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("/dashboard")
@login_required
@role_required("super_admin")
def dashboard():
    db = get_db()
    pending_requests = db.scalar(
        select(func.count(QuoteRequest.id)).where(
            QuoteRequest.status == QuoteRequestStatus.pending_review
        )
    )
    pending_caterers = db.scalar(
        select(func.count(Caterer.id)).where(Caterer.is_validated.is_(False))
    )
    active_companies = db.scalar(select(func.count(Company.id)))
    month_start = datetime.date.today().replace(day=1)
    orders_this_month = db.scalar(
        select(func.count(Order.id)).where(Order.created_at >= month_start)
    )
    recent_requests = (
        db.scalars(
            select(QuoteRequest)
            .options(joinedload(QuoteRequest.company))
            .where(QuoteRequest.status == QuoteRequestStatus.pending_review)
            .order_by(QuoteRequest.created_at.desc())
            .limit(5)
        )
        .unique()
        .all()
    )

    orders_to_invoice = (
        db.scalars(
            select(Order)
            .options(
                joinedload(Order.quote)
                .joinedload(Quote.quote_request)
                .joinedload(QuoteRequest.company),
                joinedload(Order.quote).joinedload(Quote.caterer),
            )
            .where(Order.status == OrderStatus.delivered)
            .order_by(Order.updated_at.desc())
            .limit(10)
        )
        .unique()
        .all()
    )

    return render_template(
        "admin/dashboard.html",
        user=g.current_user,
        pending_requests=pending_requests or 0,
        pending_caterers=pending_caterers or 0,
        active_companies=active_companies or 0,
        orders_this_month=orders_this_month or 0,
        recent_requests=recent_requests,
        orders_to_invoice=orders_to_invoice,
        meal_type_labels=MEAL_TYPE_LABELS,
    )


@admin_bp.route("/qualification")
@login_required
@role_required("super_admin")
def qualification():
    db = get_db()
    requests = db.scalars(
        select(QuoteRequest)
        .where(QuoteRequest.status == QuoteRequestStatus.pending_review)
        .order_by(QuoteRequest.created_at.desc())
    ).all()
    return render_template(
        "admin/qualification/list.html",
        user=g.current_user,
        requests=requests,
        meal_type_labels=MEAL_TYPE_LABELS,
    )


_REQUEST_STATUS_TABS: dict[str, str] = {
    "all": "Toutes",
    QuoteRequestStatus.pending_review.value: "En attente",
    QuoteRequestStatus.approved.value: "Approuvées",
    QuoteRequestStatus.sent_to_caterers.value: "Envoyées",
    QuoteRequestStatus.completed.value: "Terminées",
    QuoteRequestStatus.quotes_refused.value: "Devis refusés",
    QuoteRequestStatus.cancelled.value: "Annulées",
    QuoteRequestStatus.draft.value: "Brouillons",
}


_REQUESTS_PAGE_SIZE = 25


@admin_bp.route("/requests")
@login_required
@role_required("super_admin")
def requests_list():
    db = get_db()
    status_filter = request.args.get("status", "all")
    if status_filter not in _REQUEST_STATUS_TABS:
        status_filter = "all"
    page = max(1, request.args.get("page", 1, type=int) or 1)

    # Charge les QRC + caterers pour pouvoir nommer le traiteur destinataire
    # d'une demande directe (is_compare_mode=False). selectinload évite le
    # N+1 sur les ~25 demandes affichées par page.
    stmt = (
        select(QuoteRequest)
        .options(joinedload(QuoteRequest.company))
        .options(joinedload(QuoteRequest.target_caterer))
        .options(
            selectinload(QuoteRequest.caterers).joinedload(QuoteRequestCaterer.caterer)
        )
    )
    count_stmt = select(func.count(QuoteRequest.id))
    if status_filter != "all":
        stmt = stmt.where(QuoteRequest.status == status_filter)
        count_stmt = count_stmt.where(QuoteRequest.status == status_filter)
        stmt = stmt.order_by(QuoteRequest.created_at.desc())
    else:
        pending_priority = case(
            (QuoteRequest.status == QuoteRequestStatus.pending_review, 0),
            else_=1,
        )
        stmt = stmt.order_by(pending_priority, QuoteRequest.created_at.desc())

    total = db.scalar(count_stmt) or 0
    total_pages = max(1, (total + _REQUESTS_PAGE_SIZE - 1) // _REQUESTS_PAGE_SIZE)
    page = min(page, total_pages)
    rows = db.scalars(
        stmt.limit(_REQUESTS_PAGE_SIZE).offset((page - 1) * _REQUESTS_PAGE_SIZE)
    ).all()

    return render_template(
        "admin/requests/list.html",
        user=g.current_user,
        requests=rows,
        status_tabs=_REQUEST_STATUS_TABS,
        current_tab=status_filter,
        meal_type_labels=MEAL_TYPE_LABELS,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/qualification/<uuid:request_id>")
@login_required
@role_required("super_admin")
def qualification_detail(request_id):
    db = get_db()
    qr = db.scalar(
        select(QuoteRequest)
        .where(QuoteRequest.id == request_id)
        .options(
            joinedload(QuoteRequest.user),
            joinedload(QuoteRequest.company),
            selectinload(QuoteRequest.quotes).joinedload(Quote.caterer),
            # Necessaire pour afficher le bloc « Traiteur » d'une demande
            # directe (is_compare_mode=False) : la fiche du traiteur cible
            # + un de ses users comme destinataire de message.
            selectinload(QuoteRequest.caterers)
            .joinedload(QuoteRequestCaterer.caterer)
            .selectinload(Caterer.users),
            joinedload(QuoteRequest.target_caterer).selectinload(Caterer.users),
        )
    )
    if not qr:
        abort(404)
    target_caterer = qr.direct_caterer
    # Premier user du traiteur, comme cote client (cf. blueprints/client/
    # requests.py) : destinataire du message si le traiteur a un compte.
    target_caterer_user = (
        target_caterer.users[0] if target_caterer and target_caterer.users else None
    )
    return render_template(
        "admin/qualification/detail.html",
        user=g.current_user,
        qr=qr,
        target_caterer=target_caterer,
        target_caterer_user=target_caterer_user,
        meal_type_labels=MEAL_TYPE_LABELS,
    )


@admin_bp.route("/qualification/<uuid:request_id>/approve", methods=["POST"])
@login_required
@role_required("super_admin")
def qualification_approve(request_id):
    db = get_db()
    try:
        qrcs = workflow.approve_quote_request(db, request_id=request_id)
    except workflow.RequestNotFound:
        abort(404)
    log_admin_action(
        db,
        g.current_user,
        "quote_request.approve",
        target_type="quote_request",
        target_id=request_id,
        extra={"fanout_size": len(qrcs)},
    )
    db.commit()
    if qrcs:
        flash(f"Demande approuvee et envoyee a {len(qrcs)} traiteur(s).", "success")
    elif db.get(QuoteRequest, request_id).target_caterer_id is not None:
        flash(
            "Le traiteur choisi par le client n'est plus valide : la demande "
            "n'a pas ete envoyee. Pensez a contacter le client.",
            "info",
        )
    else:
        flash(
            "Demande approuvee, mais aucun traiteur valide n'est present "
            "dans le catalogue. Pensez a contacter le client.",
            "info",
        )
    return redirect(url_for("admin.requests_list"))


@admin_bp.route("/qualification/<uuid:request_id>/reject", methods=["POST"])
@login_required
@role_required("super_admin")
def qualification_reject(request_id):
    form = RejectionForm()
    if not form.validate_on_submit():
        flash("Veuillez corriger les erreurs du formulaire.", "error")
        return redirect(url_for("admin.qualification_detail", request_id=request_id))
    db = get_db()
    try:
        workflow.reject_quote_request(
            db,
            request_id=request_id,
            reason=form.rejection_reason.data,
        )
    except workflow.RequestNotFound:
        abort(404)
    log_admin_action(
        db,
        g.current_user,
        "quote_request.reject",
        target_type="quote_request",
        target_id=request_id,
        extra={"reason": form.rejection_reason.data},
    )
    db.commit()
    flash("Demande rejetee.", "info")
    return redirect(url_for("admin.requests_list"))


_EDITABLE_REQUEST_STATUSES = (
    QuoteRequestStatus.pending_review,
    QuoteRequestStatus.sent_to_caterers,
)


@admin_bp.route("/qualification/<uuid:request_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("super_admin")
def qualification_edit(request_id):
    db = get_db()
    qr = db.get(QuoteRequest, request_id)
    if not qr:
        abort(404)
    if qr.status not in _EDITABLE_REQUEST_STATUSES:
        flash("Cette demande ne peut plus etre modifiee.", "error")
        return redirect(url_for("admin.qualification_detail", request_id=request_id))

    if request.method == "POST":
        form = AdminQuoteRequestForm()
        if not form.validate_on_submit():
            flash("Veuillez corriger les erreurs du formulaire.", "error")
            return render_template(
                "admin/qualification/edit.html",
                user=g.current_user,
                qr=qr,
                meal_type_labels=MEAL_TYPE_LABELS,
            ), 400

        prev_address = (qr.event_address, qr.event_city, qr.event_zip_code)

        qr.meal_type = form.meal_type.data or None
        qr.event_date = form.event_date.data
        qr.event_start_time = form.event_start_time.data
        qr.event_end_time = form.event_end_time.data
        qr.guest_count = form.guest_count.data
        qr.event_address = (form.event_address.data or "").strip() or None
        qr.event_city = (form.event_city.data or "").strip() or None
        qr.event_zip_code = (form.event_zip_code.data or "").strip() or None
        qr.budget_global = form.budget_global.data
        qr.budget_per_person = form.budget_per_person.data
        qr.dietary_vegetarian = form.dietary_vegetarian.data
        qr.dietary_halal = form.dietary_halal.data
        qr.dietary_gluten_free = form.dietary_gluten_free.data
        qr.dietary_lactose_free = form.dietary_lactose_free.data
        qr.vegetarian_count = form.vegetarian_count.data
        qr.halal_count = form.halal_count.data
        qr.gluten_free_count = form.gluten_free_count.data
        qr.lactose_free_count = form.lactose_free_count.data
        qr.drinks_details = (form.drinks_details.data or "").strip() or None
        qr.wants_waitstaff = form.wants_waitstaff.data
        qr.service_waitstaff_details = (
            form.service_waitstaff_details.data or ""
        ).strip() or None
        qr.wants_equipment = form.wants_equipment.data
        qr.wants_decoration = form.wants_decoration.data
        qr.wants_nappes = form.wants_nappes.data
        qr.wants_livraison = form.wants_livraison.data
        qr.wants_setup = form.wants_setup.data
        qr.service_setup_time = form.service_setup_time.data
        qr.service_setup_details = (
            form.service_setup_details.data or ""
        ).strip() or None
        qr.wants_cleanup = form.wants_cleanup.data
        qr.message_to_caterer = (form.message_to_caterer.data or "").strip() or None

        # Re-géocode si l'adresse a changé (les coordonnées alimentent le
        # filtre rayon du matching). Erreur silencieuse : None garde
        # l'ancienne valeur.
        new_address = (qr.event_address, qr.event_city, qr.event_zip_code)
        if new_address != prev_address and (qr.event_address or qr.event_city):
            coords = geocoding.geocode_address(
                qr.event_address, qr.event_city, qr.event_zip_code
            )
            if coords is not None:
                qr.event_latitude, qr.event_longitude = coords

        log_admin_action(
            db,
            g.current_user,
            "quote_request.edit",
            target_type="quote_request",
            target_id=request_id,
        )

        notified = 0
        if qr.status == QuoteRequestStatus.sent_to_caterers:
            notified = workflow.notify_request_updated(db, request_id=request_id)
        db.commit()

        if notified:
            flash(
                f"Demande mise a jour. {notified} traiteur(s) notifie(s).",
                "success",
            )
        else:
            flash("Demande mise a jour.", "success")
        return redirect(url_for("admin.qualification_detail", request_id=request_id))

    return render_template(
        "admin/qualification/edit.html",
        user=g.current_user,
        qr=qr,
        meal_type_labels=MEAL_TYPE_LABELS,
    )


@admin_bp.route("/qualification/<uuid:request_id>/cancel", methods=["POST"])
@login_required
@role_required("super_admin")
def qualification_cancel(request_id):
    form = RejectionForm()
    db = get_db()
    qr = db.get(QuoteRequest, request_id)
    if not qr:
        abort(404)
    if qr.status != QuoteRequestStatus.sent_to_caterers:
        flash("Cette demande ne peut pas etre annulee.", "error")
        return redirect(url_for("admin.qualification_detail", request_id=request_id))
    if not form.validate_on_submit():
        flash("Veuillez corriger les erreurs du formulaire.", "error")
        return redirect(url_for("admin.qualification_detail", request_id=request_id))

    reason = form.rejection_reason.data
    notified = workflow.cancel_quote_request(db, request_id=request_id, reason=reason)
    log_admin_action(
        db,
        g.current_user,
        "quote_request.cancel",
        target_type="quote_request",
        target_id=request_id,
        extra={"caterers_notified": notified, "reason": reason},
    )
    db.commit()
    if notified:
        flash(f"Demande annulee. {notified} traiteur(s) notifie(s).", "info")
    else:
        flash("Demande annulee.", "info")
    return redirect(url_for("admin.requests_list"))


@admin_bp.route("/caterers")
@login_required
@role_required("super_admin")
def caterers_list():
    db = get_db()
    caterers = db.scalars(select(Caterer).order_by(Caterer.name)).all()
    # Compteur « demandes en attente de traitement par ce traiteur ».
    # = QRC.status == selected (sollicité, pas encore répondu) sur une
    # demande encore active (sent_to_caterers). On exclut les QR mortes
    # (cancelled/completed/quotes_refused) pour ne pas gonfler le badge
    # avec des demandes que le traiteur n'a plus à traiter.
    pending_qrc_rows = db.execute(
        select(
            QuoteRequestCaterer.caterer_id,
            func.count(QuoteRequestCaterer.id),
        )
        .join(QuoteRequest, QuoteRequest.id == QuoteRequestCaterer.quote_request_id)
        .where(QuoteRequestCaterer.status == QRCStatus.selected)
        .where(QuoteRequest.status == QuoteRequestStatus.sent_to_caterers)
        .group_by(QuoteRequestCaterer.caterer_id)
    ).all()
    pending_by_caterer = {cid: cnt for cid, cnt in pending_qrc_rows}
    return render_template(
        "admin/caterers/list.html",
        user=g.current_user,
        caterers=caterers,
        pending_by_caterer=pending_by_caterer,
    )


@admin_bp.route("/caterers/<uuid:caterer_id>")
@login_required
@role_required("super_admin")
def caterer_detail(caterer_id):
    db = get_db()
    caterer = db.get(Caterer, caterer_id)
    if not caterer:
        abort(404)
    return render_template(
        "admin/caterers/detail.html", user=g.current_user, caterer=caterer
    )


@admin_bp.route("/caterers/<uuid:caterer_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("super_admin")
def caterer_edit(caterer_id):
    db = get_db()
    caterer = db.get(Caterer, caterer_id)
    if not caterer:
        abort(404)
    if request.method == "POST":
        form = AdminCatererForm()
        if not form.validate_on_submit():
            flash("Veuillez corriger les erreurs du formulaire.", "error")
            return render_template(
                "admin/caterers/edit.html",
                user=g.current_user,
                caterer=caterer,
                structure_types=list(CatererStructureType),
            ), 400
        if form.name.data is not None:
            caterer.name = (form.name.data or "").strip() or caterer.name
        if form.siret.data:
            caterer.siret = form.siret.data.strip()
        if form.structure_type.data:
            caterer.structure_type = form.structure_type.data
        caterer.address = (form.address.data or "").strip() or None
        caterer.city = (form.city.data or "").strip() or None
        caterer.zip_code = (form.zip_code.data or "").strip() or None
        caterer.description = (form.description.data or "").strip() or None
        log_admin_action(
            db,
            g.current_user,
            "caterer.edit",
            target_type="caterer",
            target_id=caterer_id,
            extra={"caterer_name": caterer.name},
        )
        db.commit()
        flash(f"Traiteur {caterer.name} mis a jour.", "success")
        return redirect(url_for("admin.caterer_detail", caterer_id=caterer_id))
    return render_template(
        "admin/caterers/edit.html",
        user=g.current_user,
        caterer=caterer,
        structure_types=list(CatererStructureType),
    )


@admin_bp.route("/caterers/<uuid:caterer_id>/validate", methods=["POST"])
@login_required
@role_required("super_admin")
def caterer_validate(caterer_id):
    db = get_db()
    caterer = db.get(Caterer, caterer_id)
    if not caterer:
        abort(404)
    caterer.is_validated = True
    log_admin_action(
        db,
        g.current_user,
        "caterer.validate",
        target_type="caterer",
        target_id=caterer_id,
        extra={"caterer_name": caterer.name},
    )
    db.commit()
    flash(f"Traiteur {caterer.name} valide.", "success")
    return redirect(url_for("admin.caterer_detail", caterer_id=caterer_id))


@admin_bp.route("/caterers/<uuid:caterer_id>/invalidate", methods=["POST"])
@login_required
@role_required("super_admin")
def caterer_invalidate(caterer_id):
    db = get_db()
    caterer = db.get(Caterer, caterer_id)
    if not caterer:
        abort(404)
    caterer.is_validated = False
    staff = db.scalars(select(User).where(User.caterer_id == caterer_id)).all()
    for member in staff:
        revoke_all_sessions(db, member)
    from services.workflow import withdraw_caterer_quotes

    withdraw_caterer_quotes(db, caterer=caterer)
    log_admin_action(
        db,
        g.current_user,
        "caterer.invalidate",
        target_type="caterer",
        target_id=caterer_id,
        extra={"caterer_name": caterer.name},
    )
    db.commit()
    flash(f"Traiteur {caterer.name} invalide.", "info")
    return redirect(url_for("admin.caterer_detail", caterer_id=caterer_id))


@admin_bp.route("/companies")
@login_required
@role_required("super_admin")
def companies_list():
    db = get_db()
    companies = db.scalars(select(Company).order_by(Company.name)).all()
    return render_template(
        "admin/companies/list.html", user=g.current_user, companies=companies
    )


@admin_bp.route("/companies/<uuid:company_id>")
@login_required
@role_required("super_admin")
def company_detail(company_id):
    db = get_db()
    company = db.get(Company, company_id)
    if not company:
        abort(404)
    employees = db.scalars(
        select(CompanyEmployee).where(CompanyEmployee.company_id == company_id)
    ).all()
    services = db.scalars(
        select(CompanyService).where(CompanyService.company_id == company_id)
    ).all()
    requests = db.scalars(
        select(QuoteRequest)
        .where(QuoteRequest.company_id == company_id)
        .order_by(QuoteRequest.created_at.desc())
    ).all()
    return render_template(
        "admin/companies/detail.html",
        user=g.current_user,
        company=company,
        employees=employees,
        services=services,
        requests=requests,
        meal_type_labels=MEAL_TYPE_LABELS,
    )


@admin_bp.route("/companies/<uuid:company_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("super_admin")
def company_edit(company_id):
    db = get_db()
    company = db.get(Company, company_id)
    if not company:
        abort(404)
    if request.method == "POST":
        form = CompanySettingsForm()
        if not form.validate_on_submit():
            flash("Veuillez corriger les erreurs du formulaire.", "error")
            return render_template(
                "admin/companies/edit.html", user=g.current_user, company=company
            ), 400
        new_siret = (form.siret.data or "").strip()
        if new_siret and new_siret != company.siret:
            clash = db.scalar(
                select(Company.id).where(
                    Company.siret == new_siret, Company.id != company.id
                )
            )
            if clash is not None:
                flash("Ce SIRET est deja utilise par une autre entreprise.", "error")
                return render_template(
                    "admin/companies/edit.html", user=g.current_user, company=company
                ), 400
        if form.name.data is not None:
            company.name = (form.name.data or "").strip() or company.name
        if new_siret:
            company.siret = new_siret
        company.address = (form.address.data or "").strip() or None
        company.city = (form.city.data or "").strip() or None
        company.zip_code = (form.zip_code.data or "").strip() or None
        log_admin_action(
            db,
            g.current_user,
            "company.edit",
            target_type="company",
            target_id=company_id,
            extra={"company_name": company.name},
        )
        db.commit()
        flash(f"Entreprise {company.name} mise a jour.", "success")
        return redirect(url_for("admin.company_detail", company_id=company_id))
    return render_template(
        "admin/companies/edit.html", user=g.current_user, company=company
    )


_USER_ROLE_LABELS = {
    UserRole.client_admin: "Admin client",
    UserRole.client_user: "Utilisateur client",
    UserRole.caterer: "Traiteur",
    UserRole.super_admin: "Super admin",
}


@admin_bp.route("/users")
@login_required
@role_required("super_admin")
def users_list():
    from services.user_admin import super_admin_count, users_with_business_history

    db = get_db()
    q = (request.args.get("q") or "").strip()
    stmt = (
        select(User)
        .options(joinedload(User.company), joinedload(User.caterer))
        .order_by(User.created_at.desc())
    )
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(
            (func.lower(User.email).like(like))
            | (func.lower(User.first_name).like(like))
            | (func.lower(User.last_name).like(like))
        )
    users = db.scalars(stmt).unique().all()

    busy_ids = users_with_business_history(db)
    sa_count = super_admin_count(db)
    actor_id = g.current_user.id

    row_state = {}
    for u in users:
        is_self = u.id == actor_id
        is_super_admin = u.role == UserRole.super_admin
        is_last_super_admin = is_super_admin and sa_count <= 1
        has_history = u.id in busy_ids
        row_state[str(u.id)] = {
            "can_delete": not is_self and not is_last_super_admin and not has_history,
            "can_change_role": not is_self and not is_super_admin,
        }
    return render_template(
        "admin/users/list.html",
        user=g.current_user,
        users=users,
        q=q,
        role_labels=_USER_ROLE_LABELS,
        row_state=row_state,
    )


@admin_bp.route("/users/<uuid:user_id>/delete", methods=["POST"])
@login_required
@role_required("super_admin")
@limiter.limit("10 per minute")
def user_delete(user_id):
    from services.user_admin import can_delete_user, delete_user

    db = get_db()
    target = db.get(User, user_id)
    if not target:
        abort(404)
    blocker = can_delete_user(db, target, actor=g.current_user)
    if blocker:
        flash(blocker, "error")
        return redirect(url_for("admin.users_list"))
    target_email = target.email
    log_admin_action(
        db,
        g.current_user,
        "user.delete",
        target_type="user",
        target_id=user_id,
        extra={"email": target_email, "role": str(target.role)},
    )
    delete_user(db, target)
    db.commit()
    flash(f"Compte {target_email} supprime.", "success")
    return redirect(url_for("admin.users_list"))


@admin_bp.route("/users/<uuid:user_id>/role-change", methods=["POST"])
@login_required
@role_required("super_admin")
@limiter.limit("10 per minute")
def user_role_change(user_id):
    from models import CatererStructureType
    from services.user_admin import can_change_role, change_role

    db = get_db()
    target = db.get(User, user_id)
    if not target:
        abort(404)

    raw_role = (request.form.get("role") or "").strip()
    try:
        new_role = UserRole(raw_role)
    except ValueError:
        flash("Rôle cible invalide.", "error")
        return redirect(url_for("admin.users_list"))

    blocker = can_change_role(db, target, new_role, actor=g.current_user)
    if blocker:
        flash(blocker, "error")
        return redirect(url_for("admin.users_list"))

    old_role = str(target.role)
    if old_role == raw_role:
        return redirect(url_for("admin.users_list"))

    kwargs = {}
    if target.role != UserRole.caterer and new_role == UserRole.caterer:
        caterer_name = (request.form.get("caterer_name") or "").strip()
        caterer_siret = (request.form.get("caterer_siret") or "").strip()
        structure_raw = (request.form.get("structure_type") or "").strip()
        invoice_prefix = (request.form.get("invoice_prefix") or "").strip().upper()
        if not (caterer_name and caterer_siret and structure_raw and invoice_prefix):
            flash(
                "Nom, SIRET, type de structure et prefixe facture sont requis "
                "pour creer la fiche traiteur.",
                "error",
            )
            return redirect(url_for("admin.users_list"))
        if not is_valid_siret(caterer_siret):
            flash("Le SIRET du traiteur doit comporter 14 chiffres.", "error")
            return redirect(url_for("admin.users_list"))
        try:
            structure_type = CatererStructureType(structure_raw)
        except ValueError:
            flash("Type de structure invalide.", "error")
            return redirect(url_for("admin.users_list"))
        kwargs = {
            "caterer_name": caterer_name,
            "caterer_siret": caterer_siret,
            "structure_type": structure_type,
            "invoice_prefix": invoice_prefix,
        }

    elif target.role == UserRole.caterer and new_role in (
        UserRole.client_admin,
        UserRole.client_user,
    ):
        company_name = (request.form.get("company_name") or "").strip()
        company_siret = (request.form.get("company_siret") or "").strip()
        if not (company_name and company_siret):
            flash(
                "Nom et SIRET de l'entreprise sont requis pour creer la fiche.",
                "error",
            )
            return redirect(url_for("admin.users_list"))
        if not is_valid_siret(company_siret):
            flash("Le SIRET de l'entreprise doit comporter 14 chiffres.", "error")
            return redirect(url_for("admin.users_list"))
        if db.scalar(select(Company.id).where(Company.siret == company_siret)):
            flash(
                "Ce SIRET est déjà utilisé par une autre entreprise.",
                "error",
            )
            return redirect(url_for("admin.users_list"))
        kwargs = {"company_name": company_name, "company_siret": company_siret}

    target_email = target.email
    change_role(db, target, new_role=new_role, **kwargs)
    log_admin_action(
        db,
        g.current_user,
        "user.role_change",
        target_type="user",
        target_id=user_id,
        extra={"email": target_email, "old_role": old_role, "new_role": raw_role},
    )
    db.commit()
    flash(
        f"Role de {target_email} change : {old_role} -> {raw_role}.",
        "success",
    )
    return redirect(url_for("admin.users_list"))


@admin_bp.route("/payments")
@login_required
@role_required("super_admin")
def payments():
    status_filter = request.args.get("status", "all")
    db = get_db()
    stmt = select(Payment).order_by(Payment.created_at.desc())
    if status_filter != "all":
        try:
            status_enum = PaymentStatus(status_filter)
        except ValueError:
            status_filter = "all"
        else:
            stmt = stmt.where(Payment.status == status_enum)
    payment_list = db.scalars(stmt).all()

    total_revenue = (
        db.scalar(
            select(func.coalesce(func.sum(Payment.amount_total_cents), 0)).where(
                Payment.status == PaymentStatus.succeeded
            )
        )
        or 0
    )
    total_commission = (
        db.scalar(
            select(func.coalesce(func.sum(Payment.application_fee_cents), 0)).where(
                Payment.status == PaymentStatus.succeeded
            )
        )
        or 0
    )
    pending_count = (
        db.scalar(
            select(func.count(Payment.id)).where(
                Payment.status.in_([PaymentStatus.pending, PaymentStatus.processing])
            )
        )
        or 0
    )

    return render_template(
        "admin/payments.html",
        user=g.current_user,
        payments=payment_list,
        total_revenue=total_revenue,
        total_commission=total_commission,
        pending_count=pending_count,
        current_status=status_filter,
    )


@admin_bp.route("/stats")
@login_required
@role_required("super_admin")
def stats():
    db = get_db()
    today = datetime.date.today()
    months = []
    for i in range(11, -1, -1):
        d = today.replace(day=1) - datetime.timedelta(days=i * 30)
        month_start = d.replace(day=1)
        if month_start.month == 12:
            month_end = month_start.replace(year=month_start.year + 1, month=1)
        else:
            month_end = month_start.replace(month=month_start.month + 1)
        revenue = (
            db.scalar(
                select(func.coalesce(func.sum(Payment.amount_total_cents), 0)).where(
                    Payment.status == PaymentStatus.succeeded,
                    Payment.created_at >= month_start,
                    Payment.created_at < month_end,
                )
            )
            or 0
        )
        months.append(
            {
                "label": month_start.strftime("%b %Y"),
                "revenue": revenue / 100,
            }
        )

    top_caterers_rows = db.execute(
        select(
            Caterer.name,
            func.sum(Payment.amount_total_cents).label("revenue"),
            func.count(Payment.id).label("order_count"),
        )
        .join(Caterer, Payment.caterer_id == Caterer.id)
        .where(Payment.status == PaymentStatus.succeeded)
        .group_by(Caterer.id, Caterer.name)
        .order_by(func.sum(Payment.amount_total_cents).desc())
        .limit(5)
    ).all()
    top_caterers = [
        {
            "name": r.name,
            "revenue": (r.revenue or 0) / 100,
            "order_count": r.order_count,
        }
        for r in top_caterers_rows
    ]

    total_requests = db.scalar(select(func.count(QuoteRequest.id))) or 0
    quotes_sent = (
        db.scalar(select(func.count(Quote.id)).where(Quote.status != QuoteStatus.draft))
        or 0
    )
    quotes_accepted = (
        db.scalar(
            select(func.count(Quote.id)).where(Quote.status == QuoteStatus.accepted)
        )
        or 0
    )
    orders_paid = (
        db.scalar(
            select(func.count(Payment.id)).where(
                Payment.status == PaymentStatus.succeeded
            )
        )
        or 0
    )

    geo_rows = db.execute(
        select(
            QuoteRequest.event_city,
            func.count(QuoteRequest.id).label("cnt"),
        )
        .where(QuoteRequest.event_city.isnot(None))
        .group_by(QuoteRequest.event_city)
        .order_by(func.count(QuoteRequest.id).desc())
        .limit(10)
    ).all()
    geo_data = [{"city": r.event_city, "count": r.cnt} for r in geo_rows]

    meal_rows = db.execute(
        select(
            QuoteRequest.meal_type,
            func.count(QuoteRequest.id).label("cnt"),
        )
        .where(QuoteRequest.meal_type.isnot(None))
        .group_by(QuoteRequest.meal_type)
        .order_by(func.count(QuoteRequest.id).desc())
    ).all()
    meal_slug_to_label = {m.value: label for m, label in MEAL_TYPE_LABELS.items()}
    meal_data = [
        {"type": meal_slug_to_label.get(r.meal_type, r.meal_type), "count": r.cnt}
        for r in meal_rows
    ]

    return render_template(
        "admin/stats.html",
        user=g.current_user,
        months=months,
        top_caterers=top_caterers,
        funnel={
            "requests": total_requests,
            "quotes_sent": quotes_sent,
            "quotes_accepted": quotes_accepted,
            "orders_paid": orders_paid,
        },
        geo_data=geo_data,
        meal_data=meal_data,
    )


ORDER_STATUS_TABS = {
    "all": "Toutes",
    "upcoming": "À venir",
    "delivered": "Livrées",
    "invoiced": "Facturées",
    "paid": "Payées",
    "disputed": "Litige",
}

_TAB_TO_STATUSES = {
    "upcoming": (OrderStatus.confirmed,),
    "delivered": (OrderStatus.delivered,),
    "invoiced": (OrderStatus.invoicing, OrderStatus.invoiced),
    "paid": (OrderStatus.paid,),
    "disputed": (OrderStatus.disputed,),
}

_ADMIN_ORDER_TRANSITIONS = {
    "invoice": (OrderStatus.delivered, OrderStatus.invoiced),
    "pay": (OrderStatus.invoiced, OrderStatus.paid),
}


@admin_bp.route("/orders")
@login_required
@role_required("super_admin")
def orders_list():
    db = get_db()
    status_filter = request.args.get("status") or "all"
    if status_filter not in ORDER_STATUS_TABS:
        status_filter = "all"

    stmt = (
        select(Order)
        .options(
            joinedload(Order.quote)
            .joinedload(Quote.quote_request)
            .joinedload(QuoteRequest.company),
            joinedload(Order.quote).joinedload(Quote.caterer),
        )
        .order_by(Order.created_at.desc())
    )
    if status_filter != "all":
        stmt = stmt.where(Order.status.in_(_TAB_TO_STATUSES[status_filter]))

    orders = db.scalars(stmt).unique().all()
    return render_template(
        "admin/orders/list.html",
        user=g.current_user,
        orders=orders,
        status_tabs=ORDER_STATUS_TABS,
        current_tab=status_filter,
    )


@admin_bp.route("/orders/<uuid:order_id>")
@login_required
@role_required("super_admin")
def order_detail(order_id):
    db = get_db()
    order = db.scalar(
        select(Order)
        .options(
            joinedload(Order.quote).options(
                selectinload(Quote.lines),
                joinedload(Quote.caterer),
                joinedload(Quote.quote_request).joinedload(QuoteRequest.company),
            ),
            selectinload(Order.payments),
        )
        .where(Order.id == order_id)
    )
    if not order:
        abort(404)
    pdf_preview = (
        build_pdf_preview(order.quote, order.quote.quote_request, order.quote.caterer)
        if order.quote.lines
        else None
    )
    return render_template(
        "admin/orders/detail.html",
        user=g.current_user,
        order=order,
        pdf_preview=pdf_preview,
        meal_type_labels=MEAL_TYPE_LABELS,
    )


@admin_bp.route("/quotes/<uuid:q_id>/pdf", methods=["GET"])
@login_required
@role_required("super_admin")
@limiter.limit("20 per minute")
def quote_pdf(q_id):
    from services.quote_pdf import render_quote_pdf

    db = get_db()
    quote = db.scalar(
        select(Quote)
        .options(
            selectinload(Quote.lines),
            joinedload(Quote.caterer),
            joinedload(Quote.quote_request).options(
                joinedload(QuoteRequest.company),
                joinedload(QuoteRequest.user),
            ),
        )
        .where(Quote.id == q_id)
    )
    if not quote:
        abort(404)
    if len(quote.lines) > _MAX_PDF_LINES:
        abort(413)

    pdf_bytes = render_quote_pdf(quote, quote.quote_request, quote.caterer)
    logger.info(
        "quote_pdf_downloaded admin_user_id=%s quote_id=%s reference=%s lines=%d",
        g.current_user.id,
        quote.id,
        quote.reference,
        len(quote.lines),
    )
    return send_file(
        BytesIO(pdf_bytes),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"devis-{quote.reference}.pdf",
    )


@admin_bp.route("/orders/<uuid:order_id>/transition", methods=["POST"])
@login_required
@role_required("super_admin")
def order_transition(order_id):
    action = request.form.get("action")
    if action not in _ADMIN_ORDER_TRANSITIONS:
        abort(400)
    expected, target = _ADMIN_ORDER_TRANSITIONS[action]

    db = get_db()
    order = db.get(Order, order_id)
    if not order:
        abort(404)

    if order.status != expected:
        flash(
            f"Transition impossible : la commande est en statut {order.status.value}.",
            "error",
        )
        return redirect(url_for("admin.order_detail", order_id=order_id))

    previous = (
        OrderStatus(order.status) if isinstance(order.status, str) else order.status
    )
    order.status = target
    log_admin_action(
        db,
        g.current_user,
        f"order.{action}",
        target_type="order",
        target_id=order_id,
        extra={"from": previous.value, "to": target.value},
    )

    qr = order.quote.quote_request
    caterer_id = order.quote.caterer_id
    if action == "invoice":
        client_title = "Facture disponible"
        client_body = "Votre facture est prête. Vous pouvez la consulter depuis le détail de la commande."
        caterer_title = "Commande facturée"
        caterer_body = "La commande a été facturée par notre équipe."
    elif action == "pay":
        client_title = "Paiement reçu"
        client_body = "Le paiement de votre commande a été enregistré. Merci !"
        caterer_title = "Paiement reçu"
        caterer_body = (
            "Le paiement de la commande a été enregistré et sera viré sous peu."
        )
    else:
        client_title = caterer_title = f"Commande passée en {target.value}"
        client_body = caterer_body = ""

    notify_users(
        db,
        company_admin_user_ids(db, qr.company_id),
        type=f"order_{action}",
        title=client_title,
        body=client_body,
        related_entity_type="order",
        related_entity_id=order_id,
    )
    notify_users(
        db,
        caterer_user_ids(db, caterer_id),
        type=f"order_{action}",
        title=caterer_title,
        body=caterer_body,
        related_entity_type="order",
        related_entity_id=order_id,
    )

    if target == OrderStatus.paid:
        from services.reviews import notify_review_invite

        notify_review_invite(db, order=order)
    db.commit()
    flash(f"Commande passée en {target.value}.", "success")
    return redirect(url_for("admin.order_detail", order_id=order_id))


def _admin_messagerie_ctx(*, threads, active_thread_id, active):
    return {
        "threads": threads,
        "active_thread_id": active_thread_id,
        "active": active,
        "list_endpoint": "admin.messages",
        "thread_endpoint": "admin.message_thread",
        "show_role_badges": True,
        "read_only": False,
        "current_user_id": str(g.current_user.id),
    }


@admin_bp.route("/messages")
@login_required
@role_required("super_admin")
def messages():
    db = get_db()
    threads = messagerie_service.threads_for_viewer(db, g.current_user)
    return render_template(
        "messagerie/page.html",
        user=g.current_user,
        messagerie_ctx=_admin_messagerie_ctx(
            threads=threads,
            active_thread_id=None,
            active=None,
        ),
    )


@admin_bp.route("/messages/<uuid:thread_id>")
@login_required
@role_required("super_admin")
def message_thread(thread_id):
    db = get_db()
    active = messagerie_service.active_thread_context(
        db, thread_id=thread_id, viewer=g.current_user
    )
    if active is None:
        abort(404)
    threads = messagerie_service.threads_for_viewer(db, g.current_user)
    return render_template(
        "messagerie/page.html",
        user=g.current_user,
        messagerie_ctx=_admin_messagerie_ctx(
            threads=threads,
            active_thread_id=str(thread_id),
            active=active,
        ),
    )


@admin_bp.route("/profile", methods=["GET", "POST"])
@login_required
@role_required("super_admin")
def profile():
    user = g.current_user
    if request.method == "POST":
        form = UserProfileForm()
        if not form.validate_on_submit():
            flash("Veuillez corriger les erreurs du formulaire.", "error")
            return render_template("admin/profile.html", user=user), 400
        db = get_db()
        err = apply_profile_form(db, user, form)
        if err:
            flash(err, "error")
            return render_template("admin/profile.html", user=user), 400
        db.commit()
        _stamp_session(user)
        flash("Profil mis à jour.", "success")
        return redirect(url_for("admin.profile"))
    return render_template("admin/profile.html", user=user)


_register_notifications(admin_bp, roles=("super_admin",))

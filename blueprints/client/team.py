import datetime
import hashlib
import secrets

from flask import abort, flash, g, redirect, render_template, url_for
from sqlalchemy import func, select, update

from blueprints.client._helpers import own_service_id
from blueprints.middleware import login_required, role_required
from blueprints.scoping import (
    get_company_employee,
    get_company_service,
    get_pending_user,
)
from database import get_db
from extensions import limiter
from forms.client import EmployeeForm, ServiceForm
from models import (
    Company,
    CompanyEmployee,
    CompanyService,
    MembershipStatus,
    Order,
    OrderStatus,
    Quote,
    QuoteRequest,
    QuoteRequestStatus,
    User,
    UserRole,
)
from services.audit import log_admin_action
from services.notifications import notify
from services.password_reset import revoke_all_sessions

INVITE_TOKEN_TTL_DAYS = 7

_OPEN_REQUEST_STATUSES = (
    QuoteRequestStatus.draft,
    QuoteRequestStatus.pending_review,
    QuoteRequestStatus.approved,
    QuoteRequestStatus.sent_to_caterers,
)

# Commandes dont la facture n'est pas encore partie.
_UNBILLED_ORDER_STATUSES = (
    OrderStatus.confirmed,
    OrderStatus.delivered,
    OrderStatus.invoicing,
)


def _hash_invite_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _send_invite(db, employee) -> None:
    """Émet un nouveau lien d'invitation et l'envoie au collaborateur, après
    l'enregistrement du jeton."""
    from services import email_triggers

    raw_token = secrets.token_urlsafe(32)
    employee.invite_token = _hash_invite_token(raw_token)
    employee.invited_at = datetime.datetime.utcnow()
    db.commit()
    email_triggers.team_invite(
        employee, raw_token=raw_token, ttl_days=INVITE_TOKEN_TTL_DAYS
    )
    flash(f"Invitation envoyée à {employee.email}.", "success")


def _remove_member(db, admin, target) -> None:
    """Retire `target` de la structure de `admin` : accès révoqué, demandes
    ouvertes et commandes non facturées transférées à `admin`, retrait
    journalisé. Ne commite pas."""
    target.membership_status = MembershipStatus.rejected
    target.company_id = None
    revoke_all_sessions(db, target)
    # Les demandes encore ouvertes et les commandes pas encore
    # facturées du membre passent à l'administrateur qui le
    # retire : il en reçoit désormais les devis, les
    # notifications et la facture.
    handed_request_ids = db.scalars(
        update(QuoteRequest)
        .where(
            QuoteRequest.company_id == admin.company_id,
            QuoteRequest.user_id == target.id,
            QuoteRequest.status.in_(_OPEN_REQUEST_STATUSES),
        )
        .values(user_id=admin.id)
        .returning(QuoteRequest.id)
    ).all()
    company_quote_ids = (
        select(Quote.id)
        .join(QuoteRequest, Quote.quote_request_id == QuoteRequest.id)
        .where(QuoteRequest.company_id == admin.company_id)
    )
    handed_order_ids = db.scalars(
        update(Order)
        .where(
            Order.client_admin_id == target.id,
            Order.status.in_(_UNBILLED_ORDER_STATUSES),
            Order.quote_id.in_(company_quote_ids),
        )
        .values(client_admin_id=admin.id)
        .returning(Order.id)
        .execution_options(synchronize_session="fetch")
    ).all()
    log_admin_action(
        db,
        admin,
        "company.member_remove",
        target_type="user",
        target_id=target.id,
        extra={
            "company_id": str(admin.company_id),
            "was_admin": target.role == UserRole.client_admin,
            "handed_quote_request_ids": [str(i) for i in handed_request_ids],
            "handed_order_ids": [str(i) for i in handed_order_ids],
        },
    )


def register(bp):
    @bp.route("/team")
    @login_required
    @role_required("client_admin")
    def team():
        user = g.current_user
        db = get_db()
        services = db.scalars(
            select(CompanyService).where(CompanyService.company_id == user.company_id)
        ).all()
        employees = db.scalars(
            select(CompanyEmployee).where(CompanyEmployee.company_id == user.company_id)
        ).all()
        pending_users = db.scalars(
            select(User).where(
                User.company_id == user.company_id,
                User.membership_status == MembershipStatus.pending,
            )
        ).all()

        # Un compte actif sans fiche n'apparaissait nulle part et ne pouvait
        # pas être retiré par l'administrateur.
        members_without_card = db.scalars(
            select(User).where(
                User.company_id == user.company_id,
                User.membership_status == MembershipStatus.active,
                ~User.id.in_(
                    select(CompanyEmployee.user_id).where(
                        CompanyEmployee.company_id == user.company_id,
                        CompanyEmployee.user_id.is_not(None),
                    )
                ),
            )
        ).all()

        return render_template(
            "client/team.html",
            user=user,
            services=services,
            employees=employees,
            pending_users=pending_users,
            members_without_card=members_without_card,
        )

    @bp.route("/team/services", methods=["POST"])
    @login_required
    @role_required("client_admin")
    def team_service_create():
        user = g.current_user
        form = ServiceForm()
        if not form.validate_on_submit():
            flash("Le nom du service est obligatoire.", "error")
            return redirect(url_for("client.team"))
        db = get_db()
        service = CompanyService(
            company_id=user.company_id,
            name=form.name.data.strip(),
            description=(form.description.data or "").strip() or None,
            annual_budget=form.annual_budget.data,
        )
        db.add(service)
        db.commit()
        flash("Service cree.", "success")
        return redirect(url_for("client.team"))

    @bp.route("/team/services/<uuid:service_id>/edit", methods=["POST"])
    @login_required
    @role_required("client_admin")
    def team_service_edit(service_id):
        user = g.current_user
        db = get_db()
        service = get_company_service(service_id, user.company_id)
        form = ServiceForm()
        if not form.validate_on_submit():
            flash("Le nom du service est obligatoire.", "error")
            return redirect(url_for("client.team"))
        service.name = form.name.data.strip()
        service.description = (form.description.data or "").strip() or None
        service.annual_budget = form.annual_budget.data
        db.commit()
        flash("Service mis a jour.", "success")
        return redirect(url_for("client.team"))

    @bp.route("/team/services/<uuid:service_id>/delete", methods=["POST"])
    @login_required
    @role_required("client_admin")
    def team_service_delete(service_id):
        user = g.current_user
        db = get_db()
        service = get_company_service(service_id, user.company_id)
        employee_count = db.scalar(
            select(func.count(CompanyEmployee.id)).where(
                CompanyEmployee.service_id == service_id
            )
        )
        if employee_count > 0:
            flash(
                "Impossible de supprimer un service auquel des employes sont rattaches.",
                "error",
            )
            return redirect(url_for("client.team"))
        db.delete(service)
        db.commit()
        flash("Service supprime.", "success")
        return redirect(url_for("client.team"))

    @bp.route("/team/employees", methods=["POST"])
    @login_required
    @role_required("client_admin")
    @limiter.limit("10 per minute")
    def team_employee_create():
        user = g.current_user
        form = EmployeeForm()
        if not form.validate_on_submit():
            flash("Prenom, nom et email sont obligatoires.", "error")
            return redirect(url_for("client.team"))
        db = get_db()
        email = form.email.data.strip().lower()
        duplicate = db.scalar(
            select(CompanyEmployee).where(
                CompanyEmployee.company_id == user.company_id,
                CompanyEmployee.email == email,
            )
        )
        if duplicate:
            flash(
                "Un collaborateur avec cette adresse e-mail existe deja.",
                "error",
            )
            return redirect(url_for("client.team"))
        employee = CompanyEmployee(
            company_id=user.company_id,
            first_name=form.first_name.data.strip(),
            last_name=form.last_name.data.strip(),
            email=email,
            position=(form.position.data or "").strip() or None,
            service_id=own_service_id(db, user, form.service_id.data),
        )
        db.add(employee)
        _send_invite(db, employee)
        return redirect(url_for("client.team"))

    @bp.route("/team/employees/<uuid:employee_id>/edit", methods=["POST"])
    @login_required
    @role_required("client_admin")
    def team_employee_edit(employee_id):
        user = g.current_user
        db = get_db()
        employee = get_company_employee(employee_id, user.company_id)
        form = EmployeeForm()
        if not form.validate_on_submit():
            flash("Prenom, nom et email sont obligatoires.", "error")
            return redirect(url_for("client.team"))
        employee.first_name = form.first_name.data.strip()
        employee.last_name = form.last_name.data.strip()
        new_email = form.email.data.strip().lower()
        if employee.user_id is None and new_email != (employee.email or "").lower():
            employee.invite_token = None
            employee.invited_at = None
        employee.email = new_email
        employee.position = (form.position.data or "").strip() or None
        employee.service_id = own_service_id(db, user, form.service_id.data)
        db.commit()
        flash("Employe mis a jour.", "success")
        return redirect(url_for("client.team"))

    @bp.route("/team/employees/<uuid:employee_id>/delete", methods=["POST"])
    @login_required
    @role_required("client_admin")
    def team_employee_delete(employee_id):
        user = g.current_user
        db = get_db()
        employee = get_company_employee(employee_id, user.company_id)
        if employee.user_id == user.id:
            flash("Vous ne pouvez pas vous retirer vous-même des effectifs.", "error")
            return redirect(url_for("client.team"))
        if employee.user_id:
            target = db.get(User, employee.user_id)
            if target is not None and target.company_id == user.company_id:
                _remove_member(db, user, target)
        db.delete(employee)
        db.commit()
        flash("Employe supprime.", "success")
        return redirect(url_for("client.team"))

    @bp.route("/team/members/<uuid:user_id>/remove", methods=["POST"])
    @login_required
    @role_required("client_admin")
    def team_member_remove(user_id):
        admin = g.current_user
        db = get_db()
        if user_id == admin.id:
            flash("Vous ne pouvez pas vous retirer vous-même de la structure.", "error")
            return redirect(url_for("client.team"))
        target = db.scalar(
            select(User).where(
                User.id == user_id,
                User.company_id == admin.company_id,
                User.membership_status == MembershipStatus.active,
            )
        )
        if target is None:
            abort(404)
        _remove_member(db, admin, target)
        db.commit()
        flash("Membre retire de la structure.", "success")
        return redirect(url_for("client.team"))

    @bp.route("/team/employees/<uuid:employee_id>/invite", methods=["POST"])
    @login_required
    @role_required("client_admin")
    @limiter.limit("10 per minute")
    def team_employee_invite(employee_id):
        user = g.current_user
        db = get_db()
        employee = get_company_employee(employee_id, user.company_id)
        if employee.user_id is not None:
            flash(
                "Ce collaborateur a deja un compte; aucune invitation necessaire.",
                "info",
            )
            return redirect(url_for("client.team"))
        _send_invite(db, employee)
        return redirect(url_for("client.team"))

    @bp.route("/team/employees/<uuid:employee_id>/invite/revoke", methods=["POST"])
    @login_required
    @role_required("client_admin")
    def team_employee_invite_revoke(employee_id):
        user = g.current_user
        db = get_db()
        employee = get_company_employee(employee_id, user.company_id)
        employee.invite_token = None
        employee.invited_at = None
        db.commit()
        flash("Invitation revoquee.", "info")
        return redirect(url_for("client.team"))

    @bp.route("/team/approve/<uuid:user_id>", methods=["POST"])
    @login_required
    @role_required("client_admin")
    def team_approve(user_id):
        admin = g.current_user
        db = get_db()
        target_user = get_pending_user(user_id, admin.company_id)
        target_user.membership_status = MembershipStatus.active

        # Une fiche n'est reprise que si elle désigne déjà ce compte. Une
        # simple égalité d'adresse ne prouve pas que le demandeur contrôle
        # la boîte : on crée alors une fiche distincte et l'invitation de la
        # fiche existante reste valable.
        existing = db.scalar(
            select(CompanyEmployee).where(
                CompanyEmployee.company_id == admin.company_id,
                CompanyEmployee.user_id == target_user.id,
            )
        )
        if existing:
            existing.first_name = target_user.first_name
            existing.last_name = target_user.last_name
            existing.email = target_user.email
        else:
            db.add(
                CompanyEmployee(
                    company_id=admin.company_id,
                    first_name=target_user.first_name,
                    last_name=target_user.last_name,
                    email=target_user.email,
                    user_id=target_user.id,
                )
            )

        company = db.get(Company, admin.company_id)
        notify(
            db,
            user_id=target_user.id,
            type="membership_approved",
            title="Bienvenue !",
            body=f"Votre rattachement à {company.name if company else 'votre structure'} a été validé.",
            related_entity_type="company",
            related_entity_id=admin.company_id,
        )

        db.commit()
        flash("Membre approuve et ajoute aux effectifs.", "success")
        return redirect(url_for("client.team"))

    @bp.route("/team/reject/<uuid:user_id>", methods=["POST"])
    @login_required
    @role_required("client_admin")
    def team_reject(user_id):
        admin = g.current_user
        db = get_db()
        target_user = get_pending_user(user_id, admin.company_id)
        target_user.membership_status = MembershipStatus.rejected
        revoke_all_sessions(db, target_user)
        db.commit()
        flash("Membre rejete.", "info")
        return redirect(url_for("client.team"))

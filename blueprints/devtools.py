"""Switcher de comptes de démo, actif seulement avec ENABLE_DEMO_SEED=1.

Il connecte sans mot de passe. Hors dev local, il est verrouillé par un
code (DEV_SWITCH_KEY) : le bouton du switcher demande ce code une fois (ou
/dev/unlock), et le navigateur reçoit un cookie signé. Sans ce cookie, le
switcher ne propose que la saisie du code et la bascule répond 404. Changer
le code révoque tous les cookies émis.
"""

from __future__ import annotations

import hashlib
import hmac

from flask import (
    Blueprint,
    abort,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select

from blueprints.auth import _stamp_session
from config import settings
from database import get_db
from extensions import limiter
from models import User

devtools_bp = Blueprint("devtools", __name__, url_prefix="/dev")

DEMO_ACCOUNTS = [
    {
        # Le super admin est cree par init_db.py avec ADMIN_EMAIL.
        "email": settings.admin_email,
        "label": "Super Admin",
        "role": "super_admin",
    },
    {
        "email": "alice@acme-solutions.fr",
        "label": "Alice (Acme)",
        "role": "client_admin",
    },
    {"email": "bob@techcorp.fr", "label": "Bob (TechCorp)", "role": "client_admin"},
    {
        "email": "claire@acme-solutions.fr",
        "label": "Claire (Acme)",
        "role": "client_user",
    },
    {
        "email": "contact@saveurs-solidaires.fr",
        "label": "ESAT Saveurs",
        "role": "caterer",
    },
    {"email": "contact@traiteur-co.fr", "label": "EA Traiteur & Co", "role": "caterer"},
    {
        "email": "contact@delices-engages.fr",
        "label": "EI Delices Engages",
        "role": "caterer",
    },
    {
        "email": "contact@marmites-du-sud.fr",
        "label": "EI Marmites du Sud",
        "role": "caterer",
    },
]
_DEMO_EMAILS = {a["email"] for a in DEMO_ACCOUNTS}

UNLOCK_COOKIE = "dev_switch_unlock"
UNLOCK_MAX_AGE = 30 * 24 * 3600


def _switch_key() -> str:
    key = settings.dev_switch_key
    return key.get_secret_value() if key else ""


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        settings.secret_key.get_secret_value(), salt="dev-switch-unlock"
    )


def _key_fingerprint(key: str) -> str:
    # Lie le cookie au code en vigueur sans y mettre le code lui-même.
    return hashlib.sha256(key.encode()).hexdigest()


def switch_unlocked() -> bool:
    """Le switcher est-il utilisable par ce navigateur ?"""
    key = _switch_key()
    if not key:
        return True
    token = request.cookies.get(UNLOCK_COOKIE)
    if not token:
        return False
    try:
        payload = _serializer().loads(token, max_age=UNLOCK_MAX_AGE)
    except BadSignature:
        return False
    return hmac.compare_digest(str(payload), _key_fingerprint(key))


def _back_to():
    """Page d'où vient le formulaire du switcher, si c'est un chemin local."""
    target = request.form.get("next") or ""
    if target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("landing")


@devtools_bp.route("/unlock", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def unlock():
    key = _switch_key()
    if not key:
        abort(404)
    if request.method == "GET":
        return render_template("devtools/unlock.html")

    submitted = request.form.get("code") or ""
    if not hmac.compare_digest(submitted.encode(), key.encode()):
        flash("Code incorrect.", "error")
        if request.form.get("next"):
            return redirect(_back_to())
        return render_template("devtools/unlock.html"), 403

    resp = make_response(redirect(_back_to()))
    resp.set_cookie(
        UNLOCK_COOKIE,
        _serializer().dumps(_key_fingerprint(key)),
        max_age=UNLOCK_MAX_AGE,
        httponly=True,
        secure=settings.secure_cookies,
        samesite="Lax",
    )
    flash("Switcher de comptes déverrouillé sur ce navigateur.", "info")
    return resp


@devtools_bp.route("/lock", methods=["POST"])
def lock():
    resp = make_response(redirect(_back_to()))
    resp.delete_cookie(UNLOCK_COOKIE)
    return resp


@devtools_bp.route("/switch-account", methods=["POST"])
@limiter.exempt
def switch_account():
    if not switch_unlocked():
        abort(404)
    email = (request.form.get("email") or "").strip().lower()
    if email not in _DEMO_EMAILS:
        abort(403)

    db = get_db()
    user = db.scalar(select(User).where(User.email == email))
    if not user:
        flash(f"Compte demo introuvable : {email}.", "error")
        return redirect(url_for("auth.login"))

    _stamp_session(user)
    session.permanent = True
    flash(f"[DEV] Connecte en tant que {user.email}.", "info")
    return redirect(url_for("landing"))

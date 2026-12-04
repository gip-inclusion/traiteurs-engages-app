"""Tests des pièces jointes dans la messagerie.

Couvre l'envoi (multipart) avec fichier, la PJ seule (sans texte), le
rejet d'un type interdit, et surtout le **contrôle d'accès** à la route
de téléchargement : seuls les participants du thread peuvent récupérer
la PJ (un thread est privé).

L'envoi se teste en tant que super_admin → user : ça court-circuite le
gate VULN-04 (relation métier) sans avoir à monter une commande/devis.
CSRF est désactivé en test (cf. conftest).
"""

import io
import re
import uuid

import pytest
from PIL import Image
from sqlalchemy import select


def _png_upload():
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "blue").save(buf, format="PNG")
    buf.seek(0)
    return buf


def _user_id(email):
    from database import session_factory
    from models import User

    s = session_factory()
    try:
        return s.scalar(select(User.id).where(User.email == email))
    finally:
        s.close()


def _latest_message_with_attachment(thread_id):
    from database import session_factory
    from models import Message

    s = session_factory()
    try:
        return s.scalar(
            select(Message)
            .where(Message.thread_id == thread_id)
            .where(Message.attachment_url.is_not(None))
            .order_by(Message.created_at.desc())
        )
    finally:
        s.close()


def _cleanup_thread(thread_id):
    from database import session_factory
    from models import Message

    s = session_factory()
    try:
        s.execute(Message.__table__.delete().where(Message.thread_id == thread_id))
        s.commit()
    finally:
        s.close()


# ---------------------------------------------------------------------------
# Envoi
# ---------------------------------------------------------------------------


def test_send_message_with_attachment(client, login):
    login("admin@test.local")  # super_admin → skip VULN-04 gate
    alice_id = _user_id("alice@test.local")
    r = client.post(
        "/api/messages",
        data={
            "recipient_id": str(alice_id),
            "body": "Voici le document",
            "file": (_png_upload(), "doc.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201, r.data
    thread_id = r.get_json()["thread_id"]
    try:
        msg = _latest_message_with_attachment(uuid.UUID(thread_id))
        assert msg is not None
        assert msg.attachment_url
        assert msg.attachment_name == "doc.png"
    finally:
        _cleanup_thread(uuid.UUID(thread_id))


def test_send_attachment_only_without_body(client, login):
    """PJ seule autorisée : body vide + fichier → 201."""
    login("admin@test.local")
    alice_id = _user_id("alice@test.local")
    r = client.post(
        "/api/messages",
        data={
            "recipient_id": str(alice_id),
            "body": "",
            "file": (_png_upload(), "photo.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201, r.data
    thread_id = r.get_json()["thread_id"]
    try:
        msg = _latest_message_with_attachment(uuid.UUID(thread_id))
        assert msg is not None
        assert msg.body == ""
        assert msg.attachment_url
    finally:
        _cleanup_thread(uuid.UUID(thread_id))


def test_send_message_without_body_or_file_is_rejected(client, login):
    login("admin@test.local")
    alice_id = _user_id("alice@test.local")
    r = client.post(
        "/api/messages",
        json={"recipient_id": str(alice_id), "body": ""},
    )
    assert r.status_code == 400


def test_send_message_rejects_disallowed_file_type(client, login):
    login("admin@test.local")
    alice_id = _user_id("alice@test.local")
    r = client.post(
        "/api/messages",
        data={
            "recipient_id": str(alice_id),
            "body": "",
            "file": (io.BytesIO(b"hello world"), "notes.txt"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# Contrôle d'accès à la pièce jointe (le point sécurité)
# ---------------------------------------------------------------------------


def _send_with_attachment(client, login):
    """Envoie une PJ (admin → alice) et renvoie (message_id, thread_id)."""
    login("admin@test.local")
    alice_id = _user_id("alice@test.local")
    r = client.post(
        "/api/messages",
        data={
            "recipient_id": str(alice_id),
            "body": "doc",
            "file": (_png_upload(), "secret.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201, r.data
    thread_id = uuid.UUID(r.get_json()["thread_id"])
    msg = _latest_message_with_attachment(thread_id)
    return msg.id, thread_id


def test_attachment_downloadable_by_sender(client, login):
    msg_id, thread_id = _send_with_attachment(client, login)
    try:
        # admin est le sender (toujours loggé)
        r = client.get(f"/api/messages/{msg_id}/attachment")
        assert r.status_code == 200
        assert r.data[:8] == b"\x89PNG\r\n\x1a\n"  # vrai PNG ré-encodé
    finally:
        _cleanup_thread(thread_id)


def test_attachment_downloadable_by_recipient(client, login):
    msg_id, thread_id = _send_with_attachment(client, login)
    try:
        login("alice@test.local")  # recipient
        r = client.get(f"/api/messages/{msg_id}/attachment")
        assert r.status_code == 200
    finally:
        _cleanup_thread(thread_id)


def test_attachment_forbidden_for_third_party(client, login):
    """bob n'est ni sender ni recipient → 403, la PJ ne fuite pas."""
    msg_id, thread_id = _send_with_attachment(client, login)
    try:
        login("bob@test.local")  # tiers
        r = client.get(f"/api/messages/{msg_id}/attachment")
        assert r.status_code == 403
    finally:
        _cleanup_thread(thread_id)


def test_attachment_404_for_unknown_message(client, login):
    login("admin@test.local")
    r = client.get(f"/api/messages/{uuid.uuid4()}/attachment")
    assert r.status_code == 404


def _break_storage(monkeypatch):
    # Reproduit un stockage S3 qui refuse l'écriture (clé sans droits) :
    # le fichier est valide, seul l'enregistrement échoue.
    from botocore.exceptions import ClientError

    import services.uploads as uploads

    def _denied(*_args, **_kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")

    monkeypatch.setattr(uploads, "_s3_enabled", lambda: True)
    monkeypatch.setattr(uploads, "_save_s3", _denied)


def test_storage_failure_is_not_reported_as_a_refused_file(client, login, monkeypatch):
    _break_storage(monkeypatch)
    login("admin@test.local")
    alice_id = _user_id("alice@test.local")
    r = client.post(
        "/api/messages",
        data={
            "recipient_id": str(alice_id),
            "body": "Voici le document",
            "file": (_png_upload(), "doc.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 503, r.data
    error = r.get_json()["error"]
    assert "erreur technique" in error
    assert "formats acceptes" not in error


def test_refused_file_keeps_the_format_message(client, login):
    login("admin@test.local")
    alice_id = _user_id("alice@test.local")
    r = client.post(
        "/api/messages",
        data={
            "recipient_id": str(alice_id),
            "body": "",
            "file": (io.BytesIO(b"hello world"), "notes.txt"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 400
    assert "formats acceptes" in r.get_json()["error"]


def test_save_upload_still_returns_none_on_storage_failure(app, monkeypatch):
    # Les appelants historiques (profil traiteur) testent `is None` :
    # le contrat de save_upload ne doit pas changer.
    from werkzeug.datastructures import FileStorage

    from services.uploads import save_upload

    _break_storage(monkeypatch)
    with app.test_request_context("/"):
        upload = FileStorage(
            stream=_png_upload(), filename="doc.png", content_type="image/png"
        )
        assert save_upload(upload, subfolder="messages") is None


def test_long_attachment_name_keeps_its_real_extension(client, login):
    """Un nom long à double extension, tronqué, garde l'extension réelle."""
    login("admin@test.local")
    alice_id = _user_id("alice@test.local")
    r = client.post(
        "/api/messages",
        data={
            "recipient_id": str(alice_id),
            "body": "doc",
            "file": (_png_upload(), "y" * 300 + ".html.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201, r.data
    thread_id = uuid.UUID(r.get_json()["thread_id"])
    try:
        msg = _latest_message_with_attachment(thread_id)
        assert msg.attachment_url.endswith(".png")
        assert msg.attachment_name == "y" * 251 + ".png"
        dl = client.get(f"/api/messages/{msg.id}/attachment")
        assert dl.status_code == 200
        assert msg.attachment_name in dl.headers["Content-Disposition"]
    finally:
        _cleanup_thread(thread_id)


def _serve_from_fake_s3(monkeypatch, msg_id):
    """Fait pointer la PJ vers le stockage S3, simulé."""
    from database import session_factory
    from models import Message
    from services import uploads

    s = session_factory()
    try:
        msg = s.get(Message, msg_id)
        msg.attachment_url = "/uploads/messages/" + msg.attachment_url.split("/")[-1]
        s.commit()
    finally:
        s.close()

    class _FakeS3:
        def get_object(self, **kwargs):
            return {"Body": io.BytesIO(b"png"), "ContentType": "image/png"}

    monkeypatch.setattr(uploads, "_s3_enabled", lambda: True)
    monkeypatch.setattr(uploads, "_get_s3", lambda: _FakeS3())


@pytest.mark.parametrize("storage", ["local", "s3"])
def test_download_name_header_is_latin1_without_control_chars(
    client, login, monkeypatch, storage
):
    """gunicorn n'émet que des en-têtes latin-1 sans caractère de contrôle."""
    login("admin@test.local")
    alice_id = _user_id("alice@test.local")
    r = client.post(
        "/api/messages",
        data={
            "recipient_id": str(alice_id),
            "body": "doc",
            "file": (_png_upload(), "devis\x0b d’été.png"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 201, r.data
    thread_id = uuid.UUID(r.get_json()["thread_id"])
    try:
        msg = _latest_message_with_attachment(thread_id)
        if storage == "s3":
            _serve_from_fake_s3(monkeypatch, msg.id)
        dl = client.get(f"/api/messages/{msg.id}/attachment")
        assert dl.status_code == 200
        header = dl.headers["Content-Disposition"]
        header.encode("latin-1")
        assert not re.search(r"[\x00-\x1f\x7f]", header)
        assert "filename*=UTF-8''devis%20d%E2%80%99%C3%A9t%C3%A9.png" in header
    finally:
        _cleanup_thread(thread_id)

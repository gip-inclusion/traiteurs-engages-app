"""Les photos et le logo d'un traiteur sont des
images, et un fichier retiré n'est plus servi."""

import io

import pikepdf
import pytest
from PIL import Image
from sqlalchemy import select


def _png():
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
    buf.seek(0)
    return buf


def _pdf():
    pdf = pikepdf.new()
    pdf.add_blank_page()
    buf = io.BytesIO()
    pdf.save(buf)
    buf.seek(0)
    return buf


def _caterer():
    from database import session_factory
    from models import Caterer

    s = session_factory()
    try:
        return s.scalar(select(Caterer).where(Caterer.siret == "98765432109876"))
    finally:
        s.close()


def _set_media(photos, logo_url):
    from database import session_factory
    from models import Caterer

    s = session_factory()
    try:
        c = s.scalar(select(Caterer).where(Caterer.siret == "98765432109876"))
        c.photos = photos
        c.logo_url = logo_url
        s.commit()
    finally:
        s.close()


def _post_profile(client, **fields):
    data = {"name": "Test Caterer", **fields}
    return client.post(
        "/caterer/profile", data=data, content_type="multipart/form-data"
    )


@pytest.fixture
def local_uploads(upload_dir):
    _set_media([], None)
    yield upload_dir
    _set_media([], None)


def test_pdf_is_refused_as_caterer_photo(client, login, local_uploads):
    login("cook@test.local")
    _post_profile(client, photos=(_pdf(), "flyer.pdf"))
    assert not (_caterer().photos or [])


def test_pdf_is_refused_as_caterer_logo(client, login, local_uploads):
    login("cook@test.local")
    _post_profile(client, logo=(_pdf(), "logo.pdf"))
    assert _caterer().logo_url is None


def test_removed_photo_and_replaced_logo_are_deleted(client, login, local_uploads):
    login("cook@test.local")
    _post_profile(client, photos=(_png(), "a.png"), logo=(_png(), "logo.png"))
    caterer = _caterer()
    (photo_url,) = caterer.photos
    old_logo_url = caterer.logo_url

    def _path(url):
        return local_uploads / url[len("/static/uploads/") :]

    assert _path(photo_url).exists() and _path(old_logo_url).exists()

    _post_profile(client, photo_delete=photo_url, logo=(_png(), "logo2.png"))
    caterer = _caterer()
    assert caterer.photos == []
    assert caterer.logo_url != old_logo_url
    assert not _path(photo_url).exists()
    assert not _path(old_logo_url).exists()
    assert _path(caterer.logo_url).exists()

    _post_profile(client, logo_delete="1")
    assert not _path(caterer.logo_url).exists()

import io
import re

import pikepdf
import pytest
from PIL import Image

from services.uploads import (
    MAX_FILE_SIZE,
    _detect_real_type,
    _reencode_pdf,
    _validate,
    display_name,
    save_upload,
)


PNG_HEADER = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
JPEG_HEADER = b"\xff\xd8\xff\xe0" + b"\x00" * 12
GIF_HEADER = b"GIF89a" + b"\x00" * 10
PDF_HEADER = b"%PDF-1.4" + b"\x00" * 8
WEBP_HEADER = b"RIFF" + b"\x00\x00\x00\x00" + b"WEBP" + b"\x00" * 4


def _real_image(fmt: str) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color=(255, 0, 0)).save(buf, format=fmt)
    return buf.getvalue()


class FakeFile:
    def __init__(self, filename, data):
        self.filename = filename
        self.stream = io.BytesIO(data)

    def save(self, path):
        with open(path, "wb") as f:
            self.stream.seek(0)
            f.write(self.stream.read())


@pytest.mark.parametrize(
    "ext,header",
    [
        ("png", PNG_HEADER),
        ("jpg", JPEG_HEADER),
        ("gif", GIF_HEADER),
        ("pdf", PDF_HEADER),
        ("webp", WEBP_HEADER),
    ],
)
def test_detect_real_type(ext, header):
    assert _detect_real_type(header) == ext


def test_detect_real_type_unknown():
    assert _detect_real_type(b"\x00" * 16) is None


def test_validate_accepts_valid_png():
    f = FakeFile("photo.png", PNG_HEADER + b"\x00" * 100)
    result = _validate(f)
    assert result is not None
    declared_ext, safe_name = result
    assert declared_ext == "png"
    assert re.fullmatch(r"[0-9a-f]{32}\.png", safe_name)


def test_validate_accepts_jpg_jpeg_alias():
    f = FakeFile("photo.jpg", JPEG_HEADER + b"\x00" * 100)
    result = _validate(f)
    assert result is not None
    assert result[0] == "jpg"


def test_validate_rejects_disallowed_extension():
    f = FakeFile("script.exe", PNG_HEADER + b"\x00" * 100)
    assert _validate(f) is None


def test_validate_rejects_extension_mismatch():
    f = FakeFile("photo.png", JPEG_HEADER + b"\x00" * 100)
    assert _validate(f) is None


def test_validate_rejects_empty_file():
    f = FakeFile("photo.png", b"")
    assert _validate(f) is None


def test_validate_rejects_no_filename():
    f = FakeFile("", PNG_HEADER + b"\x00" * 100)
    assert _validate(f) is None


def test_validate_rejects_none_file():
    assert _validate(None) is None


def test_validate_rejects_oversized_file():
    data = PNG_HEADER + b"\x00" * (MAX_FILE_SIZE + 1)
    f = FakeFile("big.png", data)
    assert _validate(f) is None


def test_validate_rejects_unknown_magic_bytes():
    f = FakeFile("mystery.png", b"\x00" * 100)
    assert _validate(f) is None


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr("services.uploads.UPLOAD_DIR", str(tmp_path))
    monkeypatch.setattr("services.uploads._s3_enabled", lambda: False)
    return tmp_path


def test_save_upload_local_success(upload_dir):
    f = FakeFile("logo.png", _real_image("PNG"))
    url = save_upload(f, subfolder="test")
    assert url is not None
    assert re.fullmatch(r"/static/uploads/test/[0-9a-f]{32}\.png", url)
    saved = list((upload_dir / "test").iterdir())
    assert len(saved) == 1


def test_save_upload_returns_none_on_invalid(upload_dir):
    f = FakeFile("bad.exe", b"\x00" * 100)
    assert save_upload(f, subfolder="test") is None
    assert not (upload_dir / "test").exists()


def test_save_upload_subfolder_created(upload_dir):
    f = FakeFile("pic.jpg", _real_image("JPEG"))
    url = save_upload(f, subfolder="caterers/logos")
    assert url is not None
    assert (upload_dir / "caterers" / "logos").is_dir()


def test_save_upload_rejects_polyglot_with_bad_body(upload_dir):
    f = FakeFile("evil.jpg", JPEG_HEADER + b"\x00" * 100)
    assert save_upload(f, subfolder="test") is None
    assert not (upload_dir / "test").exists()


def test_validate_names_the_file_after_its_real_type():
    """Le nom stocké ne dépend pas du nom envoyé, même long et à double
    extension : il porte l'extension détectée."""
    f = FakeFile("l" * 100 + ".html.pdf", PDF_HEADER + b"\x00" * 100)
    result = _validate(f)
    assert result is not None
    ext, safe_name = result
    assert ext == "pdf"
    assert re.fullmatch(r"[0-9a-f]{32}\.pdf", safe_name)


@pytest.mark.parametrize(
    "filename,stored_url,expected",
    [
        ("devis.pdf", "/uploads/messages/0a1b.pdf", "devis.pdf"),
        ("l" * 300 + ".html.pdf", "/uploads/messages/0a1b.pdf", "l" * 251 + ".pdf"),
        (None, "/uploads/messages/0a1b.png", "piece-jointe.png"),
        # Ancien format de nom stocké, tronqué : extension non autorisée.
        (
            "l" * 60 + ".html",
            "/uploads/messages/0a1b_" + "l" * 60 + ".html",
            "l" * 60 + ".bin",
        ),
        ("doc.png", "/static/uploads/messages/0a1b_doc.PNG", "doc.png"),
    ],
    ids=["court", "long", "sans-nom", "ancien-format-tronque", "ancien-format"],
)
def test_display_name_uses_the_stored_extension(filename, stored_url, expected):
    assert display_name(filename, stored_url) == expected


def test_reencode_pdf_strips_document_info_and_xmp_metadata():
    marker = "titre-libre"
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.docinfo["/Title"] = marker
    with pdf.open_metadata() as meta:
        meta["dc:title"] = marker
    raw = io.BytesIO()
    pdf.save(raw)
    raw.seek(0)

    cleaned = _reencode_pdf(raw).getvalue()
    assert b"titre-libre" not in cleaned

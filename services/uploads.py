import io
import logging
import os
import uuid

from botocore.exceptions import BotoCoreError, ClientError
import pikepdf
from PIL import Image

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "gif", "webp"})
ALLOWED_EXTENSIONS = IMAGE_EXTENSIONS | {"pdf"}
LOCAL_URL_PREFIX = "/static/uploads/"
UPLOAD_DIR = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "static", "uploads"
)

PUBLIC_UPLOAD_SUBFOLDERS = frozenset({"caterers"})
MAX_DISPLAY_NAME_LENGTH = 255  # Message.attachment_name
MAX_FILE_SIZE = 10 * 1024 * 1024

_CONTENT_TYPES = {
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "gif": "image/gif",
    "webp": "image/webp",
    "pdf": "application/pdf",
}

_MAGIC_SIGNATURES = {
    "png": [(b"\x89PNG\r\n\x1a\n", 0)],
    "jpg": [(b"\xff\xd8\xff", 0)],
    "jpeg": [(b"\xff\xd8\xff", 0)],
    "gif": [(b"GIF87a", 0), (b"GIF89a", 0)],
    "webp": [(b"RIFF", 0), (b"WEBP", 8)],
    "pdf": [(b"%PDF-", 0)],
}

_EXTENSION_ALIASES = {
    "jpg": {"jpg", "jpeg"},
    "jpeg": {"jpg", "jpeg"},
}

_s3_client = None


def _get_s3():
    global _s3_client
    if _s3_client is None:
        import boto3
        from config import settings

        kwargs = {
            "aws_access_key_id": settings.s3_access_key,
            "aws_secret_access_key": settings.s3_secret_key.get_secret_value()
            if settings.s3_secret_key
            else None,
            "region_name": settings.s3_region,
        }
        if settings.s3_endpoint_url:
            kwargs["endpoint_url"] = settings.s3_endpoint_url
        _s3_client = boto3.client("s3", **kwargs)
    return _s3_client


def _s3_enabled() -> bool:
    from config import settings

    return bool(settings.s3_bucket)


def _detect_real_type(head: bytes) -> str | None:
    for ext, sigs in _MAGIC_SIGNATURES.items():
        by_offset: dict[int, list[bytes]] = {}
        for sig, off in sigs:
            by_offset.setdefault(off, []).append(sig)
        if all(
            any(head[off : off + len(sig)] == sig for sig in alts)
            for off, alts in by_offset.items()
        ):
            return ext
    return None


def _file_size(stream) -> int:
    pos = stream.tell()
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(pos)
    return size


def allowed_extension(filename: str) -> bool:
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


_PILLOW_FORMAT = {
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "png": "PNG",
    "gif": "GIF",
    "webp": "WEBP",
}

_MAX_IMAGE_PIXELS = 25_000_000


def _reencode_image(stream, ext: str):
    fmt = _PILLOW_FORMAT.get(ext)
    if fmt is None:
        return None
    try:
        Image.MAX_IMAGE_PIXELS = _MAX_IMAGE_PIXELS
        img = Image.open(stream)
        img.load()
        if img.mode not in ("RGB", "RGBA", "L", "P"):
            img = img.convert("RGBA" if fmt == "PNG" else "RGB")
        buf = io.BytesIO()
        save_kwargs = {}
        if fmt == "JPEG":
            img = img.convert("RGB")
            save_kwargs["quality"] = 85
        if fmt == "GIF" and getattr(img, "is_animated", False):
            save_kwargs["save_all"] = True
        img.save(buf, format=fmt, **save_kwargs)
        buf.seek(0)
        return buf
    except Exception:
        logger.warning("Pillow re-encode failed for %s", ext, exc_info=True)
        return None


def _reencode_pdf(stream):
    try:
        pdf = pikepdf.open(stream)
        if pikepdf.Name.Names in pdf.Root:
            names = pdf.Root[pikepdf.Name.Names]
            for key in (pikepdf.Name.JavaScript, pikepdf.Name.EmbeddedFiles):
                if key in names:
                    del names[key]
        if pikepdf.Name.OpenAction in pdf.Root:
            del pdf.Root[pikepdf.Name.OpenAction]
        if pikepdf.Name.AA in pdf.Root:
            del pdf.Root[pikepdf.Name.AA]
        # Métadonnées du document (titre, auteur, XMP) : texte libre inutile
        # au destinataire.
        if pikepdf.Name.Info in pdf.trailer:
            del pdf.trailer[pikepdf.Name.Info]
        if pikepdf.Name.Metadata in pdf.Root:
            del pdf.Root[pikepdf.Name.Metadata]
        buf = io.BytesIO()
        pdf.save(buf)
        buf.seek(0)
        pdf.close()
        return buf
    except Exception:
        logger.warning("pikepdf re-encode failed", exc_info=True)
        return None


def _validate(file, allowed=ALLOWED_EXTENSIONS):
    if not file or not file.filename:
        return None

    declared_ext = (
        file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    )
    if declared_ext not in allowed:
        logger.warning("upload rejected: extension '%s' not allowed", declared_ext)
        return None

    head = file.stream.read(16)
    file.stream.seek(0)
    real_ext = _detect_real_type(head)
    if real_ext is None:
        logger.warning(
            "upload rejected: no matching magic bytes (declared %s)", declared_ext
        )
        return None

    allowed_aliases = _EXTENSION_ALIASES.get(declared_ext, {declared_ext})
    if real_ext not in allowed_aliases:
        logger.warning(
            "upload rejected: magic bytes say %s but extension says %s",
            real_ext,
            declared_ext,
        )
        return None

    size = _file_size(file.stream)
    if size > MAX_FILE_SIZE:
        logger.warning("upload rejected: %d bytes exceeds %d", size, MAX_FILE_SIZE)
        return None
    if size == 0:
        logger.warning("upload rejected: empty file")
        return None

    # Le nom stocké ne reprend rien du nom envoyé : seule l'extension
    # détectée par les octets magiques est conservée.
    safe_name = f"{uuid.uuid4().hex}.{real_ext}"
    return real_ext, safe_name


def _stored_extension(url: str) -> str:
    """Extension du fichier stocké, ou « bin » si elle n'est pas autorisée
    (fichiers enregistrés avec l'ancien format de nom, tronqué)."""
    name = url.rsplit("/", 1)[-1]
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext if ext in ALLOWED_EXTENSIONS else "bin"


def display_name(filename: str | None, stored_url: str) -> str:
    """Nom proposé au téléchargement : celui de l'utilisateur, tronqué, suivi
    de l'extension réelle du fichier stocké."""
    ext = _stored_extension(stored_url)
    stem = filename.rsplit(".", 1)[0] if filename and "." in filename else filename
    stem = (stem or "").strip() or "piece-jointe"
    return f"{stem[: MAX_DISPLAY_NAME_LENGTH - len(ext) - 1]}.{ext}"


def _save_local(file, subfolder: str, safe_name: str) -> str:
    target_dir = os.path.join(UPLOAD_DIR, subfolder)
    os.makedirs(target_dir, exist_ok=True)
    file.save(os.path.join(target_dir, safe_name))
    return f"{LOCAL_URL_PREFIX}{subfolder}/{safe_name}"


def local_path_from_url(url: str) -> str | None:
    """Absolute path of a local upload, or None if the URL is not one or
    escapes UPLOAD_DIR."""
    if not url or not url.startswith(LOCAL_URL_PREFIX):
        return None
    root = os.path.abspath(UPLOAD_DIR)
    path = os.path.normpath(os.path.join(root, url[len(LOCAL_URL_PREFIX) :]))
    if not path.startswith(root + os.sep):
        return None
    return path


def _s3_key_from_url(url: str) -> str | None:
    if not url or not url.startswith("/uploads/"):
        return None
    return f"uploads/{url[len('/uploads/') :]}"


def _save_s3(file, subfolder: str, safe_name: str, declared_ext: str) -> str:
    from config import settings

    key = f"uploads/{subfolder}/{safe_name}"
    _get_s3().upload_fileobj(
        file.stream,
        settings.s3_bucket,
        key,
        ExtraArgs={
            "ContentType": _CONTENT_TYPES.get(declared_ext, "application/octet-stream"),
            "CacheControl": "public, max-age=31536000, immutable",
            "ACL": "private",
        },
    )
    return f"/{key}"


def _delete_local(path: str) -> bool:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("local delete failed for %s", path)
        return False
    return True


def delete_upload(url: str) -> bool:
    if url and url.startswith(LOCAL_URL_PREFIX):
        path = local_path_from_url(url)
        return path is not None and _delete_local(path)
    key = _s3_key_from_url(url)
    if key is None:
        return True
    if not _s3_enabled():
        return True
    from config import settings

    try:
        _get_s3().delete_object(Bucket=settings.s3_bucket, Key=key)
        return True
    except (BotoCoreError, ClientError):
        logger.exception("S3 delete failed for %s", key)
        return False


class UploadRejected(Exception):
    """The file itself was refused: type, size or content."""


class UploadStorageError(Exception):
    """The file was valid but the storage backend could not keep it."""


def store_upload(
    file, subfolder: str = "general", *, allowed=ALLOWED_EXTENSIONS
) -> str:
    """Validate, clean and store an upload, raising on failure.

    Unlike save_upload, the caller can tell a refused file (the user should
    pick another one) from a storage outage (retrying later may work).
    `allowed` narrows the accepted formats, e.g. IMAGE_EXTENSIONS.
    """
    result = _validate(file, allowed)
    if result is None:
        raise UploadRejected()
    declared_ext, safe_name = result

    if declared_ext == "pdf":
        clean_buf = _reencode_pdf(file.stream)
    else:
        clean_buf = _reencode_image(file.stream, declared_ext)
    if clean_buf is None:
        logger.warning("upload rejected: re-encode failed for %s", declared_ext)
        raise UploadRejected()
    file.stream = clean_buf

    if _s3_enabled():
        try:
            return _save_s3(file, subfolder, safe_name, declared_ext)
        except (BotoCoreError, ClientError) as exc:
            logger.exception("S3 upload failed for %s", safe_name)
            raise UploadStorageError() from exc
        except Exception as exc:
            logger.exception("S3 client configuration error for %s", safe_name)
            raise UploadStorageError() from exc

    return _save_local(file, subfolder, safe_name)


def save_upload(
    file, subfolder: str = "general", *, allowed=ALLOWED_EXTENSIONS
) -> str | None:
    """Same as store_upload, but returns None on any failure."""
    try:
        return store_upload(file, subfolder, allowed=allowed)
    except (UploadRejected, UploadStorageError):
        return None

from pathlib import Path
from pathlib import PurePosixPath
from urllib.parse import unquote, urlparse
from uuid import uuid4

from django.conf import settings
from django.core.files.storage import FileSystemStorage, default_storage


def _unique_filename(upload):
    extension = Path(getattr(upload, "name", "")).suffix.lower()
    return f"{uuid4().hex}{extension[:16]}"


def save_local_profile_image(upload):
    name = default_storage.save(f"profiles/{_unique_filename(upload)}", upload)
    return name, f"{settings.MEDIA_URL.rstrip('/')}/{name}"


def local_media_key_from_url(url):
    path = unquote(urlparse(url).path)
    prefix = f"{settings.MEDIA_URL.rstrip('/')}/"
    if not path.startswith(prefix):
        raise ValueError("Image URL is not stored in local media.")
    key = path[len(prefix):]
    if not key or PurePosixPath(key).is_absolute() or ".." in PurePosixPath(key).parts:
        raise ValueError("Image URL contains an invalid local media path.")
    return key


def private_id_proof_storage():
    return FileSystemStorage(location=settings.PRIVATE_ID_PROOFS_ROOT)


def save_local_id_proof(upload):
    return private_id_proof_storage().save(
        f"id_proofs/{_unique_filename(upload)}",
        upload,
    )

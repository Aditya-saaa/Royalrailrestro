"""
Cloudinary-backed file storage for Royal Rail Restro.

Configured entirely from environment variables:
  CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, CLOUDINARY_API_SECRET

Every function here is designed to never raise - a failed upload or a
failed delete returns a clear "it didn't work" signal instead of crashing
the request, so a Cloudinary outage degrades the admin action that
triggered it (with a flash message) rather than the whole site.
"""
import os

import cloudinary
import cloudinary.uploader

ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "webp", "gif"}
ALLOWED_VIDEO_EXTENSIONS = {"mp4", "webm", "mov"}

_configured = False


class StorageNotConfigured(Exception):
    """Raised (and always caught internally) when Cloudinary env vars are missing."""


def _ensure_configured():
    global _configured
    if _configured:
        return
    cloud_name = os.environ.get("CLOUDINARY_CLOUD_NAME")
    api_key = os.environ.get("CLOUDINARY_API_KEY")
    api_secret = os.environ.get("CLOUDINARY_API_SECRET")
    if not (cloud_name and api_key and api_secret):
        raise StorageNotConfigured(
            "CLOUDINARY_CLOUD_NAME, CLOUDINARY_API_KEY, and CLOUDINARY_API_SECRET "
            "must all be set as environment variables."
        )
    cloudinary.config(cloud_name=cloud_name, api_key=api_key, api_secret=api_secret, secure=True)
    _configured = True


def _allowed(filename, allowed_extensions):
    return bool(filename) and "." in filename and filename.rsplit(".", 1)[1].lower() in allowed_extensions


def _upload(file_storage, folder, resource_type, allowed_extensions):
    """Shared upload path for images and video. Returns (secure_url, public_id)
    on success, (None, None) on any failure (bad file type, no file, missing
    config, network/API error) - callers should treat None as "didn't work"
    and leave existing data untouched rather than assume success."""
    if not file_storage or not file_storage.filename:
        return None, None
    if not _allowed(file_storage.filename, allowed_extensions):
        return None, None
    try:
        _ensure_configured()
        result = cloudinary.uploader.upload(
            file_storage,
            folder=f"royal-rail-restro/{folder}",
            resource_type=resource_type,
            overwrite=False,
        )
        return result.get("secure_url"), result.get("public_id")
    except Exception as exc:  # noqa: BLE001 - deliberately broad: any failure here must degrade gracefully
        print(f"Cloudinary upload failed (folder={folder}, resource_type={resource_type}): {exc}")
        return None, None


def upload_image(file_storage, folder):
    """Upload an image. folder is a short label like 'menu', 'gallery',
    'events', or 'site' - assets land under royal-rail-restro/<folder>/ in
    the Cloudinary media library."""
    return _upload(file_storage, folder, resource_type="image", allowed_extensions=ALLOWED_IMAGE_EXTENSIONS)


def upload_video(file_storage, folder):
    return _upload(file_storage, folder, resource_type="video", allowed_extensions=ALLOWED_VIDEO_EXTENSIONS)


def delete_asset(public_id, resource_type="image"):
    """Delete a Cloudinary asset by public_id. Safe to call with a falsy
    public_id (no-op) - callers don't need to guard this themselves. Never
    raises: a failed cleanup shouldn't block or fail the admin action
    (e.g. saving a new photo) that triggered it."""
    if not public_id:
        return
    try:
        _ensure_configured()
        cloudinary.uploader.destroy(public_id, resource_type=resource_type)
    except Exception as exc:  # noqa: BLE001
        print(f"Cloudinary delete failed for public_id={public_id!r}: {exc}")

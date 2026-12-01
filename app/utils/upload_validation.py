"""Server-side checks for user-uploaded documents.

Uploaded files are served back from MEDIA_URL, so the type has to be limited
here and not only by the browser's `accept` attribute: an .html or .svg file
uploaded as a "document" would otherwise be served as a page that runs script.
"""

import os

from rest_framework import serializers

DOCUMENT_EXTENSIONS = (".pdf", ".jpg", ".jpeg", ".png", ".webp", ".doc", ".docx")
DOCUMENT_MAX_BYTES = 10 * 1024 * 1024  # 10 MB


def validate_document_upload(file, *, extensions=DOCUMENT_EXTENSIONS, max_bytes=DOCUMENT_MAX_BYTES):
    """DRF field validator: `def validate_document(self, value): return validate_document_upload(value)`."""
    if not file:
        return file
    extension = os.path.splitext(getattr(file, "name", "") or "")[1].lower()
    if extension not in extensions:
        allowed = ", ".join(ext.lstrip(".").upper() for ext in extensions)
        raise serializers.ValidationError(f"Unsupported file type. Allowed: {allowed}.")
    size = getattr(file, "size", None)
    if size is not None and size > max_bytes:
        raise serializers.ValidationError(f"File is too large. Maximum size is {max_bytes // (1024 * 1024)} MB.")
    return file

"""Local, validated profile images."""

import io
import uuid
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

IMAGE_DIR = Path(__file__).resolve().parents[1] / "data" / "profile-images"
MAX_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 16_000_000
PREFIX = "upload:"


def image_path(value: str | None) -> Path | None:
    """Resolve only generated upload identifiers inside the image directory."""
    if not value or not value.startswith(PREFIX):
        return None
    try:
        image_id = uuid.UUID(value.removeprefix(PREFIX))
    except ValueError:
        raise ValueError("Ungültiges Profilbild.") from None
    return IMAGE_DIR / f"{image_id}.png"


def store_image(data: bytes) -> str:
    """Validate, resize and store an image without its original metadata."""
    if len(data) > MAX_BYTES:
        raise ValueError("Das Profilbild darf höchstens 5 MB groß sein.")
    try:  # ruff: ignore[too-many-statements-in-try-clause]
        with Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as source:
            if source.width * source.height > MAX_PIXELS:
                raise ValueError("Das Profilbild ist zu groß.")
            image = ImageOps.exif_transpose(source)
            image.thumbnail((512, 512))
            image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
            output = io.BytesIO()
            image.save(output, format="PNG")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ValueError("Bitte ein gültiges JPEG-, PNG- oder WebP-Bild hochladen.") from error
    image_id = uuid.uuid4()
    value = f"{PREFIX}{image_id}"
    path = IMAGE_DIR / f"{image_id}.png"
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        path.write_bytes(output.getvalue())
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return value


def remove_image(value: str | None) -> None:
    """Remove a previously stored upload, if any."""
    if path := image_path(value):
        path.unlink(missing_ok=True)

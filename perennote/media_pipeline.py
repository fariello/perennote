"""Validated, raster-only, EXIF-stripped photo and signature ingest pipeline.

Accepts raw JPEG, PNG, or WebP uploads strictly via magic-byte inspection
(never trusting client ``Content-Type`` headers or filename extensions),
enforces configurable raw upload byte limits (default 20 MB, HTTP 413) and
pre-decode pixel-bomb limits (default 25 MP, HTTP 400), applies EXIF
orientation and optional validated cropping, strips all EXIF, GPS, XMP, IPTC,
ICC, and comment chunks by re-encoding fresh pixel buffers, and persists only
the sanitized derivative through ``MediaStoreAdapter`` while discarding raw
uploads immediately in ``try ... finally``.
"""

from __future__ import annotations

import hashlib
import io
import struct
import threading
import warnings
from dataclasses import dataclass
from typing import Any, BinaryIO

from PIL import Image, ImageOps, features as pil_features

from .media_store import MediaStoreAdapter
from .models import new_id

DEFAULT_MAX_RAW_UPLOAD_BYTES: int = 20 * 1024 * 1024  # 20 MB
DEFAULT_MAX_IMAGE_PIXELS: int = 25_000_000  # 25 megapixels
DEFAULT_PHOTO_MAX_WIDTH: int = 1120
DEFAULT_PHOTO_MAX_BYTES: int = 180 * 1024  # 180 KB
DEFAULT_SIGNATURE_MAX_WIDTH: int = 640
DEFAULT_SIGNATURE_MAX_HEIGHT: int = 260
DEFAULT_SIGNATURE_MAX_BYTES: int = 180 * 1024  # 180 KB

VALID_UPLOAD_ASSET_KINDS: frozenset[str] = frozenset({"photo", "signature"})
ALLOWED_RASTER_FORMATS: frozenset[str] = frozenset({"JPEG", "PNG", "WEBP"})

# Enforce Pillow's global decompression bomb threshold at import time.
Image.MAX_IMAGE_PIXELS = DEFAULT_MAX_IMAGE_PIXELS
_PIL_LIMIT_LOCK = threading.Lock()

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_JPEG_SIGNATURE = b"\xff\xd8\xff"
_POLYGLOT_MARKERS: tuple[bytes, ...] = (
    b"<script",
    b"<svg",
    b"<!doctype html",
    b"<html",
    b"<iframe",
    b"<object",
)
_TEXT_PREFIXES: tuple[bytes, ...] = (
    b"<svg",
    b"<?xml",
    b"<!doctype",
    b"<html",
    b"<script",
    b"<head",
    b"<body",
)
_CHUNK_READ_SIZE = 64 * 1024


class MediaPipelineError(ValueError):
    """Base validation error raised by the media pipeline with an HTTP status code."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class MediaTooLargeError(MediaPipelineError):
    """Raised when a raw upload exceeds the configured byte limit (HTTP 413)."""

    status_code: int = 413


class UnsupportedMediaTypeError(MediaPipelineError):
    """Raised when magic bytes indicate a non-raster or unsupported file type (HTTP 415)."""

    status_code: int = 415


class InvalidMediaPayloadError(MediaPipelineError):
    """Raised when an image payload is corrupt, polyglot, oversized in pixels, or has invalid crop."""

    status_code: int = 400


class UncompressibleMediaError(MediaPipelineError):
    """Raised when a valid image cannot be compressed within the configured byte budget (HTTP 422)."""

    status_code: int = 422


@dataclass(frozen=True)
class CropRect:
    """Validated crop rectangle in post-EXIF-transposed pixel coordinates."""

    x: int
    y: int
    w: int
    h: int


@dataclass(frozen=True)
class SanitizedMediaResult:
    """Sanitized derivative image ready for persistence via ``MediaStoreAdapter``."""

    asset_kind: str
    data: bytes
    content_type: str
    byte_size: int
    width: int
    height: int
    sha256: str
    extension: str


def verify_codecs_available() -> dict[str, bool]:
    """Verify Pillow codec support for JPEG, PNG (zlib), and WebP."""
    return {
        "jpeg": bool(pil_features.check("jpg")),
        "png": bool(pil_features.check("zlib")),
        "webp": bool(pil_features.check("webp")),
    }


def read_upload_bounded_sync(
    stream: BinaryIO,
    *,
    max_bytes: int = DEFAULT_MAX_RAW_UPLOAD_BYTES,
) -> bytearray:
    """Read at most ``max_bytes`` from a synchronous binary stream before failing with HTTP 413."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive.")
    buf = bytearray()
    try:
        while True:
            chunk = stream.read(_CHUNK_READ_SIZE)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                buf.clear()
                raise MediaTooLargeError(
                    f"Uploaded file exceeds maximum raw upload size of {max_bytes} bytes."
                )
    except Exception:
        buf.clear()
        raise
    if not buf:
        raise InvalidMediaPayloadError("Uploaded file is empty.")
    return buf


async def read_upload_bounded_async(
    upload_file: Any,
    *,
    max_bytes: int = DEFAULT_MAX_RAW_UPLOAD_BYTES,
) -> bytearray:
    """Read at most ``max_bytes`` from a FastAPI/Starlette ``UploadFile`` before failing with HTTP 413."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive.")
    buf = bytearray()
    try:
        while True:
            chunk = await upload_file.read(_CHUNK_READ_SIZE)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                buf.clear()
                raise MediaTooLargeError(
                    f"Uploaded file exceeds maximum raw upload size of {max_bytes} bytes."
                )
    except Exception:
        buf.clear()
        raise
    if not buf:
        raise InvalidMediaPayloadError("Uploaded file is empty.")
    return buf


def detect_raster_format(raw: bytes | bytearray | memoryview) -> str:
    """Identify JPEG, PNG, or WebP strictly from magic bytes; reject SVG, HTML, and all else."""
    data = bytes(raw)
    if not data:
        raise InvalidMediaPayloadError("Uploaded image payload is empty.")

    # Reject text/XML/SVG/HTML payloads immediately (even with UTF-8 BOM or leading whitespace).
    head = data[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    for prefix in _TEXT_PREFIXES:
        if head.startswith(prefix):
            raise UnsupportedMediaTypeError(
                "Only raster JPEG, PNG, and WebP images are accepted (SVG and HTML are forbidden)."
            )

    if len(data) >= 3 and data.startswith(_JPEG_SIGNATURE):
        return "JPEG"
    if len(data) >= 8 and data.startswith(_PNG_SIGNATURE):
        return "PNG"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"

    raise UnsupportedMediaTypeError(
        "Unsupported media format: only raster JPEG, PNG, and WebP images are accepted."
    )


def _contains_polyglot_markup(segment: bytes) -> bool:
    lower = segment.lower()
    return any(marker in lower for marker in _POLYGLOT_MARKERS)


def _validate_png_container(data: bytes) -> None:
    """Verify PNG chunk boundaries, reject trailing polyglot bytes after IEND, and check text chunks."""
    pos = len(_PNG_SIGNATURE)
    total = len(data)
    saw_iend = False
    while pos + 12 <= total:
        (chunk_len,) = struct.unpack(">I", data[pos : pos + 4])
        chunk_type = data[pos + 4 : pos + 8]
        chunk_data_start = pos + 8
        chunk_data_end = chunk_data_start + chunk_len
        chunk_end = chunk_data_end + 4  # CRC
        if chunk_end > total:
            raise InvalidMediaPayloadError("Corrupt or truncated PNG chunk structure.")
        if chunk_type in (b"tEXt", b"iTXt", b"zTXt"):
            if _contains_polyglot_markup(data[chunk_data_start:chunk_data_end]):
                raise InvalidMediaPayloadError("Rejected PNG containing active markup in text chunk.")
        pos = chunk_end
        if chunk_type == b"IEND":
            saw_iend = True
            break
    if not saw_iend:
        raise InvalidMediaPayloadError("Corrupt PNG: missing IEND terminator.")
    if pos < total:
        raise InvalidMediaPayloadError("Rejected PNG with unexpected trailing payload after IEND.")


def _validate_webp_container(data: bytes) -> None:
    """Verify WebP RIFF declared size matches file length so trailing polyglots are refused."""
    if len(data) < 16:
        raise InvalidMediaPayloadError("Corrupt or truncated WebP header.")
    (riff_size,) = struct.unpack("<I", data[4:8])
    expected_len = riff_size + 8
    # RIFF chunks may be padded to an even byte boundary.
    if expected_len > len(data) or len(data) - expected_len > 1:
        raise InvalidMediaPayloadError(
            "Rejected WebP with mismatched RIFF container size or trailing payload."
        )


def _validate_jpeg_container(data: bytes) -> None:
    """Verify JPEG EOI presence and reject HTML/SVG/script polyglots in comments or trailing bytes."""
    eoi_idx = data.rfind(b"\xff\xd9")
    if eoi_idx < 2:
        raise InvalidMediaPayloadError("Corrupt JPEG: missing end-of-image marker.")
    trailing = data[eoi_idx + 2 :]
    if trailing.strip():
        if _contains_polyglot_markup(trailing) or len(trailing.strip()) > 0:
            raise InvalidMediaPayloadError(
                "Rejected JPEG with unexpected trailing payload after end-of-image marker."
            )

    # Walk top-level JPEG markers up to SOS (0xFFDA) to reject HTML/script inside COM/APP segments.
    pos = 2
    total = len(data)
    while pos + 2 <= total:
        if data[pos] != 0xFF:
            break
        while pos < total and data[pos] == 0xFF:
            pos += 1
        if pos >= total:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0xDA:  # Start of Scan (entropy-coded image data follows)
            break
        if pos + 2 > total:
            raise InvalidMediaPayloadError("Corrupt JPEG marker length.")
        (seg_len,) = struct.unpack(">H", data[pos : pos + 2])
        if seg_len < 2 or pos + seg_len > total:
            raise InvalidMediaPayloadError("Corrupt JPEG segment bounds.")
        seg_body = data[pos + 2 : pos + seg_len]
        if marker == 0xFE or 0xE0 <= marker <= 0xEF:
            if _contains_polyglot_markup(seg_body):
                raise InvalidMediaPayloadError(
                    "Rejected JPEG containing active HTML/SVG/script markup in metadata segment."
                )
        pos += seg_len


def _parse_crop_rect(
    crop_x: int | float | None,
    crop_y: int | float | None,
    crop_w: int | float | None,
    crop_h: int | float | None,
    *,
    img_width: int,
    img_height: int,
) -> CropRect | None:
    vals = (crop_x, crop_y, crop_w, crop_h)
    if all(v is None for v in vals):
        return None
    if any(v is None for v in vals):
        raise InvalidMediaPayloadError(
            "Crop rectangle requires all four parameters: crop_x, crop_y, crop_w, crop_h."
        )
    try:
        rx = int(round(float(crop_x)))  # type: ignore[arg-type]
        ry = int(round(float(crop_y)))  # type: ignore[arg-type]
        rw = int(round(float(crop_w)))  # type: ignore[arg-type]
        rh = int(round(float(crop_h)))  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise InvalidMediaPayloadError("Crop rectangle parameters must be numeric.") from exc

    if rx < 0 or ry < 0 or rw <= 0 or rh <= 0:
        raise InvalidMediaPayloadError(
            "Crop rectangle coordinates must be non-negative with positive width and height."
        )
    if rx + rw > img_width or ry + rh > img_height:
        raise InvalidMediaPayloadError(
            f"Crop rectangle ({rx}, {ry}, {rw}, {rh}) exceeds image bounds ({img_width}x{img_height})."
        )
    return CropRect(x=rx, y=ry, w=rw, h=rh)


def _fresh_rgb_buffer(img: Image.Image) -> Image.Image:
    """Convert to opaque RGB and rebuild a fresh pixel buffer with zero metadata."""
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        rgb = background
    elif img.mode != "RGB":
        rgb = img.convert("RGB")
    else:
        rgb = img
    return Image.frombytes("RGB", rgb.size, rgb.tobytes())


def _fresh_rgba_buffer(img: Image.Image) -> Image.Image:
    """Convert to RGBA preserving alpha transparency and rebuild a fresh pixel buffer with zero metadata."""
    rgba = img.convert("RGBA") if img.mode != "RGBA" else img
    return Image.frombytes("RGBA", rgba.size, rgba.tobytes())


def _encode_jpeg_within_budget(
    rgb_img: Image.Image,
    *,
    max_width: int,
    max_bytes: int,
) -> tuple[bytes, int, int]:
    """Resize photo to <= max_width and deterministically encode baseline JPEG within max_bytes."""
    current = rgb_img
    if current.width > max_width:
        new_h = max(1, int(round(current.height * (max_width / current.width))))
        current = current.resize((max_width, new_h), Image.Resampling.LANCZOS)

    def _try_qualities(image: Image.Image, qualities: tuple[int, ...]) -> bytes | None:
        for q in qualities:
            out = io.BytesIO()
            image.save(
                out,
                format="JPEG",
                quality=q,
                progressive=False,
                optimize=True,
                subsampling="4:2:0",
            )
            encoded = out.getvalue()
            if len(encoded) <= max_bytes:
                return encoded
        return None

    encoded = _try_qualities(current, (86, 80, 74, 68, 62, 56, 50, 44, 38))
    if encoded is not None:
        return encoded, current.width, current.height

    # Deterministic downscale loop if quality reduction alone cannot meet byte budget.
    min_width = min(240, current.width)
    for _ in range(12):
        if current.width <= min_width:
            break
        next_w = max(min_width, int(round(current.width * 0.85)))
        if next_w >= current.width:
            break
        next_h = max(1, int(round(current.height * (next_w / current.width))))
        current = current.resize((next_w, next_h), Image.Resampling.LANCZOS)
        encoded = _try_qualities(current, (76, 66, 56, 46, 38, 30))
        if encoded is not None:
            return encoded, current.width, current.height

    encoded = _try_qualities(current, (32, 26, 20))
    if encoded is not None:
        return encoded, current.width, current.height

    raise UncompressibleMediaError(
        f"Photo could not be compressed within the {max_bytes}-byte budget."
    )


def _encode_signature_png_within_budget(
    rgba_img: Image.Image,
    *,
    max_width: int,
    max_height: int,
    max_bytes: int,
) -> tuple[bytes, int, int]:
    """Resize signature preserving RGBA alpha and encode metadata-free PNG within max_bytes."""
    current = rgba_img
    if current.width > max_width or current.height > max_height:
        scale = min(max_width / current.width, max_height / current.height)
        new_w = max(1, int(round(current.width * scale)))
        new_h = max(1, int(round(current.height * scale)))
        current = current.resize((new_w, new_h), Image.Resampling.LANCZOS)

    def _encode_png(image: Image.Image) -> bytes:
        out = io.BytesIO()
        image.save(out, format="PNG", optimize=True, compress_level=9)
        return out.getvalue()

    encoded = _encode_png(current)
    if len(encoded) <= max_bytes:
        return encoded, current.width, current.height

    min_width = min(64, current.width)
    for _ in range(12):
        if current.width <= min_width:
            break
        next_w = max(min_width, int(round(current.width * 0.85)))
        if next_w >= current.width:
            break
        next_h = max(1, int(round(current.height * (next_w / current.width))))
        current = current.resize((next_w, next_h), Image.Resampling.LANCZOS)
        encoded = _encode_png(current)
        if len(encoded) <= max_bytes:
            return encoded, current.width, current.height

    raise UncompressibleMediaError(
        f"Signature PNG could not be compressed within the {max_bytes}-byte budget."
    )


def sanitize_media(
    raw_bytes: bytes | bytearray | memoryview,
    *,
    asset_kind: str = "photo",
    max_raw_bytes: int = DEFAULT_MAX_RAW_UPLOAD_BYTES,
    max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
    photo_max_width: int = DEFAULT_PHOTO_MAX_WIDTH,
    photo_max_bytes: int = DEFAULT_PHOTO_MAX_BYTES,
    signature_max_width: int = DEFAULT_SIGNATURE_MAX_WIDTH,
    signature_max_height: int = DEFAULT_SIGNATURE_MAX_HEIGHT,
    signature_max_bytes: int = DEFAULT_SIGNATURE_MAX_BYTES,
    crop_x: int | float | None = None,
    crop_y: int | float | None = None,
    crop_w: int | float | None = None,
    crop_h: int | float | None = None,
) -> SanitizedMediaResult:
    """Validate, transpose, optionally crop, strip metadata, and re-encode a raster image.

    Raw upload bytes are processed strictly in memory and cleared before return.
    """
    kind = str(asset_kind or "").strip().lower()
    if kind not in VALID_UPLOAD_ASSET_KINDS:
        raise InvalidMediaPayloadError(
            f"Unsupported asset_kind {asset_kind!r}; expected one of: photo, signature."
        )

    raw_buf = bytearray(raw_bytes)
    try:
        if not raw_buf:
            raise InvalidMediaPayloadError("Uploaded image payload is empty.")
        if len(raw_buf) > max_raw_bytes:
            raise MediaTooLargeError(
                f"Uploaded file exceeds maximum raw upload size of {max_raw_bytes} bytes."
            )

        data_snapshot = bytes(raw_buf)
        detected_format = detect_raster_format(data_snapshot)

        if detected_format == "PNG":
            _validate_png_container(data_snapshot)
        elif detected_format == "WEBP":
            _validate_webp_container(data_snapshot)
        elif detected_format == "JPEG":
            _validate_jpeg_container(data_snapshot)

        # Open header lazily and verify dimensions BEFORE pixel decode.
        try:
            with _PIL_LIMIT_LOCK:
                prev_limit = Image.MAX_IMAGE_PIXELS
                if max_pixels != prev_limit:
                    Image.MAX_IMAGE_PIXELS = max_pixels
                try:
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", Image.DecompressionBombWarning)
                        with Image.open(io.BytesIO(data_snapshot)) as opened:
                            if opened.format != detected_format or opened.format not in ALLOWED_RASTER_FORMATS:
                                raise UnsupportedMediaTypeError(
                                    f"Image header format mismatch: detected {detected_format}, parsed {opened.format!r}."
                                )
                            width, height = opened.size
                            if width <= 0 or height <= 0:
                                raise InvalidMediaPayloadError("Image has non-positive dimensions.")
                            if width * height > max_pixels:
                                raise InvalidMediaPayloadError(
                                    f"Image dimensions {width}x{height} ({width * height} pixels) exceed "
                                    f"maximum allowed {max_pixels} pixels."
                                )
                            # Decode pixels only after pixel-bomb limit passes.
                            opened.load()
                            transposed = ImageOps.exif_transpose(opened)
                finally:
                    if Image.MAX_IMAGE_PIXELS != prev_limit:
                        Image.MAX_IMAGE_PIXELS = prev_limit
        except MediaPipelineError:
            raise
        except Image.DecompressionBombError as exc:
            raise InvalidMediaPayloadError(
                f"Image exceeds maximum allowed {max_pixels} pixels."
            ) from exc
        except Exception as exc:
            raise InvalidMediaPayloadError(f"Corrupt or unreadable {detected_format} image.") from exc

        working: Image.Image | None = None
        try:
            crop = _parse_crop_rect(
                crop_x,
                crop_y,
                crop_w,
                crop_h,
                img_width=transposed.width,
                img_height=transposed.height,
            )
            working = (
                transposed.crop((crop.x, crop.y, crop.x + crop.w, crop.y + crop.h))
                if crop is not None
                else transposed
            )

            if kind == "photo":
                clean_rgb = _fresh_rgb_buffer(working)
                try:
                    out_bytes, out_w, out_h = _encode_jpeg_within_budget(
                        clean_rgb,
                        max_width=photo_max_width,
                        max_bytes=photo_max_bytes,
                    )
                finally:
                    clean_rgb.close()
                content_type = "image/jpeg"
                extension = ".jpg"
            else:
                clean_rgba = _fresh_rgba_buffer(working)
                try:
                    out_bytes, out_w, out_h = _encode_signature_png_within_budget(
                        clean_rgba,
                        max_width=signature_max_width,
                        max_height=signature_max_height,
                        max_bytes=signature_max_bytes,
                    )
                finally:
                    clean_rgba.close()
                content_type = "image/png"
                extension = ".png"
        finally:
            if working is not None and working is not transposed:
                working.close()
            transposed.close()

        return SanitizedMediaResult(
            asset_kind=kind,
            data=out_bytes,
            content_type=content_type,
            byte_size=len(out_bytes),
            width=out_w,
            height=out_h,
            sha256=hashlib.sha256(out_bytes).hexdigest(),
            extension=extension,
        )
    finally:
        # Explicitly discard raw upload bytes.
        raw_buf.clear()


def ingest_media_blob(
    media_store: MediaStoreAdapter,
    workspace_id: str,
    raw_bytes: bytes | bytearray | memoryview,
    *,
    asset_kind: str = "photo",
    asset_id: str | None = None,
    max_raw_bytes: int = DEFAULT_MAX_RAW_UPLOAD_BYTES,
    max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
    photo_max_width: int = DEFAULT_PHOTO_MAX_WIDTH,
    photo_max_bytes: int = DEFAULT_PHOTO_MAX_BYTES,
    signature_max_width: int = DEFAULT_SIGNATURE_MAX_WIDTH,
    signature_max_height: int = DEFAULT_SIGNATURE_MAX_HEIGHT,
    signature_max_bytes: int = DEFAULT_SIGNATURE_MAX_BYTES,
    crop_x: int | float | None = None,
    crop_y: int | float | None = None,
    crop_w: int | float | None = None,
    crop_h: int | float | None = None,
) -> tuple[str, SanitizedMediaResult]:
    """Sanitize raw upload bytes and persist only the derivative via ``MediaStoreAdapter``."""
    sanitized = sanitize_media(
        raw_bytes,
        asset_kind=asset_kind,
        max_raw_bytes=max_raw_bytes,
        max_pixels=max_pixels,
        photo_max_width=photo_max_width,
        photo_max_bytes=photo_max_bytes,
        signature_max_width=signature_max_width,
        signature_max_height=signature_max_height,
        signature_max_bytes=signature_max_bytes,
        crop_x=crop_x,
        crop_y=crop_y,
        crop_w=crop_w,
        crop_h=crop_h,
    )
    resolved_id = (asset_id or new_id()).strip()
    folder = "photos" if sanitized.asset_kind == "photo" else "signatures"
    blob_key = media_store.put_blob(
        workspace_id,
        f"media/{folder}/{resolved_id}{sanitized.extension}",
        sanitized.data,
        content_type=sanitized.content_type,
        overwrite=True,
    )
    return blob_key, sanitized

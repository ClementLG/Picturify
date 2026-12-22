import io
import logging
import math
import re

from flask import current_app, has_app_context
from PIL import Image, ImageDraw, ImageFont, ImageOps
import piexif

from app.services.exif_manager import (
    _clamp_quality,
    _clamp_subsampling,
    _safe_piexif_dump,
    build_save_kwargs,
    make_stage_dest_path,
)
from app.services.lossless_io import atomic_save_pil


logger = logging.getLogger(__name__)

VALID_POSITIONS = frozenset({'center', 'bottom-right', 'bottom-left', 'top-right', 'top-left', 'tile'})
_HEX_COLOR_RE = re.compile(r'^#([0-9a-fA-F]{6})$')

_SCALE_PRESETS = {
    'small': 0.03,
    'medium': 0.048,
    'large': 0.075,
}

_MAX_LOGO_BYTES = 5 * 1024 * 1024
_MAX_LOGO_PIXELS = 10_000_000

# Candidate TrueType fonts across Linux (Docker), Windows, and macOS
_CANDIDATE_FONTS = (
    '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf',
    '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf',
    '/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf',
    '/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf',
    'DejaVuSans.ttf',
    'arialbd.ttf',
    'arial.ttf',
    'segoeui.ttf',
    'Helvetica.ttc',
)


def _load_watermark_font(font_size):
    for font_name in _CANDIDATE_FONTS:
        try:
            return ImageFont.truetype(font_name, font_size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=font_size)
    except TypeError:
        return ImageFont.load_default()


def _parse_hex_color(color):
    if isinstance(color, str):
        m = _HEX_COLOR_RE.match(color.strip())
        if m:
            hex_str = m.group(1)
            return (int(hex_str[0:2], 16), int(hex_str[2:4], 16), int(hex_str[4:6], 16))
    return (255, 255, 255)


def _parse_scale(scale):
    if isinstance(scale, str) and scale.lower() in _SCALE_PRESETS:
        return _SCALE_PRESETS[scale.lower()]
    try:
        val = float(scale)
        if not math.isfinite(val):
            return _SCALE_PRESETS['medium']
        return max(0.015, min(0.20, val))
    except (TypeError, ValueError):
        return _SCALE_PRESETS['medium']


def _prepare_watermark_exif(raw_exif, reset_orientation=False):
    """
    Removes the embedded EXIF thumbnail (so the un-watermarked original photo is never
    leaked inside the EXIF thumbnail) and optionally resets Orientation to 1 after transpose.
    """
    if not raw_exif:
        return None
    try:
        exif_dict = piexif.load(raw_exif)
        exif_dict['1st'] = {}
        exif_dict['thumbnail'] = None
        if reset_orientation and piexif.ImageIFD.Orientation in exif_dict.get('0th', {}):
            exif_dict['0th'][piexif.ImageIFD.Orientation] = 1
        return _safe_piexif_dump(exif_dict)
    except Exception as e:
        logger.debug(f"Could not clean EXIF for watermarked image: {e}")
        # Never re-inject a stale Orientation tag onto already-transposed pixels
        if reset_orientation:
            return None
    return raw_exif


def _build_text_stamp(text, base_width, base_height, scale_ratio, rgb, opacity):
    """Renders watermark text with contrast drop shadow onto a tight RGBA stamp image."""
    font_size = max(14, int(min(base_width, base_height) * scale_ratio))
    font = _load_watermark_font(font_size)

    probe = ImageDraw.Draw(Image.new('RGBA', (1, 1)))
    left, top, right, bottom = probe.textbbox((0, 0), text, font=font)
    text_w = max(1, right - left)
    text_h = max(1, bottom - top)

    max_text_w = int(base_width * 0.88)
    if text_w > max_text_w:
        font_size = max(12, int(font_size * (max_text_w / text_w)))
        font = _load_watermark_font(font_size)
        left, top, right, bottom = probe.textbbox((0, 0), text, font=font)
        text_w = max(1, right - left)
        text_h = max(1, bottom - top)

    shadow_offset = max(1, font_size // 20)
    stamp = Image.new('RGBA', (text_w + shadow_offset + 4, text_h + shadow_offset + 4), (0, 0, 0, 0))
    draw = ImageDraw.Draw(stamp)

    alpha = int(round(255 * opacity))
    # Auto contrast shadow: dark shadow for light text, light shadow for dark text
    luminance = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
    shadow_rgb = (0, 0, 0) if luminance >= 128 else (255, 255, 255)
    shadow_alpha = int(round(alpha * 0.55))

    x0 = 2 - left
    y0 = 2 - top
    draw.text((x0 + shadow_offset, y0 + shadow_offset), text, font=font, fill=(*shadow_rgb, shadow_alpha))
    draw.text((x0, y0), text, font=font, fill=(*rgb, alpha))
    return stamp


def _build_logo_stamp(logo_stream, base_width, base_height, scale_ratio, opacity):
    """Loads, validates, scales, and applies opacity to an uploaded PNG/WebP logo."""
    if hasattr(logo_stream, 'read'):
        raw = logo_stream.read(_MAX_LOGO_BYTES + 1)
    elif isinstance(logo_stream, (bytes, bytearray)):
        raw = bytes(logo_stream)
    else:
        return None

    if not raw or len(raw) > _MAX_LOGO_BYTES:
        return None

    try:
        with Image.open(io.BytesIO(raw)) as logo_img:
            if (logo_img.format or '').upper() not in ('PNG', 'WEBP'):
                return None
            if (logo_img.width * logo_img.height) > _MAX_LOGO_PIXELS:
                return None
            logo_rgba = logo_img.convert('RGBA')
    except Exception as e:
        logger.warning(f"Invalid watermark logo image: {e}")
        return None

    # Scale logo relative to image size
    target_h = max(24, int(min(base_width, base_height) * scale_ratio * 2.4))
    max_w = int(base_width * 0.40)
    ratio = min(target_h / max(1, logo_rgba.height), max_w / max(1, logo_rgba.width))
    new_w = max(1, int(round(logo_rgba.width * ratio)))
    new_h = max(1, int(round(logo_rgba.height * ratio)))
    resized = logo_rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)

    # Apply requested opacity to existing alpha channel
    if opacity < 1.0:
        r, g, b, a = resized.split()
        a = a.point(lambda p: int(round(p * opacity)))
        resized = Image.merge('RGBA', (r, g, b, a))
    return resized


def _combine_stamps(logo_stamp, text_stamp):
    if logo_stamp and not text_stamp:
        return logo_stamp
    if text_stamp and not logo_stamp:
        return text_stamp
    if not logo_stamp and not text_stamp:
        return None

    gap = max(6, int(min(logo_stamp.height, text_stamp.height) * 0.25))
    total_w = logo_stamp.width + gap + text_stamp.width
    total_h = max(logo_stamp.height, text_stamp.height)
    combined = Image.new('RGBA', (total_w, total_h), (0, 0, 0, 0))
    combined.alpha_composite(logo_stamp, (0, (total_h - logo_stamp.height) // 2))
    combined.alpha_composite(text_stamp, (logo_stamp.width + gap, (total_h - text_stamp.height) // 2))
    return combined


def _apply_stamp_to_layer(layer, stamp, position):
    width, height = layer.size
    sw, sh = stamp.size

    if position == 'tile':
        rotated = stamp.rotate(30, expand=True, resample=Image.Resampling.BICUBIC)
        rw, rh = rotated.size
        # Bound minimum tile step to >= 1/8th of image dimensions (caps total stamps & prevents CPU DoS)
        step_x = max(rw + int(width * 0.08), int(rw * 1.45), max(1, width // 8))
        step_y = max(rh + int(height * 0.08), int(rh * 1.65), max(1, height // 8))
        row_idx = 0
        for y in range(-rh // 2, height + rh, step_y):
            offset_x = (step_x // 2) if (row_idx % 2 == 1) else 0
            for x in range(-rw // 2 - offset_x, width + rw, step_x):
                layer.alpha_composite(rotated, (x, y))
            row_idx += 1
        return

    padding = max(8, int(min(width, height) * 0.025))
    if position == 'center':
        x = (width - sw) // 2
        y = (height - sh) // 2
    elif position == 'bottom-right':
        x = width - sw - padding
        y = height - sh - padding
    elif position == 'bottom-left':
        x = padding
        y = height - sh - padding
    elif position == 'top-right':
        x = width - sw - padding
        y = padding
    else:  # top-left
        x = padding
        y = padding

    x = max(0, min(width - sw, x))
    y = max(0, min(height - sh, y))
    layer.alpha_composite(stamp, (x, y))


class WatermarkManager:
    @staticmethod
    def apply_watermark(
        source_path,
        text=None,
        position='bottom-right',
        opacity=0.5,
        dest_path=None,
        quality=None,
        subsampling=None,
        color='#ffffff',
        scale='medium',
        logo_stream=None,
    ):
        """
        Applies a text and/or PNG logo watermark to the image (single corner, center,
        or diagonal tiled mosaic) while preserving EXIF (minus thumbnail), ICC color
        profile, alpha transparency (PNG/WebP/TIFF/AVIF), and visual orientation.
        """
        clean_text = str(text).strip()[:200] if text and str(text).strip() else None
        if not clean_text and logo_stream is None:
            return None

        if position not in VALID_POSITIONS:
            position = 'bottom-right'

        try:
            op = float(opacity)
            opacity = max(0.05, min(1.0, op)) if math.isfinite(op) else 0.5
        except (TypeError, ValueError):
            opacity = 0.5

        rgb = _parse_hex_color(color)
        scale_ratio = _parse_scale(scale)

        if dest_path is None:
            dest_path = make_stage_dest_path(source_path, 'watermarked_')

        if quality is None and has_app_context():
            quality = current_app.config.get('IMAGE_QUALITY', 100)
        if subsampling is None and has_app_context():
            subsampling = current_app.config.get('IMAGE_SUBSAMPLING', 0)

        quality = _clamp_quality(quality)
        subsampling = _clamp_subsampling(subsampling)

        try:
            with Image.open(source_path) as original:
                fmt = (original.format or 'JPEG').upper()
                orig_mode = original.mode
                exif_data = original.info.get('exif')
                icc_profile = original.info.get('icc_profile')
                compression = original.info.get('compression')
                orientation = int(original.getexif().get(274, 1))

                if orientation in (2, 3, 4, 5, 6, 7, 8):
                    working = ImageOps.exif_transpose(original)
                    exif_data = _prepare_watermark_exif(exif_data, reset_orientation=True)
                else:
                    working = original.copy()
                    exif_data = _prepare_watermark_exif(exif_data, reset_orientation=False)

            base_rgba = working.convert('RGBA')
            width, height = base_rgba.size

            text_stamp = (
                _build_text_stamp(clean_text, width, height, scale_ratio, rgb, opacity)
                if clean_text
                else None
            )
            logo_stamp = (
                _build_logo_stamp(logo_stream, width, height, scale_ratio, opacity)
                if logo_stream is not None
                else None
            )

            stamp = _combine_stamps(logo_stamp, text_stamp)
            if stamp is None:
                return None

            overlay = Image.new('RGBA', (width, height), (0, 0, 0, 0))
            _apply_stamp_to_layer(overlay, stamp, position)
            composited = Image.alpha_composite(base_rgba, overlay)

            keep_alpha = fmt in ('PNG', 'WEBP', 'TIFF', 'AVIF') and ('A' in orig_mode or orig_mode == 'P')
            out_img = composited if keep_alpha else composited.convert('RGB')

            if icc_profile:
                out_img.info['icc_profile'] = icc_profile
            if compression:
                out_img.info['compression'] = compression

            img_to_save, save_kwargs = build_save_kwargs(
                out_img,
                fmt,
                quality=quality,
                subsampling=subsampling,
                exif_bytes=exif_data,
            )
            atomic_save_pil(img_to_save, dest_path, **save_kwargs)
            return dest_path
        except Exception as e:
            logger.error(f"Error applying watermark to {source_path}: {e}")
            return None

import logging
import os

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

VALID_POSITIONS = frozenset({'center', 'bottom-right', 'bottom-left', 'top-right', 'top-left'})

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
    # Pillow 10.1+ supports scalable default font via size=
    try:
        return ImageFont.load_default(size=font_size)
    except TypeError:
        return ImageFont.load_default()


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
    return raw_exif


class WatermarkManager:
    @staticmethod
    def apply_watermark(
        source_path,
        text,
        position='bottom-right',
        opacity=0.5,
        dest_path=None,
        quality=None,
        subsampling=None,
    ):
        """
        Applies a legible text watermark (with subtle drop shadow) to the image while
        preserving EXIF data, ICC color profile, alpha transparency (for PNG/WebP/TIFF),
        and correct visual orientation.
        """
        if not text or not str(text).strip():
            return None

        text = str(text).strip()[:200]
        if position not in VALID_POSITIONS:
            position = 'bottom-right'

        try:
            opacity = float(opacity)
        except (TypeError, ValueError):
            opacity = 0.5
        opacity = max(0.05, min(1.0, opacity))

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

                # Apply EXIF orientation before compositing so watermark is upright & correctly placed
                if orientation in (2, 3, 4, 5, 6, 7, 8):
                    working = ImageOps.exif_transpose(original)
                    exif_data = _prepare_watermark_exif(exif_data, reset_orientation=True)
                else:
                    working = original.copy()
                    exif_data = _prepare_watermark_exif(exif_data, reset_orientation=False)

            base_rgba = working.convert('RGBA')
            width, height = base_rgba.size

            txt_layer = Image.new('RGBA', (width, height), (0, 0, 0, 0))
            font_size = max(14, int(min(width, height) * 0.045))
            font = _load_watermark_font(font_size)

            draw = ImageDraw.Draw(txt_layer)

            # Measure text and shrink font slightly if text is wider than 90% of image width
            left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
            text_width = right - left
            text_height = bottom - top

            max_text_width = int(width * 0.90)
            if text_width > max_text_width and text_width > 0:
                scaled_size = max(12, int(font_size * (max_text_width / text_width)))
                font = _load_watermark_font(scaled_size)
                left, top, right, bottom = draw.textbbox((0, 0), text, font=font)
                text_width = right - left
                text_height = bottom - top

            padding = max(8, int(min(width, height) * 0.025))

            if position == 'center':
                x = (width - text_width) / 2 - left
                y = (height - text_height) / 2 - top
            elif position == 'bottom-right':
                x = width - text_width - padding - left
                y = height - text_height - padding - top
            elif position == 'bottom-left':
                x = padding - left
                y = height - text_height - padding - top
            elif position == 'top-right':
                x = width - text_width - padding - left
                y = padding - top
            else:  # top-left
                x = padding - left
                y = padding - top

            alpha = int(round(255 * opacity))
            shadow_alpha = int(round(alpha * 0.55))
            shadow_offset = max(1, font_size // 22)

            # Subtle shadow ensures legibility on bright backgrounds
            draw.text(
                (x + shadow_offset, y + shadow_offset),
                text,
                font=font,
                fill=(0, 0, 0, shadow_alpha),
            )
            draw.text((x, y), text, font=font, fill=(255, 255, 255, alpha))

            composited = Image.alpha_composite(base_rgba, txt_layer)

            # Preserve alpha channel if source format & mode supported transparency
            keep_alpha = fmt in ('PNG', 'WEBP', 'TIFF') and ('A' in orig_mode or orig_mode == 'P')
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

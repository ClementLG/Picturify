from fractions import Fraction
import logging
import math
import os
import secrets

from flask import current_app, has_app_context
from PIL import ExifTags, Image, ImageOps
from PIL.ExifTags import GPSTAGS, TAGS
from PIL.TiffImagePlugin import IFDRational
import piexif

from app.services.lossless_io import (
    atomic_save_pil,
    inspect_jpeg_extra_metadata,
    replace_jpeg_exif_lossless,
    replace_webp_exif_lossless,
    strip_jpeg_metadata_lossless,
    strip_png_metadata_lossless,
    strip_png_xmp_lossless,
    strip_webp_exif_lossless,
)


logger = logging.getLogger(__name__)

STAGE_PREFIXES = ('purified_', 'formatted_', 'optimized_', 'watermarked_')

# Internal TIFF container geometry/layout/color-profile tags that are not user EXIF metadata
_TIFF_STRUCTURAL_TAG_IDS = frozenset({
    254, 255, 256, 257, 258, 259, 262, 266, 273, 277, 278, 279,
    280, 281, 284, 317, 322, 323, 324, 325, 338, 339, 340, 341, 34675,
})

# Build a unified lookup table mapping tag names (from both piexif and Pillow) -> (ifd_group, tag_id)
_TAG_LOOKUP = {}


def _init_tag_lookup():
    if _TAG_LOOKUP:
        return
    for tag_id, info in piexif.TAGS['Image'].items():
        _TAG_LOOKUP[info['name']] = ('0th', tag_id)
    for tag_id, info in piexif.TAGS['Exif'].items():
        _TAG_LOOKUP[info['name']] = ('Exif', tag_id)
    for tag_id, name in GPSTAGS.items():
        _TAG_LOOKUP[name] = ('GPS', tag_id)
    # Also register Pillow's TAGS names as aliases where they differ (e.g. PhotographicSensitivity)
    for tag_id, name in TAGS.items():
        if name not in _TAG_LOOKUP:
            if tag_id in piexif.TAGS['Image']:
                _TAG_LOOKUP[name] = ('0th', tag_id)
            elif tag_id in piexif.TAGS['Exif']:
                _TAG_LOOKUP[name] = ('Exif', tag_id)


def _get_config(key, default):
    if has_app_context():
        return current_app.config.get(key, default)
    return default


def _clamp_quality(quality):
    try:
        q = int(quality)
    except (TypeError, ValueError):
        q = int(_get_config('IMAGE_QUALITY', 100))
    return max(1, min(100, q))


def _clamp_subsampling(subsampling):
    try:
        s = int(subsampling)
    except (TypeError, ValueError):
        s = int(_get_config('IMAGE_SUBSAMPLING', 0))
    return max(0, min(2, s))


def make_stage_dest_path(source_path, prefix):
    """
    Generates a clean output path by replacing any existing stage prefix
    (e.g. formatted_, purified_, optimized_, watermarked_) instead of stacking them.
    """
    dir_name, file_name = os.path.split(source_path)
    base_name = file_name
    for existing in STAGE_PREFIXES:
        if base_name.startswith(existing):
            base_name = base_name[len(existing):]
            break
    return os.path.join(dir_name, f"{prefix}{base_name}")


def build_save_kwargs(image, fmt, quality=100, subsampling=0, exif_bytes=None):
    """
    Builds format-appropriate Pillow save kwargs while preserving ICC color profiles
    and avoiding invalid parameters (e.g., passing JPEG subsampling to PNG/TIFF).
    Returns (image_to_save, save_kwargs).
    """
    fmt_upper = (fmt or 'JPEG').upper()
    if fmt_upper == 'JPG':
        fmt_upper = 'JPEG'

    save_kwargs = {'format': fmt_upper}
    img_to_save = image

    icc_profile = image.info.get('icc_profile')
    if icc_profile:
        save_kwargs['icc_profile'] = icc_profile

    if exif_bytes:
        save_kwargs['exif'] = exif_bytes

    if fmt_upper == 'JPEG':
        if img_to_save.mode not in ('RGB', 'L', 'CMYK'):
            img_to_save = img_to_save.convert('RGB')
        save_kwargs['quality'] = quality
        save_kwargs['subsampling'] = subsampling
        save_kwargs['optimize'] = True
    elif fmt_upper == 'PNG':
        save_kwargs['optimize'] = True
        if quality < 100:
            save_kwargs['compress_level'] = 9
    elif fmt_upper == 'WEBP':
        if quality >= 100:
            save_kwargs['lossless'] = True
            save_kwargs['quality'] = 100
        else:
            save_kwargs['quality'] = quality
            save_kwargs['method'] = 4
    elif fmt_upper == 'AVIF':
        save_kwargs['quality'] = quality
    elif fmt_upper == 'TIFF':
        compression = image.info.get('compression')
        if compression and compression != 'raw':
            save_kwargs['compression'] = compression

    return img_to_save, save_kwargs


def _decode_user_comment(raw_bytes):
    """Decodes an EXIF UserComment byte string per the EXIF 2.3 spec."""
    if len(raw_bytes) >= 8:
        prefix = raw_bytes[:8]
        body = raw_bytes[8:]
        if prefix.startswith(b'ASCII'):
            return body.decode('ascii', errors='replace').rstrip('\x00')
        if prefix.startswith(b'UNICODE'):
            for enc in ('utf-16-be', 'utf-16-le', 'utf-8'):
                try:
                    decoded = body.decode(enc).rstrip('\x00')
                    if decoded:
                        return decoded
                except UnicodeDecodeError:
                    continue
        if prefix == b'\x00' * 8:
            return body.decode('utf-8', errors='replace').rstrip('\x00')
    return raw_bytes.decode('utf-8', errors='replace').rstrip('\x00')


def _serialize_exif_value(value, tag_name=None):
    """Converts Pillow EXIF values (IFDRational, bytes, tuples) into JSON-safe Python types."""
    if isinstance(value, IFDRational):
        try:
            f = float(value)
            return f if math.isfinite(f) else 0.0
        except (ZeroDivisionError, ValueError, TypeError):
            return 0.0
    if isinstance(value, bytes):
        if tag_name == 'UserComment':
            return _decode_user_comment(value)
        if tag_name == 'MakerNote':
            return f"<binary data: {len(value)} bytes>"
        try:
            return value.decode('utf-8').rstrip('\x00')
        except UnicodeDecodeError:
            try:
                return value.decode('latin-1').rstrip('\x00')
            except Exception:
                return f"<binary data: {len(value)} bytes>"
    if isinstance(value, str):
        cleaned = value.rstrip('\x00')
        # Pillow decodes EXIF ASCII tags using latin-1; recover UTF-8 bytes when valid
        try:
            cleaned = cleaned.encode('latin-1').decode('utf-8')
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
        return cleaned
    if isinstance(value, (tuple, list)):
        return [_serialize_exif_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _serialize_exif_value(v) for k, v in value.items()}
    if isinstance(value, (int, float, bool)) or value is None:
        if isinstance(value, float) and not math.isfinite(value):
            return 0.0
        return value
    return str(value)


def _sanitize_exif_dict(exif_dict):
    """
    Fixes common real-world camera EXIF quirks that cause piexif.dump() to crash
    (e.g., SceneType/FileSource stored as int instead of bytes, invalid Interop values).
    """
    if not isinstance(exif_dict, dict):
        return {'0th': {}, 'Exif': {}, 'GPS': {}, '1st': {}, 'thumbnail': None}

    exif_ifd = exif_dict.get('Exif')
    if isinstance(exif_ifd, dict):
        # Known piexif bug: SceneType (41729) & FileSource (41728) are Undefined (bytes)
        for byte_tag in (piexif.ExifIFD.SceneType, piexif.ExifIFD.FileSource):
            if byte_tag in exif_ifd and isinstance(exif_ifd[byte_tag], int):
                exif_ifd[byte_tag] = bytes([exif_ifd[byte_tag] & 0xFF])

        # ComponentsConfiguration (37121) must be bytes
        cc_tag = piexif.ExifIFD.ComponentsConfiguration
        if cc_tag in exif_ifd and isinstance(exif_ifd[cc_tag], (tuple, list)):
            exif_ifd[cc_tag] = bytes(int(x) & 0xFF for x in exif_ifd[cc_tag])

    return exif_dict


def _safe_piexif_dump(exif_dict):
    """
    Dumps an exif_dict via piexif.dump, sanitizing known quirks and, as a last resort,
    pruning only individual malformed tags rather than failing the whole save.
    """
    exif_dict = _sanitize_exif_dict(exif_dict)
    try:
        return piexif.dump(exif_dict)
    except Exception as first_err:
        logger.warning(f"piexif.dump failed on first pass ({first_err}); pruning incompatible tags.")
        # Clear potentially corrupt Interop/1st IFD if present and retry
        cleaned = {
            '0th': {},
            'Exif': {},
            'GPS': {},
            '1st': {},
            'thumbnail': None,
        }
        for group in ('0th', 'Exif', 'GPS'):
            for tag_id, val in (exif_dict.get(group) or {}).items():
                probe = {'0th': {}, 'Exif': {}, 'GPS': {}, '1st': {}, 'thumbnail': None}
                probe[group][tag_id] = val
                try:
                    piexif.dump(probe)
                    cleaned[group][tag_id] = val
                except Exception:
                    logger.debug(f"Dropping incompatible EXIF tag {group}[{tag_id}]")
        return piexif.dump(cleaned)


def _is_exif_dict_empty(exif_dict):
    for group in ('0th', 'Exif', 'GPS', 'Interop', '1st'):
        if exif_dict.get(group):
            return False
    return not exif_dict.get('thumbnail')


def _parse_rational(value, signed=False):
    """Parses strings like '2.8', '1/250', or floats into a (numerator, denominator) tuple."""
    text = str(value).strip()
    if text.lower() in ('nan', 'inf', '+inf', '-inf', 'infinity', '+infinity', '-infinity'):
        raise ValueError(f"Non-finite rational value: {value!r}")
    frac = Fraction(text).limit_denominator(1000000)
    num, den = frac.numerator, frac.denominator
    if not signed and num < 0:
        num = abs(num)
    return (num, den)


class ExifManager:
    @staticmethod
    def get_exif_data(image_path):
        """
        Extracts EXIF data across JPEG, PNG, WebP, TIFF, and HEIF into a clean,
        JSON-serializable dictionary.
        """
        exif_data = {}
        fmt = ''
        try:
            with Image.open(image_path) as image:
                fmt = (image.format or '').upper()
                exif = image.getexif()
                if exif:
                    # 0th IFD (Image) tags
                    for tag_id, value in exif.items():
                        if fmt == 'TIFF' and tag_id in _TIFF_STRUCTURAL_TAG_IDS:
                            continue
                        tag_name = TAGS.get(tag_id, str(tag_id))
                        if tag_name in ('ExifOffset', 'GPSInfo', 'InteropOffset'):
                            continue
                        exif_data[tag_name] = _serialize_exif_value(value, tag_name)

                    # Exif sub-IFD (camera settings, dates, lens, etc.)
                    try:
                        exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
                        if exif_ifd:
                            for tag_id, value in exif_ifd.items():
                                tag_name = TAGS.get(tag_id, str(tag_id))
                                exif_data[tag_name] = _serialize_exif_value(value, tag_name)
                    except Exception as e:
                        logger.debug(f"Could not read Exif sub-IFD: {e}")

                    # GPS sub-IFD
                    try:
                        gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
                        if gps_ifd:
                            gps_data = {}
                            for tag_id, value in gps_ifd.items():
                                sub_name = GPSTAGS.get(tag_id, str(tag_id))
                                gps_data[sub_name] = _serialize_exif_value(value, sub_name)
                            exif_data['GPSInfo'] = gps_data
                    except Exception as e:
                        logger.debug(f"Could not read GPS sub-IFD: {e}")

                # Check for embedded EXIF thumbnail (1st IFD)
                raw_exif = image.info.get('exif')
                if raw_exif:
                    try:
                        parsed = piexif.load(raw_exif)
                        thumb = parsed.get('thumbnail')
                        if thumb:
                            exif_data['Thumbnail'] = f"Embedded EXIF thumbnail ({len(thumb) / 1024.0:.1f} KB)"
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"Error extracting EXIF from {image_path}: {e}")
            return exif_data

        # Surface non-EXIF JPEG metadata (XMP / IPTC) even when EXIF itself is empty
        if fmt == 'JPEG':
            for key, summary in inspect_jpeg_extra_metadata(image_path).items():
                exif_data[key] = summary

        return exif_data

    @staticmethod
    def get_orientation(image_path):
        """Returns the EXIF Orientation tag value (1-8), defaulting to 1."""
        try:
            with Image.open(image_path) as img:
                return int(img.getexif().get(274, 1))
        except Exception:
            return 1

    @staticmethod
    def _save_with_optional_exif(
        source_path,
        dest_path,
        exif_bytes,
        quality,
        subsampling,
        strip_extra=False,
        scrub_tags=None,
        drop_xmp=False,
        drop_iptc=False,
    ):
        """
        Saves an image with the given `exif_bytes` (or stripped if `exif_bytes is None`).
        Uses 100% lossless container manipulation for JPEG/PNG/WebP when `quality >= 100`.
        Falls back to ICC/alpha-preserving Pillow save when compressing or for TIFF/other formats.
        """
        with Image.open(source_path) as probe:
            fmt = (probe.format or '').upper()
            orientation = int(probe.getexif().get(274, 1))

        # True lossless container path when user did not request lossy compression
        if quality >= 100:
            # When completely stripping EXIF on a rotated photo (Orientation 2..8),
            # we must physically transpose pixels so the photo doesn't turn sideways.
            needs_transpose = (exif_bytes is None) and (orientation in (2, 3, 4, 5, 6, 7, 8))

            if not needs_transpose:
                try:
                    if fmt == 'JPEG':
                        if exif_bytes is None and strip_extra:
                            return strip_jpeg_metadata_lossless(source_path, dest_path)
                        return replace_jpeg_exif_lossless(
                            source_path,
                            exif_bytes,
                            dest_path,
                            strip_extra_metadata=strip_extra,
                            scrub_tags=scrub_tags,
                            drop_xmp=drop_xmp,
                            drop_iptc=drop_iptc,
                        )
                    if fmt == 'PNG':
                        if exif_bytes is None:
                            return strip_png_metadata_lossless(source_path, dest_path)
                        if drop_xmp and scrub_tags and set(scrub_tags) == {'XMP'}:
                            return strip_png_xmp_lossless(source_path, dest_path)
                    if fmt == 'WEBP':
                        if exif_bytes is None:
                            return strip_webp_exif_lossless(
                                source_path, dest_path, strip_xmp=(strip_extra or drop_xmp)
                            )
                        return replace_webp_exif_lossless(
                            source_path, exif_bytes, dest_path, drop_xmp=(strip_extra or drop_xmp)
                        )
                except Exception as e:
                    logger.warning(f"Lossless {fmt} container op failed ({e}); falling back to Pillow save.")

        # Pillow save path (explicit compression, Orientation transpose, PNG EXIF edit, or TIFF)
        with Image.open(source_path) as img:
            fmt = (img.format or 'JPEG').upper()
            icc_profile = img.info.get('icc_profile')
            compression = img.info.get('compression')

            if exif_bytes is None and orientation in (2, 3, 4, 5, 6, 7, 8):
                img = ImageOps.exif_transpose(img)
                if icc_profile and 'icc_profile' not in img.info:
                    img.info['icc_profile'] = icc_profile
                if compression and 'compression' not in img.info:
                    img.info['compression'] = compression

            # For TIFF, construct a clean pixel copy so Pillow doesn't carry over old img.tag_v2 metadata
            if fmt == 'TIFF':
                clean_tiff = Image.frombytes(img.mode, img.size, img.tobytes())
                if icc_profile:
                    clean_tiff.info['icc_profile'] = icc_profile
                if compression:
                    clean_tiff.info['compression'] = compression
                img = clean_tiff

            img_to_save, save_kwargs = build_save_kwargs(
                img, fmt, quality=quality, subsampling=subsampling, exif_bytes=exif_bytes
            )
            try:
                atomic_save_pil(img_to_save, dest_path, **save_kwargs)
            except RuntimeError:
                # Fallback for libtiff refusing sub-IFD pointers with certain compression codecs
                if fmt == 'TIFF' and 'compression' in save_kwargs:
                    save_kwargs.pop('compression', None)
                    atomic_save_pil(img_to_save, dest_path, **save_kwargs)
                else:
                    raise

        return dest_path

    @staticmethod
    def remove_exif(source_path, dest_path=None, quality=None, subsampling=None):
        """
        Removes EXIF (and for JPEG/PNG also XMP/IPTC/text metadata) while preserving
        image quality and ICC color profiles.
        Uses 100% lossless container stripping when quality is 100 and image is upright.
        """
        if dest_path is None:
            dest_path = make_stage_dest_path(source_path, 'purified_')

        quality = _clamp_quality(quality)
        subsampling = _clamp_subsampling(subsampling)

        try:
            return ExifManager._save_with_optional_exif(
                source_path=source_path,
                dest_path=dest_path,
                exif_bytes=None,
                quality=quality,
                subsampling=subsampling,
                strip_extra=True,
            )
        except Exception as e:
            logger.error(f"Error purifying image {source_path}: {e}")
            return None

    @staticmethod
    def get_lat_lon(exif_data):
        """Returns (latitude, longitude) in decimal degrees, or (None, None) if unavailable."""
        if not exif_data or 'GPSInfo' not in exif_data:
            return None, None

        gps_info = exif_data['GPSInfo']
        gps_latitude = gps_info.get('GPSLatitude')
        gps_latitude_ref = gps_info.get('GPSLatitudeRef')
        gps_longitude = gps_info.get('GPSLongitude')
        gps_longitude_ref = gps_info.get('GPSLongitudeRef')

        if (
            gps_latitude is None
            or gps_latitude_ref is None
            or gps_longitude is None
            or gps_longitude_ref is None
        ):
            return None, None

        try:
            lat = ExifManager._convert_to_degrees(gps_latitude)
            lon = ExifManager._convert_to_degrees(gps_longitude)

            lat_ref = (
                gps_latitude_ref.decode('ascii', errors='ignore')
                if isinstance(gps_latitude_ref, bytes)
                else str(gps_latitude_ref)
            ).strip().upper()
            lon_ref = (
                gps_longitude_ref.decode('ascii', errors='ignore')
                if isinstance(gps_longitude_ref, bytes)
                else str(gps_longitude_ref)
            ).strip().upper()

            if lat_ref == 'S':
                lat = -abs(lat)
            if lon_ref == 'W':
                lon = -abs(lon)

            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                return None, None
            return lat, lon
        except Exception as e:
            logger.warning(f"Invalid GPS data in EXIF: {e}")
            return None, None

    @staticmethod
    def _convert_to_degrees(value):
        """Converts GPS coordinates from EXIF DMS sequence to decimal degrees (float)."""
        if not isinstance(value, (list, tuple)) or len(value) < 3:
            raise ValueError(f"Expected 3-element DMS sequence, got {value!r}")
        d = float(value[0])
        m = float(value[1])
        s = float(value[2])
        if not (math.isfinite(d) and math.isfinite(m) and math.isfinite(s)):
            raise ValueError("Non-finite GPS coordinate component.")
        return d + (m / 60.0) + (s / 3600.0)

    @staticmethod
    def _convert_to_dms(value):
        """
        Converts decimal degrees to EXIF DMS rational tuples with 1/10000s precision
        (~3mm accuracy) and carry-over handling.
        """
        value = abs(float(value))
        d = int(value)
        rem_min = (value - d) * 60.0
        m = int(rem_min)
        s_scaled = round((rem_min - m) * 60.0 * 10000)

        if s_scaled >= 60 * 10000:
            s_scaled -= 60 * 10000
            m += 1
        if m >= 60:
            m -= 60
            d += 1

        return ((d, 1), (m, 1), (int(s_scaled), 10000))

    @staticmethod
    def _load_piexif_from_image(source_path):
        with Image.open(source_path) as image:
            fmt = (image.format or '').upper()
            raw_exif = image.info.get('exif')
            if not raw_exif and fmt == 'TIFF':
                try:
                    ex = image.getexif()
                    if ex:
                        raw_exif = ex.tobytes()
                except Exception:
                    raw_exif = None
        if raw_exif:
            try:
                parsed = piexif.load(raw_exif)
                if fmt == 'TIFF':
                    for tid in _TIFF_STRUCTURAL_TAG_IDS:
                        parsed.get('0th', {}).pop(tid, None)
                return parsed
            except Exception as e:
                logger.warning(f"Could not parse existing EXIF via piexif ({e}); starting fresh.")
        return {'0th': {}, 'Exif': {}, 'GPS': {}, '1st': {}, 'thumbnail': None}

    @staticmethod
    def modify_exif(source_path, changes, dest_path=None, quality=None, subsampling=None):
        """
        Modifies specific EXIF tags (losslessly for JPEG/WebP when quality == 100).
        Supports strings, integers, rationals (e.g. '2.8', '1/250'), UTF-8 UserComment,
        GPS lat/lon updates, and clearing GPS via `changes['clear_gps'] = True`.
        """
        if dest_path is None:
            dest_path = make_stage_dest_path(source_path, 'formatted_')

        quality = _clamp_quality(quality)
        subsampling = _clamp_subsampling(subsampling)

        try:
            exif_dict = ExifManager._load_piexif_from_image(source_path)

            if changes.get('clear_gps'):
                exif_dict['GPS'] = {}

            processed_fields = 0
            for key, value in changes.items():
                if key == 'clear_gps':
                    continue
                if processed_fields >= 50:
                    break
                if value is None or str(value).strip() == '':
                    continue

                processed_fields += 1
                str_val = str(value).strip()[:2000]

                # GPS Handling
                if key == 'gps_lat':
                    try:
                        lat = float(str_val)
                        if not -90.0 <= lat <= 90.0:
                            logger.warning(f"Latitude out of range: {lat}")
                            continue
                        ref = 'N' if lat >= 0 else 'S'
                        exif_dict['GPS'].setdefault(piexif.GPSIFD.GPSVersionID, (2, 3, 0, 0))
                        exif_dict['GPS'][piexif.GPSIFD.GPSLatitude] = ExifManager._convert_to_dms(lat)
                        exif_dict['GPS'][piexif.GPSIFD.GPSLatitudeRef] = ref.encode('ascii')
                    except ValueError as e:
                        logger.warning(f"Invalid GPS latitude {value!r}: {e}")
                    continue

                if key == 'gps_lon':
                    try:
                        lon = float(str_val)
                        if not -180.0 <= lon <= 180.0:
                            logger.warning(f"Longitude out of range: {lon}")
                            continue
                        ref = 'E' if lon >= 0 else 'W'
                        exif_dict['GPS'].setdefault(piexif.GPSIFD.GPSVersionID, (2, 3, 0, 0))
                        exif_dict['GPS'][piexif.GPSIFD.GPSLongitude] = ExifManager._convert_to_dms(lon)
                        exif_dict['GPS'][piexif.GPSIFD.GPSLongitudeRef] = ref.encode('ascii')
                    except ValueError as e:
                        logger.warning(f"Invalid GPS longitude {value!r}: {e}")
                    continue

                group, tag_id = ExifManager._find_tag_info(key)
                if not group or tag_id is None:
                    logger.debug(f"Unknown EXIF tag ignored: {key}")
                    continue

                if key == 'UserComment':
                    try:
                        encoded_val = b'ASCII\x00\x00\x00' + str_val.encode('ascii')
                    except UnicodeEncodeError:
                        encoded_val = b'UNICODE\x00' + str_val.encode('utf-16-be')
                    exif_dict[group][tag_id] = encoded_val
                    continue

                piexif_group = 'Image' if group == '0th' else group
                tag_meta = piexif.TAGS.get(piexif_group, {}).get(tag_id)
                if not tag_meta:
                    continue

                tag_type = tag_meta['type']
                try:
                    if tag_type == piexif.TYPES.Ascii:
                        exif_dict[group][tag_id] = str_val.encode('utf-8')
                    elif tag_type == piexif.TYPES.Undefined:
                        exif_dict[group][tag_id] = str_val.encode('utf-8')
                    elif tag_type in (piexif.TYPES.Short, piexif.TYPES.Long, piexif.TYPES.SLong):
                        num = float(str_val)
                        if not math.isfinite(num):
                            raise ValueError(f"Non-finite numeric value: {value!r}")
                        exif_dict[group][tag_id] = int(num)
                    elif tag_type == piexif.TYPES.Rational:
                        exif_dict[group][tag_id] = _parse_rational(str_val, signed=False)
                    elif tag_type == piexif.TYPES.SRational:
                        exif_dict[group][tag_id] = _parse_rational(str_val, signed=True)
                    else:
                        logger.debug(f"Skipping unsupported EXIF type {tag_type} for tag {key}")
                except (ValueError, ZeroDivisionError, OverflowError) as e:
                    logger.warning(f"Could not convert value {value!r} for tag {key}: {e}")

            scrub_tags = [k for k in changes.keys() if k != 'clear_gps']
            if changes.get('clear_gps') or 'gps_lat' in changes or 'gps_lon' in changes:
                scrub_tags.append('GPSInfo')

            exif_bytes = None if _is_exif_dict_empty(exif_dict) else _safe_piexif_dump(exif_dict)
            return ExifManager._save_with_optional_exif(
                source_path=source_path,
                dest_path=dest_path,
                exif_bytes=exif_bytes,
                quality=quality,
                subsampling=subsampling,
                strip_extra=False,
                scrub_tags=scrub_tags,
            )
        except Exception as e:
            logger.error(f"Error modifying EXIF on {source_path}: {e}")
            return None

    @staticmethod
    def delete_tags(source_path, tags_to_delete, dest_path=None, quality=None, subsampling=None):
        """
        Removes specific EXIF tags from the image losslessly (when quality == 100).
        Supports deleting individual tags as well as 'GPSInfo' to strip all GPS data.
        """
        if dest_path is None:
            dest_path = make_stage_dest_path(source_path, 'formatted_')

        quality = _clamp_quality(quality)
        subsampling = _clamp_subsampling(subsampling)

        try:
            exif_dict = ExifManager._load_piexif_from_image(source_path)
            drop_xmp = False
            drop_iptc = False

            for tag_name in tags_to_delete:
                if tag_name == 'GPSInfo':
                    exif_dict['GPS'] = {}
                    continue
                if tag_name == 'XMP':
                    drop_xmp = True
                    continue
                if tag_name == 'IPTC':
                    drop_iptc = True
                    continue
                if tag_name == 'Thumbnail':
                    exif_dict['1st'] = {}
                    exif_dict['thumbnail'] = None
                    continue
                group, tag_id = ExifManager._find_tag_info(tag_name)
                if group and tag_id is not None and tag_id in exif_dict.get(group, {}):
                    del exif_dict[group][tag_id]

            exif_bytes = None if _is_exif_dict_empty(exif_dict) else _safe_piexif_dump(exif_dict)
            return ExifManager._save_with_optional_exif(
                source_path=source_path,
                dest_path=dest_path,
                exif_bytes=exif_bytes,
                quality=quality,
                subsampling=subsampling,
                strip_extra=False,
                scrub_tags=list(tags_to_delete),
                drop_xmp=drop_xmp,
                drop_iptc=drop_iptc,
            )
        except Exception as e:
            logger.error(f"Error deleting EXIF tags on {source_path}: {e}")
            return None

    @staticmethod
    def keep_only_tags(source_path, kept_tags, dest_path=None, quality=None, subsampling=None):
        """
        Removes all EXIF tags EXCEPT those in `kept_tags` (and strips embedded thumbnails,
        XMP/IPTC/comments on JPEG) while preserving visual quality and ICC color profiles.
        """
        if dest_path is None:
            dest_path = make_stage_dest_path(source_path, 'optimized_')

        quality = _clamp_quality(quality)
        subsampling = _clamp_subsampling(subsampling)
        kept_set = set(kept_tags)

        try:
            exif_dict = ExifManager._load_piexif_from_image(source_path)

            if _is_exif_dict_empty(exif_dict):
                # Still strip any non-EXIF metadata (XMP, IPTC, COM, PNG text) cleanly
                return ExifManager._save_with_optional_exif(
                    source_path=source_path,
                    dest_path=dest_path,
                    exif_bytes=None,
                    quality=quality,
                    subsampling=subsampling,
                    strip_extra=True,
                )

            def should_keep(group_name, tag_id):
                if group_name == '0th':
                    info = piexif.TAGS['Image'].get(tag_id)
                    tag_name = info['name'] if info else TAGS.get(tag_id)
                elif group_name == 'Exif':
                    info = piexif.TAGS['Exif'].get(tag_id)
                    tag_name = info['name'] if info else TAGS.get(tag_id)
                elif group_name == 'GPS':
                    tag_name = GPSTAGS.get(tag_id)
                else:
                    return False

                if not tag_name:
                    return False
                if tag_name in kept_set:
                    return True
                # Also match Pillow alias (e.g. PhotographicSensitivity vs ISOSpeedRatings)
                pil_name = TAGS.get(tag_id) if group_name in ('0th', 'Exif') else None
                return bool(pil_name and pil_name in kept_set)

            filtered = {
                '0th': {tid: val for tid, val in exif_dict.get('0th', {}).items() if should_keep('0th', tid)},
                'Exif': {tid: val for tid, val in exif_dict.get('Exif', {}).items() if should_keep('Exif', tid)},
                'GPS': {tid: val for tid, val in exif_dict.get('GPS', {}).items() if should_keep('GPS', tid)},
                '1st': {},
                'thumbnail': None,
            }

            exif_bytes = None if _is_exif_dict_empty(filtered) else _safe_piexif_dump(filtered)
            return ExifManager._save_with_optional_exif(
                source_path=source_path,
                dest_path=dest_path,
                exif_bytes=exif_bytes,
                quality=quality,
                subsampling=subsampling,
                strip_extra=True,
            )
        except Exception as e:
            logger.error(f"Error optimizing EXIF tags on {source_path}: {e}")
            return None

    @staticmethod
    def fuzz_gps(source_path, radius_km=5.0, dest_path=None, quality=None, subsampling=None):
        """
        Privacy-preserving GPS Location Fuzzing:
        Shifts the photo's GPS coordinates by a cryptographically random offset
        uniformly distributed within `radius_km` (0.1 - 100 km), strips secondary
        high-precision GPS tags (altitude, timestamp, direction, speed), and scrubs
        exact GPS from XMP — 100% losslessly on JPEG/WebP when quality == 100.
        """
        try:
            r = float(radius_km)
            radius_km = max(0.1, min(100.0, r)) if math.isfinite(r) else 5.0
        except (TypeError, ValueError):
            radius_km = 5.0

        exif_data = ExifManager.get_exif_data(source_path)
        lat, lon = ExifManager.get_lat_lon(exif_data)
        if lat is None or lon is None:
            return None

        if dest_path is None:
            dest_path = make_stage_dest_path(source_path, 'formatted_')

        quality = _clamp_quality(quality)
        subsampling = _clamp_subsampling(subsampling)

        try:
            # Uniform random point inside disk of radius `radius_km` (min 20% offset so never exact!)
            u = 0.04 + 0.96 * (secrets.randbelow(10_000_000) / 10_000_000.0)
            dist_km = radius_km * math.sqrt(u)
            angle = 2.0 * math.pi * (secrets.randbelow(10_000_000) / 10_000_000.0)

            d_lat = (dist_km * math.cos(angle)) / 111.32
            cos_lat = max(0.05, math.cos(math.radians(lat)))
            d_lon = (dist_km * math.sin(angle)) / (111.32 * cos_lat)

            new_lat = max(-89.999, min(89.999, lat + d_lat))
            new_lon = ((lon + d_lon + 180.0) % 360.0) - 180.0

            exif_dict = ExifManager._load_piexif_from_image(source_path)
            # Replace entire GPS IFD so altitude/timestamp/bearing cannot refine the location
            exif_dict['GPS'] = {
                piexif.GPSIFD.GPSVersionID: (2, 3, 0, 0),
                piexif.GPSIFD.GPSLatitude: ExifManager._convert_to_dms(new_lat),
                piexif.GPSIFD.GPSLatitudeRef: (b'N' if new_lat >= 0 else b'S'),
                piexif.GPSIFD.GPSLongitude: ExifManager._convert_to_dms(new_lon),
                piexif.GPSIFD.GPSLongitudeRef: (b'E' if new_lon >= 0 else b'W'),
            }

            exif_bytes = _safe_piexif_dump(exif_dict)
            return ExifManager._save_with_optional_exif(
                source_path=source_path,
                dest_path=dest_path,
                exif_bytes=exif_bytes,
                quality=quality,
                subsampling=subsampling,
                strip_extra=False,
                scrub_tags=['GPSInfo'],
            )
        except Exception as e:
            logger.error(f"Error fuzzing GPS on {source_path}: {e}")
            return None

    @staticmethod
    def _find_tag_info(tag_name):
        """Finds which IFD group and tag ID a tag string belongs to. Returns (group, tag_id)."""
        _init_tag_lookup()
        return _TAG_LOOKUP.get(tag_name, (None, None))

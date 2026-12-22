"""
Pure-Python camera RAW metadata & high-resolution preview extractor.

Supports:
- Canon CR3 (ISOBMFF container: CMT1/CMT2/CMT4 EXIF/GPS boxes, XMP uuid box, PRVW/mdat JPEG preview)
- TIFF-based RAW formats: DNG, CR2, NEF, ARW, ORF, RW2, PEF, RAF (EXIF/GPS/XMP + embedded JPEG preview)

Extracts the full-resolution embedded JPEG preview without re-encoding it and merges
the camera's EXIF/GPS/XMP metadata losslessly so Picturify can inspect, audit, edit,
fuzz GPS, watermark, or purify RAW photos safely with zero extra C dependencies.
"""

import io
import logging
import os
import struct

from PIL import Image
import piexif

from app.services.exif_manager import (
    _TIFF_STRUCTURAL_TAG_IDS,
    _is_exif_dict_empty,
    _safe_piexif_dump,
    build_save_kwargs,
)
from app.services.lossless_io import (
    XMP_HEADER,
    _parse_jpeg_segments,
    _serialize_jpeg_segments,
    atomic_save_pil,
    atomic_write_bytes,
)


logger = logging.getLogger(__name__)

RAW_EXTENSIONS = frozenset({'dng', 'cr2', 'cr3', 'nef', 'arw', 'orf', 'rw2', 'raf', 'pef'})

# Canon CR3 UUIDs
_CR3_CANON_META_UUID = bytes.fromhex('85c0b687820f11e08111f4ce462b6a48')
_CR3_XMP_UUID = bytes.fromhex('be7acfcb97a942e89c71999491e3afac')

# Max embedded JPEG candidates and ISOBMFF boxes to probe (anti-DoS bounds on crafted RAW files)
_MAX_JPEG_CANDIDATES = 16
_MAX_ISOBMFF_BOXES = 2000
_MAX_RAW_PIXELS = 50_000_000


def is_raw_extension(ext):
    return (ext or '').lower().lstrip('.') in RAW_EXTENSIONS


def _iter_isobmff_boxes(data, start, end):
    """Safely yields (box_type, payload_start, payload_end) inside an ISOBMFF slice."""
    pos = start
    while pos + 8 <= end:
        size = struct.unpack('>I', data[pos:pos + 4])[0]
        box_type = data[pos + 4:pos + 8]
        header_len = 8

        if size == 1:
            if pos + 16 > end:
                break
            size = struct.unpack('>Q', data[pos + 8:pos + 16])[0]
            header_len = 16
        elif size == 0:
            size = end - pos

        if size < header_len or pos + size > end:
            break

        yield box_type, pos + header_len, pos + size
        pos += size


def _read_tiff_ifd0_tags(raw_tiff):
    """
    Pure-Python TIFF IFD0 reader supporting both little-endian ('II') and big-endian ('MM')
    headers. Correctly reads Canon CR3 CMT1 (0th), CMT2 (Exif), and CMT4 (GPS) blocks
    without depending on piexif's Image-only root IFD tag table.
    """
    tags = {}
    if len(raw_tiff) < 8:
        return tags

    endian_mark = raw_tiff[0:2]
    if endian_mark == b'II':
        bo = '<'
    elif endian_mark == b'MM':
        bo = '>'
    else:
        return tags

    magic = struct.unpack(bo + 'H', raw_tiff[2:4])[0]
    if magic != 42:
        return tags

    ifd_offset = struct.unpack(bo + 'I', raw_tiff[4:8])[0]
    if ifd_offset + 2 > len(raw_tiff):
        return tags

    count = struct.unpack(bo + 'H', raw_tiff[ifd_offset:ifd_offset + 2])[0]
    pos = ifd_offset + 2

    type_sizes = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 7: 1, 9: 4, 10: 8}

    for _ in range(min(count, 512)):
        if pos + 12 > len(raw_tiff):
            break
        tag_id, ftype, fcount = struct.unpack(bo + 'HHI', raw_tiff[pos:pos + 8])
        val_field = raw_tiff[pos + 8:pos + 12]
        pos += 12

        unit = type_sizes.get(ftype)
        if not unit or fcount == 0 or fcount > 65536:
            continue
        byte_len = unit * fcount
        if byte_len > 8192:
            continue

        if byte_len <= 4:
            raw_val = val_field[:byte_len]
        else:
            val_offset = struct.unpack(bo + 'I', val_field)[0]
            if val_offset + byte_len > len(raw_tiff):
                continue
            raw_val = raw_tiff[val_offset:val_offset + byte_len]

        try:
            if ftype == 2:  # ASCII
                tags[tag_id] = raw_val.rstrip(b'\x00')
            elif ftype == 7:  # UNDEFINED
                tags[tag_id] = raw_val
            elif ftype == 1:  # BYTE
                vals = struct.unpack(bo + f'{fcount}B', raw_val)
                tags[tag_id] = vals[0] if fcount == 1 else vals
            elif ftype == 3:  # SHORT
                vals = struct.unpack(bo + f'{fcount}H', raw_val)
                tags[tag_id] = vals[0] if fcount == 1 else vals
            elif ftype == 4:  # LONG
                vals = struct.unpack(bo + f'{fcount}I', raw_val)
                tags[tag_id] = vals[0] if fcount == 1 else vals
            elif ftype == 9:  # SLONG
                vals = struct.unpack(bo + f'{fcount}i', raw_val)
                tags[tag_id] = vals[0] if fcount == 1 else vals
            elif ftype == 5:  # RATIONAL
                nums = struct.unpack(bo + f'{fcount * 2}I', raw_val)
                pairs = tuple((nums[i], nums[i + 1]) for i in range(0, len(nums), 2))
                tags[tag_id] = pairs[0] if fcount == 1 else pairs
            elif ftype == 10:  # SRATIONAL
                nums = struct.unpack(bo + f'{fcount * 2}i', raw_val)
                pairs = tuple((nums[i], nums[i + 1]) for i in range(0, len(nums), 2))
                tags[tag_id] = pairs[0] if fcount == 1 else pairs
        except struct.error:
            continue

    return tags


def _parse_cr3_metadata_and_previews(data):
    """
    Parses Canon CR3 (ISOBMFF) boxes to extract:
      (exif_dict, xmp_xml_bytes_or_None, jpeg_preview_candidates)
    """
    exif_dict = {'0th': {}, 'Exif': {}, 'GPS': {}, '1st': {}, 'thumbnail': None}
    xmp_bytes = None
    previews = []

    def parse_tiff_ifd_into(raw_tiff, target_group):
        parsed_tags = _read_tiff_ifd0_tags(raw_tiff)
        for tid, val in parsed_tags.items():
            if target_group == '0th' and tid in _TIFF_STRUCTURAL_TAG_IDS:
                continue
            exif_dict[target_group][tid] = val

    box_counter = [0]

    def walk(start, end, depth=0):
        nonlocal xmp_bytes
        if depth > 6 or box_counter[0] >= _MAX_ISOBMFF_BOXES:
            return
        for box_type, p_start, p_end in _iter_isobmff_boxes(data, start, end):
            box_counter[0] += 1
            if box_counter[0] > _MAX_ISOBMFF_BOXES:
                return
            if box_type in (b'moov', b'trak', b'mdia', b'minf', b'stbl'):
                walk(p_start, p_end, depth + 1)
            elif box_type == b'uuid' and (p_end - p_start) > 16:
                box_uuid = data[p_start:p_start + 16]
                body_start = p_start + 16
                if box_uuid == _CR3_CANON_META_UUID:
                    walk(body_start, p_end, depth + 1)
                elif box_uuid == _CR3_XMP_UUID:
                    raw_xmp = data[body_start:p_end].strip(b'\x00 \t\r\n')
                    if raw_xmp and len(raw_xmp) < 60_000:
                        xmp_bytes = raw_xmp
            elif box_type == b'CMT1':
                parse_tiff_ifd_into(data[p_start:p_end], '0th')
            elif box_type == b'CMT2':
                parse_tiff_ifd_into(data[p_start:p_end], 'Exif')
            elif box_type == b'CMT4':
                parse_tiff_ifd_into(data[p_start:p_end], 'GPS')
            elif box_type == b'PRVW':
                # Canon PRVW box: 16-byte header + embedded JPEG preview
                prvw_data = data[p_start:p_end]
                soi = prvw_data.find(b'\xFF\xD8\xFF')
                if soi != -1:
                    previews.append(prvw_data[soi:])

    walk(0, len(data), 0)
    return exif_dict, xmp_bytes, previews


def _extract_embedded_xmp_bytes(data):
    """Finds an embedded <x:xmpmeta ...>...</x:xmpmeta> XML packet inside raw bytes."""
    start = data.find(b'<x:xmpmeta')
    if start == -1:
        return None
    end = data.find(b'</x:xmpmeta>', start)
    if end == -1:
        return None
    packet = data[start:end + len(b'</x:xmpmeta>')]
    if len(packet) > 60_000:
        return None
    return packet


def _scan_embedded_jpegs(data, max_candidates=_MAX_JPEG_CANDIDATES):
    """
    Finds valid embedded JPEG previews inside a RAW file and returns the largest
    one by pixel area (skipping tiny thumbnails when a full-res preview exists).
    """
    best_bytes = None
    best_area = -1
    pos = 0
    found = 0
    n = len(data)

    while pos < n and found < max_candidates:
        soi = data.find(b'\xFF\xD8\xFF', pos)
        if soi == -1:
            break

        # Validate JPEG marker byte right after \xFF\xD8\xFF (must be standard APP/DQT/DHT/SOF)
        if soi + 4 >= n or data[soi + 3] not in (0xE0, 0xE1, 0xE2, 0xDB, 0xC0, 0xC2, 0xC4, 0xEE):
            pos = soi + 3
            continue

        # Try parsing JPEG via Pillow starting at soi (bounded to a sensible slice)
        # First locate a plausible EOI (\xFF\xD9) after soi
        search_from = soi + 4
        candidate_valid = False

        # Probe up to 3 EOI occurrences in case an EXIF thumbnail inside the JPEG has its own EOI
        eoi_pos = search_from
        for _ in range(4):
            eoi = data.find(b'\xFF\xD9', eoi_pos)
            if eoi == -1:
                break
            cand = data[soi:eoi + 2]
            eoi_pos = eoi + 2
            if len(cand) < 1024:
                continue
            try:
                with Image.open(io.BytesIO(cand)) as probe:
                    if probe.format == 'JPEG':
                        w, h = probe.size
                        area = w * h
                        if area > _MAX_RAW_PIXELS:
                            continue
                        probe.verify()
                        if area > best_area:
                            best_area = area
                            best_bytes = cand
                        candidate_valid = True
                        found += 1
                        pos = eoi + 2
                        break
            except Exception:
                continue

        if not candidate_valid:
            pos = soi + 3

    return best_bytes


def _pick_largest_valid_jpeg(candidates):
    best_bytes = None
    best_area = -1
    for cand in candidates:
        try:
            with Image.open(io.BytesIO(cand)) as probe:
                if probe.format != 'JPEG':
                    continue
                w, h = probe.size
                area = w * h
                if area > _MAX_RAW_PIXELS:
                    continue
                probe.verify()
                if area > best_area:
                    best_area = area
                    best_bytes = cand
        except Exception:
            continue
    return best_bytes


def _extract_tiff_raw_exif(raw_path):
    """Extracts EXIF/GPS tags from TIFF-based RAW files (DNG, CR2, NEF, ARW, ORF, etc.)."""
    exif_dict = {'0th': {}, 'Exif': {}, 'GPS': {}, '1st': {}, 'thumbnail': None}
    try:
        parsed = piexif.load(raw_path)
        for group in ('0th', 'Exif', 'GPS'):
            for tid, val in parsed.get(group, {}).items():
                if group == '0th' and tid in _TIFF_STRUCTURAL_TAG_IDS:
                    continue
                # Skip huge binary MakerNote / DNG private tables (> 8 KB) to keep JPEG APP1 under 64 KB
                if isinstance(val, (bytes, bytearray)) and len(val) > 8192:
                    continue
                exif_dict[group][tid] = val
        return exif_dict
    except Exception:
        pass

    # Fallback: read via Pillow getexif()
    try:
        with Image.open(raw_path) as img:
            ex = img.getexif()
            if ex:
                parsed = piexif.load(ex.tobytes())
                for group in ('0th', 'Exif', 'GPS'):
                    for tid, val in parsed.get(group, {}).items():
                        if group == '0th' and tid in _TIFF_STRUCTURAL_TAG_IDS:
                            continue
                        if isinstance(val, (bytes, bytearray)) and len(val) > 8192:
                            continue
                        exif_dict[group][tid] = val
    except Exception as e:
        logger.debug(f"Fallback Pillow TIFF RAW EXIF read failed: {e}")
    return exif_dict


def _inject_exif_and_xmp_into_jpeg(jpeg_bytes, exif_bytes, xmp_bytes):
    """Injects extracted EXIF and XMP into a preview JPEG without re-encoding pixels."""
    try:
        segments, scan_tail = _parse_jpeg_segments(jpeg_bytes)
    except ValueError:
        return jpeg_bytes

    filtered = []
    for marker, payload in segments:
        # Drop old preview EXIF/XMP if we have richer RAW EXIF/XMP to replace them
        if exif_bytes and marker == 0xE1 and payload and payload.startswith(b'Exif\x00\x00'):
            continue
        if xmp_bytes and marker == 0xE1 and payload and payload.startswith(XMP_HEADER):
            continue
        filtered.append((marker, payload))

    insert_idx = 0
    while insert_idx < len(filtered) and filtered[insert_idx][0] == 0xE0:
        insert_idx += 1

    if exif_bytes and (len(exif_bytes) + 2) <= 0xFFFF:
        if not exif_bytes.startswith(b'Exif\x00\x00'):
            exif_bytes = b'Exif\x00\x00' + exif_bytes
        filtered.insert(insert_idx, (0xE1, exif_bytes))
        insert_idx += 1

    if xmp_bytes:
        xmp_payload = xmp_bytes if xmp_bytes.startswith(XMP_HEADER) else (XMP_HEADER + xmp_bytes)
        if (len(xmp_payload) + 2) <= 0xFFFF:
            filtered.insert(insert_idx, (0xE1, xmp_payload))

    return _serialize_jpeg_segments(filtered, scan_tail)


class RawHandler:
    @staticmethod
    def extract_to_jpeg(raw_path, dest_jpeg_path, quality=100, subsampling=0):
        """
        Extracts the high-resolution embedded JPEG preview + full EXIF/GPS/XMP metadata
        from a camera RAW file (.cr3, .dng, .cr2, .nef, .arw, .orf, .rw2, .pef, .raf).
        Returns `dest_jpeg_path` on success, or None if unreadable.
        """
        try:
            with open(raw_path, 'rb') as f:
                data = f.read()
        except OSError as e:
            logger.error(f"Could not read RAW file {raw_path}: {e}")
            return None

        if len(data) < 16:
            return None

        is_cr3 = (data[4:8] == b'ftyp') and (b'crx' in data[8:24] or b'CRX' in data[8:24])
        preview_candidates = []
        xmp_bytes = None

        if is_cr3:
            exif_dict, xmp_bytes, preview_candidates = _parse_cr3_metadata_and_previews(data)
        else:
            exif_dict = _extract_tiff_raw_exif(raw_path)
            xmp_bytes = _extract_embedded_xmp_bytes(data)

        # Find best embedded JPEG preview (prefer PRVW box or largest embedded JPEG)
        preview_jpeg = _pick_largest_valid_jpeg(preview_candidates)
        if preview_jpeg is None:
            preview_jpeg = _scan_embedded_jpegs(data)

        exif_bytes = None
        if not _is_exif_dict_empty(exif_dict):
            try:
                exif_bytes = _safe_piexif_dump(exif_dict)
            except Exception as e:
                logger.warning(f"Could not serialize RAW EXIF: {e}")

        if preview_jpeg is not None:
            final_jpeg = _inject_exif_and_xmp_into_jpeg(preview_jpeg, exif_bytes, xmp_bytes)
            atomic_write_bytes(dest_jpeg_path, final_jpeg)
            return dest_jpeg_path

        # Fallback for uncompressed TIFF/DNG without embedded JPEG preview
        try:
            with Image.open(raw_path) as img:
                img_to_save, save_kwargs = build_save_kwargs(
                    img, 'JPEG', quality=quality, subsampling=subsampling, exif_bytes=exif_bytes
                )
                atomic_save_pil(img_to_save, dest_jpeg_path, **save_kwargs)
            if xmp_bytes:
                with open(dest_jpeg_path, 'rb') as f:
                    raw_out = f.read()
                atomic_write_bytes(
                    dest_jpeg_path,
                    _inject_exif_and_xmp_into_jpeg(raw_out, None, xmp_bytes),
                )
            return dest_jpeg_path
        except Exception as e:
            logger.error(f"Failed to extract preview from RAW file {raw_path}: {e}")
            return None

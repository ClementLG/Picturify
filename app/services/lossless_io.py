"""
Lossless container-level metadata operations for JPEG, PNG, and WebP,
plus safe atomic file writing and XMP/IPTC synchronization utilities.

These helpers modify or strip metadata segments/chunks directly at the binary
container level without decoding or re-encoding image pixel data, preserving
100% original visual quality and ICC color profiles.
"""

import io
import os
import struct
import tempfile
import xml.etree.ElementTree as ET
import piexif


PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'
PNG_METADATA_CHUNKS = frozenset({
    b'eXIf',
    b'tEXt',
    b'zTXt',
    b'iTXt',
    b'tIME',
    b'dSIG',
})

XMP_HEADER = b'http://ns.adobe.com/xap/1.0/\x00'
XMP_EXT_HEADER = b'http://ns.adobe.com/xmp/extension/\x00'
PHOTOSHOP_IRB_HEADER = b'Photoshop 3.0\x00'

# JPEG markers without a 2-byte length field
_JPEG_STANDALONE_MARKERS = frozenset({0x01, 0xD0, 0xD1, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9})

# Register common XMP namespaces so serialized XML stays clean and standard
_XMP_NAMESPACES = {
    'x': 'adobe:ns:meta/',
    'rdf': 'http://www.w3.org/1999/02/22-rdf-syntax-ns#',
    'xmp': 'http://ns.adobe.com/xap/1.0/',
    'xmpMM': 'http://ns.adobe.com/xap/1.0/mm/',
    'stEvt': 'http://ns.adobe.com/xap/1.0/sType/ResourceEvent#',
    'stRef': 'http://ns.adobe.com/xap/1.0/sType/ResourceRef#',
    'tiff': 'http://ns.adobe.com/tiff/1.0/',
    'exif': 'http://ns.adobe.com/exif/1.0/',
    'exifEX': 'http://cipa.jp/exif/1.0/',
    'aux': 'http://ns.adobe.com/exif/1.0/aux/',
    'dc': 'http://purl.org/dc/elements/1.1/',
    'photoshop': 'http://ns.adobe.com/photoshop/1.0/',
    'crs': 'http://ns.adobe.com/camera-raw-settings/1.0/',
    'Iptc4xmpCore': 'http://iptc.org/std/Iptc4xmpCore/1.0/xmlns/',
}
for _prefix, _uri in _XMP_NAMESPACES.items():
    ET.register_namespace(_prefix, _uri)

# Mapping from EXIF tag names -> XMP local XML names (attributes & elements) to scrub
_EXIF_TO_XMP_LOCAL_NAMES = {
    'Software': frozenset({'CreatorTool', 'Software', 'softwareAgent', 'History'}),
    'Make': frozenset({'Make'}),
    'Model': frozenset({'Model'}),
    'Artist': frozenset({'Artist', 'creator'}),
    'Copyright': frozenset({'Copyright', 'rights'}),
    'ImageDescription': frozenset({'ImageDescription', 'description'}),
    'DateTime': frozenset({'ModifyDate', 'MetadataDate', 'DateTime'}),
    'DateTimeOriginal': frozenset({'DateTimeOriginal', 'CreateDate', 'DateCreated'}),
    'DateTimeDigitized': frozenset({'DateTimeDigitized'}),
    'LensModel': frozenset({'Lens', 'LensModel'}),
    'LensMake': frozenset({'LensMake'}),
    'LensSpecification': frozenset({'LensInfo', 'LensSpecification'}),
    'BodySerialNumber': frozenset({'SerialNumber', 'BodySerialNumber'}),
    'LensSerialNumber': frozenset({'LensSerialNumber'}),
    'CameraOwnerName': frozenset({'OwnerName', 'CameraOwnerName'}),
    'UserComment': frozenset({'UserComment'}),
    'FNumber': frozenset({'FNumber'}),
    'ExposureTime': frozenset({'ExposureTime'}),
    'ISOSpeedRatings': frozenset({'ISOSpeedRatings', 'PhotographicSensitivity'}),
    'PhotographicSensitivity': frozenset({'ISOSpeedRatings', 'PhotographicSensitivity'}),
    'FocalLength': frozenset({'FocalLength'}),
}

# Mapping from EXIF tag names -> IPTC IIM Record 2 dataset numbers to scrub
_EXIF_TO_IPTC_DATASETS = {
    'Software': frozenset({65, 70}),      # OriginatingProgram, ProgramVersion
    'Artist': frozenset({80}),            # By-line
    'Copyright': frozenset({116}),        # Copyright Notice
    'ImageDescription': frozenset({120}), # Caption/Abstract
    'DateTimeOriginal': frozenset({55, 60}),  # DateCreated, TimeCreated
}


def atomic_write_bytes(dest_path, data):
    """Atomically writes raw bytes to dest_path using a same-directory temp file."""
    dest_dir = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(dest_dir, exist_ok=True)
    _, ext = os.path.splitext(dest_path)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='wb', dir=dest_dir, prefix='.tmp_', suffix=ext, delete=False
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, dest_path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def atomic_save_pil(image, dest_path, **save_kwargs):
    """Atomically saves a Pillow Image to dest_path using a same-directory temp file."""
    dest_dir = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(dest_dir, exist_ok=True)
    _, ext = os.path.splitext(dest_path)
    tmp_path = None
    try:
        fd, tmp_path = tempfile.mkstemp(dir=dest_dir, prefix='.tmp_', suffix=ext)
        os.close(fd)
        image.save(tmp_path, **save_kwargs)
        os.replace(tmp_path, dest_path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _parse_jpeg_segments(data):
    """
    Parses a JPEG byte stream into:
      (segments, scan_tail)
    where `segments` is a list of `(marker_byte, payload_bytes)` before the first SOS,
    and `scan_tail` is the verbatim bytes from the first SOS (`\\xFF\\xDA`) to EOF.
    """
    if len(data) < 4 or data[0:2] != b'\xFF\xD8':
        raise ValueError("Not a valid JPEG stream (missing SOI).")

    pos = 2
    n = len(data)
    segments = []

    while pos < n:
        if data[pos] != 0xFF:
            raise ValueError(f"Expected JPEG marker at offset {pos}, got 0x{data[pos]:02X}.")

        marker_start = pos
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            raise ValueError("Truncated JPEG marker.")

        marker = data[pos]
        pos += 1

        if marker == 0xDA:
            return segments, data[marker_start:]

        if marker == 0xD9:
            return segments, data[marker_start:]

        if marker in _JPEG_STANDALONE_MARKERS:
            segments.append((marker, None))
            continue

        if pos + 2 > n:
            raise ValueError(f"Truncated length for JPEG marker 0xFF{marker:02X}.")

        seg_len = struct.unpack('>H', data[pos:pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            raise ValueError(f"Invalid segment length {seg_len} for marker 0xFF{marker:02X}.")

        payload = data[pos + 2:pos + seg_len]
        segments.append((marker, payload))
        pos += seg_len

    raise ValueError("Unexpected end of JPEG before SOS.")


def _is_essential_jpeg_app_segment(marker, payload):
    """Returns True if an APPn/COM segment is needed for accurate image/color rendering."""
    if marker == 0xE0:  # APP0 (JFIF)
        return True
    if marker == 0xE2:  # APP2: keep ONLY ICC color profile chunks (strip MPF thumbnails, FlashPix)
        return payload is not None and payload.startswith(b'ICC_PROFILE\x00')
    if marker == 0xEE:  # APP14: keep Adobe color transform header (critical for CMYK/YCCK)
        return payload is not None and payload.startswith(b'Adobe')
    if (0xE1 <= marker <= 0xEF) or marker == 0xFE:
        return False
    return True


def _serialize_jpeg_segments(segments, scan_tail):
    out = bytearray(b'\xFF\xD8')
    for marker, payload in segments:
        out.append(0xFF)
        out.append(marker)
        if payload is not None:
            seg_len = len(payload) + 2
            if seg_len > 0xFFFF:
                raise ValueError(f"JPEG segment 0xFF{marker:02X} exceeds 65535 bytes ({seg_len}).")
            out.extend(struct.pack('>H', seg_len))
            out.extend(payload)
    out.extend(scan_tail)
    return bytes(out)


def _xml_local_name(tag):
    if '}' in tag:
        return tag.rsplit('}', 1)[1]
    return tag


def _extract_xmp_xml_slice(xmp_body_str):
    """Extracts the <x:xmpmeta>...</x:xmpmeta> or <rdf:RDF>...</rdf:RDF> substring."""
    for tag in ('x:xmpmeta', 'rdf:RDF'):
        start = xmp_body_str.find(f'<{tag}')
        end_marker = f'</{tag}>'
        end = xmp_body_str.rfind(end_marker)
        if start != -1 and end != -1 and end > start:
            return xmp_body_str[start:end + len(end_marker)]
    return xmp_body_str.strip()


def clean_xmp_payload_for_tags(xmp_payload, tag_names):
    """
    Removes XMP attributes and elements corresponding to `tag_names` (e.g. 'Software'
    removes xmp:CreatorTool, tiff:Software, stEvt:softwareAgent, xmpMM:History;
    'GPSInfo' removes all GPS* XMP tags).
    Returns updated APP1 XMP payload bytes (with XMP_HEADER), or None if XMP should be dropped.
    """
    if not xmp_payload or not xmp_payload.startswith(XMP_HEADER) or not tag_names:
        return xmp_payload

    target_locals = set()
    scrub_gps = False
    for tag in tag_names:
        if tag in ('GPSInfo', 'gps_lat', 'gps_lon') or tag.startswith('GPS'):
            scrub_gps = True
        mapped = _EXIF_TO_XMP_LOCAL_NAMES.get(tag)
        if mapped:
            target_locals.update(mapped)
        else:
            target_locals.add(tag)

    xml_text = xmp_payload[len(XMP_HEADER):].decode('utf-8', errors='replace')
    if '<!DOCTYPE' in xml_text.upper() or '<!ENTITY' in xml_text.upper():
        return None

    xml_slice = _extract_xmp_xml_slice(xml_text)
    try:
        root = ET.fromstring(xml_slice)
    except ET.ParseError:
        return xmp_payload

    changed = False

    def should_remove(local_name):
        if local_name in target_locals:
            return True
        if scrub_gps and local_name.startswith('GPS'):
            return True
        return False

    # Iterative traversal with depth & node bounds (immune to RecursionError on deeply nested XML)
    stack = [(root, 0)]
    visited = 0
    max_nodes = 10_000
    max_depth = 64
    while stack:
        elem, depth = stack.pop()
        visited += 1
        if visited > max_nodes or depth > max_depth:
            # Crafted/abusive XMP packet: safest action is to drop it rather than leak stale tags
            return None

        for attr_key in list(elem.attrib.keys()):
            if should_remove(_xml_local_name(attr_key)):
                del elem.attrib[attr_key]
                changed = True

        for child in list(elem):
            if should_remove(_xml_local_name(child.tag)):
                elem.remove(child)
                changed = True
            else:
                stack.append((child, depth + 1))

    if not changed:
        return xmp_payload

    try:
        serialized = ET.tostring(root, encoding='unicode')
    except RecursionError:
        return None
    packet = (
        '<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>\n'
        f'{serialized}\n'
        '<?xpacket end="w"?>'
    )
    new_payload = XMP_HEADER + packet.encode('utf-8')
    if len(new_payload) + 2 > 0xFFFF:
        return None
    return new_payload


def _clean_iptc_iim_block(iim_bytes, datasets_to_remove):
    """Strips specified Record 2 datasets from an IPTC IIM byte stream."""
    pos = 0
    n = len(iim_bytes)
    out = bytearray()
    changed = False

    while pos + 5 <= n:
        if iim_bytes[pos] != 0x1C:
            # Unrecognized trailing/malformed bytes; preserve as-is
            out.extend(iim_bytes[pos:])
            break

        record = iim_bytes[pos + 1]
        dataset = iim_bytes[pos + 2]
        size_field = struct.unpack('>H', iim_bytes[pos + 3:pos + 5])[0]
        header_len = 5

        if size_field & 0x8000:
            # Extended dataset tag (size_field low 15 bits = byte count of length)
            ext_len_bytes = size_field & 0x7FFF
            if pos + 5 + ext_len_bytes > n:
                out.extend(iim_bytes[pos:])
                break
            data_len = int.from_bytes(iim_bytes[pos + 5:pos + 5 + ext_len_bytes], 'big')
            header_len = 5 + ext_len_bytes
        else:
            data_len = size_field

        end = pos + header_len + data_len
        if end > n:
            out.extend(iim_bytes[pos:])
            break

        if record == 2 and dataset in datasets_to_remove:
            changed = True
        else:
            out.extend(iim_bytes[pos:end])
        pos = end

    return bytes(out), changed


def clean_iptc_payload_for_tags(app13_payload, tag_names):
    """
    Removes matching IPTC IIM Record 2 datasets inside a Photoshop APP13 segment
    (e.g. OriginatingProgram / ProgramVersion when 'Software' is deleted).
    """
    if not app13_payload or not app13_payload.startswith(PHOTOSHOP_IRB_HEADER) or not tag_names:
        return app13_payload

    datasets = set()
    for tag in tag_names:
        mapped = _EXIF_TO_IPTC_DATASETS.get(tag)
        if mapped:
            datasets.update(mapped)

    if not datasets:
        return app13_payload

    pos = len(PHOTOSHOP_IRB_HEADER)
    n = len(app13_payload)
    out = bytearray(PHOTOSHOP_IRB_HEADER)
    changed = False

    while pos + 12 <= n:
        sig = app13_payload[pos:pos + 4]
        if sig != b'8BIM':
            return app13_payload

        res_id = struct.unpack('>H', app13_payload[pos + 4:pos + 6])[0]
        name_len = app13_payload[pos + 6]
        # Pascal string padded to even total length (1 + name_len)
        padded_name_len = (1 + name_len + 1) & ~1
        size_offset = pos + 6 + padded_name_len
        if size_offset + 4 > n:
            return app13_payload

        res_size = struct.unpack('>I', app13_payload[size_offset:size_offset + 4])[0]
        data_start = size_offset + 4
        data_end = data_start + res_size
        if data_end > n:
            return app13_payload

        next_pos = data_end + (res_size & 1)  # padded to even byte boundary
        res_data = app13_payload[data_start:data_end]

        if res_id == 0x0404:  # IPTC-NAA record
            cleaned_iim, iim_changed = _clean_iptc_iim_block(res_data, datasets)
            if iim_changed:
                changed = True
                if cleaned_iim:
                    out.extend(app13_payload[pos:size_offset])
                    out.extend(struct.pack('>I', len(cleaned_iim)))
                    out.extend(cleaned_iim)
                    if len(cleaned_iim) & 1:
                        out.append(0)
            else:
                out.extend(app13_payload[pos:next_pos])
        else:
            out.extend(app13_payload[pos:next_pos])

        pos = next_pos

    if not changed:
        return app13_payload
    if len(out) <= len(PHOTOSHOP_IRB_HEADER):
        return None
    return bytes(out)


def inspect_jpeg_extra_metadata(source_path):
    """
    Inspects non-EXIF metadata segments (XMP, IPTC) present in a JPEG file.
    Returns a dict with human-readable summaries (e.g. {'XMP': '...', 'IPTC': '...'}).
    """
    extra = {}
    try:
        with open(source_path, 'rb') as f:
            raw = f.read()
        if not raw.startswith(b'\xFF\xD8'):
            return extra
        segments, _ = _parse_jpeg_segments(raw)
    except Exception:
        return extra

    xmp_bytes = 0
    xmp_tool = None
    iptc_bytes = 0

    for marker, payload in segments:
        if payload is None:
            continue
        if marker == 0xE1 and payload.startswith(XMP_HEADER):
            xmp_bytes += len(payload)
            try:
                xml_slice = _extract_xmp_xml_slice(
                    payload[len(XMP_HEADER):].decode('utf-8', errors='replace')
                )
                if '<!DOCTYPE' not in xml_slice.upper() and '<!ENTITY' not in xml_slice.upper():
                    root = ET.fromstring(xml_slice)
                    for elem in root.iter():
                        for k, v in elem.attrib.items():
                            if _xml_local_name(k) == 'CreatorTool' and v.strip():
                                xmp_tool = v.strip()
                                break
                        if xmp_tool:
                            break
                        if _xml_local_name(elem.tag) == 'CreatorTool' and elem.text and elem.text.strip():
                            xmp_tool = elem.text.strip()
                            break
            except Exception:
                pass
        elif marker == 0xE1 and payload.startswith(XMP_EXT_HEADER):
            xmp_bytes += len(payload)
        elif marker == 0xED:  # APP13 IPTC / Photoshop IRB
            iptc_bytes += len(payload)

    if xmp_bytes > 0:
        kb = xmp_bytes / 1024.0
        if xmp_tool:
            extra['XMP'] = f"Adobe XMP ({xmp_tool}, {kb:.1f} KB)"
        else:
            extra['XMP'] = f"XMP metadata packet ({kb:.1f} KB)"

    if iptc_bytes > 0:
        extra['IPTC'] = f"IPTC / Photoshop metadata ({iptc_bytes / 1024.0:.1f} KB)"

    return extra


_IPTC_DATASET_LABELS = {
    5: 'ObjectName',
    25: 'Keywords',
    55: 'DateCreated',
    60: 'TimeCreated',
    65: 'OriginatingProgram',
    70: 'ProgramVersion',
    80: 'By-line',
    85: 'By-lineTitle',
    90: 'City',
    92: 'Sublocation',
    95: 'Province/State',
    100: 'CountryCode',
    101: 'Country',
    105: 'Headline',
    110: 'Credit',
    115: 'Source',
    116: 'CopyrightNotice',
    120: 'Caption',
}

_XMP_INTERESTING_FIELDS = (
    'CreatorTool', 'Software', 'RawFileName', 'Rating', 'Label',
    'CreateDate', 'ModifyDate', 'DateCreated', 'MetadataDate',
    'Make', 'Model', 'Lens', 'LensModel', 'SerialNumber', 'OwnerName',
    'City', 'State', 'Country', 'Credit', 'Source', 'Headline',
)


def _parse_iptc_iim_dict(iim_bytes):
    """Parses IPTC IIM Record 2 datasets into a readable dictionary."""
    result = {}
    pos = 0
    n = len(iim_bytes)
    while pos + 5 <= n:
        if iim_bytes[pos] != 0x1C:
            break
        record = iim_bytes[pos + 1]
        dataset = iim_bytes[pos + 2]
        size_field = struct.unpack('>H', iim_bytes[pos + 3:pos + 5])[0]
        header_len = 5
        if size_field & 0x8000:
            ext_len_bytes = size_field & 0x7FFF
            if pos + 5 + ext_len_bytes > n:
                break
            data_len = int.from_bytes(iim_bytes[pos + 5:pos + 5 + ext_len_bytes], 'big')
            header_len = 5 + ext_len_bytes
        else:
            data_len = size_field
        end = pos + header_len + data_len
        if end > n:
            break

        if record == 2 and dataset in _IPTC_DATASET_LABELS:
            label = _IPTC_DATASET_LABELS[dataset]
            raw_val = iim_bytes[pos + header_len:end]
            try:
                val = raw_val.decode('utf-8').strip('\x00 ')
            except UnicodeDecodeError:
                val = raw_val.decode('latin-1', errors='replace').strip('\x00 ')
            if val:
                if label == 'Keywords':
                    result.setdefault('Keywords', []).append(val)
                else:
                    result[label] = val
        pos = end
    return result


def _parse_app13_iptc(app13_payload):
    if not app13_payload or not app13_payload.startswith(PHOTOSHOP_IRB_HEADER):
        return {}
    pos = len(PHOTOSHOP_IRB_HEADER)
    n = len(app13_payload)
    while pos + 12 <= n:
        if app13_payload[pos:pos + 4] != b'8BIM':
            break
        res_id = struct.unpack('>H', app13_payload[pos + 4:pos + 6])[0]
        name_len = app13_payload[pos + 6]
        padded_name_len = (1 + name_len + 1) & ~1
        size_offset = pos + 6 + padded_name_len
        if size_offset + 4 > n:
            break
        res_size = struct.unpack('>I', app13_payload[size_offset:size_offset + 4])[0]
        data_start = size_offset + 4
        data_end = data_start + res_size
        if data_end > n:
            break
        if res_id == 0x0404:
            return _parse_iptc_iim_dict(app13_payload[data_start:data_end])
        pos = data_end + (res_size & 1)
    return {}


def _parse_xmp_xml_details(xml_text):
    """Extracts structured fields from an XMP XML packet safely."""
    details = {}
    if not xml_text or '<!DOCTYPE' in xml_text.upper() or '<!ENTITY' in xml_text.upper():
        return details

    xml_slice = _extract_xmp_xml_slice(xml_text)
    try:
        root = ET.fromstring(xml_slice)
    except ET.ParseError:
        return details

    crs_ns = 'http://ns.adobe.com/camera-raw-settings/1.0/'
    crs_count = 0
    history_count = 0
    node_count = 0

    for elem in root.iter():
        node_count += 1
        if node_count > 5000:
            break
        local = _xml_local_name(elem.tag)

        # Count Lightroom/Camera Raw develop settings
        for attr_k, attr_v in elem.attrib.items():
            a_local = _xml_local_name(attr_k)
            if crs_ns in attr_k:
                crs_count += 1
            if a_local in _XMP_INTERESTING_FIELDS and attr_v and attr_v.strip():
                details.setdefault(a_local, attr_v.strip())

        if crs_ns in elem.tag:
            crs_count += 1

        if local == 'History':
            history_count += sum(1 for child in elem.iter() if _xml_local_name(child.tag) == 'li')
        elif local in ('creator', 'rights', 'description', 'subject'):
            items = [
                child.text.strip()
                for child in elem.iter()
                if _xml_local_name(child.tag) == 'li' and child.text and child.text.strip()
            ]
            if items:
                key_map = {
                    'creator': 'Creator',
                    'rights': 'Rights',
                    'description': 'Description',
                    'subject': 'Keywords',
                }
                details[key_map[local]] = items[:30] if local == 'subject' else ', '.join(items[:10])
        elif local in _XMP_INTERESTING_FIELDS and elem.text and elem.text.strip():
            details.setdefault(local, elem.text.strip())

    if history_count > 0:
        details['EditHistoryEntries'] = history_count
    if crs_count > 0:
        details['CameraRawSettings'] = f"{crs_count} develop tag(s)"

    return details


def _read_webp_xmp_chunk(source_path):
    """Reads the XMP chunk directly from a WebP RIFF container without loading pixel data."""
    try:
        file_size = os.path.getsize(source_path)
        with open(source_path, 'rb') as f:
            header = f.read(12)
            if len(header) < 12 or header[0:4] != b'RIFF' or header[8:12] != b'WEBP':
                return None
            for _ in range(512):
                ch = f.read(8)
                if len(ch) < 8:
                    break
                fourcc = ch[0:4]
                size = struct.unpack('<I', ch[4:8])[0]
                if fourcc == b'XMP ' and 0 < size <= 256 * 1024:
                    return f.read(size)
                skip = size + (size & 1)
                if f.tell() + skip > file_size:
                    break
                f.seek(skip, os.SEEK_CUR)
    except OSError:
        return None
    return None


def _read_png_xmp_chunk(source_path):
    """Reads an Adobe XMP iTXt chunk directly from a PNG without loading IDAT pixels."""
    try:
        file_size = os.path.getsize(source_path)
        with open(source_path, 'rb') as f:
            sig = f.read(8)
            if sig != PNG_SIGNATURE:
                return None
            for _ in range(2048):
                ch = f.read(8)
                if len(ch) < 8:
                    break
                length = struct.unpack('>I', ch[0:4])[0]
                ctype = ch[4:8]
                if f.tell() + length + 4 > file_size:
                    break
                if ctype == b'iTXt' and 0 < length <= 256 * 1024:
                    payload = f.read(length)
                    f.seek(4, os.SEEK_CUR)  # skip CRC
                    if payload.startswith(b'XML:com.adobe.xmp\x00'):
                        return payload
                else:
                    f.seek(length + 4, os.SEEK_CUR)
                if ctype == b'IEND':
                    break
    except OSError:
        return None
    return None


def extract_detailed_xmp_iptc(source_path):
    """
    Returns detailed structured XMP and IPTC metadata dictionaries plus raw byte sizes.
    Reads container chunks directly so large JPEG/PNG/WebP/TIFF/AVIF files never allocate
    excessive RAM and XMP chunks placed after image data are always detected.
    """
    result = {'xmp': {}, 'iptc': {}, 'xmp_bytes': 0, 'iptc_bytes': 0}
    try:
        with open(source_path, 'rb') as f:
            head = f.read(12)
    except OSError:
        return result

    if head.startswith(b'\xFF\xD8'):
        try:
            with open(source_path, 'rb') as f:
                raw = f.read(4 * 1024 * 1024)
            segments, _ = _parse_jpeg_segments(raw)
        except (OSError, ValueError):
            return result

        for marker, payload in segments:
            if payload is None:
                continue
            if marker == 0xE1 and payload.startswith(XMP_HEADER):
                result['xmp_bytes'] += len(payload)
                xml_text = payload[len(XMP_HEADER):].decode('utf-8', errors='replace')
                result['xmp'].update(_parse_xmp_xml_details(xml_text))
            elif marker == 0xE1 and payload.startswith(XMP_EXT_HEADER):
                result['xmp_bytes'] += len(payload)
            elif marker == 0xED:
                result['iptc_bytes'] += len(payload)
                result['iptc'].update(_parse_app13_iptc(payload))
        return result

    # Container-aware XMP scan for PNG and WebP (handles XMP placed after IDAT/VP8 pixels)
    raw_xmp_bytes = None
    if head.startswith(PNG_SIGNATURE):
        raw_xmp_bytes = _read_png_xmp_chunk(source_path)
    elif len(head) >= 12 and head[0:4] == b'RIFF' and head[8:12] == b'WEBP':
        raw_xmp_bytes = _read_webp_xmp_chunk(source_path)

    if raw_xmp_bytes:
        xmp_start = raw_xmp_bytes.find(b'<x:xmpmeta')
        xmp_end = raw_xmp_bytes.find(b'</x:xmpmeta>', xmp_start) if xmp_start != -1 else -1
        if xmp_start != -1 and xmp_end != -1:
            xml_bytes = raw_xmp_bytes[xmp_start:xmp_end + len(b'</x:xmpmeta>')]
            result['xmp_bytes'] = len(xml_bytes)
            result['xmp'].update(_parse_xmp_xml_details(xml_bytes.decode('utf-8', errors='replace')))
            return result

    # Generic fallback for TIFF/AVIF/HEIF (check header and tail slices)
    try:
        file_size = os.path.getsize(source_path)
        with open(source_path, 'rb') as f:
            slices = [f.read(512 * 1024)]
            if file_size > 512 * 1024:
                f.seek(max(0, file_size - 256 * 1024))
                slices.append(f.read(256 * 1024))
        for raw in slices:
            xmp_start = raw.find(b'<x:xmpmeta')
            if xmp_start != -1:
                xmp_end = raw.find(b'</x:xmpmeta>', xmp_start)
                if xmp_end != -1 and (xmp_end - xmp_start) < 65_536:
                    xml_bytes = raw[xmp_start:xmp_end + len(b'</x:xmpmeta>')]
                    result['xmp_bytes'] = len(xml_bytes)
                    result['xmp'].update(_parse_xmp_xml_details(xml_bytes.decode('utf-8', errors='replace')))
                    break
    except OSError:
        pass

    return result


def strip_jpeg_metadata_lossless(source_path, dest_path):
    """
    Losslessly removes EXIF, XMP, IPTC, comments, and hidden MPF thumbnails from a JPEG
    while preserving JFIF, ICC color profiles, Adobe color transform, and exact scan data.
    """
    with open(source_path, 'rb') as f:
        raw = f.read()

    segments, scan_tail = _parse_jpeg_segments(raw)
    kept = [
        (marker, payload)
        for marker, payload in segments
        if _is_essential_jpeg_app_segment(marker, payload)
    ]
    cleaned = _serialize_jpeg_segments(kept, scan_tail)
    atomic_write_bytes(dest_path, cleaned)
    return dest_path


def replace_jpeg_exif_lossless(
    source_path,
    exif_bytes,
    dest_path,
    strip_extra_metadata=False,
    scrub_tags=None,
    drop_xmp=False,
    drop_iptc=False,
):
    """
    Losslessly replaces or inserts an APP1 EXIF segment in a JPEG without touching pixel data.
    Preserves JFIF (APP0), ICC color profiles (APP2), and Adobe transform (APP14).
    - If strip_extra_metadata=True: removes XMP, IPTC, COM, and non-ICC APP segments.
    - If scrub_tags is provided: removes corresponding fields inside XMP and IPTC so
      Windows/macOS/Lightroom do not display stale ghost metadata.
    - If drop_xmp / drop_iptc is True: removes the entire XMP / IPTC segment.
    """
    with open(source_path, 'rb') as f:
        raw = f.read()

    segments, scan_tail = _parse_jpeg_segments(raw)

    filtered = []
    for marker, payload in segments:
        # Always drop old EXIF APP1 segments
        if marker == 0xE1 and payload is not None and payload.startswith(b'Exif\x00\x00'):
            continue

        if strip_extra_metadata and not _is_essential_jpeg_app_segment(marker, payload):
            continue

        # Handle XMP APP1 segments
        if marker == 0xE1 and payload is not None and (
            payload.startswith(XMP_HEADER) or payload.startswith(XMP_EXT_HEADER)
        ):
            if drop_xmp:
                continue
            if scrub_tags and payload.startswith(XMP_HEADER):
                payload = clean_xmp_payload_for_tags(payload, scrub_tags)
                if payload is None:
                    continue

        # Handle IPTC / Photoshop APP13 segments
        if marker == 0xED and payload is not None:
            if drop_iptc:
                continue
            if scrub_tags:
                payload = clean_iptc_payload_for_tags(payload, scrub_tags)
                if payload is None:
                    continue

        filtered.append((marker, payload))

    if exif_bytes:
        if not exif_bytes.startswith(b'Exif\x00\x00'):
            exif_bytes = b'Exif\x00\x00' + exif_bytes
        if len(exif_bytes) + 2 > 0xFFFF:
            raise ValueError("EXIF payload exceeds JPEG 64KB APP1 segment limit.")
        # Place APP1 EXIF right after APP0 (JFIF spec compliance) or at the very beginning
        insert_idx = 0
        while insert_idx < len(filtered) and filtered[insert_idx][0] == 0xE0:
            insert_idx += 1
        filtered.insert(insert_idx, (0xE1, exif_bytes))

    updated = _serialize_jpeg_segments(filtered, scan_tail)
    atomic_write_bytes(dest_path, updated)
    return dest_path


def strip_png_metadata_lossless(source_path, dest_path):
    """
    Losslessly strips eXIf, tEXt, zTXt, iTXt, tIME, and dSIG chunks from a PNG
    without re-compressing IDAT streams. Preserves transparency, 16-bit depth,
    animation chunks (APNG), and ICC/color profile chunks (iCCP, sRGB, gAMA, cHRM, cICP).
    """
    with open(source_path, 'rb') as f:
        raw = f.read()

    if len(raw) < 8 or raw[:8] != PNG_SIGNATURE:
        raise ValueError("Not a valid PNG stream.")

    pos = 8
    n = len(raw)
    out = bytearray(PNG_SIGNATURE)
    saw_iend = False

    while pos + 12 <= n:
        length = struct.unpack('>I', raw[pos:pos + 4])[0]
        chunk_type = raw[pos + 4:pos + 8]
        chunk_end = pos + 12 + length
        if chunk_end > n:
            raise ValueError(f"Truncated PNG chunk {chunk_type!r} at offset {pos}.")

        if chunk_type not in PNG_METADATA_CHUNKS:
            out.extend(raw[pos:chunk_end])

        pos = chunk_end
        if chunk_type == b'IEND':
            saw_iend = True
            break

    if not saw_iend:
        raise ValueError("PNG missing IEND chunk.")

    atomic_write_bytes(dest_path, bytes(out))
    return dest_path


def _strip_webp_chunks_bytes(raw, drop_exif=False, drop_xmp=False):
    """
    Losslessly strips EXIF and/or XMP chunks from a WebP RIFF stream and updates
    VP8X header flags + RIFF size without decoding or re-encoding image frames.
    """
    if len(raw) < 12 or raw[0:4] != b'RIFF' or raw[8:12] != b'WEBP':
        raise ValueError("Not a valid WebP RIFF stream.")

    chunks = []
    pos = 12
    n = len(raw)
    chunk_count = 0
    while pos + 8 <= n:
        chunk_count += 1
        if chunk_count > 512:
            raise ValueError("WebP container exceeds maximum allowed chunk count.")
        fourcc = raw[pos:pos + 4]
        size = struct.unpack('<I', raw[pos + 4:pos + 8])[0]
        data_start = pos + 8
        data_end = data_start + size
        if data_end > n:
            raise ValueError(f"Truncated WebP chunk {fourcc!r}.")
        payload = raw[data_start:data_end]
        pos = data_end + (size & 1)

        if drop_exif and fourcc == b'EXIF':
            continue
        if drop_xmp and fourcc == b'XMP ':
            continue
        chunks.append((fourcc, payload))

    has_exif = any(c == b'EXIF' for c, _ in chunks)
    has_xmp = any(c == b'XMP ' for c, _ in chunks)

    # Update VP8X feature flags if present (bit 3 = EXIF 0x08, bit 2 = XMP 0x04)
    updated_chunks = []
    for fourcc, payload in chunks:
        if fourcc == b'VP8X' and len(payload) == 10:
            flags = payload[0]
            if not has_exif:
                flags &= ~0x08
            if not has_xmp:
                flags &= ~0x04
            payload = bytes([flags]) + payload[1:]
        updated_chunks.append((fourcc, payload))

    body = bytearray(b'WEBP')
    for fourcc, payload in updated_chunks:
        body.extend(fourcc)
        body.extend(struct.pack('<I', len(payload)))
        body.extend(payload)
        if len(payload) & 1:
            body.append(0)

    out = b'RIFF' + struct.pack('<I', len(body)) + bytes(body)
    return out


def strip_webp_exif_lossless(source_path, dest_path, strip_xmp=True):
    """Losslessly strips EXIF (and optionally XMP) chunks from a WebP container."""
    with open(source_path, 'rb') as f:
        raw = f.read()

    cleaned = _strip_webp_chunks_bytes(raw, drop_exif=True, drop_xmp=strip_xmp)
    atomic_write_bytes(dest_path, cleaned)
    return dest_path


def replace_webp_exif_lossless(source_path, exif_bytes, dest_path, drop_xmp=False):
    """Losslessly inserts or replaces EXIF chunk in a WebP container (and optionally drops XMP)."""
    with open(source_path, 'rb') as f:
        raw = f.read()

    if drop_xmp:
        raw = _strip_webp_chunks_bytes(raw, drop_exif=False, drop_xmp=True)

    if exif_bytes:
        out_buf = io.BytesIO()
        piexif.insert(exif_bytes, raw, out_buf)
        result_bytes = out_buf.getvalue()
    else:
        result_bytes = _strip_webp_chunks_bytes(raw, drop_exif=True, drop_xmp=drop_xmp)

    atomic_write_bytes(dest_path, result_bytes)
    return dest_path


def strip_png_xmp_lossless(source_path, dest_path):
    """Losslessly removes only XMP iTXt chunks from a PNG while preserving EXIF, alpha, and ICC."""
    with open(source_path, 'rb') as f:
        raw = f.read()

    if len(raw) < 8 or raw[:8] != PNG_SIGNATURE:
        raise ValueError("Not a valid PNG stream.")

    pos = 8
    n = len(raw)
    out = bytearray(PNG_SIGNATURE)
    saw_iend = False

    while pos + 12 <= n:
        length = struct.unpack('>I', raw[pos:pos + 4])[0]
        chunk_type = raw[pos + 4:pos + 8]
        chunk_end = pos + 12 + length
        if chunk_end > n:
            raise ValueError(f"Truncated PNG chunk {chunk_type!r} at offset {pos}.")

        is_xmp = (
            chunk_type == b'iTXt'
            and raw[pos + 8:pos + 8 + min(length, 18)] == b'XML:com.adobe.xmp\x00'
        )
        if not is_xmp:
            out.extend(raw[pos:chunk_end])

        pos = chunk_end
        if chunk_type == b'IEND':
            saw_iend = True
            break

    if not saw_iend:
        raise ValueError("PNG missing IEND chunk.")

    atomic_write_bytes(dest_path, bytes(out))
    return dest_path

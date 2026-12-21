"""
Visual Privacy Audit engine for Picturify.

Evaluates EXIF, XMP, IPTC, GPS, and embedded thumbnails to compute a clear
0-100 privacy score (100 = completely clean) and actionable risk findings.
"""


class PrivacyAudit:
    @staticmethod
    def analyze(exif_data, extra_metadata=None, lat=None, lon=None):
        exif_data = exif_data or {}
        extra = extra_metadata or {'xmp': {}, 'iptc': {}, 'xmp_bytes': 0, 'iptc_bytes': 0}
        xmp = extra.get('xmp') or {}
        iptc = extra.get('iptc') or {}

        score = 100
        findings = []
        sensitive_tags = []

        # 1. Exact GPS coordinates (High Risk)
        if (lat is not None and lon is not None) or 'GPSInfo' in exif_data:
            score -= 35
            loc_str = f" ({lat:.4f}, {lon:.4f})" if (lat is not None and lon is not None) else ""
            findings.append({
                'severity': 'high',
                'color': 'is-danger',
                'icon': 'fa-map-marker-alt',
                'title': 'GPS Location Embedded',
                'detail': f'Reveals capture coordinates{loc_str}. Fuzz or remove before sharing.',
                'tags': ['GPSInfo'],
            })
            sensitive_tags.append('GPSInfo')

        # 2. Unique hardware serial numbers & owner name (High Risk)
        serial_keys = [
            k for k in ('BodySerialNumber', 'LensSerialNumber', 'CameraOwnerName', 'HostComputer')
            if k in exif_data
        ]
        if serial_keys or 'SerialNumber' in xmp or 'OwnerName' in xmp:
            score -= 20
            labels = list(serial_keys)
            if 'SerialNumber' in xmp and 'BodySerialNumber' not in labels:
                labels.append('XMP:SerialNumber')
            findings.append({
                'severity': 'high',
                'color': 'is-danger',
                'icon': 'fa-fingerprint',
                'title': 'Device Identifiers / Serial Numbers',
                'detail': f"Uniquely identifies your hardware: {', '.join(labels)}.",
                'tags': serial_keys + (['XMP'] if ('SerialNumber' in xmp or 'OwnerName' in xmp) else []),
            })
            sensitive_tags.extend(serial_keys)

        # 3. Adobe XMP / Lightroom history & RAW filename (Medium Risk)
        if 'XMP' in exif_data or extra.get('xmp_bytes', 0) > 0:
            score -= 15
            clues = []
            if 'CreatorTool' in xmp:
                clues.append(f"Tool: {xmp['CreatorTool']}")
            if 'RawFileName' in xmp:
                clues.append(f"RAW: {xmp['RawFileName']}")
            if 'EditHistoryEntries' in xmp:
                clues.append(f"{xmp['EditHistoryEntries']} edit history step(s)")
            if 'CameraRawSettings' in xmp:
                clues.append(xmp['CameraRawSettings'])
            detail = ' ; '.join(clues) if clues else f"Embedded XMP metadata ({extra.get('xmp_bytes', 0) / 1024:.1f} KB)."
            findings.append({
                'severity': 'medium',
                'color': 'is-warning',
                'icon': 'fa-code',
                'title': 'Hidden Adobe XMP Metadata',
                'detail': detail,
                'tags': ['XMP'],
            })
            sensitive_tags.append('XMP')

        # 4. Embedded EXIF Thumbnail (Medium Risk)
        if 'Thumbnail' in exif_data:
            score -= 10
            findings.append({
                'severity': 'medium',
                'color': 'is-warning',
                'icon': 'fa-image',
                'title': 'Embedded EXIF Thumbnail',
                'detail': f"{exif_data['Thumbnail']} — can leak an uncropped or original preview.",
                'tags': ['Thumbnail'],
            })
            sensitive_tags.append('Thumbnail')

        # 5. IPTC metadata (Medium Risk)
        if 'IPTC' in exif_data or extra.get('iptc_bytes', 0) > 0:
            score -= 10
            iptc_keys = ', '.join(list(iptc.keys())[:5]) if iptc else 'Photoshop/IPTC record'
            findings.append({
                'severity': 'medium',
                'color': 'is-warning',
                'icon': 'fa-tags',
                'title': 'IPTC Metadata Present',
                'detail': f"Contains {iptc_keys}.",
                'tags': ['IPTC'],
            })
            sensitive_tags.append('IPTC')

        # 6. Capture Timestamps (Medium/Low Risk)
        date_keys = [k for k in ('DateTimeOriginal', 'DateTimeDigitized', 'DateTime') if k in exif_data]
        if date_keys:
            score -= 8
            findings.append({
                'severity': 'low',
                'color': 'is-info',
                'icon': 'fa-clock',
                'title': 'Exact Capture Timestamps',
                'detail': f"Records date/time ({exif_data[date_keys[0]]}).",
                'tags': date_keys,
            })

        # 7. Camera & Lens Fingerprint (Low Risk)
        gear_keys = [k for k in ('Make', 'Model', 'LensModel', 'LensMake') if k in exif_data]
        if gear_keys:
            score -= 5
            gear_summary = ' '.join(str(exif_data[k]) for k in gear_keys[:3])
            findings.append({
                'severity': 'low',
                'color': 'is-info',
                'icon': 'fa-camera',
                'title': 'Camera & Lens Info',
                'detail': gear_summary,
                'tags': gear_keys,
            })

        # 8. Software / Author attribution (Low Risk)
        attr_keys = [k for k in ('Software', 'Artist', 'Copyright', 'UserComment') if k in exif_data]
        if attr_keys:
            score -= 4
            findings.append({
                'severity': 'low',
                'color': 'is-info',
                'icon': 'fa-user-tag',
                'title': 'Author & Software Tags',
                'detail': ', '.join(f"{k}: {str(exif_data[k])[:40]}" for k in attr_keys[:3]),
                'tags': attr_keys,
            })

        score = max(0, min(100, score))

        if not findings:
            level, label, color = 'clean', 'Clean — No Metadata Leaks', 'is-success'
        elif score >= 80:
            level, label, color = 'low', 'Low Exposure', 'is-info'
        elif score >= 50:
            level, label, color = 'medium', 'Moderate Exposure', 'is-warning'
        else:
            level, label, color = 'high', 'High Privacy Exposure', 'is-danger'

        # Deduplicate sensitive tags preserving order
        dedup_sensitive = list(dict.fromkeys(sensitive_tags))

        return {
            'score': score,
            'level': level,
            'label': label,
            'color': color,
            'findings': findings,
            'sensitive_tags': dedup_sensitive,
        }

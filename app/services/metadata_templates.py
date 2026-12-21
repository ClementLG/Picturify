import re


_VALID_TAG_RE = re.compile(r'^[A-Za-z0-9_]{1,64}$')


class MetadataTemplates:
    """
    Defines built-in templates, tag groups for custom template building,
    and validation helpers for user-supplied custom templates (JSON import/export).
    """

    TAG_GROUPS = {
        'Camera & Lens': [
            'Make', 'Model', 'LensMake', 'LensModel', 'LensSpecification',
        ],
        'Shooting Settings': [
            'ISOSpeedRatings', 'PhotographicSensitivity', 'FNumber', 'ExposureTime',
            'FocalLength', 'FocalLengthIn35mmFilm', 'ExposureBiasValue',
            'WhiteBalance', 'Flash', 'MeteringMode', 'ExposureProgram',
        ],
        'Dates & Time': [
            'DateTimeOriginal', 'DateTimeDigitized', 'DateTime',
        ],
        'Author & Copyright': [
            'Artist', 'Copyright', 'ImageDescription', 'UserComment',
        ],
        'Color & Orientation': [
            'Orientation', 'ColorSpace',
        ],
        'Software': [
            'Software',
        ],
        'GPS Location': [
            'GPSVersionID', 'GPSLatitudeRef', 'GPSLatitude', 'GPSLongitudeRef',
            'GPSLongitude', 'GPSAltitudeRef', 'GPSAltitude', 'GPSTimeStamp',
            'GPSDateStamp', 'GPSImgDirectionRef', 'GPSImgDirection',
        ],
    }

    TEMPLATES = {
        'flickr': [
            'Make', 'Model', 'LensModel', 'LensMake', 'LensSpecification',
            'ISOSpeedRatings', 'PhotographicSensitivity', 'ISO',
            'FNumber', 'ExposureTime', 'FocalLength', 'FocalLengthIn35mmFilm',
            'ExposureBiasValue', 'WhiteBalance', 'Flash', 'MeteringMode', 'ExposureProgram',
            'DateTimeOriginal', 'DateTimeDigitized', 'DateTime',
            'GPSVersionID', 'GPSLatitudeRef', 'GPSLatitude', 'GPSLongitudeRef', 'GPSLongitude',
            'GPSAltitudeRef', 'GPSAltitude', 'GPSTimeStamp', 'GPSSatellites', 'GPSStatus',
            'GPSMeasureMode', 'GPSDOP', 'GPSSpeedRef', 'GPSSpeed', 'GPSTrackRef', 'GPSTrack',
            'GPSImgDirectionRef', 'GPSImgDirection', 'GPSMapDatum', 'GPSDestLatitudeRef',
            'GPSDestLatitude', 'GPSDestLongitudeRef', 'GPSDestLongitude', 'GPSDestBearingRef',
            'GPSDestBearing', 'GPSDestDistanceRef', 'GPSDestDistance', 'GPSProcessingMethod',
            'GPSAreaInformation', 'GPSDateStamp', 'GPSDifferential',
            'Orientation', 'ColorSpace',
            'Software', 'ImageDescription', 'Artist', 'Copyright',
        ],
        'photography': [
            'Make', 'Model', 'LensModel', 'LensMake', 'LensSpecification',
            'ISOSpeedRatings', 'PhotographicSensitivity', 'ISO',
            'FNumber', 'ExposureTime', 'FocalLength', 'FocalLengthIn35mmFilm',
            'ExposureBiasValue', 'WhiteBalance', 'Flash', 'MeteringMode', 'ExposureProgram',
            'DateTimeOriginal', 'DateTimeDigitized',
            'Orientation', 'ColorSpace',
            'ImageDescription', 'Artist', 'Copyright',
        ],
        'privacy': [
            'Orientation', 'ColorSpace', 'Artist', 'Copyright', 'ImageDescription',
        ],
    }

    @staticmethod
    def get_template(name):
        return MetadataTemplates.TEMPLATES.get(name)

    @staticmethod
    def list_templates():
        return list(MetadataTemplates.TEMPLATES.keys())

    @staticmethod
    def sanitize_custom_tags(raw_tags):
        """Validates a user-provided list of EXIF tag names (max 200 safe identifiers)."""
        if not isinstance(raw_tags, list):
            return []
        cleaned = []
        seen = set()
        for item in raw_tags:
            if not isinstance(item, str):
                continue
            tag = item.strip()
            if _VALID_TAG_RE.match(tag) and tag not in seen:
                seen.add(tag)
                cleaned.append(tag)
                if len(cleaned) >= 200:
                    break
        return cleaned

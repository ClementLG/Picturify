class MetadataTemplates:
    """
    Defines templates for metadata filtering.
    Each template contains a list of EXIF tag names (strings) that should be PRESERVED.
    """

    TEMPLATES = {
        'flickr': [
            # Camera Info
            'Make', 'Model', 'LensModel', 'LensMake', 'LensSpecification',

            # Shooting Settings
            'ISOSpeedRatings', 'PhotographicSensitivity', 'ISO',
            'FNumber', 'ExposureTime', 'FocalLength', 'FocalLengthIn35mmFilm',
            'ExposureBiasValue', 'WhiteBalance', 'Flash', 'MeteringMode', 'ExposureProgram',

            # Dates
            'DateTimeOriginal', 'DateTimeDigitized', 'DateTime',

            # GPS
            'GPSVersionID', 'GPSLatitudeRef', 'GPSLatitude', 'GPSLongitudeRef', 'GPSLongitude',
            'GPSAltitudeRef', 'GPSAltitude', 'GPSTimeStamp', 'GPSSatellites', 'GPSStatus',
            'GPSMeasureMode', 'GPSDOP', 'GPSSpeedRef', 'GPSSpeed', 'GPSTrackRef', 'GPSTrack',
            'GPSImgDirectionRef', 'GPSImgDirection', 'GPSMapDatum', 'GPSDestLatitudeRef',
            'GPSDestLatitude', 'GPSDestLongitudeRef', 'GPSDestLongitude', 'GPSDestBearingRef',
            'GPSDestBearing', 'GPSDestDistanceRef', 'GPSDestDistance', 'GPSProcessingMethod',
            'GPSAreaInformation', 'GPSDateStamp', 'GPSDifferential',

            # Orientation & Color
            'Orientation', 'ColorSpace',

            # Software & Attribution
            'Software', 'ImageDescription', 'Artist', 'Copyright',
        ],
        'photography': [
            # Camera & Lens (no GPS, no serial numbers)
            'Make', 'Model', 'LensModel', 'LensMake', 'LensSpecification',
            # Shooting Settings
            'ISOSpeedRatings', 'PhotographicSensitivity', 'ISO',
            'FNumber', 'ExposureTime', 'FocalLength', 'FocalLengthIn35mmFilm',
            'ExposureBiasValue', 'WhiteBalance', 'Flash', 'MeteringMode', 'ExposureProgram',
            # Dates
            'DateTimeOriginal', 'DateTimeDigitized',
            # Orientation & Color
            'Orientation', 'ColorSpace',
            # Attribution
            'ImageDescription', 'Artist', 'Copyright',
        ],
        'privacy': [
            # Keep only orientation, color space, and author attribution (no GPS, camera, or dates)
            'Orientation', 'ColorSpace', 'Artist', 'Copyright', 'ImageDescription',
        ],
    }

    @staticmethod
    def get_template(name):
        return MetadataTemplates.TEMPLATES.get(name)

    @staticmethod
    def list_templates():
        return list(MetadataTemplates.TEMPLATES.keys())

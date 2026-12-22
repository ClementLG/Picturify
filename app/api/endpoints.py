import os
import shutil
import tempfile

from flask import current_app, jsonify, request, send_file

from app.api import api
from app.services.exif_manager import ExifManager
from app.services.image_handler import ImageHandler
from app.services.lossless_io import extract_detailed_xmp_iptc
from app.services.privacy_audit import PrivacyAudit
from app.services.rate_limiter import rate_limit
from app.services.storage_manager import StorageManager


@api.route('/health', methods=['GET'])
def health():
    return jsonify({'status': 'ok'}), 200


@api.route('/analyze', methods=['POST'])
@rate_limit('api', 'RATE_LIMIT_API_PER_MIN', default_limit=30)
def analyze():
    ImageHandler.maybe_cleanup()

    if 'image' not in request.files:
        return jsonify({'error': 'No image provided'}), 400

    if not StorageManager.ensure_capacity(incoming_files=1):
        return jsonify({'error': 'Server storage is temporarily busy. Please retry shortly.'}), 503

    file = request.files['image']
    filename = ImageHandler.save_image(file)

    if not filename:
        return jsonify({'error': 'Invalid file'}), 400

    file_path = ImageHandler.get_path(filename)
    try:
        exif_data = ExifManager.get_exif_data(file_path)
        extra_metadata = extract_detailed_xmp_iptc(file_path)
        lat, lon = ExifManager.get_lat_lon(exif_data)
        privacy_audit = PrivacyAudit.analyze(exif_data, extra_metadata, lat, lon)
        image_info = ImageHandler.get_image_info(file_path)
        display_name = ImageHandler.get_display_name(filename)
    finally:
        # Immediately remove temp file after stateless API analysis to prevent disk exhaustion
        ImageHandler.delete_file(filename)

    return jsonify({
        'filename': filename,
        'display_name': display_name,
        'image_info': {
            'width': image_info['width'],
            'height': image_info['height'],
            'format': image_info['format'],
            'size_bytes': image_info['size_bytes'],
            'has_icc': image_info['has_icc'],
        },
        'gps': {'lat': lat, 'lon': lon} if (lat is not None and lon is not None) else None,
        'privacy_audit': privacy_audit,
        'xmp': extra_metadata.get('xmp', {}),
        'iptc': extra_metadata.get('iptc', {}),
        'exif_data': exif_data,
    })


@api.route('/purify', methods=['POST'])
@rate_limit('api', 'RATE_LIMIT_API_PER_MIN', default_limit=30)
def purify():
    ImageHandler.maybe_cleanup()

    if 'image' not in request.files:
        return jsonify({'error': 'No image provided'}), 400

    if not StorageManager.ensure_capacity(incoming_files=1):
        return jsonify({'error': 'Server storage is temporarily busy. Please retry shortly.'}), 503

    file = request.files['image']
    filename = ImageHandler.save_image(file)

    if not filename:
        return jsonify({'error': 'Invalid file'}), 400

    raw_quality = request.form.get('quality') or request.args.get('quality')
    try:
        quality = int(raw_quality) if raw_quality is not None else current_app.config.get('IMAGE_QUALITY', 100)
    except ValueError:
        quality = current_app.config.get('IMAGE_QUALITY', 100)
    quality = max(1, min(100, quality))

    file_path = ImageHandler.get_path(filename)
    purified_path = ExifManager.remove_exif(file_path, quality=quality)

    if not purified_path or not os.path.isfile(purified_path):
        ImageHandler.delete_file(filename)
        return jsonify({'error': 'Processing failed'}), 500

    try:
        mime_type = ImageHandler.get_mime_type(purified_path)
        purified_filename = os.path.basename(purified_path)
        download_name = ImageHandler.get_display_name(purified_filename, keep_stage_prefix=True)

        # Cap RAM usage at 10 MB per concurrent API request; spill larger files safely to a temp file
        payload = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024, mode='w+b')
        with open(purified_path, 'rb') as f:
            shutil.copyfileobj(f, payload, length=64 * 1024)
        payload.seek(0)
    except Exception:
        if 'payload' in locals():
            payload.close()
        raise
    finally:
        ImageHandler.delete_file(filename)
        if os.path.exists(purified_path):
            try:
                os.remove(purified_path)
            except OSError:
                pass

    return send_file(payload, mimetype=mime_type, download_name=download_name)

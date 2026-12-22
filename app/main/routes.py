from concurrent.futures import ThreadPoolExecutor
import io
import json
import math
import os
import re
import secrets
import tempfile
import zipfile

from flask import (
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from PIL import Image

from app.main import main
from app.services.exif_manager import ExifManager, build_save_kwargs
from app.services.image_handler import ImageHandler
from app.services.lossless_io import extract_detailed_xmp_iptc
from app.services.metadata_templates import MetadataTemplates
from app.services.privacy_audit import PrivacyAudit
from app.services.rate_limiter import rate_limit, rate_limiter
from app.services.storage_manager import StorageManager
from app.services.watermark_manager import WatermarkManager


_MAX_SESSION_OWNED_FILES = 25
_UPLOAD_CHUNK_SIZE = 2 * 1024 * 1024  # 2 MB per chunk (safe for slow connections & reverse proxies)
_MAX_CHUNK_BYTES = 4 * 1024 * 1024
_HEX32_RE = re.compile(r'^[0-9a-f]{32}$')


def _parse_quality(raw_value):
    default_q = current_app.config.get('IMAGE_QUALITY', 100)
    try:
        q = int(raw_value)
    except (TypeError, ValueError):
        return default_q
    return max(1, min(100, q))


def _parse_radius_km(raw_value, default=5.0):
    try:
        r = float(raw_value)
        if not math.isfinite(r):
            return default
        return max(0.1, min(100.0, r))
    except (TypeError, ValueError):
        return default


def _register_owned_files(filenames):
    """
    Records uploaded filenames in the caller's signed session, prunes expired entries,
    and enforces this session's fair-share storage quota without affecting other users.
    """
    owned = [f for f in session.get('owned_files', []) if ImageHandler.file_exists(f)]
    for fname in filenames:
        if fname and fname not in owned:
            owned.append(fname)

    # Evict only this session's oldest unprotected files if it exceeds SESSION_MAX_MB
    protected = set(filenames) | set(session.get('batch_files', []))
    evicted = StorageManager.enforce_session_quota(owned, protected_filenames=protected)
    if evicted:
        evicted_set = set(evicted)
        owned = [f for f in owned if f not in evicted_set]

    session['owned_files'] = owned[-_MAX_SESSION_OWNED_FILES:]
    session.permanent = True


def _is_owned_file(filename):
    if not filename:
        return False
    return (
        filename in session.get('owned_files', [])
        or filename in session.get('batch_files', [])
    )


def _get_owned_file_path(filename):
    """Returns resolved path only if the file belongs to this session and exists on disk."""
    if not _is_owned_file(filename):
        return None
    file_path = ImageHandler.get_path(filename)
    if not file_path or not os.path.isfile(file_path):
        return None
    return file_path


def _get_valid_batch_files():
    """Returns existing files in the current session batch and prunes missing ones."""
    filenames = session.get('batch_files', [])
    if not filenames:
        return []
    valid = [f for f in filenames if ImageHandler.file_exists(f)]
    if len(valid) != len(filenames):
        session['batch_files'] = valid
    return valid


def _sync_session_filename(old_filename, new_filename=None):
    """Keeps both session['owned_files'] and session['batch_files'] in sync on rename/delete."""
    for key in ('owned_files', 'batch_files'):
        items = session.get(key)
        if not items or old_filename not in items:
            continue
        if new_filename is None:
            updated = [f for f in items if f != old_filename]
        else:
            updated = [new_filename if f == old_filename else f for f in items]
        if updated:
            session[key] = updated
        else:
            session.pop(key, None)


def _finalize_file_replacement(old_filename, new_path):
    """Deletes the superseded file if renamed and updates session ownership."""
    new_filename = os.path.basename(new_path)
    if new_filename != old_filename:
        ImageHandler.delete_file(old_filename)
        _sync_session_filename(old_filename, new_filename)
    return new_filename


@main.route('/', methods=['GET', 'POST'])
def index():
    max_batch = current_app.config.get('MAX_BATCH_SIZE', 10)

    if request.method == 'POST':
        if current_app.config.get('RATE_LIMIT_ENABLED', True):
            limit = int(current_app.config.get('RATE_LIMIT_UPLOAD_PER_MIN', 30))
            client_ip = request.remote_addr or 'unknown'
            allowed, retry_after = rate_limiter.is_allowed(f'upload:{client_ip}', limit, 60)
            if not allowed:
                flash('Too many uploads. Please wait a moment and try again.', 'warning')
                resp = redirect(url_for('main.index'))
                resp.headers['Retry-After'] = str(retry_after)
                return resp

        ImageHandler.maybe_cleanup()

        if 'image' not in request.files:
            flash('No file part in request.', 'warning')
            return redirect(request.url)

        files = [f for f in request.files.getlist('image') if f and f.filename]
        if not files:
            flash('No file selected.', 'warning')
            return redirect(request.url)

        if len(files) > max_batch:
            flash(f'Too many files selected. Maximum is {max_batch}.', 'warning')
            return redirect(request.url)

        current_batch = _get_valid_batch_files()
        if len(current_batch) + len(files) > max_batch:
            flash(f'Cannot add files. Total batch size would exceed {max_batch}.', 'warning')
            return redirect(url_for('main.batch_result') if current_batch else request.url)

        if not StorageManager.ensure_capacity(incoming_files=len(files)):
            flash('Server storage is temporarily busy with active uploads. Please retry in a moment.', 'warning')
            return redirect(request.url)

        saved_filenames = []
        skipped_count = 0
        for file in files:
            filename = ImageHandler.save_image(file)
            if filename:
                saved_filenames.append(filename)
            else:
                skipped_count += 1

        if not saved_filenames:
            flash(
                'No valid image files could be processed. Supported formats: JPG, PNG, WEBP, AVIF, HEIC, TIFF, RAW.',
                'danger',
            )
            return redirect(request.url)

        _register_owned_files(saved_filenames)

        if skipped_count > 0:
            flash(f'{skipped_count} unsupported or corrupted file(s) were skipped.', 'warning')

        if len(saved_filenames) == 1 and not current_batch:
            return redirect(url_for('main.result', filename=saved_filenames[0]))

        session['batch_files'] = current_batch + saved_filenames
        return redirect(url_for('main.batch_result'))

    return render_template('index.html', max_batch_size=max_batch)


def _cleanup_chunk_parts(upload_token):
    """Deletes any partial chunk files belonging to an upload token."""
    if not upload_token or not _HEX32_RE.match(upload_token):
        return
    upload_folder = current_app.config['UPLOAD_FOLDER']
    if not os.path.isdir(upload_folder):
        return
    prefix = f".tmp_chunk_{upload_token}_"
    try:
        for name in os.listdir(upload_folder):
            if name.startswith(prefix) and name.endswith('.part'):
                try:
                    os.remove(os.path.join(upload_folder, name))
                except OSError:
                    pass
    except OSError:
        pass


@main.route('/upload/init', methods=['POST'])
def upload_init():
    """Initializes a chunked upload session so large photos never hit proxy/worker timeouts."""
    if current_app.config.get('RATE_LIMIT_ENABLED', True):
        limit = int(current_app.config.get('RATE_LIMIT_UPLOAD_PER_MIN', 30))
        client_ip = request.remote_addr or 'unknown'
        allowed, retry_after = rate_limiter.is_allowed(f'upload:{client_ip}', limit, 60)
        if not allowed:
            resp = jsonify({'error': 'Too many uploads. Please wait a moment and try again.'})
            resp.status_code = 429
            resp.headers['Retry-After'] = str(retry_after)
            return resp

    ImageHandler.maybe_cleanup()
    payload = request.get_json(silent=True) or {}
    try:
        file_count = int(payload.get('file_count', 0))
    except (TypeError, ValueError):
        file_count = 0

    max_batch = current_app.config.get('MAX_BATCH_SIZE', 10)
    if file_count < 1 or file_count > max_batch:
        return jsonify({'error': f'Please select between 1 and {max_batch} files.'}), 400

    current_batch = _get_valid_batch_files()
    if len(current_batch) + file_count > max_batch:
        return jsonify({'error': f'Cannot add files. Total batch size would exceed {max_batch}.'}), 400

    if not StorageManager.ensure_capacity(incoming_files=file_count):
        return jsonify({
            'error': 'Server storage is temporarily busy with active uploads. Please retry in a moment.'
        }), 503

    # Clean up any abandoned previous chunk upload in this session
    prev = session.get('active_upload')
    if isinstance(prev, dict) and prev.get('token'):
        _cleanup_chunk_parts(prev['token'])

    upload_token = secrets.token_hex(16)
    session['active_upload'] = {
        'token': upload_token,
        'files': [],
        'file_ids': [],
        'expected': file_count,
        'skipped': 0,
        'bytes_received': 0,
    }
    session.permanent = True

    return jsonify({
        'upload_token': upload_token,
        'chunk_size': _UPLOAD_CHUNK_SIZE,
        'max_file_size': current_app.config.get('MAX_CONTENT_LENGTH', 150 * 1024 * 1024),
    })


@main.route('/upload/chunk', methods=['POST'])
def upload_chunk():
    """Receives a single idempotent chunk of a file and validates/commits on the final chunk."""
    if current_app.config.get('RATE_LIMIT_ENABLED', True):
        limit = int(current_app.config.get('RATE_LIMIT_CHUNK_PER_MIN', 300))
        client_ip = request.remote_addr or 'unknown'
        allowed, retry_after = rate_limiter.is_allowed(f'chunk:{client_ip}', limit, 60)
        if not allowed:
            resp = jsonify({'error': 'Too many upload chunks. Please slow down.'})
            resp.status_code = 429
            resp.headers['Retry-After'] = str(retry_after)
            return resp

    active = session.get('active_upload')
    upload_token = request.form.get('upload_token', '')
    if not isinstance(active, dict) or not upload_token or active.get('token') != upload_token:
        return jsonify({'error': 'Invalid or expired upload session.'}), 400

    file_id = request.form.get('file_id', '')
    original_filename = request.form.get('filename', '')
    if not _HEX32_RE.match(file_id) or not original_filename:
        return jsonify({'error': 'Invalid chunk parameters.'}), 400

    if not ImageHandler.allowed_file(original_filename):
        active['skipped'] = active.get('skipped', 0) + 1
        session['active_upload'] = active
        return jsonify({
            'status': 'file_skipped',
            'error': f'Unsupported file type: {original_filename}',
        }), 400

    # Prevent abusing one upload_token to create more partial files than declared in /upload/init
    seen_ids = list(active.get('file_ids', []))
    expected_count = int(active.get('expected', 1))
    if file_id not in seen_ids:
        if len(seen_ids) >= expected_count:
            return jsonify({'error': 'Upload file count limit exceeded for this session.'}), 400
        seen_ids.append(file_id)
        active['file_ids'] = seen_ids
        session['active_upload'] = active

    try:
        chunk_index = int(request.form.get('chunk_index', -1))
        total_chunks = int(request.form.get('total_chunks', 0))
        chunk_size = int(request.form.get('chunk_size', _UPLOAD_CHUNK_SIZE))
    except (TypeError, ValueError):
        return jsonify({'error': 'Invalid chunk metadata.'}), 400

    if (
        chunk_index < 0
        or total_chunks < 1
        or total_chunks > 1000
        or chunk_index >= total_chunks
        or chunk_size < 1
        or chunk_size > _MAX_CHUNK_BYTES
    ):
        return jsonify({'error': 'Chunk index or size out of range.'}), 400

    chunk_file = request.files.get('chunk')
    if not chunk_file:
        return jsonify({'error': 'Missing chunk payload.'}), 400

    chunk_data = chunk_file.read(_MAX_CHUNK_BYTES + 1)
    if len(chunk_data) > _MAX_CHUNK_BYTES:
        return jsonify({'error': 'Chunk exceeds maximum allowed chunk size.'}), 413

    max_total = current_app.config.get('MAX_CONTENT_LENGTH', 150 * 1024 * 1024)
    max_session_total = max(
        max_total, current_app.config.get('MAX_SESSION_STORAGE_BYTES', 150 * 1024 * 1024)
    )
    offset = chunk_index * chunk_size
    end_pos = offset + len(chunk_data)
    if end_pos > max_total:
        return jsonify({'error': 'File exceeds maximum allowed size.'}), 413

    if (active.get('bytes_received', 0) + len(chunk_data)) > (max_session_total * 2):
        return jsonify({'error': 'Session upload quota exceeded.'}), 413

    upload_folder = current_app.config['UPLOAD_FOLDER']
    part_path = os.path.join(upload_folder, f".tmp_chunk_{upload_token}_{file_id}.part")

    # Prevent sparse-file seek attacks (chunks must be sequential or idempotent retries)
    if chunk_index > 0:
        if not os.path.isfile(part_path) or offset > os.path.getsize(part_path):
            return jsonify({'error': 'Out-of-order upload chunk.'}), 400

    if chunk_index == 0:
        ImageHandler.enforce_storage_limit()

    try:
        os.makedirs(upload_folder, exist_ok=True)
        mode = 'r+b' if os.path.exists(part_path) else 'wb'
        with open(part_path, mode) as fp:
            fp.seek(offset)
            fp.write(chunk_data)
            if chunk_index == total_chunks - 1:
                fp.truncate(end_pos)
    except OSError as e:
        current_app.logger.error(f"Chunk write error in {upload_folder}: {e}")
        return jsonify({'error': 'Failed to store upload chunk.'}), 500

    active['bytes_received'] = active.get('bytes_received', 0) + len(chunk_data)
    session['active_upload'] = active

    if chunk_index < total_chunks - 1:
        return jsonify({'status': 'chunk_ok', 'chunk_index': chunk_index})

    # Final chunk received: run full validation, pixel-bomb check, HEIC conversion, and commit
    saved_filename = ImageHandler.save_image_from_path(part_path, original_filename)
    if not saved_filename:
        active['skipped'] = active.get('skipped', 0) + 1
        session['active_upload'] = active
        return jsonify({'status': 'file_skipped', 'error': 'Invalid or corrupted image file.'}), 400

    _register_owned_files([saved_filename])
    files_list = list(active.get('files', []))
    if saved_filename not in files_list:
        files_list.append(saved_filename)
    active['files'] = files_list
    session['active_upload'] = active

    return jsonify({'status': 'file_complete', 'filename': saved_filename})


@main.route('/upload/complete', methods=['POST'])
def upload_complete():
    """Finalizes a chunked upload session and returns the target redirect URL."""
    payload = request.get_json(silent=True) or {}
    upload_token = payload.get('upload_token', '')
    active = session.get('active_upload')

    if not isinstance(active, dict) or not upload_token or active.get('token') != upload_token:
        return jsonify({'error': 'Invalid or expired upload session.'}), 400

    _cleanup_chunk_parts(upload_token)
    session.pop('active_upload', None)

    saved_filenames = [f for f in active.get('files', []) if ImageHandler.file_exists(f)]
    if not saved_filenames:
        return jsonify({
            'error': 'No valid image files could be processed. Supported formats: JPG, PNG, WEBP, AVIF, HEIC, TIFF, RAW.'
        }), 400

    skipped = active.get('skipped', 0)
    if skipped > 0:
        flash(f'{skipped} unsupported or corrupted file(s) were skipped.', 'warning')

    current_batch = _get_valid_batch_files()
    if len(saved_filenames) == 1 and not current_batch:
        return jsonify({'redirect': url_for('main.result', filename=saved_filenames[0])})

    session['batch_files'] = current_batch + saved_filenames
    return jsonify({'redirect': url_for('main.batch_result')})


@main.route('/upload/abort', methods=['POST'])
def upload_abort():
    """Cancels an active chunked upload and cleans up any partial files."""
    payload = request.get_json(silent=True) or {}
    upload_token = payload.get('upload_token', '')
    active = session.get('active_upload')

    if isinstance(active, dict) and active.get('token'):
        if not upload_token or upload_token == active.get('token'):
            _cleanup_chunk_parts(active['token'])
            for fname in active.get('files', []):
                ImageHandler.delete_file(fname)
                _sync_session_filename(fname, new_filename=None)
            session.pop('active_upload', None)

    return jsonify({'status': 'aborted'})


@main.route('/about')
def about():
    return render_template('about.html')


@main.route('/session/keepalive', methods=['POST'])
@rate_limit('action', 'RATE_LIMIT_ACTION_PER_MIN', default_limit=60)
def session_keepalive():
    """
    Refreshes sliding idle TTL for files owned by the active session while the user
    is actively editing in the browser (without requiring a form submit).
    """
    payload = request.get_json(silent=True) or {}
    touched = 0

    filename = payload.get('filename')
    if isinstance(filename, str) and filename:
        file_path = _get_owned_file_path(filename)
        if file_path:
            StorageManager.touch(file_path)
            touched += 1

    if payload.get('batch'):
        for fname in _get_valid_batch_files():
            fpath = ImageHandler.get_path(fname)
            if fpath and os.path.isfile(fpath):
                StorageManager.touch(fpath)
                touched += 1

    if touched == 0:
        return jsonify({'status': 'expired'}), 404
    return jsonify({'status': 'ok', 'touched': touched})


@main.route('/preview/<filename>')
def preview(filename):
    """Serves a private preview ONLY to the session that owns the uploaded file."""
    file_path = _get_owned_file_path(filename)
    if not file_path:
        return 'File not found', 404
    mime_type = ImageHandler.get_mime_type(file_path)
    return send_file(file_path, mimetype=mime_type, conditional=False)


@main.route('/result/<filename>')
def result(filename):
    file_path = _get_owned_file_path(filename)
    if not file_path:
        flash('File not found or expired.', 'warning')
        return redirect(url_for('main.index'))

    # Refresh sliding idle TTL while the owner is actively inspecting/editing
    StorageManager.touch(file_path)

    exif_data = ExifManager.get_exif_data(file_path)
    extra_metadata = extract_detailed_xmp_iptc(file_path)
    lat, lon = ExifManager.get_lat_lon(exif_data)
    privacy_audit = PrivacyAudit.analyze(exif_data, extra_metadata, lat, lon)
    gps_info = exif_data.get('GPSInfo')
    image_info = ImageHandler.get_image_info(file_path)
    display_name = ImageHandler.get_display_name(filename)
    stage_label, stage_class = ImageHandler.get_stage_badge(filename)
    trigger_download = request.args.get('download') == 'true'

    return render_template(
        'result.html',
        filename=filename,
        display_name=display_name,
        stage_label=stage_label,
        stage_class=stage_class,
        image_info=image_info,
        exif_data=exif_data,
        extra_metadata=extra_metadata,
        privacy_audit=privacy_audit,
        gps_info=gps_info,
        lat=lat,
        lon=lon,
        trigger_download=trigger_download,
        template_list=MetadataTemplates.list_templates(),
        tag_groups=MetadataTemplates.TAG_GROUPS,
    )


@main.route('/download/<filename>')
def download(filename):
    file_path = _get_owned_file_path(filename)
    if not file_path:
        return 'File not found', 404

    StorageManager.touch(file_path)

    quality = _parse_quality(request.args.get('quality', 100))
    download_name = ImageHandler.get_display_name(filename, keep_stage_prefix=True)
    mime_type = ImageHandler.get_mime_type(file_path)

    if quality < 100:
        try:
            subsampling = current_app.config.get('IMAGE_SUBSAMPLING', 0)
            img_io = io.BytesIO()
            with Image.open(file_path) as img:
                fmt = (img.format or 'JPEG').upper()
                exif_bytes = img.info.get('exif')
                if not exif_bytes and fmt == 'TIFF':
                    try:
                        ex = img.getexif()
                        if ex:
                            exif_bytes = ex.tobytes()
                    except Exception:
                        exif_bytes = None
                img_to_save, save_kwargs = build_save_kwargs(
                    img, fmt, quality=quality, subsampling=subsampling, exif_bytes=exif_bytes
                )
                try:
                    img_to_save.save(img_io, **save_kwargs)
                except RuntimeError:
                    if fmt == 'TIFF' and 'compression' in save_kwargs:
                        save_kwargs.pop('compression', None)
                        img_io = io.BytesIO()
                        img_to_save.save(img_io, **save_kwargs)
                    else:
                        raise

            img_io.seek(0)
            return send_file(
                img_io,
                as_attachment=True,
                download_name=download_name,
                mimetype=mime_type,
            )
        except Exception as e:
            current_app.logger.error(f"Error compressing {filename} for download: {e}")

    return send_file(file_path, as_attachment=True, download_name=download_name, mimetype=mime_type)


@main.route('/delete_selected/<filename>', methods=['POST'])
@rate_limit('action', 'RATE_LIMIT_ACTION_PER_MIN', default_limit=60)
def delete_selected(filename):
    ImageHandler.maybe_cleanup()
    file_path = _get_owned_file_path(filename)
    if not file_path:
        flash('File not found.', 'warning')
        return redirect(url_for('main.index'))

    selected_tags = request.form.getlist('selected_tags')[:100]
    if not selected_tags:
        flash('No tags selected.', 'info')
        return redirect(url_for('main.result', filename=filename))

    modified_path = ExifManager.delete_tags(file_path, selected_tags)
    if modified_path:
        modified_filename = _finalize_file_replacement(filename, modified_path)
        flash(f'Deleted {len(selected_tags)} tag(s) losslessly.', 'success')
        return redirect(url_for('main.result', filename=modified_filename))

    flash('Error deleting selected tags.', 'danger')
    return redirect(url_for('main.result', filename=filename))


@main.route('/purify/<filename>', methods=['POST'])
@rate_limit('action', 'RATE_LIMIT_ACTION_PER_MIN', default_limit=60)
def purify(filename):
    ImageHandler.maybe_cleanup()
    file_path = _get_owned_file_path(filename)
    if not file_path:
        flash('File not found.', 'warning')
        return redirect(url_for('main.index'))

    quality = _parse_quality(request.form.get('quality', current_app.config['IMAGE_QUALITY']))
    purified_path = ExifManager.remove_exif(file_path, quality=quality)

    if purified_path:
        purified_filename = _finalize_file_replacement(filename, purified_path)
        flash('All metadata removed cleanly.', 'success')
        return redirect(url_for('main.result', filename=purified_filename, download='true'))

    flash('Error purifying file.', 'danger')
    return redirect(url_for('main.result', filename=filename))


@main.route('/fuzz_gps/<filename>', methods=['POST'])
@rate_limit('action', 'RATE_LIMIT_ACTION_PER_MIN', default_limit=60)
def fuzz_gps(filename):
    ImageHandler.maybe_cleanup()
    file_path = _get_owned_file_path(filename)
    if not file_path:
        flash('File not found.', 'warning')
        return redirect(url_for('main.index'))

    radius_km = _parse_radius_km(request.form.get('radius_km', 5.0))

    quality = _parse_quality(request.form.get('quality', current_app.config['IMAGE_QUALITY']))
    fuzzed_path = ExifManager.fuzz_gps(file_path, radius_km=radius_km, quality=quality)

    if fuzzed_path:
        fuzzed_filename = _finalize_file_replacement(filename, fuzzed_path)
        flash(f'GPS coordinates fuzzed within ~{radius_km:g} km losslessly.', 'success')
        return redirect(url_for('main.result', filename=fuzzed_filename))

    flash('No GPS coordinates found to fuzz.', 'warning')
    return redirect(url_for('main.result', filename=filename))


@main.route('/apply_template/<filename>', methods=['POST'])
@rate_limit('action', 'RATE_LIMIT_ACTION_PER_MIN', default_limit=60)
def apply_template(filename):
    ImageHandler.maybe_cleanup()
    file_path = _get_owned_file_path(filename)
    if not file_path:
        flash('File not found.', 'warning')
        return redirect(url_for('main.index'))

    template_name = (request.form.get('template_name') or '').strip()
    raw_custom_tags = request.form.get('custom_tags')
    label = template_name.capitalize()

    if template_name.startswith('__custom__') or raw_custom_tags:
        try:
            parsed = json.loads(raw_custom_tags or '[]')
        except (TypeError, ValueError):
            parsed = []
        kept_tags = MetadataTemplates.sanitize_custom_tags(parsed)
        if not kept_tags:
            flash('Custom template has no valid tags to keep.', 'warning')
            return redirect(url_for('main.result', filename=filename))
        custom_label = (request.form.get('custom_template_name') or 'Custom').strip()[:40]
        label = custom_label or 'Custom'
    else:
        if not template_name:
            flash('No template selected.', 'warning')
            return redirect(url_for('main.result', filename=filename))
        kept_tags = MetadataTemplates.get_template(template_name)

    if kept_tags is None:
        flash('Invalid template selected.', 'warning')
        return redirect(url_for('main.result', filename=filename))

    quality = _parse_quality(request.form.get('quality', current_app.config['IMAGE_QUALITY']))
    optimized_path = ExifManager.keep_only_tags(file_path, kept_tags, quality=quality)

    if optimized_path:
        optimized_filename = _finalize_file_replacement(filename, optimized_path)
        flash(f'Metadata optimized for {label} mode!', 'success')
        return redirect(url_for('main.result', filename=optimized_filename))

    flash('Error processing file with template.', 'danger')
    return redirect(url_for('main.result', filename=filename))


@main.route('/finish/<filename>', methods=['POST'])
def finish(filename):
    if _is_owned_file(filename):
        ImageHandler.delete_file(filename)
        _sync_session_filename(filename, new_filename=None)
    flash('Session finished. File cleanup completed.', 'info')
    if _get_valid_batch_files():
        return redirect(url_for('main.batch_result'))
    return redirect(url_for('main.index'))


@main.route('/edit/<filename>', methods=['POST'])
@rate_limit('action', 'RATE_LIMIT_ACTION_PER_MIN', default_limit=60)
def edit(filename):
    ImageHandler.maybe_cleanup()
    file_path = _get_owned_file_path(filename)
    if not file_path:
        flash('File not found.', 'warning')
        return redirect(url_for('main.index'))

    changes = {}
    if request.form.get('clear_gps') in ('1', 'true', 'on'):
        changes['clear_gps'] = True

    for key, value in request.form.items():
        if key in ('csrf_token', 'clear_gps'):
            continue
        if value and value.strip():
            changes[key] = value.strip()

    # Backward compatibility for lowercase field names
    if 'artist' in changes:
        changes['Artist'] = changes.pop('artist')
    if 'copyright' in changes:
        changes['Copyright'] = changes.pop('copyright')
    if 'description' in changes:
        changes['ImageDescription'] = changes.pop('description')

    if not changes:
        flash('No metadata changes provided.', 'info')
        return redirect(url_for('main.result', filename=filename))

    modified_path = ExifManager.modify_exif(file_path, changes)
    if modified_path:
        modified_filename = _finalize_file_replacement(filename, modified_path)
        flash('Metadata updated successfully!', 'success')
        return redirect(url_for('main.result', filename=modified_filename))

    flash('Error updating metadata.', 'danger')
    return redirect(url_for('main.result', filename=filename))


@main.route('/watermark/<filename>', methods=['POST'])
@rate_limit('action', 'RATE_LIMIT_ACTION_PER_MIN', default_limit=60)
def watermark(filename):
    ImageHandler.maybe_cleanup()
    file_path = _get_owned_file_path(filename)
    if not file_path:
        flash('File not found.', 'warning')
        return redirect(url_for('main.index'))

    text = (request.form.get('watermark_text') or '').strip()
    position = request.form.get('watermark_position', 'bottom-right')
    color = request.form.get('watermark_color', '#ffffff')
    scale = request.form.get('watermark_scale', 'medium')
    try:
        opacity = float(request.form.get('watermark_opacity', 0.5))
    except (TypeError, ValueError):
        opacity = 0.5

    logo_file = request.files.get('watermark_logo')
    logo_stream = logo_file.stream if (logo_file and logo_file.filename) else None

    quality = _parse_quality(request.form.get('quality', current_app.config['IMAGE_QUALITY']))

    if not text and logo_stream is None:
        flash('Watermark text or PNG logo is required.', 'warning')
        return redirect(url_for('main.result', filename=filename))

    watermarked_path = WatermarkManager.apply_watermark(
        file_path,
        text=text,
        position=position,
        opacity=opacity,
        quality=quality,
        color=color,
        scale=scale,
        logo_stream=logo_stream,
    )

    if watermarked_path:
        watermarked_filename = _finalize_file_replacement(filename, watermarked_path)
        flash('Watermark applied successfully!', 'success')
        return redirect(url_for('main.result', filename=watermarked_filename))

    flash('Error applying watermark.', 'danger')
    return redirect(url_for('main.result', filename=filename))


# --- Batch Routes ---

@main.route('/batch_result')
def batch_result():
    filenames = _get_valid_batch_files()
    if not filenames:
        flash('No active batch.', 'info')
        return redirect(url_for('main.index'))

    batch_items = []
    for fname in filenames:
        fpath = ImageHandler.get_path(fname)
        StorageManager.touch(fpath)
        info = ImageHandler.get_image_info(fpath)
        stage_label, stage_class = ImageHandler.get_stage_badge(fname)
        batch_items.append({
            'filename': fname,
            'display_name': ImageHandler.get_display_name(fname),
            'stage_label': stage_label,
            'stage_class': stage_class,
            'size_human': info['size_human'],
            'width': info['width'],
            'height': info['height'],
            'format': info['format'],
            'mtime': info['mtime'],
        })

    return render_template(
        'batch_results.html',
        filenames=filenames,
        batch_items=batch_items,
        template_list=MetadataTemplates.list_templates(),
    )


@main.route('/batch_action', methods=['POST'])
@rate_limit('action', 'RATE_LIMIT_ACTION_PER_MIN', default_limit=60)
def batch_action():
    ImageHandler.maybe_cleanup()
    filenames = _get_valid_batch_files()
    action = request.form.get('action') or ''

    if not filenames:
        flash('No batch to process.', 'warning')
        return redirect(url_for('main.index'))

    quality = _parse_quality(request.form.get('quality', current_app.config['IMAGE_QUALITY']))
    subsampling = current_app.config.get('IMAGE_SUBSAMPLING', 0)

    if action == 'purify':
        def worker(item):
            fname, fpath = item
            out = ExifManager.remove_exif(fpath, quality=quality, subsampling=subsampling)
            return fname, out

        label = 'Purified'
    elif action.startswith('template_'):
        template_name = action[len('template_'):]
        kept_tags = MetadataTemplates.get_template(template_name)
        if not kept_tags:
            flash('Invalid template selected.', 'warning')
            return redirect(url_for('main.batch_result'))

        def worker(item):
            fname, fpath = item
            out = ExifManager.keep_only_tags(
                fpath, kept_tags, quality=quality, subsampling=subsampling
            )
            return fname, out

        label = f'Optimized ({template_name.capitalize()})'
    elif action == 'custom_template':
        try:
            parsed = json.loads(request.form.get('custom_tags') or '[]')
        except (TypeError, ValueError):
            parsed = []
        kept_tags = MetadataTemplates.sanitize_custom_tags(parsed)
        if not kept_tags:
            flash('Custom template has no valid tags to keep.', 'warning')
            return redirect(url_for('main.batch_result'))
        custom_label = (request.form.get('custom_template_name') or 'Custom').strip()[:40]

        def worker(item):
            fname, fpath = item
            out = ExifManager.keep_only_tags(
                fpath, kept_tags, quality=quality, subsampling=subsampling
            )
            return fname, out

        label = f'Optimized ({custom_label or "Custom"})'
    elif action == 'fuzz_gps':
        radius_km = _parse_radius_km(request.form.get('radius_km', 5.0))

        def worker(item):
            fname, fpath = item
            out = ExifManager.fuzz_gps(
                fpath, radius_km=radius_km, quality=quality, subsampling=subsampling
            )
            return fname, out

        label = f'Fuzzed GPS (~{radius_km:g} km)'
    else:
        flash('Unknown batch action.', 'warning')
        return redirect(url_for('main.batch_result'))

    work_items = [(f, ImageHandler.get_path(f)) for f in filenames]
    work_items = [(f, p) for f, p in work_items if p and os.path.isfile(p)]

    max_workers = min(4, max(1, len(work_items)))
    if max_workers > 1:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            results = list(executor.map(worker, work_items))
    else:
        results = [worker(item) for item in work_items]

    new_filenames = []
    processed_count = 0
    for old_fname, out_path in results:
        if out_path and os.path.isfile(out_path):
            new_fname = os.path.basename(out_path)
            if new_fname != old_fname:
                ImageHandler.delete_file(old_fname)
                _sync_session_filename(old_fname, new_fname)
            new_filenames.append(new_fname)
            processed_count += 1
        else:
            new_filenames.append(old_fname)

    session['batch_files'] = new_filenames
    flash(f'{label} {processed_count} image(s) successfully.', 'success')
    return redirect(url_for('main.batch_result'))


@main.route('/download_batch', methods=['POST'])
@rate_limit('action', 'RATE_LIMIT_ACTION_PER_MIN', default_limit=60)
def download_batch():
    filenames = _get_valid_batch_files()
    if not filenames:
        flash('No files to download.', 'warning')
        return redirect(url_for('main.index'))

    # SpooledTemporaryFile caps RAM usage at 10 MB and spills larger ZIPs cleanly to disk
    spooled = tempfile.SpooledTemporaryFile(max_size=10 * 1024 * 1024, mode='w+b')
    used_arcnames = {}
    added_count = 0
    with zipfile.ZipFile(spooled, 'w', zipfile.ZIP_STORED) as zf:
        for fname in filenames:
            file_path = ImageHandler.get_path(fname)
            if not file_path or not os.path.isfile(file_path):
                continue

            clean_name = ImageHandler.get_display_name(fname, keep_stage_prefix=True)
            if clean_name in used_arcnames:
                used_arcnames[clean_name] += 1
                stem, ext = os.path.splitext(clean_name)
                arcname = f"{stem}_{used_arcnames[clean_name]}{ext}"
            else:
                used_arcnames[clean_name] = 1
                arcname = clean_name

            zf.write(file_path, arcname=arcname)
            added_count += 1

    if added_count == 0:
        spooled.close()
        flash('Files in your batch have expired. Please upload again.', 'warning')
        return redirect(url_for('main.index'))

    spooled.seek(0)
    return send_file(
        spooled,
        mimetype='application/zip',
        as_attachment=True,
        download_name='picturify_batch.zip',
    )


@main.route('/delete_batch_file/<filename>', methods=['POST'])
def delete_batch_file(filename):
    current_batch = session.get('batch_files', [])
    if filename in current_batch:
        current_batch.remove(filename)
        ImageHandler.delete_file(filename)
        _sync_session_filename(filename, new_filename=None)
        flash(f'Removed {ImageHandler.get_display_name(filename)}.', 'info')
        if current_batch:
            session['batch_files'] = current_batch
            return redirect(url_for('main.batch_result'))
        session.pop('batch_files', None)
        return redirect(url_for('main.index'))

    flash('File not in batch.', 'warning')
    return redirect(url_for('main.batch_result'))


@main.route('/clear_batch', methods=['POST'])
def clear_batch():
    """Removes all files in the current batch from disk and session."""
    current_batch = session.get('batch_files', [])
    for fname in current_batch:
        ImageHandler.delete_file(fname)
        _sync_session_filename(fname, new_filename=None)

    session.pop('batch_files', None)
    flash('Batch cleared and files deleted.', 'info')
    return redirect(url_for('main.index'))

import logging
import os
import random
import re
import threading
import time
import uuid

from flask import current_app
from PIL import Image
import pillow_heif
from werkzeug.utils import secure_filename

from app.services.exif_manager import STAGE_PREFIXES, build_save_kwargs
from app.services.lossless_io import atomic_save_pil


logger = logging.getLogger(__name__)

# Register HEIF/HEIC opener with Pillow
pillow_heif.register_heif_opener()

_UUID_PREFIX_RE = re.compile(r'^[0-9a-f]{32}_')
_CLEANUP_LOCK = threading.Lock()
_LAST_CLEANUP_TS = 0.0

FORMAT_TO_MIME = {
    'JPEG': 'image/jpeg',
    'JPG': 'image/jpeg',
    'PNG': 'image/png',
    'WEBP': 'image/webp',
    'TIFF': 'image/tiff',
    'HEIF': 'image/heif',
    'HEIC': 'image/heic',
}


class ImageHandler:
    @staticmethod
    def allowed_file(filename):
        if not filename or '.' not in filename:
            return False
        ext = filename.rsplit('.', 1)[1].lower()
        return ext in current_app.config['ALLOWED_EXTENSIONS']

    @staticmethod
    def save_image(file):
        if not file or not file.filename or not ImageHandler.allowed_file(file.filename):
            return None

        upload_folder = current_app.config['UPLOAD_FOLDER']
        os.makedirs(upload_folder, exist_ok=True)
        temp_path = os.path.join(upload_folder, f".tmp_upload_{uuid.uuid4().hex}")
        try:
            file.save(temp_path)
        except Exception as e:
            logger.error(f"Error saving uploaded file: {e}")
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            return None

        return ImageHandler.save_image_from_path(temp_path, file.filename)

    @staticmethod
    def save_image_from_path(source_temp_path, original_filename):
        """
        Validates, converts (if HEIC/HEIF), and commits a temporary uploaded file
        into UPLOAD_FOLDER. Always removes `source_temp_path` when done.
        """
        if not source_temp_path or not os.path.isfile(source_temp_path):
            return None

        if not original_filename or not ImageHandler.allowed_file(original_filename):
            try:
                os.remove(source_temp_path)
            except OSError:
                pass
            return None

        ImageHandler.enforce_storage_limit()

        # Extract extension BEFORE secure_filename so non-ASCII stems (e.g. "éé.jpg") don't break
        original_ext = original_filename.rsplit('.', 1)[1].lower()
        safe_name = secure_filename(original_filename)
        if not safe_name or '.' not in safe_name:
            safe_name = f"image.{original_ext}"

        stem, ext = safe_name.rsplit('.', 1)
        ext = ext.lower()
        if not stem:
            stem = 'image'

        unique_id = uuid.uuid4().hex
        upload_folder = current_app.config['UPLOAD_FOLDER']
        os.makedirs(upload_folder, exist_ok=True)

        if ext in ('heic', 'heif'):
            unique_filename = f"{unique_id}_{stem}.jpg"
            file_path = os.path.join(upload_folder, unique_filename)
            try:
                quality = current_app.config.get('IMAGE_QUALITY', 100)
                subsampling = current_app.config.get('IMAGE_SUBSAMPLING', 0)

                with Image.open(source_temp_path) as img:
                    exif_bytes = img.info.get('exif')
                    img_to_save, save_kwargs = build_save_kwargs(
                        img,
                        'JPEG',
                        quality=quality,
                        subsampling=subsampling,
                        exif_bytes=exif_bytes,
                    )
                    atomic_save_pil(img_to_save, file_path, **save_kwargs)
            except Exception as e:
                logger.error(f"Error converting HEIC/HEIF: {e}")
                if os.path.exists(file_path):
                    try:
                        os.remove(file_path)
                    except OSError:
                        pass
                return None
            finally:
                if os.path.exists(source_temp_path):
                    try:
                        os.remove(source_temp_path)
                    except OSError:
                        pass
        else:
            unique_filename = f"{unique_id}_{stem}.{ext}"
            file_path = os.path.join(upload_folder, unique_filename)
            try:
                os.replace(source_temp_path, file_path)
            except Exception as e:
                logger.error(f"Error committing uploaded file: {e}")
                if os.path.exists(source_temp_path):
                    try:
                        os.remove(source_temp_path)
                    except OSError:
                        pass
                return None

        # Deep verification using Pillow (detects corrupt, spoofed, non-raster, or pixel-bomb files)
        allowed_formats = current_app.config.get(
            'ALLOWED_IMAGE_FORMATS', {'JPEG', 'PNG', 'WEBP', 'TIFF', 'HEIF'}
        )
        max_pixels = current_app.config.get('MAX_IMAGE_PIXELS', 50_000_000)

        try:
            with Image.open(file_path) as img:
                detected_fmt = (img.format or '').upper()
                if detected_fmt not in allowed_formats:
                    raise ValueError(f"Disallowed image format: {detected_fmt}")
                if (img.width * img.height) > max_pixels:
                    raise ValueError(
                        f"Image resolution {img.width}x{img.height} exceeds {max_pixels} pixel limit."
                    )
                img.verify()
        except Exception as e:
            logger.error(f"Invalid image file (PIL verification failed): {e}")
            if os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except OSError:
                    pass
            return None

        return unique_filename

    @staticmethod
    def get_path(filename):
        """
        Safely resolves a stored filename within UPLOAD_FOLDER.
        Returns None if filename is empty or attempts path traversal.
        """
        if not filename or not isinstance(filename, str):
            return None

        if '/' in filename or '\\' in filename or '..' in filename:
            return None

        safe_name = secure_filename(filename)
        if not safe_name or safe_name != filename:
            return None

        upload_root = os.path.abspath(current_app.config['UPLOAD_FOLDER'])
        resolved = os.path.abspath(os.path.join(upload_root, safe_name))
        try:
            if os.path.commonpath([upload_root, resolved]) != upload_root:
                return None
        except ValueError:
            return None

        if resolved == upload_root:
            return None
        return resolved

    @staticmethod
    def file_exists(filename):
        file_path = ImageHandler.get_path(filename)
        return bool(file_path and os.path.isfile(file_path))

    @staticmethod
    def delete_file(filename):
        if not filename:
            return
        file_path = ImageHandler.get_path(filename)
        if file_path and os.path.isfile(file_path):
            try:
                os.remove(file_path)
            except OSError as e:
                logger.error(f"Error deleting file {filename}: {e}")

    @staticmethod
    def get_display_name(filename, keep_stage_prefix=False):
        """Strips the internal 32-char UUID prefix (and optionally stage prefix) for clean UI/download names."""
        if not filename:
            return ''
        stage = ''
        rest = filename
        for prefix in STAGE_PREFIXES:
            if rest.startswith(prefix):
                stage = prefix
                rest = rest[len(prefix):]
                break
        rest = _UUID_PREFIX_RE.sub('', rest, count=1)
        return f"{stage}{rest}" if keep_stage_prefix else rest

    @staticmethod
    def get_stage_badge(filename):
        """Returns (label, bulma_class) for a stored filename."""
        if not filename:
            return ('Original', 'is-light')
        if filename.startswith('purified_'):
            return ('Purified', 'is-success')
        if filename.startswith('optimized_'):
            return ('Optimized', 'is-info')
        if filename.startswith('formatted_'):
            return ('Edited', 'is-warning')
        if filename.startswith('watermarked_'):
            return ('Watermarked', 'is-link')
        return ('Original', 'is-light')

    @staticmethod
    def get_mime_type(file_path):
        """Detects the real image MIME type via Pillow."""
        try:
            with Image.open(file_path) as img:
                fmt = (img.format or 'JPEG').upper()
                return FORMAT_TO_MIME.get(fmt, f"image/{fmt.lower()}")
        except Exception:
            ext = os.path.splitext(file_path)[1].lstrip('.').upper()
            return FORMAT_TO_MIME.get(ext, 'application/octet-stream')

    @staticmethod
    def format_file_size(num_bytes):
        for unit in ('B', 'KB', 'MB', 'GB'):
            if num_bytes < 1024 or unit == 'GB':
                return f"{num_bytes:.1f} {unit}" if unit != 'B' else f"{num_bytes} B"
            num_bytes /= 1024.0
        return f"{num_bytes:.1f} GB"

    @staticmethod
    def get_image_info(file_path):
        """Returns lightweight image metadata (dimensions, format, size, ICC presence, mtime)."""
        info = {
            'width': None,
            'height': None,
            'format': 'Unknown',
            'mode': None,
            'size_bytes': 0,
            'size_human': '0 B',
            'has_icc': False,
            'mtime': 0,
            'mime_type': 'application/octet-stream',
        }
        try:
            stat = os.stat(file_path)
            info['size_bytes'] = stat.st_size
            info['size_human'] = ImageHandler.format_file_size(stat.st_size)
            info['mtime'] = stat.st_mtime_ns
            with Image.open(file_path) as img:
                info['width'], info['height'] = img.size
                fmt = (img.format or 'Unknown').upper()
                info['format'] = fmt
                info['mode'] = img.mode
                info['has_icc'] = 'icc_profile' in img.info
                info['mime_type'] = FORMAT_TO_MIME.get(fmt, f"image/{fmt.lower()}")
        except Exception as e:
            logger.debug(f"Could not inspect image info for {file_path}: {e}")
        return info

    @staticmethod
    def enforce_storage_limit():
        """Evicts oldest stored files when either file count or total disk bytes exceed limits."""
        upload_folder = current_app.config['UPLOAD_FOLDER']
        max_files = current_app.config.get('MAX_STORED_FILES', 100)
        max_bytes = current_app.config.get('MAX_STORAGE_BYTES', 500 * 1024 * 1024)

        if not os.path.exists(upload_folder):
            return

        files = []
        total_bytes = 0
        try:
            with os.scandir(upload_folder) as entries:
                for entry in entries:
                    if entry.is_file() and not entry.name.startswith('.tmp_'):
                        try:
                            st = entry.stat()
                            files.append((st.st_mtime, st.st_size, entry.path))
                            total_bytes += st.st_size
                        except OSError:
                            pass
        except OSError as e:
            logger.error(f"Error listing upload folder: {e}")
            return

        if len(files) < max_files and total_bytes < max_bytes:
            return

        files.sort(key=lambda item: item[0])
        remaining_count = len(files)

        for _, fsize, file_path in files:
            if remaining_count < max_files and total_bytes < max_bytes:
                break
            try:
                os.remove(file_path)
                remaining_count -= 1
                total_bytes -= fsize
            except FileNotFoundError:
                remaining_count -= 1
                total_bytes -= fsize
            except OSError as e:
                logger.error(f"Error removing old file {file_path}: {e}")

    @staticmethod
    def maybe_cleanup():
        """
        Triggers a non-blocking background cleanup based on probability and a
        minimum interval throttle, so web requests are never stalled by disk scans.
        """
        global _LAST_CLEANUP_TS

        prob = current_app.config.get('CLEANUP_PROBABILITY', 0.25)
        if random.random() >= prob:
            return

        min_interval = current_app.config.get('CLEANUP_MIN_INTERVAL_SECONDS', 30)
        now = time.monotonic()

        with _CLEANUP_LOCK:
            if now - _LAST_CLEANUP_TS < min_interval:
                return
            _LAST_CLEANUP_TS = now

        upload_folder = current_app.config['UPLOAD_FOLDER']
        max_age = current_app.config.get('MAX_FILE_AGE_SECONDS', 600)

        thread = threading.Thread(
            target=ImageHandler._cleanup_directory,
            args=(upload_folder, max_age),
            daemon=True,
        )
        thread.start()

    @staticmethod
    def cleanup_old_files(max_age_seconds=3600, upload_folder=None):
        """Synchronously removes expired files from UPLOAD_FOLDER."""
        folder = upload_folder or current_app.config['UPLOAD_FOLDER']
        ImageHandler._cleanup_directory(folder, max_age_seconds)

    @staticmethod
    def _cleanup_directory(upload_folder, max_age_seconds):
        if not upload_folder or not os.path.exists(upload_folder):
            return

        now = time.time()
        try:
            with os.scandir(upload_folder) as entries:
                file_entries = [e for e in entries if e.is_file()]

            if len(file_entries) > 100:
                file_entries = random.sample(file_entries, 100)

            for entry in file_entries:
                try:
                    age = now - entry.stat().st_mtime
                    # Leave active temp files alone unless orphaned (> 5 minutes old)
                    if entry.name.startswith('.tmp_') and age < 300:
                        continue
                    if age > max_age_seconds:
                        os.remove(entry.path)
                except OSError:
                    pass
        except Exception as e:
            logger.error(f"Error during cleanup: {e}")

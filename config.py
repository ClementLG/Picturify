import os
import secrets
import tempfile
from dotenv import load_dotenv

load_dotenv()


def _get_or_create_secret_key():
    env_key = os.environ.get('SECRET_KEY')
    if env_key:
        return env_key

    # Share a single generated secret across multi-worker Gunicorn processes
    key_path = os.path.join(tempfile.gettempdir(), 'picturify_secret.key')
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            generated = secrets.token_hex(32)
            os.write(fd, generated.encode('ascii'))
            return generated
        finally:
            os.close(fd)
    except FileExistsError:
        try:
            with open(key_path, 'r', encoding='ascii') as f:
                existing = f.read().strip()
                if existing:
                    return existing
        except OSError:
            pass
    except OSError:
        pass
    return secrets.token_hex(32)


def _get_int_env(name, default, min_val=None, max_val=None):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if min_val is not None:
        value = max(min_val, value)
    if max_val is not None:
        value = min(max_val, value)
    return value


def _get_float_env(name, default, min_val=None, max_val=None):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if min_val is not None:
        value = max(min_val, value)
    if max_val is not None:
        value = min(max_val, value)
    return value


class Config:
    # Secret key for session signing (use env var in production!)
    SECRET_KEY = _get_or_create_secret_key()

    # Directory where uploaded files are temporarily stored
    UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER') or os.path.join(
        os.path.abspath(os.path.dirname(__file__)), 'app', 'static', 'uploads'
    )

    # Max upload size (default 150 MB)
    MAX_CONTENT_LENGTH = _get_int_env('MAX_CONTENT_LENGTH', 150 * 1024 * 1024, min_val=1024 * 1024)

    # Allowed image extensions
    ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'tif', 'tiff', 'webp', 'heic', 'heif'}

    # Maximum number of files to keep in storage before cleanup triggers
    MAX_STORED_FILES = _get_int_env('MAX_STORED_FILES', 100, min_val=1)

    # Maximum number of files a user can upload in a single batch session
    MAX_BATCH_SIZE = _get_int_env('MAX_BATCH_SIZE', 10, min_val=1, max_val=100)

    # Probability (0-1) that a cleanup run triggers on a request
    CLEANUP_PROBABILITY = _get_float_env('CLEANUP_PROBABILITY', 0.25, min_val=0.0, max_val=1.0)

    # Minimum interval (in seconds) between background cleanup scans
    CLEANUP_MIN_INTERVAL_SECONDS = _get_int_env('CLEANUP_MIN_INTERVAL_SECONDS', 30, min_val=1)

    # How old a file must be (in seconds) to be considered for deletion
    MAX_FILE_AGE_SECONDS = _get_int_env('MAX_FILE_AGE_SECONDS', 600, min_val=60)

    # Output quality for re-encoded images (1-100).
    # 100 = Lossless container metadata ops where supported / best quality when re-encoding.
    IMAGE_QUALITY = _get_int_env('IMAGE_QUALITY', 100, min_val=1, max_val=100)

    # Image Processing: Chroma subsampling (0-2) when re-encoding JPEG.
    # 0 = 4:4:4 (Best, keeps all color info), 1 = 4:2:2, 2 = 4:2:0 (Standard JPEG).
    IMAGE_SUBSAMPLING = _get_int_env('IMAGE_SUBSAMPLING', 0, min_val=0, max_val=2)

    # Cookie hardening
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'

    @staticmethod
    def init_app(app):
        upload_folder = app.config.get('UPLOAD_FOLDER', Config.UPLOAD_FOLDER)
        os.makedirs(upload_folder, exist_ok=True)

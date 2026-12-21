import logging
import os
import secrets
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, 'instance')

_logger = logging.getLogger(__name__)


def _get_bool_env(name, default=False):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ('1', 'true', 'yes', 'on')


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


def _get_or_create_secret_key():
    env_key = os.environ.get('SECRET_KEY')
    if env_key:
        return env_key

    # Prefer writable private data directory (parent of UPLOAD_FOLDER if set, else instance/)
    upload_env = os.environ.get('UPLOAD_FOLDER')
    candidate_dirs = []
    if upload_env:
        candidate_dirs.append(os.path.dirname(os.path.abspath(upload_env)))
    candidate_dirs.append(INSTANCE_DIR)

    for key_dir in candidate_dirs:
        try:
            os.makedirs(key_dir, exist_ok=True)
            key_path = os.path.join(key_dir, '.secret_key')
            try:
                fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    generated = secrets.token_hex(32)
                    os.write(fd, generated.encode('ascii'))
                    _logger.warning(
                        "SECRET_KEY environment variable is not set; generated a local secret key."
                    )
                    return generated
                finally:
                    os.close(fd)
            except FileExistsError:
                with open(key_path, 'r', encoding='ascii') as f:
                    existing = f.read().strip()
                    if existing:
                        return existing
        except OSError:
            continue
    return secrets.token_hex(32)


class Config:
    # Secret key for session signing (ALWAYS set SECRET_KEY via env var in production!)
    SECRET_KEY = _get_or_create_secret_key()

    # Private upload directory OUTSIDE app/static/ so user photos are never publicly served
    UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER') or os.path.join(INSTANCE_DIR, 'uploads')

    # Max upload size (default 150 MB)
    MAX_CONTENT_LENGTH = _get_int_env('MAX_CONTENT_LENGTH', 150 * 1024 * 1024, min_val=1024 * 1024)

    # Allowed image extensions & matching Pillow formats (never SVG/PDF/EPS)
    ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'tif', 'tiff', 'webp', 'heic', 'heif'}
    ALLOWED_IMAGE_FORMATS = {'JPEG', 'PNG', 'WEBP', 'TIFF', 'HEIF'}

    # Anti-decompression-bomb pixel cap (default 50 MP — fits 45MP full-frame DSLRs safely)
    MAX_IMAGE_PIXELS = _get_int_env('MAX_IMAGE_PIXELS', 50_000_000, min_val=1_000_000, max_val=200_000_000)

    # Storage limits (both file count and total bytes to prevent disk exhaustion DoS)
    MAX_STORED_FILES = _get_int_env('MAX_STORED_FILES', 100, min_val=1)
    MAX_STORAGE_BYTES = _get_int_env('MAX_STORAGE_BYTES', 500 * 1024 * 1024, min_val=10 * 1024 * 1024)

    # Maximum number of files a user can upload in a single batch session
    MAX_BATCH_SIZE = _get_int_env('MAX_BATCH_SIZE', 10, min_val=1, max_val=100)

    # Rate limiting (sliding window per client IP)
    RATE_LIMIT_ENABLED = _get_bool_env('RATE_LIMIT_ENABLED', True)
    RATE_LIMIT_UPLOAD_PER_MIN = _get_int_env('RATE_LIMIT_UPLOAD_PER_MIN', 30, min_val=1)
    RATE_LIMIT_CHUNK_PER_MIN = _get_int_env('RATE_LIMIT_CHUNK_PER_MIN', 300, min_val=10)
    RATE_LIMIT_API_PER_MIN = _get_int_env('RATE_LIMIT_API_PER_MIN', 30, min_val=1)
    RATE_LIMIT_ACTION_PER_MIN = _get_int_env('RATE_LIMIT_ACTION_PER_MIN', 60, min_val=1)

    # Reverse proxy support (number of trusted reverse proxies in front of Gunicorn, e.g. 1 for Nginx/Traefik)
    PROXY_FIX_COUNT = _get_int_env('PROXY_FIX_COUNT', 1, min_val=0, max_val=5)

    # HTTPS & Cookie hardening (set FORCE_HTTPS=true / SESSION_COOKIE_SECURE=true in HTTPS production)
    FORCE_HTTPS = _get_bool_env('FORCE_HTTPS', False)
    SESSION_COOKIE_SECURE = _get_bool_env('SESSION_COOKIE_SECURE', FORCE_HTTPS)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    PERMANENT_SESSION_LIFETIME = _get_int_env('SESSION_LIFETIME_SECONDS', 7200, min_val=300)

    # Background cleanup configuration
    CLEANUP_PROBABILITY = _get_float_env('CLEANUP_PROBABILITY', 0.25, min_val=0.0, max_val=1.0)
    CLEANUP_MIN_INTERVAL_SECONDS = _get_int_env('CLEANUP_MIN_INTERVAL_SECONDS', 30, min_val=1)
    MAX_FILE_AGE_SECONDS = _get_int_env('MAX_FILE_AGE_SECONDS', 600, min_val=60)

    # Output quality for re-encoded images (1-100).
    # 100 = Lossless container metadata ops where supported / best quality when re-encoding.
    IMAGE_QUALITY = _get_int_env('IMAGE_QUALITY', 100, min_val=1, max_val=100)

    # Image Processing: Chroma subsampling (0-2) when re-encoding JPEG.
    IMAGE_SUBSAMPLING = _get_int_env('IMAGE_SUBSAMPLING', 0, min_val=0, max_val=2)

    @staticmethod
    def init_app(app):
        upload_folder = app.config.get('UPLOAD_FOLDER', Config.UPLOAD_FOLDER)
        os.makedirs(upload_folder, exist_ok=True)
        try:
            os.chmod(upload_folder, 0o700)
        except OSError:
            pass

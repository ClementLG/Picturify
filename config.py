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


def _get_mb_env_as_bytes(mb_env_name, legacy_bytes_env_name, default_mb, min_mb=1):
    """
    Reads a human-friendly MB env var (e.g. STORAGE_MAX_MB=500), falling back
    to legacy raw-bytes env var (e.g. MAX_STORAGE_BYTES) for backward compatibility.
    """
    raw_mb = os.environ.get(mb_env_name)
    if raw_mb is not None:
        try:
            mb = max(min_mb, int(raw_mb))
            return mb * 1024 * 1024
        except ValueError:
            pass
    if legacy_bytes_env_name and os.environ.get(legacy_bytes_env_name) is not None:
        return _get_int_env(legacy_bytes_env_name, default_mb * 1024 * 1024, min_val=min_mb * 1024 * 1024)
    return default_mb * 1024 * 1024


def _get_ttl_seconds(minutes_env_name, legacy_seconds_env_name, default_minutes, min_seconds=30):
    """
    Reads a human-friendly minutes env var (e.g. FILE_TTL_MINUTES=5), falling back
    to legacy seconds env var (e.g. MAX_FILE_AGE_SECONDS) for backward compatibility.
    """
    raw_min = os.environ.get(minutes_env_name)
    if raw_min is not None:
        try:
            secs = int(float(raw_min) * 60)
            return max(min_seconds, secs)
        except ValueError:
            pass
    if legacy_seconds_env_name and os.environ.get(legacy_seconds_env_name) is not None:
        return _get_int_env(legacy_seconds_env_name, default_minutes * 60, min_val=min_seconds)
    return default_minutes * 60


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
    # --- Security & Sessions ---
    SECRET_KEY = _get_or_create_secret_key()
    FORCE_HTTPS = _get_bool_env('FORCE_HTTPS', False)
    SESSION_COOKIE_SECURE = _get_bool_env('SESSION_COOKIE_SECURE', FORCE_HTTPS)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    PERMANENT_SESSION_LIFETIME = _get_int_env('SESSION_LIFETIME_SECONDS', 7200, min_val=300)
    # Fail-closed: only trust X-Forwarded-* headers when explicitly configured behind a reverse proxy
    PROXY_FIX_COUNT = _get_int_env('PROXY_FIX_COUNT', 0, min_val=0, max_val=5)

    # --- Private Upload Storage ---
    UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER') or os.path.join(INSTANCE_DIR, 'uploads')

    # Max single upload request / file size (default 150 MB)
    MAX_CONTENT_LENGTH = _get_mb_env_as_bytes('MAX_UPLOAD_MB', 'MAX_CONTENT_LENGTH', default_mb=150, min_mb=1)

    # Allowed image extensions (standard raster + AVIF + camera RAW) & Pillow formats
    ALLOWED_EXTENSIONS = {
        'png', 'jpg', 'jpeg', 'tif', 'tiff', 'webp', 'heic', 'heif', 'avif',
        'dng', 'cr2', 'cr3', 'nef', 'arw', 'orf', 'rw2', 'raf', 'pef',
    }
    ALLOWED_IMAGE_FORMATS = {'JPEG', 'PNG', 'WEBP', 'TIFF', 'HEIF', 'AVIF'}

    # Anti-decompression-bomb pixel cap (default 50 MP — fits 45MP full-frame DSLRs)
    MAX_IMAGE_PIXELS = _get_int_env('MAX_IMAGE_PIXELS', 50_000_000, min_val=1_000_000, max_val=200_000_000)

    # --- Smart Multi-User Storage & Cleanup Policy ---
    # Global storage caps (high watermark; sweeper evicts LRU down to STORAGE_TARGET_RATIO)
    MAX_STORAGE_BYTES = _get_mb_env_as_bytes('STORAGE_MAX_MB', 'MAX_STORAGE_BYTES', default_mb=500, min_mb=10)
    MAX_STORED_FILES = _get_int_env(
        'STORAGE_MAX_FILES',
        _get_int_env('MAX_STORED_FILES', 100, min_val=5),
        min_val=5,
    )
    # Fair-share quota per concurrent user session (prevents one user from evicting everyone else)
    MAX_SESSION_STORAGE_BYTES = _get_mb_env_as_bytes('SESSION_MAX_MB', None, default_mb=150, min_mb=5)
    MAX_BATCH_SIZE = _get_int_env('MAX_BATCH_SIZE', 10, min_val=1, max_val=100)

    # Sliding idle TTL: photos untouched for FILE_TTL_MINUTES are deleted automatically
    MAX_FILE_AGE_SECONDS = _get_ttl_seconds('FILE_TTL_MINUTES', 'MAX_FILE_AGE_SECONDS', default_minutes=5, min_seconds=30)
    # Abandoned partial chunk / temp files expire much faster (default 2 min)
    TEMP_FILE_TTL_SECONDS = _get_int_env('TEMP_FILE_TTL_SECONDS', 120, min_val=30)
    # Active-session protection: never evict another user's file touched within the last N seconds
    ACTIVE_FILE_GRACE_SECONDS = _get_int_env('ACTIVE_FILE_GRACE_SECONDS', 30, min_val=0)
    # Deterministic background sweeper cadence (in seconds)
    CLEANUP_INTERVAL_SECONDS = _get_int_env('CLEANUP_INTERVAL_SECONDS', 60, min_val=10)
    # Hysteresis target ratio when evicting under pressure (0.8 = free down to 80% of cap)
    STORAGE_TARGET_RATIO = 0.8

    # --- Rate Limiting (per client IP, sliding window) ---
    RATE_LIMIT_ENABLED = _get_bool_env('RATE_LIMIT_ENABLED', True)
    RATE_LIMIT_UPLOAD_PER_MIN = _get_int_env('RATE_LIMIT_UPLOAD_PER_MIN', 30, min_val=1)
    RATE_LIMIT_CHUNK_PER_MIN = _get_int_env('RATE_LIMIT_CHUNK_PER_MIN', 300, min_val=10)
    RATE_LIMIT_API_PER_MIN = _get_int_env('RATE_LIMIT_API_PER_MIN', 30, min_val=1)
    RATE_LIMIT_ACTION_PER_MIN = _get_int_env('RATE_LIMIT_ACTION_PER_MIN', 60, min_val=1)

    # --- Image Processing ---
    # 100 = True lossless container metadata ops where supported
    IMAGE_QUALITY = _get_int_env('IMAGE_QUALITY', 100, min_val=1, max_val=100)
    IMAGE_SUBSAMPLING = _get_int_env('IMAGE_SUBSAMPLING', 0, min_val=0, max_val=2)

    @staticmethod
    def init_app(app):
        upload_folder = app.config.get('UPLOAD_FOLDER', Config.UPLOAD_FOLDER)
        os.makedirs(upload_folder, exist_ok=True)
        try:
            os.chmod(upload_folder, 0o700)
        except OSError:
            pass

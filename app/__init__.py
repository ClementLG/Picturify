import gzip
import threading
from urllib.parse import urlparse

from flask import Flask, flash, jsonify, redirect, request, url_for
from flask_talisman import Talisman
from flask_wtf.csrf import CSRFError, CSRFProtect
from PIL import Image
from werkzeug.middleware.proxy_fix import ProxyFix

from config import Config


CONTENT_SECURITY_POLICY = {
    'default-src': ["'self'"],
    'script-src': ["'self'"],
    'style-src': ["'self'", "'unsafe-inline'"],
    'font-src': ["'self'"],
    'img-src': [
        "'self'",
        'data:',
        'blob:',
        'https://*.tile.openstreetmap.org',
    ],
    'connect-src': ["'self'"],
    'object-src': ["'none'"],
    'base-uri': ["'self'"],
    'frame-ancestors': ["'none'"],
    'form-action': ["'self'"],
}


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    # Cap Pillow decompression bomb threshold globally
    max_pixels = app.config.get('MAX_IMAGE_PIXELS', 50_000_000)
    Image.MAX_IMAGE_PIXELS = max_pixels

    # Respect X-Forwarded-* headers when deployed behind a reverse proxy (Nginx/Traefik/Caddy)
    proxy_count = app.config.get('PROXY_FIX_COUNT', 0)
    if proxy_count > 0:
        app.wsgi_app = ProxyFix(
            app.wsgi_app,
            x_for=proxy_count,
            x_proto=proxy_count,
            x_host=proxy_count,
            x_prefix=proxy_count,
        )

    # Security Plugins: CSRF + Strict Security Headers + Nonce-based CSP
    csrf = CSRFProtect(app)
    force_https = bool(app.config.get('FORCE_HTTPS', False))
    Talisman(
        app,
        content_security_policy=CONTENT_SECURITY_POLICY,
        content_security_policy_nonce_in=['script-src'],
        force_https=force_https,
        strict_transport_security=force_https,
        session_cookie_secure=bool(app.config.get('SESSION_COOKIE_SECURE', force_https)),
        frame_options='DENY',
        referrer_policy='strict-origin-when-cross-origin',
        permissions_policy={
            'camera': '()',
            'microphone': '()',
            'geolocation': '()',
            'payment': '()',
            'usb': '()',
            'browsing-topics': '()',
        },
    )

    config_class.init_app(app)

    from app.services.storage_manager import StorageManager
    StorageManager.start_sweeper(app)

    from app.main import main as main_blueprint
    app.register_blueprint(main_blueprint)

    from app.api import api as api_blueprint
    csrf.exempt(api_blueprint)
    app.register_blueprint(api_blueprint, url_prefix='/api/v1')

    _register_security_hooks(app)
    _register_error_handlers(app)

    return app


def _is_api_request():
    return request.path.startswith('/api/')


def _is_safe_redirect_url(target):
    """Prevents Open Redirects by ensuring target URL is strictly same-origin."""
    if not target:
        return False
    ref_url = urlparse(request.host_url)
    test_url = urlparse(target)
    return (
        test_url.scheme in ('http', 'https', '')
        and (test_url.netloc == '' or test_url.netloc == ref_url.netloc)
    )


_COMPRESSIBLE_MIMETYPES = frozenset({
    'text/html',
    'text/css',
    'application/javascript',
    'text/javascript',
    'image/svg+xml',
})
# Only compress public pages without reflected third-party photo metadata (prevents BREACH)
_COMPRESSIBLE_DYNAMIC_PATHS = frozenset({'/', '/about'})
_STATIC_GZIP_CACHE = {}
_STATIC_GZIP_CACHE_MAX = 64
_STATIC_GZIP_LOCK = threading.Lock()


def _register_security_hooks(app):
    @app.after_request
    def add_hardening_headers(response):
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cross-Origin-Opener-Policy'] = 'same-origin'
        response.headers['Cross-Origin-Resource-Policy'] = 'same-origin'

        is_static = request.path.startswith('/static/')
        if is_static:
            if request.path.startswith('/static/vendor/'):
                response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
            else:
                response.headers['Cache-Control'] = 'public, max-age=86400'
        else:
            # Prevent shared proxies or browsers from caching private photos/EXIF/API responses
            response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, private'
            response.headers['Pragma'] = 'no-cache'

        # Gzip-compress public static assets and public landing pages only (avoids BREACH on
        # authenticated/CSRF pages that reflect untrusted uploaded EXIF/XMP/IPTC metadata)
        can_compress_path = is_static or request.path in _COMPRESSIBLE_DYNAMIC_PATHS
        if (
            can_compress_path
            and 200 <= response.status_code < 300
            and response.status_code != 204
            and 'Content-Encoding' not in response.headers
            and response.mimetype in _COMPRESSIBLE_MIMETYPES
            and 'gzip' in request.headers.get('Accept-Encoding', '').lower()
        ):
            if response.direct_passthrough:
                response.direct_passthrough = False
            data = response.get_data()
            if len(data) >= 500:
                if is_static:
                    cache_key = (request.path, response.headers.get('ETag') or len(data))
                    with _STATIC_GZIP_LOCK:
                        compressed = _STATIC_GZIP_CACHE.get(cache_key)
                    if compressed is None:
                        compressed = gzip.compress(data, compresslevel=6)
                        with _STATIC_GZIP_LOCK:
                            if len(_STATIC_GZIP_CACHE) >= _STATIC_GZIP_CACHE_MAX:
                                _STATIC_GZIP_CACHE.clear()
                            _STATIC_GZIP_CACHE[cache_key] = compressed
                else:
                    compressed = gzip.compress(data, compresslevel=5)

                if len(compressed) < len(data):
                    response.set_data(compressed)
                    response.headers['Content-Encoding'] = 'gzip'
                    response.headers['Content-Length'] = str(len(compressed))
                    response.vary.add('Accept-Encoding')

        return response


def _register_error_handlers(app):
    @app.errorhandler(413)
    def request_entity_too_large(_error):
        max_mb = round(app.config.get('MAX_CONTENT_LENGTH', 0) / (1024 * 1024))
        msg = f'File upload exceeds the maximum allowed size ({max_mb} MB).'
        if _is_api_request():
            return jsonify({'error': msg}), 413
        flash(msg, 'danger')
        return redirect(url_for('main.index'))

    @app.errorhandler(429)
    def too_many_requests(_error):
        msg = 'Too many requests. Please wait a moment and try again.'
        if _is_api_request():
            return jsonify({'error': msg}), 429
        flash(msg, 'warning')
        return redirect(url_for('main.index'))

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        if _is_api_request():
            return jsonify({'error': error.description}), 400
        flash('Session expired or invalid security token. Please try again.', 'warning')
        ref = request.referrer
        if _is_safe_redirect_url(ref):
            return redirect(ref)
        return redirect(url_for('main.index'))

    @app.errorhandler(404)
    def not_found(_error):
        if _is_api_request():
            return jsonify({'error': 'Resource not found'}), 404
        flash('Page or file not found.', 'warning')
        return redirect(url_for('main.index'))

    @app.errorhandler(500)
    def internal_error(error):
        app.logger.error(f"Unhandled internal error: {error}")
        if _is_api_request():
            return jsonify({'error': 'Internal server error'}), 500
        flash('An unexpected error occurred while processing your request.', 'danger')
        return redirect(url_for('main.index'))

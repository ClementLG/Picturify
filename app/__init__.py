from flask import Flask, flash, jsonify, redirect, request, url_for
from flask_wtf.csrf import CSRFProtect, CSRFError
from flask_talisman import Talisman
from config import Config


def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    # Security Plugins
    csrf = CSRFProtect(app)
    # Enable Security Headers, disable CSP (for inline scripts/Leaflet) and HTTPS redirect
    Talisman(app, content_security_policy=None, force_https=False)

    config_class.init_app(app)

    from app.main import main as main_blueprint
    app.register_blueprint(main_blueprint)

    from app.api import api as api_blueprint
    csrf.exempt(api_blueprint)
    app.register_blueprint(api_blueprint, url_prefix='/api/v1')

    _register_error_handlers(app)

    return app


def _is_api_request():
    return request.path.startswith('/api/')


def _register_error_handlers(app):
    @app.errorhandler(413)
    def request_entity_too_large(_error):
        max_mb = round(app.config.get('MAX_CONTENT_LENGTH', 0) / (1024 * 1024))
        msg = f'File upload exceeds the maximum allowed size ({max_mb} MB).'
        if _is_api_request():
            return jsonify({'error': msg}), 413
        flash(msg, 'danger')
        return redirect(url_for('main.index'))

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        if _is_api_request():
            return jsonify({'error': error.description}), 400
        flash('Session expired or invalid security token. Please try again.', 'warning')
        return redirect(request.referrer or url_for('main.index'))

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

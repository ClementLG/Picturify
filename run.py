import os
from app import create_app

app = create_app()

if __name__ == '__main__':
    # Only enable debug mode when explicitly running in development
    is_dev = (
        os.environ.get('FLASK_ENV') == 'development'
        or os.environ.get('FLASK_DEBUG') == '1'
    )
    host = os.environ.get('FLASK_HOST', '127.0.0.1')
    port = int(os.environ.get('FLASK_PORT', '5000'))
    app.run(debug=is_dev, host=host, port=port)

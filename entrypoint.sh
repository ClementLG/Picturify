#!/bin/sh
set -e

if [ "$FLASK_ENV" = "development" ]; then
    echo "Starting in DEBUG mode with Flask development server..."
    exec python run.py
else
    echo "Starting in PRODUCTION mode with Gunicorn..."
    exec gunicorn \
        --bind 0.0.0.0:5000 \
        --workers 4 \
        --threads 4 \
        --worker-class gthread \
        --timeout 120 \
        --graceful-timeout 30 \
        --keep-alive 5 \
        --max-requests 1000 \
        --max-requests-jitter 100 \
        --limit-request-line 4094 \
        --limit-request-fields 100 \
        run:app
fi

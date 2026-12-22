"""
Thread-safe, bounded-memory sliding-window rate limiter for Flask endpoints.
Works with ProxyFix (uses request.remote_addr) and requires no external infrastructure.
"""

from collections import deque
from functools import wraps
import threading
import time

from flask import current_app, flash, jsonify, redirect, request, url_for


_MAX_TRACKED_KEYS = 10_000


class SlidingWindowRateLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._hits = {}
        self._last_prune = time.monotonic()

    def is_allowed(self, key, limit, window_seconds=60):
        """
        Records a hit for `key` if under `limit` within `window_seconds`.
        Returns (allowed: bool, retry_after_seconds: int).
        """
        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            # Periodic pruning to bound memory even under IP-spray attacks
            if (now - self._last_prune) > 60 or len(self._hits) > _MAX_TRACKED_KEYS:
                self._prune(cutoff)
                self._last_prune = now

            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= limit:
                retry_after = max(1, int(window_seconds - (now - bucket[0])) + 1)
                return False, retry_after

            bucket.append(now)
            return True, 0

    def _prune(self, cutoff):
        stale_keys = []
        for k, bucket in self._hits.items():
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if not bucket:
                stale_keys.append(k)
        for k in stale_keys:
            del self._hits[k]
        # Hard cap if still too large
        if len(self._hits) > _MAX_TRACKED_KEYS:
            for k in list(self._hits.keys())[:len(self._hits) - _MAX_TRACKED_KEYS]:
                del self._hits[k]

    def reset(self):
        with self._lock:
            self._hits.clear()


rate_limiter = SlidingWindowRateLimiter()


def rate_limit(scope, limit_config_key, default_limit=30, window_seconds=60):
    """Decorator applying per-IP rate limiting to a Flask route."""
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            if not current_app.config.get('RATE_LIMIT_ENABLED', True):
                return fn(*args, **kwargs)

            limit = int(current_app.config.get(limit_config_key, default_limit))
            client_ip = request.remote_addr or 'unknown'
            key = f"{scope}:{client_ip}"
            allowed, retry_after = rate_limiter.is_allowed(key, limit, window_seconds)

            if not allowed:
                wants_json = (
                    request.path.startswith('/api/')
                    or request.path.startswith('/session/')
                    or request.is_json
                )
                if wants_json:
                    resp = jsonify({'error': 'Rate limit exceeded. Please try again later.'})
                    resp.status_code = 429
                    resp.headers['Retry-After'] = str(retry_after)
                    return resp
                flash('Too many requests. Please wait a moment before trying again.', 'warning')
                resp = redirect(url_for('main.index'))
                resp.headers['Retry-After'] = str(retry_after)
                return resp

            return fn(*args, **kwargs)
        return wrapped
    return decorator

"""
Smart, concurrency-safe storage and cleanup manager for Picturify.

Features:
- Deterministic background sweeper daemon (cleans idle photos even with zero traffic).
- Multi-worker coordination via stamp file (prevents 4 Gunicorn workers scanning simultaneously).
- 3-pass cleanup:
    1. Fast expiry of abandoned .tmp_* / .part files (TEMP_FILE_TTL_SECONDS).
    2. Sliding idle TTL expiry of inactive photos (MAX_FILE_AGE_SECONDS).
    3. Hysteresis LRU eviction down to 80% of quota while protecting actively-used files
       within ACTIVE_FILE_GRACE_SECONDS so concurrent users never lose active photos.
- Fair-share per-session storage quotas (one user evicts only their own oldest files).
"""

import logging
import os
import threading
import time

from flask import current_app, has_app_context


logger = logging.getLogger(__name__)

_SWEEPER_LOCK = threading.Lock()
_STARTED_FOLDERS = set()


class StorageManager:
    @staticmethod
    def touch(file_path):
        """Refreshes a file's mtime to extend its sliding idle TTL while the owner is active."""
        if not file_path:
            return
        try:
            os.utime(file_path, None)
        except OSError:
            pass

    @staticmethod
    def get_usage(upload_folder):
        """Returns (file_count, total_bytes) of non-temp stored files."""
        if not upload_folder or not os.path.isdir(upload_folder):
            return 0, 0
        count = 0
        total_bytes = 0
        try:
            with os.scandir(upload_folder) as entries:
                for entry in entries:
                    if not entry.is_file() or entry.name.startswith('.tmp_'):
                        continue
                    try:
                        total_bytes += entry.stat().st_size
                        count += 1
                    except OSError:
                        pass
        except OSError:
            pass
        return count, total_bytes

    @staticmethod
    def sweep(
        upload_folder=None,
        file_ttl=None,
        temp_ttl=None,
        max_files=None,
        max_bytes=None,
        active_grace=None,
        target_ratio=None,
        reserve_bytes=0,
        reserve_files=0,
    ):
        """
        Runs a deterministic 3-pass cleanup:
          1. Remove expired temporary/chunk files (.tmp_*).
          2. Remove expired idle user photos (age > file_ttl).
          3. If still above quota (including any requested reservation), evict LRU files
             older than `active_grace` down to `target_ratio` (default 80% hysteresis).
        """
        cfg = current_app.config if has_app_context() else {}
        folder = upload_folder or cfg.get('UPLOAD_FOLDER')
        if not folder or not os.path.isdir(folder):
            return {
                'removed_temp': 0,
                'removed_expired': 0,
                'removed_lru': 0,
                'remaining_files': 0,
                'remaining_bytes': 0,
            }

        file_ttl = cfg.get('MAX_FILE_AGE_SECONDS', 300) if file_ttl is None else file_ttl
        temp_ttl = cfg.get('TEMP_FILE_TTL_SECONDS', 120) if temp_ttl is None else temp_ttl
        max_files = cfg.get('MAX_STORED_FILES', 100) if max_files is None else max_files
        max_bytes = cfg.get('MAX_STORAGE_BYTES', 500 * 1024 * 1024) if max_bytes is None else max_bytes
        active_grace = cfg.get('ACTIVE_FILE_GRACE_SECONDS', 30) if active_grace is None else active_grace
        target_ratio = cfg.get('STORAGE_TARGET_RATIO', 0.8) if target_ratio is None else target_ratio

        now = time.time()
        removed_temp = 0
        removed_expired = 0
        removed_lru = 0
        live_files = []  # (mtime, size, path)
        total_bytes = 0

        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not entry.is_file():
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue

                    age = now - st.st_mtime

                    # Pass 1: Abandoned temp/chunk files expire quickly
                    if entry.name.startswith('.tmp_'):
                        if age >= temp_ttl:
                            try:
                                os.remove(entry.path)
                                removed_temp += 1
                            except OSError:
                                pass
                        continue

                    # Pass 2: Idle user photos past sliding TTL
                    if age >= file_ttl:
                        try:
                            os.remove(entry.path)
                            removed_expired += 1
                        except OSError:
                            pass
                        continue

                    live_files.append((st.st_mtime, st.st_size, entry.path))
                    total_bytes += st.st_size
        except OSError as e:
            logger.error(f"Storage sweep failed for {folder}: {e}")

        # Pass 3: Pressure-based LRU eviction with hysteresis & active-user grace protection
        needs_eviction = (
            (len(live_files) + reserve_files) > max_files
            or (total_bytes + reserve_bytes) > max_bytes
        )

        if needs_eviction and live_files:
            target_files = max(0, min(max_files - reserve_files, int(max_files * target_ratio)))
            target_bytes = max(0, min(max_bytes - reserve_bytes, int(max_bytes * target_ratio)))

            # Least recently used first
            live_files.sort(key=lambda item: item[0])
            kept = []
            remaining_count = len(live_files)

            for mtime, size, path in live_files:
                over_target = remaining_count > target_files or total_bytes > target_bytes
                is_protected = (now - mtime) < active_grace

                if over_target and not is_protected:
                    try:
                        os.remove(path)
                        removed_lru += 1
                        remaining_count -= 1
                        total_bytes -= size
                        continue
                    except FileNotFoundError:
                        remaining_count -= 1
                        total_bytes -= size
                        continue
                    except OSError:
                        pass
                kept.append((mtime, size, path))

            live_files = kept

        total_removed = removed_temp + removed_expired + removed_lru
        if total_removed > 0:
            logger.info(
                "Storage sweep cleaned %d files (temp=%d, expired=%d, lru=%d); remaining=%d (%.1f MB)",
                total_removed,
                removed_temp,
                removed_expired,
                removed_lru,
                len(live_files),
                total_bytes / (1024 * 1024),
            )

        return {
            'removed_temp': removed_temp,
            'removed_expired': removed_expired,
            'removed_lru': removed_lru,
            'remaining_files': len(live_files),
            'remaining_bytes': total_bytes,
        }

    @staticmethod
    def ensure_capacity(incoming_bytes=0, incoming_files=1, upload_folder=None):
        """
        Ensures global storage has room for an incoming upload without evicting
        concurrent users' recently-active files. Returns True if space is available.
        """
        cfg = current_app.config if has_app_context() else {}
        folder = upload_folder or cfg.get('UPLOAD_FOLDER')
        max_files = cfg.get('MAX_STORED_FILES', 100)
        max_bytes = cfg.get('MAX_STORAGE_BYTES', 500 * 1024 * 1024)

        count, total_bytes = StorageManager.get_usage(folder)
        if (count + incoming_files) <= max_files and (total_bytes + incoming_bytes) <= max_bytes:
            return True

        summary = StorageManager.sweep(
            upload_folder=folder,
            reserve_bytes=incoming_bytes,
            reserve_files=incoming_files,
        )
        return (
            (summary['remaining_files'] + incoming_files) <= max_files
            and (summary['remaining_bytes'] + incoming_bytes) <= max_bytes
        )

    @staticmethod
    def enforce_session_quota(
        owned_filenames,
        upload_folder=None,
        max_session_bytes=None,
        protected_filenames=None,
    ):
        """
        Enforces a fair-share disk budget per user session by evicting ONLY this
        session's oldest unprotected files when over `max_session_bytes`.
        Returns the list of filenames removed from disk.
        """
        if not owned_filenames:
            return []

        cfg = current_app.config if has_app_context() else {}
        folder = upload_folder or cfg.get('UPLOAD_FOLDER')
        if not folder or not os.path.isdir(folder):
            return []

        if max_session_bytes is None:
            max_session_bytes = cfg.get('MAX_SESSION_STORAGE_BYTES', 150 * 1024 * 1024)

        protected = set(protected_filenames or ())
        entries = []
        session_bytes = 0

        for fname in owned_filenames:
            fpath = os.path.join(folder, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                st = os.stat(fpath)
                entries.append((st.st_mtime, st.st_size, fname, fpath))
                session_bytes += st.st_size
            except OSError:
                continue

        if session_bytes <= max_session_bytes:
            return []

        # Evict oldest unprotected files of THIS session first
        entries.sort(key=lambda item: item[0])
        evicted = []
        for _, size, fname, fpath in entries:
            if session_bytes <= max_session_bytes:
                break
            if fname in protected:
                continue
            try:
                os.remove(fpath)
                evicted.append(fname)
                session_bytes -= size
            except FileNotFoundError:
                evicted.append(fname)
                session_bytes -= size
            except OSError:
                pass

        return evicted

    @staticmethod
    def _should_worker_sweep(upload_folder, interval_seconds):
        """
        Coordinates multiple Gunicorn workers using a lightweight timestamp file
        so only one worker performs the periodic directory scan per interval.
        """
        parent = os.path.dirname(os.path.abspath(upload_folder))
        stamp_path = os.path.join(parent, '.cleanup_stamp')
        now = time.time()
        min_gap = max(5.0, interval_seconds * 0.8)

        try:
            if os.path.exists(stamp_path):
                age = now - os.stat(stamp_path).st_mtime
                if age < min_gap:
                    return False
            with open(stamp_path, 'wb') as f:
                f.write(str(int(now)).encode('ascii'))
            return True
        except OSError:
            return True

    @staticmethod
    def start_sweeper(app):
        """
        Starts a deterministic background sweeper daemon thread for `app`.
        Safe across multiple Gunicorn workers and automatically disabled during tests.
        """
        if app.config.get('TESTING'):
            return

        upload_folder = os.path.abspath(app.config['UPLOAD_FOLDER'])
        interval = int(app.config.get('CLEANUP_INTERVAL_SECONDS', 60))
        sweep_cfg = {
            'upload_folder': upload_folder,
            'file_ttl': int(app.config.get('MAX_FILE_AGE_SECONDS', 300)),
            'temp_ttl': int(app.config.get('TEMP_FILE_TTL_SECONDS', 120)),
            'max_files': int(app.config.get('MAX_STORED_FILES', 100)),
            'max_bytes': int(app.config.get('MAX_STORAGE_BYTES', 500 * 1024 * 1024)),
            'active_grace': int(app.config.get('ACTIVE_FILE_GRACE_SECONDS', 30)),
            'target_ratio': float(app.config.get('STORAGE_TARGET_RATIO', 0.8)),
        }

        with _SWEEPER_LOCK:
            if upload_folder in _STARTED_FOLDERS:
                return
            _STARTED_FOLDERS.add(upload_folder)

        def _loop():
            # Run an initial sweep shortly after boot to clean leftover files from previous restarts
            time.sleep(min(5, interval))
            while True:
                try:
                    if StorageManager._should_worker_sweep(upload_folder, interval):
                        StorageManager.sweep(**sweep_cfg)
                except Exception as e:
                    logger.error(f"Background sweeper error: {e}")
                time.sleep(interval)

        thread = threading.Thread(target=_loop, name='picturify-sweeper', daemon=True)
        thread.start()

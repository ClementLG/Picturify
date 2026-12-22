import io
import os
import shutil
import unittest
import zipfile

from PIL import Image
import piexif

from app import create_app
from app.services.rate_limiter import rate_limiter
from config import Config
from tests.utils import create_dummy_image, get_exif_data, get_srgb_icc_profile


class TestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    CLEANUP_PROBABILITY = 0.0
    RATE_LIMIT_ENABLED = False
    PROXY_FIX_COUNT = 0
    UPLOAD_FOLDER = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tests', 'uploads'
    )


class TestRoutes(unittest.TestCase):
    def setUp(self):
        self.app = create_app(TestConfig)
        self.client = self.app.test_client()
        self.app_context = self.app.app_context()
        self.app_context.push()

        os.makedirs(TestConfig.UPLOAD_FOLDER, exist_ok=True)

    def tearDown(self):
        self.app_context.pop()
        if os.path.exists(TestConfig.UPLOAD_FOLDER):
            shutil.rmtree(TestConfig.UPLOAD_FOLDER, ignore_errors=True)

    def test_upload_analyze_with_rationals_and_gps_json(self):
        """API /analyze must serialize real EXIF rationals (FNumber, ExposureTime, GPS) to valid JSON."""
        filename = os.path.join(TestConfig.UPLOAD_FOLDER, 'test_real_exif.jpg')
        exif_dict = {
            '0th': {piexif.ImageIFD.Make: b'Canon', piexif.ImageIFD.Model: b'EOS R5'},
            'Exif': {
                piexif.ExifIFD.FNumber: (28, 10),
                piexif.ExifIFD.ExposureTime: (1, 500),
                piexif.ExifIFD.ISOSpeedRatings: 200,
            },
            'GPS': {
                piexif.GPSIFD.GPSLatitude: ((48, 1), (51, 1), (2400, 100)),
                piexif.GPSIFD.GPSLatitudeRef: b'N',
                piexif.GPSIFD.GPSLongitude: ((2, 1), (21, 1), (800, 100)),
                piexif.GPSIFD.GPSLongitudeRef: b'E',
            },
        }
        create_dummy_image(filename, exif_data=exif_dict, icc_profile=get_srgb_icc_profile())

        with open(filename, 'rb') as img:
            response = self.client.post(
                '/api/v1/analyze',
                data={'image': (img, 'test_real_exif.jpg')},
                content_type='multipart/form-data',
            )

        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertIn('filename', payload)
        self.assertIn('exif_data', payload)
        self.assertEqual(payload['exif_data'].get('Make'), 'Canon')
        self.assertAlmostEqual(payload['exif_data'].get('FNumber'), 2.8, places=2)
        self.assertIsNotNone(payload.get('gps'))
        self.assertAlmostEqual(payload['gps']['lat'], 48.8567, places=3)
        self.assertTrue(payload['image_info']['has_icc'])

    def test_api_purify_preserves_mime_types_and_strips_exif(self):
        """API /purify must return the actual image MIME type (JPEG, PNG, WebP) and strip EXIF."""
        cases = [
            ('test_exif.jpg', 'JPEG', 'image/jpeg'),
            ('test_exif.png', 'PNG', 'image/png'),
            ('test_exif.webp', 'WEBP', 'image/webp'),
        ]
        exif_dict = {'0th': {piexif.ImageIFD.Make: b'TestCamera'}}

        for fname, fmt, expected_mime in cases:
            path = os.path.join(TestConfig.UPLOAD_FOLDER, fname)
            create_dummy_image(path, format=fmt, exif_data=exif_dict)

            with open(path, 'rb') as img:
                response = self.client.post(
                    '/api/v1/purify',
                    data={'image': (img, fname)},
                    content_type='multipart/form-data',
                )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, expected_mime)
            with Image.open(io.BytesIO(response.data)) as out_img:
                self.assertEqual(out_img.format, fmt)
                self.assertNotIn('exif', out_img.info)

    def test_api_purify_compression_option(self):
        """API /purify supports explicit quality compression when requested."""
        src = os.path.join(TestConfig.UPLOAD_FOLDER, 'compress.jpg')
        create_dummy_image(src, format='JPEG', size=(400, 400), quality=100)

        with open(src, 'rb') as img:
            resp_lossless = self.client.post(
                '/api/v1/purify',
                data={'image': (img, 'compress.jpg'), 'quality': '100'},
                content_type='multipart/form-data',
            )
        with open(src, 'rb') as img:
            resp_compressed = self.client.post(
                '/api/v1/purify',
                data={'image': (img, 'compress.jpg'), 'quality': '60'},
                content_type='multipart/form-data',
            )

        self.assertEqual(resp_lossless.status_code, 200)
        self.assertEqual(resp_compressed.status_code, 200)
        self.assertLess(len(resp_compressed.data), len(resp_lossless.data))

    def test_web_single_workflow_and_download(self):
        """Full single-image web workflow: upload -> edit -> watermark -> purify -> download -> finish."""
        src = os.path.join(TestConfig.UPLOAD_FOLDER, 'workflow.jpg')
        exif_dict = {'0th': {piexif.ImageIFD.Make: b'Leica'}}
        create_dummy_image(src, format='JPEG', size=(160, 120), exif_data=exif_dict)

        with open(src, 'rb') as f:
            resp = self.client.post('/', data={'image': (f, 'workflow.jpg')}, content_type='multipart/form-data')
        self.assertEqual(resp.status_code, 302)
        self.assertIn('/result/', resp.location)
        uploaded_name = resp.location.rsplit('/result/', 1)[1]

        # View result page
        page = self.client.get(f'/result/{uploaded_name}')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'Leica', page.data)

        # Edit EXIF
        edit_resp = self.client.post(
            f'/edit/{uploaded_name}',
            data={'Artist': 'Alice', 'Copyright': '© 2026 Alice'},
        )
        self.assertEqual(edit_resp.status_code, 302)
        edited_name = edit_resp.location.rsplit('/result/', 1)[1]

        # Download lossless
        with self.client.get(f'/download/{edited_name}') as dl_resp:
            self.assertEqual(dl_resp.status_code, 200)
            self.assertIn('formatted_workflow.jpg', dl_resp.headers.get('Content-Disposition', ''))

        # Purify
        purify_resp = self.client.post(f'/purify/{edited_name}', data={'quality': '100'})
        self.assertEqual(purify_resp.status_code, 302)
        purified_name = purify_resp.location.rsplit('/result/', 1)[1].split('?')[0]
        self.assertIsNone(get_exif_data(os.path.join(TestConfig.UPLOAD_FOLDER, purified_name)))

        # Finish cleans up
        fin_resp = self.client.post(f'/finish/{purified_name}')
        self.assertEqual(fin_resp.status_code, 302)
        self.assertFalse(os.path.exists(os.path.join(TestConfig.UPLOAD_FOLDER, purified_name)))

    def test_batch_workflow_syncs_single_edits_and_zips_cleanly(self):
        """Editing a single photo from a batch must keep it in session['batch_files'] and ZIP must succeed."""
        p1 = os.path.join(TestConfig.UPLOAD_FOLDER, 'a.jpg')
        p2 = os.path.join(TestConfig.UPLOAD_FOLDER, 'b.png')
        exif_dict = {'0th': {piexif.ImageIFD.Make: b'Olympus'}}
        create_dummy_image(p1, format='JPEG', exif_data=exif_dict)
        create_dummy_image(p2, format='PNG', exif_data=exif_dict)

        with open(p1, 'rb') as f1, open(p2, 'rb') as f2:
            resp = self.client.post(
                '/',
                data={'image': [(f1, 'a.jpg'), (f2, 'b.png')]},
                content_type='multipart/form-data',
            )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.location.endswith('/batch_result'))

        with self.client.session_transaction() as sess:
            batch = list(sess.get('batch_files', []))
        self.assertEqual(len(batch), 2)

        # Edit first file individually from result page -> session batch must update, not drop it!
        first_file = batch[0]
        edit_resp = self.client.post(f'/edit/{first_file}', data={'Artist': 'BatchAuthor'})
        self.assertEqual(edit_resp.status_code, 302)
        updated_first = edit_resp.location.rsplit('/result/', 1)[1]

        with self.client.session_transaction() as sess:
            updated_batch = list(sess.get('batch_files', []))
        self.assertEqual(len(updated_batch), 2)
        self.assertIn(updated_first, updated_batch)
        self.assertNotIn(first_file, updated_batch)

        # Batch purify all
        act_resp = self.client.post('/batch_action', data={'action': 'purify', 'quality': '100'})
        self.assertEqual(act_resp.status_code, 302)

        # Download ZIP
        zip_resp = self.client.post('/download_batch')
        self.assertEqual(zip_resp.status_code, 200)
        self.assertEqual(zip_resp.mimetype, 'application/zip')
        with zipfile.ZipFile(io.BytesIO(zip_resp.data), 'r') as zf:
            names = zf.namelist()
            self.assertEqual(len(names), 2)
            self.assertIn('purified_a.jpg', names)
            self.assertIn('purified_b.png', names)
            # Verify ZIP_STORED (no wasted deflate compression on images)
            for info in zf.infolist():
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)

    def test_security_idor_protection_and_private_preview(self):
        """A different session (User B) must not view, preview, download, edit, or delete User A's photo."""
        src = os.path.join(TestConfig.UPLOAD_FOLDER, 'private.jpg')
        create_dummy_image(src, format='JPEG', exif_data={'0th': {piexif.ImageIFD.Make: b'Canon'}})

        user_a = self.app.test_client()
        user_b = self.app.test_client()

        with open(src, 'rb') as f:
            resp = user_a.post('/', data={'image': (f, 'private.jpg')}, content_type='multipart/form-data')
        self.assertEqual(resp.status_code, 302)
        fname = resp.location.rsplit('/result/', 1)[1]

        # Owner (User A) can preview & download
        with user_a.get(f'/preview/{fname}') as r:
            self.assertEqual(r.status_code, 200)
            self.assertIn('no-store', r.headers.get('Cache-Control', ''))
            self.assertEqual(r.headers.get('X-Content-Type-Options'), 'nosniff')

        # Attacker (User B) is blocked on every single endpoint
        self.assertEqual(user_b.get(f'/preview/{fname}').status_code, 404)
        self.assertEqual(user_b.get(f'/download/{fname}').status_code, 404)
        self.assertEqual(user_b.get(f'/result/{fname}').status_code, 302)
        self.assertEqual(user_b.post(f'/edit/{fname}', data={'Artist': 'Hacker'}).status_code, 302)
        self.assertEqual(user_b.post(f'/purify/{fname}').status_code, 302)
        self.assertEqual(user_b.post(f'/finish/{fname}').status_code, 302)

        # User A's file must still exist untouched after User B's attempts
        self.assertTrue(os.path.isfile(os.path.join(TestConfig.UPLOAD_FOLDER, fname)))

    def test_security_headers_nonce_csp_and_spoofed_upload_rejection(self):
        """Responses must send strict nonce-based CSP and security headers, and reject spoofed SVG/HTML uploads."""
        resp = self.client.get('/')
        self.assertEqual(resp.status_code, 200)
        csp = resp.headers.get('Content-Security-Policy', '')
        self.assertIn('nonce-', csp)
        self.assertIn("object-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        # Ensure script-src does NOT allow unsafe-inline
        script_part = [p for p in csp.split(';') if 'script-src' in p][0]
        self.assertNotIn('unsafe-inline', script_part)
        self.assertEqual(resp.headers.get('X-Frame-Options'), 'DENY')
        self.assertEqual(resp.headers.get('X-Content-Type-Options'), 'nosniff')
        self.assertEqual(resp.headers.get('Cross-Origin-Opener-Policy'), 'same-origin')
        self.assertEqual(resp.headers.get('Cross-Origin-Resource-Policy'), 'same-origin')
        self.assertIn('camera=()', resp.headers.get('Permissions-Policy', ''))

        # Spoofed SVG/HTML disguised as .jpg must be rejected
        svg_payload = io.BytesIO(b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>')
        bad = self.client.post(
            '/api/v1/analyze',
            data={'image': (svg_payload, 'evil.jpg')},
            content_type='multipart/form-data',
        )
        self.assertEqual(bad.status_code, 400)

    def test_security_api_rate_limit_and_zero_disk_leak(self):
        """API /analyze must clean up temp files immediately and enforce rate limits with 429 + Retry-After."""
        rate_limiter.reset()
        self.app.config['RATE_LIMIT_ENABLED'] = True
        self.app.config['RATE_LIMIT_API_PER_MIN'] = 2

        src = os.path.join(TestConfig.UPLOAD_FOLDER, 'rl.jpg')
        create_dummy_image(src, format='JPEG')
        raw_bytes = open(src, 'rb').read()
        os.remove(src)

        for _ in range(2):
            r = self.client.post(
                '/api/v1/analyze',
                data={'image': (io.BytesIO(raw_bytes), 'rl.jpg')},
                content_type='multipart/form-data',
            )
            self.assertEqual(r.status_code, 200)

        # Verify zero leftover files after stateless /api/v1/analyze
        self.assertEqual(os.listdir(TestConfig.UPLOAD_FOLDER), [])

        # 3rd request within window must be throttled with 429 + Retry-After
        r3 = self.client.post(
            '/api/v1/analyze',
            data={'image': (io.BytesIO(raw_bytes), 'rl.jpg')},
            content_type='multipart/form-data',
        )
        self.assertEqual(r3.status_code, 429)
        self.assertIn('Retry-After', r3.headers)

    def test_security_csrf_error_blocks_open_redirect(self):
        """CSRF error handler must never redirect to an external Referer URL."""
        class CsrfTestConfig(TestConfig):
            WTF_CSRF_ENABLED = True

        csrf_app = create_app(CsrfTestConfig)
        client = csrf_app.test_client()
        resp = client.post('/', headers={'Referer': 'https://evil.example/phish'})
        self.assertEqual(resp.status_code, 302)
        self.assertNotIn('evil.example', resp.location)

    def test_chunked_upload_reassembly_idempotent_retry_and_abort(self):
        """Chunked upload must reassemble multi-chunk photos losslessly, tolerate retried chunks, and clean up on abort."""
        src = os.path.join(TestConfig.UPLOAD_FOLDER, 'chunk_src.jpg')
        exif_dict = {'0th': {piexif.ImageIFD.Make: b'Nikon', piexif.ImageIFD.Model: b'Z8'}}
        create_dummy_image(src, format='JPEG', size=(240, 180), exif_data=exif_dict, icc_profile=get_srgb_icc_profile())
        raw_bytes = open(src, 'rb').read()
        with Image.open(src) as orig:
            orig_pixels = list(orig.getdata())
        os.remove(src)

        # 1. Init chunked upload
        init_resp = self.client.post('/upload/init', json={'file_count': 1})
        self.assertEqual(init_resp.status_code, 200)
        token = init_resp.get_json()['upload_token']

        # Split photo into 3 tiny chunks and intentionally RETRY chunk 1 twice (simulating slow/flaky link)
        chunk_size = max(1, len(raw_bytes) // 3)
        chunks = [raw_bytes[i:i + chunk_size] for i in range(0, len(raw_bytes), chunk_size)]
        file_id = 'a' * 32

        send_order = list(range(len(chunks)))
        if len(chunks) > 1:
            send_order.insert(1, 1)  # duplicate retry of chunk 1

        saved_name = None
        for idx in send_order:
            r = self.client.post(
                '/upload/chunk',
                data={
                    'upload_token': token,
                    'file_id': file_id,
                    'filename': 'big_photo.jpg',
                    'chunk_index': str(idx),
                    'total_chunks': str(len(chunks)),
                    'chunk_size': str(chunk_size),
                    'chunk': (io.BytesIO(chunks[idx]), 'chunk.bin'),
                },
                content_type='multipart/form-data',
            )
            self.assertEqual(r.status_code, 200)
            body = r.get_json()
            if idx == len(chunks) - 1:
                self.assertEqual(body['status'], 'file_complete')
                saved_name = body['filename']
            else:
                self.assertEqual(body['status'], 'chunk_ok')

        self.assertIsNotNone(saved_name)

        # 2. Complete upload -> returns redirect to /result/<saved_name> and pixels/EXIF are intact
        done_resp = self.client.post('/upload/complete', json={'upload_token': token})
        self.assertEqual(done_resp.status_code, 200)
        redirect_url = done_resp.get_json()['redirect']
        self.assertIn(f'/result/{saved_name}', redirect_url)

        saved_path = os.path.join(TestConfig.UPLOAD_FOLDER, saved_name)
        with Image.open(saved_path) as img:
            self.assertEqual(list(img.getdata()), orig_pixels)
        self.assertEqual(get_exif_data(saved_path)['0th'][piexif.ImageIFD.Make], b'Nikon')

        # 3. Abort cleans up partial .part files
        init2 = self.client.post('/upload/init', json={'file_count': 1})
        token2 = init2.get_json()['upload_token']
        self.client.post(
            '/upload/chunk',
            data={
                'upload_token': token2,
                'file_id': 'b' * 32,
                'filename': 'aborted.jpg',
                'chunk_index': '0',
                'total_chunks': '3',
                'chunk_size': str(chunk_size),
                'chunk': (io.BytesIO(chunks[0]), 'chunk.bin'),
            },
            content_type='multipart/form-data',
        )
        abort_resp = self.client.post('/upload/abort', json={'upload_token': token2})
        self.assertEqual(abort_resp.status_code, 200)
        remaining_parts = [f for f in os.listdir(TestConfig.UPLOAD_FOLDER) if f.endswith('.part')]
        self.assertEqual(remaining_parts, [])

        # 4. Cannot abuse a single upload_token to upload more distinct file_ids than file_count
        init3 = self.client.post('/upload/init', json={'file_count': 1})
        token3 = init3.get_json()['upload_token']
        r_ok = self.client.post(
            '/upload/chunk',
            data={
                'upload_token': token3,
                'file_id': 'c' * 32,
                'filename': 'first.jpg',
                'chunk_index': '0',
                'total_chunks': '2',
                'chunk_size': str(chunk_size),
                'chunk': (io.BytesIO(chunks[0]), 'chunk.bin'),
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r_ok.status_code, 200)
        r_extra = self.client.post(
            '/upload/chunk',
            data={
                'upload_token': token3,
                'file_id': 'd' * 32,
                'filename': 'second_uninvited.jpg',
                'chunk_index': '0',
                'total_chunks': '2',
                'chunk_size': str(chunk_size),
                'chunk': (io.BytesIO(chunks[0]), 'chunk.bin'),
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r_extra.status_code, 400)

        # 5. Sparse-file seek attack (jumping directly to chunk_index=50 without chunk 0) must be rejected
        r_sparse = self.client.post(
            '/upload/chunk',
            data={
                'upload_token': token3,
                'file_id': 'c' * 32,
                'filename': 'first.jpg',
                'chunk_index': '50',
                'total_chunks': '51',
                'chunk_size': str(2 * 1024 * 1024),
                'chunk': (io.BytesIO(b'x'), 'chunk.bin'),
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(r_sparse.status_code, 400)
        self.client.post('/upload/abort', json={'upload_token': token3})

    def test_health_endpoint_and_graceful_503_when_saturated(self):
        """Health endpoint returns 200 and /upload/init returns 503 if active concurrent uploads saturate capacity."""
        health = self.client.get('/api/v1/health')
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.get_json(), {'status': 'ok'})

        # Fill capacity with brand-new active files protected by ACTIVE_FILE_GRACE_SECONDS
        self.app.config['MAX_STORED_FILES'] = 1
        self.app.config['ACTIVE_FILE_GRACE_SECONDS'] = 60
        active_file = os.path.join(TestConfig.UPLOAD_FOLDER, 'active_busy.jpg')
        create_dummy_image(active_file, size=(40, 40))

        busy_resp = self.client.post('/upload/init', json={'file_count': 1})
        self.assertEqual(busy_resp.status_code, 503)
        self.assertTrue(os.path.exists(active_file))

    def test_session_keepalive_extends_ttl_for_owner_only(self):
        """POST /session/keepalive refreshes mtime for the owner and rejects non-owners (IDOR safe)."""
        import time

        src = os.path.join(TestConfig.UPLOAD_FOLDER, 'keepalive.jpg')
        create_dummy_image(src, format='JPEG')

        owner = self.app.test_client()
        other = self.app.test_client()

        with open(src, 'rb') as f:
            resp = owner.post('/', data={'image': (f, 'keepalive.jpg')}, content_type='multipart/form-data')
        fname = resp.location.rsplit('/result/', 1)[1]
        fpath = os.path.join(TestConfig.UPLOAD_FOLDER, fname)

        # Age the file by 4 minutes
        old_time = time.time() - 240
        os.utime(fpath, (old_time, old_time))

        # Non-owner cannot keepalive someone else's file
        self.assertEqual(other.post('/session/keepalive', json={'filename': fname}).status_code, 404)
        self.assertAlmostEqual(os.stat(fpath).st_mtime, old_time, delta=2)

        # Owner keepalive refreshes mtime to now
        ka = owner.post('/session/keepalive', json={'filename': fname})
        self.assertEqual(ka.status_code, 200)
        self.assertGreater(os.stat(fpath).st_mtime, old_time + 200)

    def test_new_routes_fuzz_gps_custom_templates_logo_watermark_and_self_hosted_csp(self):
        """Test /fuzz_gps, custom JSON template, PNG logo watermark, and strict self-only CSP without external CDNs."""
        import json

        # 1. Self-hosted CSP must have zero external script/style/font CDNs
        home = self.client.get('/')
        csp = home.headers.get('Content-Security-Policy', '')
        for external in ('unpkg.com', 'jsdelivr.net', 'cdnjs.cloudflare.com', 'fonts.googleapis.com'):
            self.assertNotIn(external, csp)
        self.assertEqual(self.client.get('/static/vendor/bulma/bulma.min.css').status_code, 200)
        self.assertEqual(self.client.get('/static/vendor/leaflet/leaflet.js').status_code, 200)

        # 2. Upload photo with GPS + EXIF
        src = os.path.join(TestConfig.UPLOAD_FOLDER, 'full_feat.jpg')
        exif_dict = {
            '0th': {
                piexif.ImageIFD.Make: b'Sony',
                piexif.ImageIFD.Artist: b'Photographer',
                piexif.ImageIFD.Software: b'Lightroom',
            },
            'GPS': {
                piexif.GPSIFD.GPSLatitude: ((48, 1), (51, 1), (2400, 100)),
                piexif.GPSIFD.GPSLatitudeRef: b'N',
                piexif.GPSIFD.GPSLongitude: ((2, 1), (21, 1), (800, 100)),
                piexif.GPSIFD.GPSLongitudeRef: b'E',
            },
        }
        create_dummy_image(src, format='JPEG', size=(160, 120), exif_data=exif_dict)

        with open(src, 'rb') as f:
            up = self.client.post('/', data={'image': (f, 'full_feat.jpg')}, content_type='multipart/form-data')
        fname = up.location.rsplit('/result/', 1)[1]

        # Result page renders Privacy Audit card
        page = self.client.get(f'/result/{fname}')
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'Privacy Audit', page.data)
        self.assertIn(b'Fuzz GPS', page.data)

        # 3. Fuzz GPS route
        fuzz_resp = self.client.post(f'/fuzz_gps/{fname}', data={'radius_km': '5'})
        self.assertEqual(fuzz_resp.status_code, 302)
        fname = fuzz_resp.location.rsplit('/result/', 1)[1]

        # 4. Custom JSON template route (keep ONLY Artist)
        tpl_resp = self.client.post(
            f'/apply_template/{fname}',
            data={
                'template_name': '__custom__',
                'custom_template_name': 'MyCustom',
                'custom_tags': json.dumps(['Artist']),
            },
        )
        self.assertEqual(tpl_resp.status_code, 302)
        fname = tpl_resp.location.rsplit('/result/', 1)[1]
        exif_after_tpl = get_exif_data(os.path.join(TestConfig.UPLOAD_FOLDER, fname))
        self.assertIn(piexif.ImageIFD.Artist, exif_after_tpl['0th'])
        self.assertNotIn(piexif.ImageIFD.Make, exif_after_tpl['0th'])

        # 5. Advanced watermark with PNG logo + tile
        logo_buf = io.BytesIO()
        Image.new('RGBA', (24, 24), (255, 255, 255, 200)).save(logo_buf, format='PNG')
        logo_buf.seek(0)
        wm_resp = self.client.post(
            f'/watermark/{fname}',
            data={
                'watermark_text': '© Test',
                'watermark_position': 'tile',
                'watermark_color': '#00ffcc',
                'watermark_scale': 'small',
                'watermark_opacity': '0.5',
                'watermark_logo': (logo_buf, 'logo.png'),
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(wm_resp.status_code, 302)

    def test_performance_gzip_caching_and_accessibility_seo(self):
        """Verify gzip compression, static caching, lightweight logo assets, SEO meta, and accessibility."""
        import gzip as gzip_mod

        # 1. Homepage HTML: gzip compressed, no-store, SEO description, accessible controls
        r_html = self.client.get('/', headers={'Accept-Encoding': 'gzip, deflate'})
        self.assertEqual(r_html.status_code, 200)
        self.assertEqual(r_html.headers.get('Content-Encoding'), 'gzip')
        self.assertIn('Accept-Encoding', r_html.headers.get('Vary', ''))
        self.assertIn('no-store', r_html.headers.get('Cache-Control', ''))
        html = gzip_mod.decompress(r_html.data).decode('utf-8')
        self.assertIn('<meta name="description"', html)
        self.assertIn('aria-label="Toggle dark or light mode"', html)
        self.assertIn('<main ', html)
        self.assertIn('img/logo.webp', html)
        self.assertIn('defer></script>', html)

        # 2. Vendor CSS: gzipped & immutable cache
        with self.client.get(
            '/static/vendor/bulma/bulma.min.css',
            headers={'Accept-Encoding': 'gzip'},
        ) as r_bulma:
            self.assertEqual(r_bulma.status_code, 200)
            self.assertEqual(r_bulma.headers.get('Content-Encoding'), 'gzip')
            self.assertIn('immutable', r_bulma.headers.get('Cache-Control', ''))
            self.assertLess(len(r_bulma.data), 35_000)

        # 3. Font Awesome CSS: font-display: swap (no font-display: block)
        with self.client.get(
            '/static/vendor/fontawesome/css/all.min.css',
            headers={'Accept-Encoding': 'gzip'},
        ) as r_fa:
            self.assertEqual(r_fa.status_code, 200)
            fa_css = gzip_mod.decompress(r_fa.data).decode('utf-8')
            self.assertNotIn('font-display:block', fa_css)
            self.assertIn('font-display:swap', fa_css)

        # 4. Custom CSS: 24h cache & gzipped
        with self.client.get(
            '/static/css/custom.css',
            headers={'Accept-Encoding': 'gzip'},
        ) as r_css:
            self.assertEqual(r_css.status_code, 200)
            self.assertEqual(r_css.headers.get('Content-Encoding'), 'gzip')
            self.assertIn('max-age=86400', r_css.headers.get('Cache-Control', ''))

        # 5. Optimized binary images are tiny and not double-compressed
        for path in ('/static/img/logo.webp', '/static/img/favicon.png'):
            with self.client.get(path, headers={'Accept-Encoding': 'gzip'}) as r_img:
                self.assertEqual(r_img.status_code, 200)
                self.assertIsNone(r_img.headers.get('Content-Encoding'))
                self.assertLess(len(r_img.data), 15_000)

        # 6. BREACH mitigation: dynamic pages reflecting uploaded EXIF metadata must NOT be gzipped
        buf = io.BytesIO()
        Image.new('RGB', (20, 20), (10, 20, 30)).save(buf, format='JPEG')
        buf.seek(0)
        up = self.client.post(
            '/',
            data={'image': (buf, 'breach_test.jpg')},
            content_type='multipart/form-data',
        )
        self.assertEqual(up.status_code, 302)
        res_page = self.client.get(up.location, headers={'Accept-Encoding': 'gzip'})
        self.assertEqual(res_page.status_code, 200)
        self.assertIsNone(res_page.headers.get('Content-Encoding'))

    def test_edge_cases_mixed_chunk_batch_empty_custom_tpl_and_keepalive_429(self):
        """Mixed chunked batch skips invalid extension, empty custom batch template refuses wipe, keepalive 429 is JSON."""
        # 1. Mixed chunked batch: 1 unsupported .txt + 1 valid .jpg -> valid photo still completes cleanly
        init_r = self.client.post('/upload/init', json={'file_count': 2})
        self.assertEqual(init_r.status_code, 200)
        token = init_r.get_json()['upload_token']

        bad_r = self.client.post(
            '/upload/chunk',
            data={
                'upload_token': token,
                'file_id': 'a' * 32,
                'filename': 'notes.txt',
                'chunk_index': '0',
                'total_chunks': '1',
                'chunk_size': '1024',
                'chunk': (io.BytesIO(b'hello'), 'chunk.bin'),
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(bad_r.status_code, 400)
        self.assertEqual(bad_r.get_json().get('status'), 'file_skipped')

        buf = io.BytesIO()
        Image.new('RGB', (32, 32), (10, 20, 30)).save(buf, format='JPEG')
        buf.seek(0)
        ok_r = self.client.post(
            '/upload/chunk',
            data={
                'upload_token': token,
                'file_id': 'b' * 32,
                'filename': 'good.jpg',
                'chunk_index': '0',
                'total_chunks': '1',
                'chunk_size': '102400',
                'chunk': (buf, 'chunk.bin'),
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(ok_r.status_code, 200)
        self.assertEqual(ok_r.get_json().get('status'), 'file_complete')

        done_r = self.client.post('/upload/complete', json={'upload_token': token})
        self.assertEqual(done_r.status_code, 200)
        self.assertIn('/result/', done_r.get_json()['redirect'])

        # 2. Empty custom_template in batch_action must NOT wipe tags
        buf1, buf2 = io.BytesIO(), io.BytesIO()
        ex = piexif.dump({'0th': {piexif.ImageIFD.Artist: b'KeepMe'}, 'Exif': {}, 'GPS': {}, '1st': {}, 'thumbnail': None})
        Image.new('RGB', (20, 20), (1, 2, 3)).save(buf1, format='JPEG', exif=ex)
        Image.new('RGB', (20, 20), (4, 5, 6)).save(buf2, format='JPEG', exif=ex)
        buf1.seek(0)
        buf2.seek(0)
        up = self.client.post(
            '/',
            data={'image': [(buf1, 'b1.jpg'), (buf2, 'b2.jpg')]},
            content_type='multipart/form-data',
        )
        self.assertEqual(up.status_code, 302)
        with self.client.session_transaction() as sess:
            batch_before = list(sess.get('batch_files', []))
        self.assertEqual(len(batch_before), 2)

        ba = self.client.post(
            '/batch_action',
            data={'action': 'custom_template', 'custom_tags': '[]', 'custom_template_name': 'Empty'},
        )
        self.assertEqual(ba.status_code, 302)
        # EXIF Artist must remain untouched because empty custom template was rejected
        from app.services.exif_manager import ExifManager
        self.assertEqual(
            ExifManager.get_exif_data(os.path.join(TestConfig.UPLOAD_FOLDER, batch_before[0])).get('Artist'),
            'KeepMe',
        )

        # 3. /session/keepalive rate limit must return JSON 429 (not 302 redirect)
        from app.services.rate_limiter import rate_limiter
        rate_limiter.reset()
        prev_rl = self.app.config.get('RATE_LIMIT_ENABLED')
        prev_lim = self.app.config.get('RATE_LIMIT_ACTION_PER_MIN')
        try:
            self.app.config['RATE_LIMIT_ENABLED'] = True
            self.app.config['RATE_LIMIT_ACTION_PER_MIN'] = 1
            self.client.post('/session/keepalive', json={'batch': True})
            r429 = self.client.post('/session/keepalive', json={'batch': True})
            self.assertEqual(r429.status_code, 429)
            self.assertTrue(r429.is_json)
            self.assertIn('Retry-After', r429.headers)
        finally:
            self.app.config['RATE_LIMIT_ENABLED'] = prev_rl
            self.app.config['RATE_LIMIT_ACTION_PER_MIN'] = prev_lim
            rate_limiter.reset()


if __name__ == '__main__':
    unittest.main()

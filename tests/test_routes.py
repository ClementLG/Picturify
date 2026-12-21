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


if __name__ == '__main__':
    unittest.main()

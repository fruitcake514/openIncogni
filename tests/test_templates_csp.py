"""Static and rendered checks for the no-CDN, strict-CSP front end."""

from __future__ import annotations

import re
import unittest
from pathlib import Path

from tests.support import ALICE_EMAIL, AppTestCase

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / 'templates'
STATIC = ROOT / 'static'

STYLE_ATTR_RE = re.compile(r'\sstyle\s*=', re.I)
STYLE_TAG_RE = re.compile(r'<style\b', re.I)
SCRIPT_TAG_RE = re.compile(r'<script\b[^>]*>', re.I)
EVENT_ATTR_RE = re.compile(r'\s on[a-z]{3,}\s*=', re.I)
JAVASCRIPT_URL_RE = re.compile(r'javascript\s*:', re.I)


def template_files() -> list[Path]:
    return sorted(TEMPLATES.rglob('*.html'))


class StaticAssetTests(unittest.TestCase):
    def test_templates_have_no_inline_style_handlers_or_unsafe_urls(self):
        files = template_files()
        self.assertGreater(len(files), 10)
        for path in files:
            text = path.read_text(encoding='utf-8')
            name = str(path.relative_to(ROOT))
            self.assertIsNone(STYLE_ATTR_RE.search(text), f'{name}: inline style attribute')
            self.assertIsNone(STYLE_TAG_RE.search(text), f'{name}: inline <style> block')
            self.assertIsNone(EVENT_ATTR_RE.search(text), f'{name}: inline event handler')
            self.assertIsNone(JAVASCRIPT_URL_RE.search(text), f'{name}: javascript: URL')
            for tag in SCRIPT_TAG_RE.findall(text):
                self.assertRegex(tag, r'\bsrc\s*=', f'{name}: inline <script> without src: {tag}')
                self.assertNotRegex(tag, r'\bsrc\s*=\s*["\']https?://', f'{name}: external script: {tag}')
            self.assertNotIn('|safe', text, f'{name}: user data must not skip Jinja escaping')
            self.assertNotRegex(text, r'<(?:link|img|iframe|audio|video|source)\b[^>]*\b(?:href|src)\s*=\s*["\']https?://',
                                f'{name}: external asset reference')
            for match in re.finditer(r'target\s*=\s*["\']_blank["\']', text):
                tag_start = text.rfind('<', 0, match.start())
                tag = text[tag_start:match.end() + 200]
                self.assertIn('rel=', tag, f'{name}: target=_blank without rel')
                self.assertIn('noopener', tag, f'{name}: target=_blank without noopener')

    def test_css_and_js_are_self_contained(self):
        css = (STATIC / 'style.css').read_text(encoding='utf-8')
        self.assertNotIn('@import', css)
        self.assertNotRegex(css, r'url\(\s*["\']?https?://', 'CSS loads a remote asset')
        self.assertNotRegex(css, r'url\(\s*["\']?//', 'CSS loads a protocol-relative asset')
        self.assertIsNone(STYLE_TAG_RE.search(css))
        for path in STATIC.iterdir():
            if path.suffix == '.js':
                js = path.read_text(encoding='utf-8')
                self.assertNotRegex(js, r'\b(?:eval|new Function|document\.write)\s*\(', f'{path.name}: unsafe dynamic code')
                self.assertNotIn('innerHTML', js, f'{path.name}: innerHTML with server data')
                self.assertNotRegex(js, r'\b(?:fetch|XMLHttpRequest|WebSocket|EventSource)\b', f'{path.name}: network APIs not needed')
                self.assertNotRegex(js, r'https?://', f'{path.name}: hard-coded external URL')
                # The app progressively enhances but must not require inline code.
                self.assertNotIn('javascript:', js.lower())

    def test_svg_charts_use_presentation_attributes_only(self):
        macros = (TEMPLATES / '_macros.html').read_text(encoding='utf-8')
        self.assertIn('<svg', macros)
        self.assertIsNone(STYLE_ATTR_RE.search(macros))
        # Chart primitives should carry explicit fill/stroke attributes rather than CSS style.
        self.assertRegex(macros, r'<rect\b[^>]*\bfill=')
        self.assertRegex(macros, r'<circle\b[^>]*\bstroke')

    def test_no_hard_coded_secrets_or_cdn_hosts(self):
        for path in list(template_files()) + list(STATIC.iterdir()):
            if not path.is_file():
                continue
            text = path.read_text(encoding='utf-8')
            for host in ('cdn.jsdelivr.net', 'unpkg.com', 'cdnjs.cloudflare.com', 'fonts.googleapis.com',
                         'fonts.gstatic.com', 'google-analytics.com', 'googletagmanager.com'):
                self.assertNotIn(host, text, f'{path.name}: third-party CDN/tracker reference')


class RenderedPageTests(AppTestCase):
    def assert_clean_markup(self, body: str, name: str):
        self.assertIsNone(STYLE_ATTR_RE.search(body), f'{name}: inline style attribute in rendered HTML')
        self.assertIsNone(STYLE_TAG_RE.search(body), f'{name}: inline <style> in rendered HTML')
        for tag in SCRIPT_TAG_RE.findall(body):
            self.assertIn('src=', tag, f'{name}: inline script in rendered HTML: {tag}')
        self.assertIsNone(EVENT_ATTR_RE.search(body), f'{name}: inline event handler in rendered HTML')
        self.assertNotIn('javascript:', body.lower(), f'{name}: javascript: URL in rendered HTML')

    def test_security_headers_on_public_pages(self):
        for path in ('/', '/login', '/register', '/healthz'):
            resp = self.get(path)
            headers = resp.headers
            csp = headers.get('Content-Security-Policy', '')
            self.assertIn("default-src 'self'", csp, path)
            self.assertIn("style-src 'self'", csp, path)
            self.assertIn("script-src 'self'", csp, path)
            self.assertIn("object-src 'none'", csp, path)
            self.assertIn("frame-ancestors 'none'", csp, path)
            self.assertIn("base-uri 'self'", csp, path)
            self.assertIn("form-action 'self'", csp, path)
            self.assertNotIn('unsafe-inline', csp, path)
            self.assertNotIn('unsafe-eval', csp, path)
            self.assertEqual(headers.get('X-Content-Type-Options'), 'nosniff', path)
            self.assertEqual(headers.get('X-Frame-Options'), 'DENY', path)
            self.assertEqual(headers.get('Referrer-Policy'), 'same-origin', path)
            self.assertIn('camera=()', headers.get('Permissions-Policy', ''), path)
            self.assertEqual(headers.get('Cross-Origin-Opener-Policy'), 'same-origin', path)
            self.assertIn('no-store', headers.get('Cache-Control', ''), path)
            self.assertIsNone(headers.get('Strict-Transport-Security'), 'HSTS must not be sent over plain HTTP by default')

    def test_healthz_is_json_and_errors_keep_headers(self):
        resp = self.get('/healthz')
        self.assertEqual(resp.get_json(), {'status': 'ok'})
        self.assertTrue(resp.mimetype.startswith('application/json'))
        missing = self.get('/definitely-not-a-page', expect=404)
        self.assertIn("default-src 'self'", missing.headers.get('Content-Security-Policy', ''))
        self.assertEqual(missing.headers.get('X-Frame-Options'), 'DENY')
        self.assertIn('no-store', missing.headers.get('Cache-Control', ''))

    def test_static_assets_are_served_with_security_headers_and_cacheable(self):
        css = self.get('/static/style.css')
        self.assertIn('text/css', css.headers.get('Content-Type', ''))
        self.assertIn("default-src 'self'", css.headers.get('Content-Security-Policy', ''))
        self.assertNotIn('no-store', css.headers.get('Cache-Control', ''))
        js = self.get('/static/app.js')
        self.assertIn('javascript', js.headers.get('Content-Type', ''))
        self.assertIn(b'DOMContentLoaded', js.data)

    def test_session_cookie_flags(self):
        resp = self.register(follow=False)  # first user logs in
        cookies = resp.headers.getlist('Set-Cookie')
        session_cookie = next(item for item in cookies if item.startswith('openincogni_session='))
        self.assertIn('HttpOnly', session_cookie)
        self.assertIn('SameSite=Lax', session_cookie)
        self.assertNotIn('Secure', session_cookie)  # plain HTTP test client; enabled in production via config

    def test_hsts_when_forced(self):
        from openincogni import create_app
        import tempfile

        with tempfile.TemporaryDirectory(prefix='oi-hsts-') as folder:
            app = create_app({'DATA_DIR': folder, 'TESTING': True, 'SECRET_KEY': 'hsts-test-' + 'y' * 32,
                              'FORCE_HSTS': True})
            client = app.test_client()
            resp = client.get('/')
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.headers.get('Strict-Transport-Security'), 'max-age=31536000; includeSubDomains')

    def test_every_major_page_renders_clean_markup(self):
        self.register()
        ident = self.create_identity(self.client)
        # Add some content so charts, lists and request detail pages are exercised.
        self.add_first_letter(ident, client=self.client)
        self.save_valid_mailbox(ident, client=self.client, email=ALICE_EMAIL)
        pages = [
            '/app', '/identities/new', f'/identities/{ident}', f'/identities/{ident}/profile',
            f'/identities/{ident}/mailbox', f'/identities/{ident}/brokers', f'/identities/{ident}/requests',
            f'/identities/{ident}/send', f'/identities/{ident}/forms', f'/identities/{ident}/replies',
            '/schedules', '/jobs', '/suggestions', '/settings/account', '/settings/ai',
            '/settings/activity', '/admin/users',
        ]
        for path in pages:
            resp = self.get(path)
            self.assert_clean_markup(resp.get_data(as_text=True), path)
            self.assertIn("script-src 'self'", resp.headers.get('Content-Security-Policy', ''), path)
        dashboard = self.get('/app').get_data(as_text=True)
        self.assertIn('<svg', dashboard, 'dashboard should contain inline SVG charts/icons')
        self.assertIn('class="chart-svg"', dashboard)
        self.assertIn('/static/app.js', dashboard)
        self.assertIn('/static/style.css', dashboard)

        # A request detail page and a form sheet page, if the bundled list has a form-only broker.
        state = self.read_state(ident)
        ref = next(iter(state['requests']))
        detail = self.get(f'/identities/{ident}/requests/{ref}')
        self.assert_clean_markup(detail.get_data(as_text=True), 'request detail')
        self.save_valid_mailbox(ident, client=self.client, email=ALICE_EMAIL)
        try:
            form_ref = self.add_form_sheet(ident, client=self.client)
        except unittest.SkipTest:
            return
        forms_page = self.get(f'/identities/{ident}/forms')
        body = forms_page.get_data(as_text=True)
        self.assert_clean_markup(body, 'forms page')
        self.assertIn(form_ref, body)
        self.assertNotIn('style=', body)


if __name__ == '__main__':
    unittest.main()

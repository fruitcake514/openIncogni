import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlsplit

import requests

from tests.support import (
    ALICE_EMAIL, TEST_SECRET, AppTestCase, closed_port_url, flash_text,
)
from openincogni import ai, engine_ctx, mailbox, services, triage
from openincogni.security import SecretBox

_MISSING = object()

UNCLEAR_TEXT = 'Hello, our team reviewed the file on Tuesday. Thanks for your patience.'
DETAILS_TEXT = 'We cannot process this request without additional information.'
SAFE_DRAFT = ('Thank you for your message. Please continue using the details in my original request. '
              'I will not send an identity document.')


class MockAIServer:
    """Tiny local OpenAI-compatible server; no external network is ever used in tests."""

    def __init__(self):
        self.chat_queue: list[tuple[int, object]] = []
        self.models_queue: list[tuple[int, object]] = []
        self.requests: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, fmt, *args):
                pass

            def _write(self, status, payload):
                if isinstance(payload, bytes):
                    data = payload
                elif isinstance(payload, str):
                    data = payload.encode('utf-8')
                else:
                    data = json.dumps(payload).encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Connection', 'close')
                self.end_headers()
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                self.close_connection = True

            def do_GET(self):
                path = urlsplit(self.path).path
                headers = {k.lower(): v for k, v in self.headers.items()}
                owner.requests.append({'method': 'GET', 'path': path, 'headers': headers, 'body': None})
                if path.endswith('/models'):
                    if owner.models_queue:
                        status, payload = owner.models_queue.pop(0)
                    else:
                        status, payload = 200, {'object': 'list', 'data': [{'id': 'mock-a'}, {'id': 'mock-b'}]}
                    self._write(status, payload)
                    return
                self._write(404, {'error': {'message': 'not found'}})

            def do_POST(self):
                path = urlsplit(self.path).path
                length = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(length) if length else b''
                try:
                    body = json.loads(raw.decode('utf-8')) if raw else None
                except ValueError:
                    body = raw.decode('utf-8', 'replace')
                headers = {k.lower(): v for k, v in self.headers.items()}
                owner.requests.append({'method': 'POST', 'path': path, 'headers': headers, 'body': body})
                if path.endswith('/chat/completions'):
                    if owner.chat_queue:
                        status, payload = owner.chat_queue.pop(0)
                    else:
                        status, payload = 200, {
                            'model': 'mock-model',
                            'choices': [{'message': {'role': 'assistant', 'content': '{}'}}],
                            'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
                        }
                    if callable(payload):
                        payload = payload(body)
                    self._write(status, payload)
                    return
                self._write(404, {'error': {'message': 'not found'}})

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._httpd = Server(('127.0.0.1', 0), Handler)
        self.url = 'http://127.0.0.1:%d/v1' % self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        self._thread.start()

    def stop(self):
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3)

    def queue_chat(self, content=None, *, status=200, payload=_MISSING, usage=None, model='mock-model'):
        if payload is not _MISSING:
            body = payload
        elif status >= 400:
            body = {'error': {'message': 'mock provider error'}}
        else:
            body = {
                'model': model,
                'choices': [{'message': {'role': 'assistant',
                                         'content': content if content is not None else '{}'}}],
                'usage': usage or {'prompt_tokens': 11, 'completion_tokens': 7},
            }
        self.chat_queue.append((status, body))

    def queue_models(self, ids=('mock-a', 'mock-b'), *, status=200, payload=_MISSING):
        body = payload if payload is not _MISSING else {'object': 'list', 'data': [{'id': i} for i in ids]}
        self.models_queue.append((status, body))


class AIClientTests(unittest.TestCase):
    def setUp(self):
        self.server = MockAIServer()
        self.addCleanup(self.server.stop)
        self.config = {'base_url': self.server.url, 'api_key': 'sk-test-key', 'model': 'mock-model',
                       'temperature': 0.2, 'max_tokens': 800, 'enabled': True}

    def test_normalize_urls(self):
        self.assertEqual(ai.normalize_base_url(''), 'https://api.openai.com/v1/chat/completions')
        self.assertEqual(ai.normalize_base_url('http://localhost:11434/v1/'), 'http://localhost:11434/v1/chat/completions')
        self.assertEqual(ai.normalize_base_url('https://example.test/v1/chat/completions'),
                         'https://example.test/v1/chat/completions')
        for bad in ('ftp://example.test/v1', 'not-a-url', 'example.test/v1'):
            with self.subTest(bad=bad):
                with self.assertRaises(ai.AIError):
                    ai.normalize_base_url(bad)
        self.assertEqual(ai.models_url('http://localhost:11434/v1/'), 'http://localhost:11434/v1/models')
        self.assertEqual(ai.models_url('https://example.test/v1/chat/completions'), 'https://example.test/v1/models')
        self.assertEqual(ai.models_url(''), 'https://api.openai.com/v1/models')

    def test_config_problem(self):
        self.assertIn('turned off', ai.config_problem({}))
        self.assertIn('turned off', ai.config_problem({**self.config, 'enabled': False}))
        self.assertIn('URL and model', ai.config_problem({'enabled': True, 'base_url': '', 'model': ''}))
        oa = {'enabled': True, 'base_url': 'https://api.openai.com/v1', 'model': 'gpt-x', 'api_key': None}
        self.assertIn('API key is required for OpenAI', ai.config_problem(oa))
        self.assertEqual(ai.config_problem({**oa, 'api_key': 'sk'}), '')
        self.assertEqual(ai.config_problem(self.config), '')

    def test_extract_json_tolerates_fences_and_prose(self):
        self.assertEqual(ai.extract_json('{"a": 1}'), {'a': 1})
        self.assertEqual(ai.extract_json('```json\n{"a": 2}\n```'), {'a': 2})
        self.assertEqual(ai.extract_json('Here you go:\n{"a": {"b": "}"}, "c": "x"}\nThanks!'),
                         {'a': {'b': '}'}, 'c': 'x'})
        self.assertEqual(ai.extract_json('first {"one": 1} then {"two": 2}'), {'one': 1})
        for bad in ('not json', '[1, 2, 3]', '{"unterminated":'):
            with self.subTest(bad=bad):
                with self.assertRaises(ai.AIError):
                    ai.extract_json(bad)

    def test_chat_completion_parses_content_usage_and_headers(self):
        self.server.queue_chat('  The answer.  ', usage={'prompt_tokens': 42, 'completion_tokens': 9})
        result = ai.chat_completion({**self.config, 'base_url': self.server.url + '/chat/completions'},
                                    [{'role': 'user', 'content': 'Hi'}], temperature=0.5, max_tokens=123)
        self.assertEqual(result['content'], 'The answer.')
        self.assertEqual((result['prompt_tokens'], result['completion_tokens'], result['model']),
                         (42, 9, 'mock-model'))
        req = self.server.requests[-1]
        self.assertEqual(req['path'], '/v1/chat/completions')
        self.assertEqual(req['headers']['authorization'], 'Bearer sk-test-key')
        self.assertEqual(req['body']['model'], 'mock-model')
        self.assertEqual((req['body']['temperature'], req['body']['max_tokens'], req['body']['stream']),
                         (0.5, 123, False))

    def test_chat_completion_accepts_content_parts(self):
        self.server.queue_chat([{'type': 'text', 'text': 'Hello '}, {'type': 'text', 'text': 'world'}])
        result = ai.chat_completion(self.config, [{'role': 'user', 'content': 'Hi'}])
        self.assertEqual(result['content'], 'Hello world')

    def test_chat_completion_errors(self):
        cases = [
            ({'status': 400, 'payload': {'error': {'message': 'bad model'}}}, 'HTTP 400', 'bad model'),
            ({'status': 503, 'payload': 'oops'}, 'HTTP 503', 'oops'),
            ({'payload': 'not json'}, 'not JSON', None),
            ({'payload': {'choices': []}}, 'no choices', None),
            ({'content': '   '}, 'empty answer', None),
        ]
        for kwargs, first, second in cases:
            with self.subTest(first=first):
                self.server.queue_chat(**kwargs)
                with self.assertRaises(ai.AIError) as caught:
                    ai.chat_completion(self.config, [{'role': 'user', 'content': 'Hi'}])
                self.assertIn(first, str(caught.exception))
                if second:
                    self.assertIn(second, str(caught.exception))

    def test_chat_completion_transport_errors(self):
        with mock.patch('openincogni.ai.requests.post', side_effect=requests.exceptions.Timeout()):
            with self.assertRaises(ai.AIError) as caught:
                ai.chat_completion(self.config, [{'role': 'user', 'content': 'Hi'}])
        self.assertIn('did not answer in time', str(caught.exception))
        with self.assertRaises(ai.AIError) as caught:
            ai.chat_completion({**self.config, 'base_url': closed_port_url()},
                               [{'role': 'user', 'content': 'Hi'}])
        self.assertIn('Could not connect to the AI provider', str(caught.exception))

    def test_test_connection_lists_models(self):
        self.server.queue_models(ids=('alpha', 'beta', 'gamma'))
        result = ai.test_connection(self.config)
        self.assertTrue(result['ok'])
        self.assertEqual(result['models'], ['alpha', 'beta', 'gamma'])
        self.assertEqual(result['message'], 'Connected. 3 models available.')
        req = self.server.requests[-1]
        self.assertEqual((req['method'], req['path'], req['headers']['authorization']),
                         ('GET', '/v1/models', 'Bearer sk-test-key'))

    def test_test_connection_falls_back_to_chat_when_models_missing(self):
        for status in (404, 405, 501):
            with self.subTest(status=status):
                self.server.queue_models(status=status, payload={'error': {'message': 'no models here'}})
                self.server.queue_chat('ok')
                result = ai.test_connection(self.config)
                self.assertTrue(result['ok'])
                self.assertEqual(result['models'], [])
                self.assertEqual(result['message'], 'Connected via chat completion (mock-model).')
                req = self.server.requests[-1]
                self.assertEqual(req['method'], 'POST')
                self.assertEqual(req['body']['max_tokens'], 16)
                self.assertEqual(req['body']['temperature'], 0)

    def test_test_connection_failures(self):
        self.server.queue_models(status=401, payload={'error': {'message': 'bad key'}})
        with self.assertRaises(ai.AIError) as caught:
            ai.test_connection(self.config)
        self.assertIn('HTTP 401', str(caught.exception))
        self.assertIn('bad key', str(caught.exception))
        self.assertEqual(len(self.server.requests), 1)
        with self.assertRaises(ai.AIError) as caught:
            ai.test_connection({'base_url': closed_port_url(), 'model': 'm'}, timeout=0.5)
        self.assertIn('Could not connect', str(caught.exception))
        with self.assertRaises(ai.AIError) as caught:
            ai.test_connection({'base_url': '', 'model': 'm'})
        self.assertIn('turned off', str(caught.exception))

    def _json_reply(self, data):
        return json.dumps(data)

    def test_classify_reply_normalizes_and_sends_prompt(self):
        content = self._json_reply({
            'kind': 'No-Record', 'confidence': '1.7', 'summary': '  They found\nnothing. ',
            'teach_phrase': '  no   records   found ', 'needs_reply': 'yes', 'draft_reply': '  Some draft.  ',
        })
        self.server.queue_chat(content, model='returned-model', usage={'prompt_tokens': 100, 'completion_tokens': 20})
        config = {**self.config, 'custom_prompt': 'Use plain words.'}
        result = ai.classify_reply(config, reply_text='We found no records.', broker='Acme', ref='req-12345678',
                                   profile={'name': 'Alice', 'city': 'Austin', 'country': 'United States'})
        self.assertEqual(result['kind'], 'no_record')
        self.assertEqual(result['confidence'], 1.0)
        self.assertEqual(result['summary'], 'They found nothing.')
        self.assertEqual(result['teach_phrase'], 'no records found')
        self.assertTrue(result['needs_reply'])
        self.assertEqual(result['draft_body'], 'Some draft.')
        self.assertEqual(result['model'], 'returned-model')
        self.assertEqual((result['prompt_tokens'], result['completion_tokens']), (100, 20))
        req = self.server.requests[-1]
        messages = req['body']['messages']
        self.assertEqual(messages[0]['role'], 'system')
        self.assertIn('Additional instructions from the account owner', messages[0]['content'])
        self.assertIn('Use plain words.', messages[0]['content'])
        self.assertIn('Broker: Acme', messages[1]['content'])
        self.assertIn('req-12345678', messages[1]['content'])
        self.assertIn('Client name: Alice', messages[1]['content'])
        self.assertIn('We found no records.', messages[1]['content'])

    def test_classify_reply_clamps_and_defaults(self):
        self.server.queue_chat(self._json_reply({'kind': 'made-up', 'confidence': '-3', 'needs_reply': 'false'}))
        result = ai.classify_reply(self.config, reply_text='x', broker='b', ref='req-12345678', profile={})
        self.assertEqual(result['kind'], 'unclear')
        self.assertEqual(result['confidence'], 0.0)
        self.assertFalse(result['needs_reply'])
        self.assertEqual(result['summary'], 'The AI did not summarize the reply.')
        self.server.queue_chat(self._json_reply({'kind': 'done', 'confidence': 'not-a-number'}))
        result = ai.classify_reply(self.config, reply_text='x', broker='b', ref='req-12345678', profile={})
        self.assertEqual((result['kind'], result['confidence']), ('done', 0.0))
        self.server.queue_chat('this is not json')
        with self.assertRaises(ai.AIError):
            ai.classify_reply(self.config, reply_text='x', broker='b', ref='req-12345678', profile={})

    def test_draft_reply_success_and_reference_fallback(self):
        ref = 'req-12345678'
        self.server.queue_chat(self._json_reply({
            'subject': 'Re: your request ' + ref, 'body': SAFE_DRAFT, 'notes': '  Kept it brief. ',
        }), model='draft-model', usage={'prompt_tokens': 50, 'completion_tokens': 25})
        result = ai.draft_reply(
            {**self.config, 'custom_prompt': 'Be kind.'}, broker='Acme', ref=ref,
            profile={'name': 'Alice', 'city': 'Austin'}, law_name='CCPA', reply_text='Need more details.',
            classification='wants_details', meaning='They ask for details.',
            standard_subject='Re: request [' + ref + ']', standard_body='Standard body text.',
            instruction='Make it shorter.',
        )
        self.assertEqual(result['subject'], 'Re: your request ' + ref)
        self.assertEqual(result['body'], SAFE_DRAFT)
        self.assertEqual(result['notes'], 'Kept it brief.')
        self.assertEqual(result['standard_subject'], 'Re: request [' + ref + ']')
        self.assertEqual(result['model'], 'draft-model')
        self.assertEqual((result['prompt_tokens'], result['completion_tokens']), (50, 25))
        req = self.server.requests[-1]
        self.assertIn('Be kind.', req['body']['messages'][0]['content'])
        user = req['body']['messages'][1]['content']
        for expected in ('Broker: Acme', ref, 'wants_details', 'They ask for details.',
                         'Standard body text.', 'Make it shorter.', 'CCPA'):
            self.assertIn(expected, user)
        # A model subject without the request reference falls back to the reviewed standard subject.
        self.server.queue_chat(self._json_reply({'subject': 'Deleted', 'body': SAFE_DRAFT, 'notes': ''}))
        result = ai.draft_reply(
            self.config, broker='Acme', ref=ref, profile={'name': 'Alice'}, law_name='CCPA',
            reply_text='', classification='done', meaning='Deleted', standard_subject='Re: [' + ref + ']',
            standard_body='Body.',
        )
        self.assertEqual(result['subject'], 'Re: [' + ref + ']')

    def test_draft_reply_rejects_unsafe_body(self):
        ref = 'req-12345678'
        self.server.queue_chat(self._json_reply({
            'subject': 'Re: ' + ref, 'body': 'Here is my SSN 123-45-6789 and my request ' + ref, 'notes': '',
        }))
        result = ai.draft_reply(
            self.config, broker='Acme', ref=ref, profile={'name': 'Alice'}, law_name='CCPA',
            reply_text='', classification='wants_details', meaning='', standard_subject='Re: ' + ref,
            standard_body='Body.',
        )
        self.assertEqual(result['body'], '')
        self.assertNotIn('123-45-6789', result['body'])

    def test_clean_draft_safety_rules(self):
        safe = 'Please proceed using the details in my original privacy request.'
        self.assertEqual(ai.clean_draft(safe, 'req-12345678'), safe)
        self.assertEqual(ai.clean_draft('```text\n' + safe + '\n```', 'req-12345678'), safe)
        normalised = ai.clean_draft('Line one.\r\nLine two.\r\n\r\n\r\n\r\nLine three.', 'req-12345678')
        self.assertNotIn('\r', normalised)
        self.assertNotIn('\n\n\n', normalised)
        unsafe = [
            'Please send your details to https://evil.example/form now.',
            'My SSN is 123-45-6789 and I agree to this request.',
            'I have attached my passport copy for your review.',
            'Here is my date of birth: 1 January 1990.',
            'Hello [Your Name], please proceed with my request.',
            'too short',
            'x' * 7001,
        ]
        for text in unsafe:
            with self.subTest(text=text[:40]):
                self.assertEqual(ai.clean_draft(text, 'req-12345678'), '')


class AISettingsTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.box = SecretBox(TEST_SECRET)

    def test_defaults_and_save_load_encrypts_key(self):
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertEqual((cfg['base_url'], cfg['model'], cfg['enabled'], cfg['has_key'], cfg['api_key']),
                         (ai.DEFAULT_BASE_URL, ai.DEFAULT_MODEL, False, False, None))
        ai.save_settings(self.conn, self.uid, self.box, {
            'base_url': 'http://127.0.0.1:11434/v1', 'api_key': 'sk-secret-value', 'model': 'llama3.1:8b',
            'temperature': '0.4', 'max_tokens': '512', 'enabled': True, 'custom_prompt': 'Be brief.',
        })
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertEqual(cfg['base_url'], 'http://127.0.0.1:11434/v1')
        self.assertEqual(cfg['api_key'], 'sk-secret-value')
        self.assertTrue(cfg['has_key'])
        self.assertEqual((cfg['model'], cfg['temperature'], cfg['max_tokens'], cfg['enabled'], cfg['custom_prompt']),
                         ('llama3.1:8b', 0.4, 512, True, 'Be brief.'))
        raw = self.conn.execute('SELECT api_key_enc FROM ai_settings WHERE user_id = ?', (self.uid,)).fetchone()[0]
        self.assertNotIn('sk-secret-value', raw)
        self.assertEqual(self.box.decrypt(raw), 'sk-secret-value')
        # Saving without a key keeps the stored one.
        ai.save_settings(self.conn, self.uid, self.box, {
            'base_url': 'http://127.0.0.1:11434/v1', 'api_key': '', 'model': 'llama3.2', 'enabled': False,
        })
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertEqual((cfg['api_key'], cfg['model'], cfg['enabled']), ('sk-secret-value', 'llama3.2', False))
        # Clearing removes it.
        ai.save_settings(self.conn, self.uid, self.box, {
            'base_url': 'http://127.0.0.1:11434/v1', 'model': 'llama3.2',
        }, clear_key=True)
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertFalse(cfg['has_key'])
        self.assertIsNone(cfg['api_key'])

    def test_save_clamps_and_rejects_bad_values(self):
        ai.save_settings(self.conn, self.uid, self.box, {
            'base_url': 'http://localhost:8000/v1', 'model': 'm', 'temperature': '5', 'max_tokens': '10',
        })
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertEqual((cfg['temperature'], cfg['max_tokens']), (2.0, 64))
        ai.save_settings(self.conn, self.uid, self.box, {
            'base_url': 'http://localhost:8000/v1', 'model': 'm', 'temperature': '-1', 'max_tokens': '99999',
        })
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertEqual((cfg['temperature'], cfg['max_tokens']), (0.0, 8000))
        bad_cases = [
            {'base_url': 'not-a-url', 'model': 'm'},
            {'base_url': 'http://localhost:8000/v1', 'model': ''},
            {'base_url': 'http://localhost:8000/v1', 'model': 'm', 'temperature': 'abc'},
            {'base_url': 'http://localhost:8000/v1', 'model': 'm', 'max_tokens': 'xyz'},
        ]
        for data in bad_cases:
            with self.subTest(data=data):
                with self.assertRaises(ai.AIError):
                    ai.save_settings(self.conn, self.uid, self.box, data)
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertEqual(cfg['model'], 'm')

    def test_record_run_writes_row_and_swallows_errors(self):
        ai.record_run(self.conn, user_id=self.uid, identity_id=None, task='classify_reply', model='m',
                      status='error', prompt_tokens=5, completion_tokens=2, latency_ms=100, error='boom')
        row = self.conn.execute('SELECT * FROM ai_runs WHERE user_id = ?', (self.uid,)).fetchone()
        self.assertEqual((row['task'], row['status'], row['prompt_tokens'], row['completion_tokens'],
                          row['latency_ms'], row['error']), ('classify_reply', 'error', 5, 2, 100, 'boom'))
        broken = mock.Mock()
        broken.execute.side_effect = RuntimeError('db down')
        ai.record_run(broken, user_id=self.uid, identity_id=None, task='x')  # must not raise


class TriageAITests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')
        self.ref = self.add_first_letter(self.ident)
        self.box = SecretBox(TEST_SECRET)
        self.server = MockAIServer()
        self.addCleanup(self.server.stop)

    def identity(self):
        return services.get_identity(self.conn, self.ident, self.uid)

    def configure_ai(self, **overrides):
        data = {'base_url': self.server.url, 'api_key': 'sk-test-key', 'model': 'mock-model',
                'temperature': '0.2', 'max_tokens': '800', 'enabled': True}
        data.update(overrides)
        ai.save_settings(self.conn, self.uid, self.box, data)

    def set_identity(self, **fields):
        sets = ', '.join(key + ' = ?' for key in fields)
        self.conn.execute('UPDATE identities SET ' + sets + ' WHERE id = ?',
                          list(fields.values()) + [self.ident])

    @staticmethod
    def classify_json(**overrides):
        data = {'kind': 'done', 'confidence': 0.9, 'summary': 'They deleted the records.',
                'teach_phrase': 'reviewed the file on tuesday', 'needs_reply': False, 'draft_reply': ''}
        data.update(overrides)
        return json.dumps(data)

    def draft_json(self, ref=None, *, subject=None, body=None, **overrides):
        ref = ref or self.ref
        data = {'subject': subject if subject is not None else 'Re: your reply [' + ref + ']',
                'body': body if body is not None else SAFE_DRAFT, 'notes': 'Looks fine.'}
        data.update(overrides)
        return json.dumps(data)

    def test_suggest_mode_creates_pending_suggestion_and_apply_teaches(self):
        self.server.queue_chat(self.classify_json())
        with self.app.app_context():
            self.configure_ai()
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, UNCLEAR_TEXT,
                                            'privacy@broker.example')
            self.assertEqual(outcome['result']['kind'], 'unclear')
            ai_summary = outcome['ai']
            self.assertTrue(ai_summary['enabled'])
            self.assertEqual(len(ai_summary['classifications']), 1)
            item = ai_summary['classifications'][0]
            self.assertEqual((item['kind'], item['confidence'], item['teach_phrase']),
                             ('done', 0.9, 'reviewed the file on tuesday'))
            suggestion = self.conn.execute('SELECT * FROM ai_suggestions WHERE id = ?',
                                           (item['suggestion_id'],)).fetchone()
            self.assertEqual((suggestion['status'], suggestion['ref'], suggestion['kind'],
                              suggestion['user_id'], suggestion['identity_id']),
                             ('pending', self.ref, 'done', self.uid, self.ident))
            runs = self.conn.execute('SELECT * FROM ai_runs ORDER BY id').fetchall()
            self.assertEqual(len(runs), 1)
            self.assertEqual((runs[0]['task'], runs[0]['status'], runs[0]['model'],
                              runs[0]['prompt_tokens'], runs[0]['completion_tokens']),
                             ('classify_reply', 'ok', 'mock-model', 11, 7))
            self.assertEqual(self.count('SELECT COUNT(*) FROM reply_results WHERE identity_id = ?', (self.ident,)), 1)
            self.assertNotEqual(self.read_state(self.ident)['requests'][self.ref]['state'], 'done')
            # Manual apply teaches the phrase and re-reads the reply.
            applied = triage.apply_suggestion(self.conn, self.box, self.identity(), item['suggestion_id'])
            self.assertTrue(applied['applied'])
            state = self.read_state(self.ident)
            self.assertEqual(state['requests'][self.ref]['state'], 'done')
            self.assertIn(['done', 'reviewed the file on tuesday'], state['learned'])
            after = self.conn.execute('SELECT * FROM ai_suggestions WHERE id = ?',
                                      (item['suggestion_id'],)).fetchone()
            self.assertEqual(after['status'], 'applied')
            self.assertIsNotNone(after['engine_result'])
            actions = [row[0] for row in self.conn.execute('SELECT action FROM audit_log')]
            self.assertIn('ai_suggestion_applied', actions)
            with self.assertRaises(services.ServiceError):
                triage.apply_suggestion(self.conn, self.box, self.identity(), item['suggestion_id'])
        # The provider saw the configured key and model.
        req = self.server.requests[-1]
        self.assertEqual(req['path'], '/v1/chat/completions')
        self.assertEqual(req['headers']['authorization'], 'Bearer sk-test-key')
        self.assertEqual(req['body']['model'], 'mock-model')

    def test_auto_mode_applies_confident_classification(self):
        self.set_identity(ai_mode='auto')
        self.server.queue_chat(self.classify_json(confidence=0.85))
        with self.app.app_context():
            self.configure_ai()
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, UNCLEAR_TEXT)
            summary = outcome['ai']
            self.assertTrue(any('Applied AI classification done' in note for note in summary['notes']))
            self.assertEqual(self.read_state(self.ident)['requests'][self.ref]['state'], 'done')
            suggestion = self.conn.execute('SELECT * FROM ai_suggestions').fetchone()
            self.assertEqual(suggestion['status'], 'applied')
            self.assertEqual(suggestion['confidence'], 0.85)

    def test_auto_mode_low_confidence_stays_pending(self):
        self.set_identity(ai_mode='auto')
        self.server.queue_chat(self.classify_json(confidence=0.79))
        with self.app.app_context():
            self.configure_ai()
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, UNCLEAR_TEXT)
            self.assertFalse(any('Applied AI classification' in note for note in outcome['ai']['notes']))
            self.assertNotEqual(self.read_state(self.ident)['requests'][self.ref]['state'], 'done')
            row = self.conn.execute('SELECT * FROM ai_suggestions').fetchone()
            self.assertEqual(row['status'], 'pending')
            self.assertEqual(self.read_state(self.ident).get('learned', []), [])

    def test_auto_mode_bad_phrase_or_unclear_not_applied(self):
        self.set_identity(ai_mode='auto')
        self.server.queue_chat(self.classify_json(confidence=0.95, teach_phrase='hello there'))
        with self.app.app_context():
            self.configure_ai()
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, UNCLEAR_TEXT)
            notes = ' '.join(outcome['ai']['notes'])
            self.assertIn('was not applied', notes)
            self.assertNotEqual(self.read_state(self.ident)['requests'][self.ref]['state'], 'done')
            self.assertEqual(self.conn.execute('SELECT status FROM ai_suggestions').fetchone()[0], 'pending')
            self.assertEqual(self.read_state(self.ident).get('learned', []), [])
        # A confident 'unclear' is never applied.
        self.server.queue_chat(self.classify_json(kind='unclear', confidence=0.99, teach_phrase=''))
        with self.app.app_context():
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, UNCLEAR_TEXT)
            self.assertFalse(any('Applied AI classification' in note for note in outcome['ai']['notes']))
            statuses = [row[0] for row in self.conn.execute('SELECT status FROM ai_suggestions ORDER BY id')]
            self.assertEqual(statuses, ['pending', 'pending'])

    def test_ai_disabled_makes_no_request_and_logs_nothing(self):
        self.configure_ai(enabled=False)
        self.server.queue_chat(self.classify_json())
        with self.app.app_context():
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, UNCLEAR_TEXT)
            self.assertFalse(outcome['ai']['enabled'])
            self.assertIn('AI is turned off', ' '.join(outcome['ai']['notes']))
            self.assertEqual(self.count('SELECT COUNT(*) FROM ai_suggestions'), 0)
            self.assertEqual(self.count('SELECT COUNT(*) FROM ai_runs'), 0)
            self.assertEqual(self.count('SELECT COUNT(*) FROM reply_results WHERE identity_id = ?', (self.ident,)), 1)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(outcome['result']['kind'], 'unclear')

    def test_identity_ai_mode_off_makes_no_request(self):
        self.set_identity(ai_mode='off')
        self.configure_ai()
        self.server.queue_chat(self.classify_json())
        with self.app.app_context():
            self.configure_ai()
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, UNCLEAR_TEXT)
            self.assertFalse(outcome['ai']['enabled'])
            self.assertIn('AI is turned off for this identity', ' '.join(outcome['ai']['notes']))
            self.assertEqual(self.count('SELECT COUNT(*) FROM ai_suggestions'), 0)
            self.assertEqual(self.count('SELECT COUNT(*) FROM ai_runs'), 0)
            self.assertEqual(self.count('SELECT COUNT(*) FROM reply_results WHERE identity_id = ?', (self.ident,)), 1)
            with self.assertRaises(services.ServiceError) as caught:
                triage.generate_draft(self.conn, self.box, self.identity(), self.ref, 'request')
            self.assertIn('AI is turned off for this identity', str(caught.exception))
        self.assertEqual(self.server.requests, [])

    def test_provider_error_is_logged_without_breaking_reply_processing(self):
        self.server.queue_chat(status=500)
        with self.app.app_context():
            self.configure_ai()
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, UNCLEAR_TEXT)
            self.assertIn('AI classification failed', ' '.join(outcome['ai']['notes']))
            self.assertEqual(self.count('SELECT COUNT(*) FROM ai_suggestions'), 0)
            run = self.conn.execute('SELECT * FROM ai_runs').fetchone()
            self.assertEqual((run['task'], run['status']), ('classify_reply', 'error'))
            self.assertIn('HTTP 500', run['error'])
            self.assertEqual(self.count('SELECT COUNT(*) FROM reply_results WHERE identity_id = ?', (self.ident,)), 1)
        self.assertEqual(len(self.server.requests), 1)

    def test_connection_failure_is_logged(self):
        with self.app.app_context():
            self.configure_ai(base_url=closed_port_url())
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, UNCLEAR_TEXT)
            self.assertIn('AI classification failed', ' '.join(outcome['ai']['notes']))
            run = self.conn.execute('SELECT * FROM ai_runs').fetchone()
            self.assertEqual(run['status'], 'error')
            self.assertIn('Could not connect', run['error'])

    def test_capture_replies_wraps_engine_read(self):
        with self.app.app_context():
            with engine_ctx.capture_replies() as captured:
                result = services.op_read_reply(self.ident, self.ref, UNCLEAR_TEXT)
            self.assertEqual(result['kind'], 'unclear')
            self.assertEqual(len(captured), 1)
            self.assertEqual((captured[0]['ref'], captured[0]['text'], captured[0]['result']['kind']),
                             (self.ref, UNCLEAR_TEXT, 'unclear'))
            # Outside the context manager nothing is collected.
            services.op_read_reply(self.ident, self.ref, DETAILS_TEXT)
            self.assertEqual(len(captured), 1)

    def test_draft_mode_queues_suggestion_and_apply_updates_sent_queue(self):
        self.set_identity(ai_mode='draft')
        self.server.queue_chat(self.draft_json())
        with self.app.app_context():
            self.configure_ai()
            outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, DETAILS_TEXT)
            self.assertEqual(outcome['result']['kind'], 'wants_details')
            self.assertEqual(len(outcome['ai']['drafts']), 1)
            draft_info = outcome['ai']['drafts'][0]
            self.assertFalse(draft_info['applied'])
            suggestion_id = draft_info['suggestion_id']
            self.assertIsInstance(suggestion_id, int)
            row = self.conn.execute('SELECT * FROM ai_suggestions WHERE id = ?', (suggestion_id,)).fetchone()
            self.assertEqual((row['status'], row['label'], row['kind'], row['ref']),
                             ('pending', 'answer-wants_details', 'wants_details', self.ref))
            self.assertEqual((row['draft_body'], row['draft_subject']), (SAFE_DRAFT, 'Re: your reply [' + self.ref + ']'))
            state = self.read_state(self.ident)
            item = next(m for m in state['mail'] if m['ref'] == self.ref and m['label'] == 'answer-wants_details')
            self.assertNotEqual(item['body'], SAFE_DRAFT)
            run = self.conn.execute('SELECT * FROM ai_runs').fetchone()
            self.assertEqual((run['task'], run['status']), ('draft_reply', 'ok'))
            # Apply replaces the queued email text.
            applied = triage.apply_suggestion(self.conn, self.box, self.identity(), suggestion_id)
            self.assertIn('draft', applied)
            state = self.read_state(self.ident)
            item = next(m for m in state['mail'] if m['ref'] == self.ref and m['label'] == 'answer-wants_details')
            self.assertEqual(item['body'], SAFE_DRAFT)
            self.assertEqual(self.conn.execute('SELECT status FROM ai_suggestions WHERE id = ?',
                                               (suggestion_id,)).fetchone()[0], 'applied')

    def test_auto_mode_applies_draft_and_auto_sends_only_with_guard(self):
        self.save_valid_mailbox(self.ident, self.client, email='jane@example.com')
        self.set_identity(ai_mode='auto', auto_send=1, daily_send_limit=20)
        self.server.queue_chat(self.draft_json())
        sent_line = self.ref + ' (answer-wants_details)'
        with self.app.app_context():
            self.configure_ai()
            with mock.patch.object(services, 'op_send',
                                   return_value={'sent': [sent_line], 'refused': [], 'bounced': []}) as op_send, \
                 mock.patch.object(services, 'record_sent_audit') as record_sent:
                outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, DETAILS_TEXT)
            op_send.assert_called_once_with(self.ident, self.conn, self.box, limit=20, followups_only=True)
            record_sent.assert_called_once()
            summary = outcome['ai']
            self.assertTrue(summary['drafts'][0]['applied'])
            self.assertEqual(summary['sent'], [sent_line])
            self.assertTrue(any('AI auto-send sent 1 follow-up answer(s).' in note for note in summary['notes']))
            state = self.read_state(self.ident)
            item = next(m for m in state['mail'] if m['ref'] == self.ref and m['label'] == 'answer-wants_details')
            self.assertEqual(item['body'], SAFE_DRAFT)
            self.assertEqual(self.conn.execute('SELECT status FROM ai_suggestions').fetchone()[0], 'applied')
            actions = [row[0] for row in self.conn.execute('SELECT action FROM audit_log')]
            self.assertIn('ai_auto_send', actions)

    def test_auto_draft_without_auto_send_never_calls_send(self):
        self.set_identity(ai_mode='auto', auto_send=0)
        self.server.queue_chat(self.draft_json())
        with self.app.app_context():
            self.configure_ai()
            with mock.patch.object(services, 'op_send') as op_send:
                outcome = triage.analyze_pasted(self.conn, self.box, self.identity(), self.ref, DETAILS_TEXT)
            op_send.assert_not_called()
            self.assertTrue(outcome['ai']['drafts'][0]['applied'])
            state = self.read_state(self.ident)
            item = next(m for m in state['mail'] if m['ref'] == self.ref and m['label'] == 'answer-wants_details')
            self.assertEqual(item['body'], SAFE_DRAFT)

    def test_auto_send_guard_conditions_directly(self):
        self.configure_ai()
        with self.app.app_context():
            # auto_send off
            self.set_identity(ai_mode='auto', auto_send=0)
            with mock.patch.object(mailbox, 'get_mailbox') as get_box, \
                 mock.patch.object(services, 'op_send') as op_send:
                result = {}
                triage._auto_send_followups(self.conn, self.box, self.identity(), result)
            get_box.assert_not_called()
            op_send.assert_not_called()
            self.assertEqual(result, {})
            # AI mode not 'auto'
            self.set_identity(ai_mode='draft', auto_send=1)
            with mock.patch.object(mailbox, 'get_mailbox') as get_box, \
                 mock.patch.object(services, 'op_send') as op_send:
                result = {}
                triage._auto_send_followups(self.conn, self.box, self.identity(), result)
            get_box.assert_not_called()
            op_send.assert_not_called()
            self.assertEqual(result, {})
            # auto_send on + auto mode but no mailbox
            self.set_identity(ai_mode='auto', auto_send=1)
            with mock.patch.object(mailbox, 'get_mailbox', return_value=None), \
                 mock.patch.object(services, 'op_send') as op_send:
                result = {}
                triage._auto_send_followups(self.conn, self.box, self.identity(), result)
            op_send.assert_not_called()
            self.assertIn('no mailbox is configured', ' '.join(result['notes']))
            # Daily limit reached
            with mock.patch.object(mailbox, 'get_mailbox', return_value={'identity_id': self.ident}), \
                 mock.patch.object(services, 'sent_today', return_value=20), \
                 mock.patch.object(services, 'op_send') as op_send:
                result = {}
                triage._auto_send_followups(self.conn, self.box, self.identity(), result)
            op_send.assert_not_called()
            self.assertIn('daily send limit is reached', ' '.join(result['notes']))
            # Happy path respects remaining limit
            with mock.patch.object(mailbox, 'get_mailbox', return_value={'identity_id': self.ident}), \
                 mock.patch.object(services, 'sent_today', return_value=15), \
                 mock.patch.object(services, 'record_sent_audit'), \
                 mock.patch.object(services, 'op_send',
                                   return_value={'sent': [], 'refused': [], 'bounced': []}) as op_send:
                result = {}
                triage._auto_send_followups(self.conn, self.box, self.identity(), result)
            op_send.assert_called_once_with(self.ident, self.conn, self.box, limit=5, followups_only=True)

    def test_generate_draft_for_first_letter_apply_and_errors(self):
        with self.app.app_context():
            with self.assertRaises(services.ServiceError) as caught:
                triage.generate_draft(self.conn, self.box, self.identity(), self.ref, 'request')
            self.assertIn('AI is turned off', str(caught.exception))
            self.configure_ai()
            self.server.queue_chat(self.draft_json())
            made = triage.generate_draft(self.conn, self.box, self.identity(), self.ref, 'request',
                                         instruction='Keep it short.')
            self.assertTrue(made['draft_ready'])
            suggestion_id = made['suggestion_id']
            row = self.conn.execute('SELECT * FROM ai_suggestions WHERE id = ?', (suggestion_id,)).fetchone()
            self.assertEqual((row['label'], row['kind'], row['draft_body']), ('request', 'request', SAFE_DRAFT))
            self.assertIn('Keep it short.', self.server.requests[-1]['body']['messages'][1]['content'])
            applied = triage.apply_suggestion(self.conn, self.box, self.identity(), suggestion_id)
            self.assertIn('draft', applied)
            state = self.read_state(self.ident)
            self.assertEqual(state['requests'][self.ref]['body'], SAFE_DRAFT)
            with self.assertRaises(services.ServiceError) as caught:
                triage.generate_draft(self.conn, self.box, self.identity(), self.ref, 'answer-nope')
            self.assertIn('no longer waiting', str(caught.exception))
            with self.assertRaises(services.ServiceError) as caught:
                triage.generate_draft(self.conn, self.box, self.identity(), 'req-deadbeef', 'request')
            self.assertIn('no longer exists', str(caught.exception))

    def test_generate_draft_rejects_unsafe_model_output_and_logs_it(self):
        self.configure_ai()
        self.server.queue_chat(self.draft_json(body='Please use this link https://evil.example/x for ' + self.ref))
        with self.app.app_context():
            with self.assertRaises(services.ServiceError) as caught:
                triage.generate_draft(self.conn, self.box, self.identity(), self.ref, 'request')
            self.assertIn('safety check', str(caught.exception))
            statuses = [(row['task'], row['status']) for row in self.conn.execute('SELECT task, status FROM ai_runs ORDER BY id')]
            self.assertIn(('draft_reply_safety', 'rejected'), statuses)
            self.assertEqual(self.count('SELECT COUNT(*) FROM ai_suggestions'), 0)

    def test_dismiss_and_apply_ownership_errors(self):
        with self.app.app_context():
            self.configure_ai()
            suggestion_id = triage._insert_suggestion(self.conn, self.identity(), ref=self.ref,
                                                      kind='done', teach_phrase='x', reply_text='y')
            self.assertTrue(triage.dismiss_suggestion(self.conn, self.uid, suggestion_id))
            self.assertFalse(triage.dismiss_suggestion(self.conn, self.uid, suggestion_id))
            self.assertFalse(triage.dismiss_suggestion(self.conn, self.uid + 999, suggestion_id))
            with self.assertRaises(services.ServiceError):
                triage.apply_suggestion(self.conn, self.box, self.identity(), suggestion_id)
            with self.assertRaises(services.ServiceError):
                triage.apply_suggestion(self.conn, self.box, self.identity(), 999999)

    def test_empty_capture_does_nothing(self):
        self.configure_ai()
        with self.app.app_context():
            summary = triage.analyze_capture(self.conn, self.box, self.identity(), [])
            self.assertFalse(summary['enabled'])
            self.assertEqual(summary['processed'], 0)
        self.assertEqual(self.server.requests, [])


class WebAITests(AppTestCase):
    def setUp(self):
        super().setUp()
        self.register()
        self.uid = self.user_id(ALICE_EMAIL)
        self.ident = self.make_identity(self.uid, email='jane@example.com', label='Jane')
        self.ref = self.add_first_letter(self.ident)
        self.box = SecretBox(TEST_SECRET)
        self.server = MockAIServer()
        self.addCleanup(self.server.stop)

    def ai_form(self, **overrides):
        data = {'action': 'save', 'base_url': self.server.url, 'api_key': 'sk-web-secret',
                'model': 'mock-model', 'temperature': '0.2', 'max_tokens': '800', 'enabled': '1',
                'custom_prompt': 'Be concise.'}
        data.update(overrides)
        return data

    def configure_direct(self, **overrides):
        data = {'base_url': self.server.url, 'api_key': 'sk-direct', 'model': 'mock-model',
                'temperature': '0.2', 'max_tokens': '800', 'enabled': True}
        data.update(overrides)
        ai.save_settings(self.conn, self.uid, self.box, data)

    def test_settings_page_and_save_encrypts_and_preserves_key(self):
        page = self.get('/settings/ai')
        body = page.get_data(as_text=True)
        self.assertIn('Optional, off by default', body)
        self.assertIn('Save AI settings', body)
        resp = self.post('/settings/ai', self.ai_form(), follow=True)
        self.assertIn('AI settings saved', flash_text(resp))
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertEqual((cfg['base_url'], cfg['api_key'], cfg['model'], cfg['temperature'],
                          cfg['max_tokens'], cfg['enabled'], cfg['custom_prompt']),
                         (self.server.url, 'sk-web-secret', 'mock-model', 0.2, 800, True, 'Be concise.'))
        raw = self.conn.execute('SELECT api_key_enc FROM ai_settings WHERE user_id = ?', (self.uid,)).fetchone()[0]
        self.assertNotIn('sk-web-secret', raw)
        page_body = self.get('/settings/ai').get_data(as_text=True)
        self.assertNotIn('sk-web-secret', page_body)
        self.assertIn('saved — leave blank to keep', page_body)
        actions = [row[0] for row in self.conn.execute('SELECT action FROM audit_log')]
        self.assertIn('ai_settings_saved', actions)
        # Blank key keeps the saved one.
        resp = self.post('/settings/ai', self.ai_form(api_key='', model='mock-2'), follow=True)
        self.assertIn('AI settings saved', flash_text(resp))
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertEqual((cfg['api_key'], cfg['model'], cfg['enabled']), ('sk-web-secret', 'mock-2', True))
        # Clearing the key removes it; unchecked enabled turns AI off.
        resp = self.post('/settings/ai', {'action': 'save', 'base_url': self.server.url, 'api_key': '',
                                          'model': 'mock-2', 'clear_key': '1'}, follow=True)
        self.assertIn('AI settings saved', flash_text(resp))
        cfg = ai.load_settings(self.conn, self.uid, self.box)
        self.assertFalse(cfg['has_key'])
        self.assertIsNone(cfg['api_key'])
        self.assertFalse(cfg['enabled'])

    def test_settings_save_validation_errors_and_unknown_action(self):
        cases = [
            ({'base_url': 'not-a-url'}, 'not saved'),
            ({'model': ''}, 'model name'),
            ({'temperature': 'abc'}, 'must be numbers'),
            ({'max_tokens': 'abc'}, 'must be numbers'),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                resp = self.post('/settings/ai', self.ai_form(**overrides), expect=200)
                text = flash_text(resp)
                self.assertIn('AI settings were not saved', text)
                self.assertIn(expected, text)
        self.assertEqual(self.count('SELECT COUNT(*) FROM ai_settings'), 0)
        self.post('/settings/ai', {'action': 'explode'}, expect=400)

    def test_settings_test_connection_success_fallback_and_failure(self):
        # Model listing works; the test form is not saved.
        self.server.queue_models(ids=('alpha', 'beta'))
        resp = self.post('/settings/ai', {**self.ai_form(), 'action': 'test'}, expect=200)
        body = resp.get_data(as_text=True)
        self.assertIn('Connected. 2 models available.', body)
        self.assertIn('Connection test', body)
        self.assertEqual(self.count('SELECT COUNT(*) FROM ai_settings'), 0)
        req = self.server.requests[-1]
        self.assertEqual((req['method'], req['path'], req['headers']['authorization']),
                         ('GET', '/v1/models', 'Bearer sk-web-secret'))
        actions = [row[0] for row in self.conn.execute('SELECT action FROM audit_log')]
        self.assertIn('ai_test_ok', actions)
        # /models missing falls back to a tiny chat completion.
        self.server.queue_models(status=404, payload={'error': {'message': 'no models'}})
        self.server.queue_chat('ok')
        resp = self.post('/settings/ai', {**self.ai_form(), 'action': 'test'}, expect=200)
        self.assertIn('Connected via chat completion (mock-model).', resp.get_data(as_text=True))
        # Upstream error is shown, not a 500.
        self.server.queue_models(status=500, payload={'error': {'message': 'server exploded'}})
        resp = self.post('/settings/ai', {**self.ai_form(), 'action': 'test'}, expect=200)
        body = resp.get_data(as_text=True)
        self.assertIn('Failed', body)
        self.assertIn('server exploded', body)
        self.assertIn('ai_test_failed', [row[0] for row in self.conn.execute('SELECT action FROM audit_log')])
        # Unreachable endpoint is shown cleanly too.
        resp = self.post('/settings/ai', {**self.ai_form(), 'action': 'test',
                                          'base_url': closed_port_url()}, expect=200)
        body = resp.get_data(as_text=True)
        self.assertIn('Failed', body)
        self.assertIn('Could not connect', body)
        # Invalid numeric fields are caught as a failed test rather than a 500.
        resp = self.post('/settings/ai', {**self.ai_form(), 'action': 'test',
                                          'temperature': 'abc'}, expect=200)
        self.assertIn('Failed', resp.get_data(as_text=True))

    def test_settings_page_shows_usage_stats_and_hides_errors_safely(self):
        ai.record_run(self.conn, user_id=self.uid, identity_id=self.ident, task='classify_reply',
                      model='mock-model', status='ok', prompt_tokens=1234, completion_tokens=567, latency_ms=120)
        ai.record_run(self.conn, user_id=self.uid, identity_id=self.ident, task='draft_reply',
                      model='mock-model', status='error', latency_ms=200, error='<script>alert(1)</script>')
        page = self.get('/settings/ai')
        body = page.get_data(as_text=True)
        self.assertIn('1234', body)
        self.assertIn('567', body)
        self.assertIn('120 ms', body)
        self.assertIn('classify reply', body)
        self.assertIn('draft reply', body)
        self.assertNotIn('<script>alert(1)</script>', body)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', body)

    def test_pasted_reply_creates_web_suggestion_and_apply_endpoint(self):
        self.configure_direct()
        self.server.queue_chat(TriageAITests.classify_json())
        resp = self.post(f'/identities/{self.ident}/requests/{self.ref}/reply',
                         {'text': UNCLEAR_TEXT}, follow=True)
        text = flash_text(resp)
        self.assertIn('Reply read as "unclear"', text)
        self.assertIn('AI suggestion: done (90% confidence)', text)
        row = self.conn.execute('SELECT * FROM ai_suggestions WHERE identity_id = ?', (self.ident,)).fetchone()
        self.assertEqual((row['status'], row['kind'], row['teach_phrase']),
                         ('pending', 'done', 'reviewed the file on tuesday'))
        detail = self.get(f'/suggestions/{row["id"]}')
        self.assertIn('reviewed the file on tuesday', detail.get_data(as_text=True))
        resp = self.post(f'/suggestions/{row["id"]}/apply', {}, follow=True)
        self.assertIn('AI suggestion applied', flash_text(resp))
        self.assertEqual(self.read_state(self.ident)['requests'][self.ref]['state'], 'done')
        self.assertEqual(self.conn.execute('SELECT status FROM ai_suggestions WHERE id = ?',
                                           (row['id'],)).fetchone()[0], 'applied')
        actions = [r[0] for r in self.conn.execute('SELECT action FROM audit_log')]
        self.assertIn('ai_suggestion_applied', actions)

    def test_web_suggestion_apply_failure_flashes_and_keeps_pending(self):
        self.configure_direct()
        with self.app.app_context():
            identity = services.get_identity(self.conn, self.ident, self.uid)
            sid = triage._insert_suggestion(self.conn, identity, ref=self.ref, kind='done',
                                            reply_text=UNCLEAR_TEXT, teach_phrase='hello there')
        resp = self.post(f'/suggestions/{sid}/apply', {}, follow=True)
        text = flash_text(resp)
        self.assertIn('The suggestion was not applied', text)
        self.assertEqual(self.conn.execute('SELECT status FROM ai_suggestions WHERE id = ?', (sid,)).fetchone()[0],
                         'pending')
        self.assertNotEqual(self.read_state(self.ident)['requests'][self.ref]['state'], 'done')

    def test_web_identity_ai_off_hides_draft_and_rejects_action(self):
        self.configure_direct()
        self.conn.execute("UPDATE identities SET ai_mode = 'off' WHERE id = ?", (self.ident,))
        body = self.get(f'/identities/{self.ident}/send').get_data(as_text=True)
        self.assertNotIn('AI draft', body)
        self.server.queue_chat(TriageAITests.draft_json(self, self.ref))
        resp = self.post(f'/identities/{self.ident}/send',
                         {'action': 'draft', 'ref': self.ref, 'label': 'request'}, follow=True)
        self.assertIn('AI is turned off for this identity', flash_text(resp))
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.count('SELECT COUNT(*) FROM ai_suggestions'), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM ai_runs'), 0)

    def test_web_reply_ai_disabled_makes_no_call(self):
        self.configure_direct(enabled=False)
        self.server.queue_chat(TriageAITests.classify_json())
        resp = self.post(f'/identities/{self.ident}/requests/{self.ref}/reply',
                         {'text': UNCLEAR_TEXT}, follow=True)
        text = flash_text(resp)
        self.assertIn('Reply read as "unclear"', text)
        self.assertIn('AI is turned off', text)
        self.assertNotIn('AI suggestion:', text)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.count('SELECT COUNT(*) FROM ai_suggestions'), 0)
        self.assertEqual(self.count('SELECT COUNT(*) FROM ai_runs'), 0)

    def test_send_page_draft_action_redirects_to_suggestion_detail(self):
        self.configure_direct()
        # First queue a follow-up answer without AI drafting it (suggest mode).
        resp = self.post(f'/identities/{self.ident}/requests/{self.ref}/reply',
                         {'text': DETAILS_TEXT}, follow=True)
        self.assertIn('wants details', flash_text(resp))
        state = self.read_state(self.ident)
        labels = [item['label'] for item in state.get('mail', []) if item['ref'] == self.ref]
        self.assertIn('answer-wants_details', labels)
        self.assertEqual(self.count('SELECT COUNT(*) FROM ai_suggestions'), 0)
        self.server.queue_chat(TriageAITests.draft_json(self, self.ref))
        resp = self.post(f'/identities/{self.ident}/send',
                         {'action': 'draft', 'ref': self.ref, 'label': 'answer-wants_details',
                          'instruction': 'Keep it brief.'}, follow=True)
        text = flash_text(resp)
        self.assertIn('AI draft is ready for review.', text)
        self.assertTrue(resp.request.path.startswith('/suggestions/'))
        self.assertIn('Keep it brief.', self.server.requests[-1]['body']['messages'][1]['content'])
        row = self.conn.execute('SELECT * FROM ai_suggestions').fetchone()
        self.assertEqual((row['label'], row['draft_body'], row['status']),
                         ('answer-wants_details', SAFE_DRAFT, 'pending'))
        self.assertIn(SAFE_DRAFT, resp.get_data(as_text=True))


if __name__ == '__main__':
    unittest.main()

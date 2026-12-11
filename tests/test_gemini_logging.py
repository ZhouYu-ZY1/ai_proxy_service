"""Standalone access/client logging must not expose Gemini query credentials."""
import io
import logging
import unittest
from unittest.mock import patch

import httpx
from uvicorn.logging import AccessFormatter

import app  # Installs the standalone service logging configuration.


class GeminiQueryLoggingTests(unittest.TestCase):
    def capture(self, name, emit, formatter=None):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(formatter or logging.Formatter('%(message)s'))
        logger = logging.getLogger(name)
        with patch.object(logger, 'handlers', [handler]), patch.object(logger, 'propagate', False), \
             patch.object(logger, 'level', logging.INFO), patch.object(logger, 'disabled', False):
            emit(logger)
        return stream.getvalue()

    def test_uvicorn_native_access_logs_redact_query_key_and_keep_access_fields(self):
        for version in ('v1beta', 'v1'):
            path = f'/{version}/models/gemini:streamGenerateContent?key=access-secret&alt=sse&key=second-secret'
            rendered = self.capture('uvicorn.access', lambda logger: logger.info(
                '%s - "%s %s HTTP/%s" %d', '127.0.0.1:1234', 'POST', path, '1.1', 200),
                AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False))
            self.assertNotIn('access-secret', rendered)
            self.assertNotIn('second-secret', rendered)
            self.assertIn(f'POST /{version}/models/gemini:streamGenerateContent', rendered)
            self.assertIn('alt=sse', rendered)
            self.assertIn('200 OK', rendered)

    def test_httpx_url_arguments_redact_query_key_and_keep_nonsecret_parameters(self):
        url = httpx.URL('https://upstream.test/v1beta/models/gemini:generateContent?alt=json&key=httpx-secret')
        rendered = self.capture('httpx', lambda logger: logger.info(
            'HTTP Request: %s %s "%s %d %s"', 'POST', url, 'HTTP/1.1', 200, 'OK'))
        self.assertNotIn('httpx-secret', rendered)
        self.assertIn('alt=json', rendered)
        self.assertIn('HTTP/1.1 200 OK', rendered)
        self.assertEqual(url.params['key'], 'httpx-secret', 'Logging must not mutate the real request URL')

    def test_preformatted_native_url_log_redacts_query_key(self):
        rendered = self.capture('httpx', lambda logger: logger.info(
            'HTTP Request: POST https://upstream.test/v1/models/gemini:generateContent?key=formatted-secret&alt=json "HTTP/1.1 200 OK"'))
        self.assertNotIn('formatted-secret', rendered)
        self.assertIn('alt=json', rendered)

    def test_noncredential_logs_keep_formatting(self):
        rendered = self.capture('uvicorn.access', lambda logger: logger.info(
            '%s - "%s %s HTTP/%s" %d', '127.0.0.1:1234', 'GET', '/admin?section=gemini', '1.1', 200),
            AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False))
        self.assertEqual(rendered, '127.0.0.1:1234 - "GET /admin?section=gemini HTTP/1.1" 200 OK\n')


if __name__ == '__main__':
    unittest.main()

"""The API client must turn every failure into ApiError (never a raw traceback)."""
import http.client
import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from osu_tools.api import ApiError, Client


class Response:
    """Context-manager response; `read` either fails (mid-body) or returns `body`."""

    def __init__(self, body=b'{}', error=None):
        self.body, self.error = body, error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        if self.error:
            raise self.error
        return self.body


class TrackedHTTPError(urllib.error.HTTPError):
    closed_by_client = False

    def close(self):
        self.closed_by_client = True
        super().close()


def http_error(code):
    return TrackedHTTPError('https://osu.ppy.sh/x', code, 'err', {}, io.BytesIO(b''))


class ApiErrorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'XDG_CACHE_HOME': temp.name, 'XDG_CONFIG_HOME': temp.name,
                                      'OSU_API_CLIENT_ID': '42', 'OSU_API_CLIENT_SECRET': 'secret'})
        env.start()
        self.addCleanup(env.stop)

    def test_failures_while_reading_the_body_become_api_errors(self):
        failures = [ConnectionResetError(104, 'reset by peer'),
                    http.client.IncompleteRead(b'{"a"', 50),
                    http.client.RemoteDisconnected('closed'),
                    TimeoutError('timed out')]
        for failure in failures:
            with self.subTest(failure=type(failure).__name__):
                client = Client(token='t', opener=lambda req, timeout, f=failure: Response(error=f))
                with self.assertRaises(ApiError) as ctx:
                    client.get('users/1/osu')
                self.assertIn('Cannot reach osu! API', str(ctx.exception))

    def test_http_status_is_exposed_not_parsed_from_the_message(self):
        for code in (403, 429, 500):
            with self.subTest(code=code):
                def opener(req, timeout, code=code):
                    raise http_error(code)
                with self.assertRaises(ApiError) as ctx:
                    Client(token='t', opener=opener).get('x')
                self.assertEqual(ctx.exception.status, code)

    def test_http_error_responses_are_closed(self):
        for code in (401, 404, 429, 500):
            with self.subTest(code=code):
                error = http_error(code)

                def opener(req, timeout, error=error):
                    raise error
                try:
                    Client(token='t', opener=opener).get('x')
                except ApiError:
                    pass
                self.assertTrue(error.closed_by_client)

    def test_404_is_none(self):
        def opener(req, timeout):
            raise http_error(404)
        self.assertIsNone(Client(token='t', opener=opener).get('x'))

    def test_token_response_without_access_token_is_an_api_error(self):
        client = Client(opener=lambda req, timeout: Response(json.dumps({'error': 'weird'}).encode()))
        with self.assertRaisesRegex(ApiError, 'access token'):
            client.token()

    def test_token_endpoint_404_is_an_api_error_not_a_type_error(self):
        def opener(req, timeout):
            raise http_error(404)
        with self.assertRaises(ApiError):
            Client(opener=opener).token()

    def test_garbage_expires_in_does_not_break_a_valid_token(self):
        body = json.dumps({'access_token': 'abc', 'expires_in': None}).encode()
        self.assertEqual(Client(opener=lambda req, timeout: Response(body)).token(), 'abc')

    def test_401_refreshes_the_token_once_then_succeeds(self):
        calls = {'api': 0, 'token': 0}

        def opener(req, timeout):
            if req.full_url.endswith('/oauth/token'):
                calls['token'] += 1
                return Response(json.dumps({'access_token': f"tok{calls['token']}", 'expires_in': 3600}).encode())
            calls['api'] += 1
            if calls['api'] == 1:
                raise http_error(401)
            self.assertEqual(req.get_header('Authorization'), 'Bearer tok2')
            return Response(b'{"ok": true}')

        self.assertEqual(Client(opener=opener).get('users/1/osu'), {'ok': True})
        self.assertEqual(calls, {'api': 2, 'token': 2})

    def test_persistent_401_gives_up_after_one_retry(self):
        calls = {'api': 0}

        def opener(req, timeout):
            if req.full_url.endswith('/oauth/token'):
                return Response(json.dumps({'access_token': 't', 'expires_in': 3600}).encode())
            calls['api'] += 1
            raise http_error(401)

        with self.assertRaises(ApiError) as ctx:
            Client(opener=opener).get('users/1/osu')
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(calls['api'], 2)


if __name__ == '__main__':
    unittest.main()

"""Small, opt-in osu! API v2 client. No external Python dependencies."""
import http.client
import json
import os
from pathlib import Path
import stat
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from .paths import cache_dir, config_dir

API_BASE = 'https://osu.ppy.sh'


class ApiError(RuntimeError):
    """Any osu! API failure. `status` is the HTTP status when there was one."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def credentials():
    cid = os.environ.get('OSU_API_CLIENT_ID')
    secret = os.environ.get('OSU_API_CLIENT_SECRET')
    if cid and secret:
        return str(cid), secret
    for filename in (config_dir() / 'api.conf', Path('~/.local/share/osu-tools/api.conf').expanduser()):
        if not filename.is_file():
            continue
        if os.name == 'posix' and filename.stat().st_mode & (stat.S_IRGRP | stat.S_IROTH):
            raise ApiError(f'{filename} is readable by other users; chmod 600 it first')
        vals = {}
        for line in filename.read_text(encoding='utf-8').splitlines():
            k, sep, v = line.strip().partition('=')
            if sep and not k.startswith('#'):
                vals[k.strip()] = v.strip().strip('"\'')
        if vals.get('client_id') and vals.get('client_secret'):
            return vals['client_id'], vals['client_secret']
    raise ApiError('API credentials missing; set OSU_API_CLIENT_ID/OSU_API_CLIENT_SECRET '
                   'or ~/.config/osu-tools/api.conf with client_id= and client_secret= (chmod 600)')


class Client:
    def __init__(self, base=API_BASE, opener=None, token=None):
        self.base = base.rstrip('/')
        self.opener = opener or urllib.request.urlopen
        self._token = token

    def token(self):
        if self._token:
            return self._token
        cid, secret = credentials()
        cache = cache_dir() / 'token.json'
        try:
            blob = json.loads(cache.read_text())
            if blob.get('client_id') == cid and blob.get('expires_at', 0) > time.time() + 60:
                self._token = blob['access_token']
                return self._token
        except (OSError, ValueError, KeyError, TypeError):
            pass
        body = urllib.parse.urlencode({'client_id': cid, 'client_secret': secret,
                                      'grant_type': 'client_credentials', 'scope': 'public'}).encode()
        request = urllib.request.Request(self.base+'/oauth/token', data=body,
                                         headers={'Accept': 'application/json',
                                                  'Content-Type': 'application/x-www-form-urlencoded'})
        data = self._request(request)
        if not isinstance(data, dict) or not data.get('access_token'):
            raise ApiError('osu! API token response did not include an access token')
        self._token = data['access_token']
        try:
            ttl = int(data.get('expires_in', 3600))
        except (TypeError, ValueError):
            ttl = 3600
        try:
            cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Write atomically to prevent torn cache records.
            fd, temp = tempfile.mkstemp(dir=cache.parent, prefix='.token-')
            try:
                os.chmod(temp, 0o600)
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    json.dump({'client_id': cid, 'access_token': self._token,
                               'expires_at': time.time() + ttl}, f)
                os.replace(temp, cache)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
        except OSError:
            pass  # cache failures must not prevent API calls
        return self._token

    def _request(self, request):
        try:
            with self.opener(request, timeout=15) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            exc.close()  # an HTTPError is a live response; don't hold its connection until GC
            if exc.code == 404:
                return None
            if exc.code == 429:
                raise ApiError('osu! API rate limit reached; retry later', status=429) from exc
            raise ApiError(f'osu! API returned HTTP {exc.code} for {request.full_url}',
                           status=exc.code) from exc
        except (OSError, http.client.HTTPException) as exc:
            # URLError, timeouts, resets and truncated bodies (read inside json.load) all land here.
            raise ApiError(f'Cannot reach osu! API: {exc}') from exc
        except (ValueError, KeyError) as exc:
            raise ApiError('Unexpected osu! API response') from exc

    def get(self, path, params=None):
        url = self.base + '/api/v2/' + path.lstrip('/')
        if params:
            url += '?' + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers={
            'Authorization': 'Bearer ' + self.token(),
            'Accept': 'application/json',
            'User-Agent': 'osu-tools/0.2 (personal lightweight CLI)'})
        try:
            return self._request(request)
        except ApiError as exc:
            if exc.status == 401:
                self._token = None
                request.remove_header('Authorization')
                # revoke cache: token may have been invalidated early
                try: (cache_dir() / 'token.json').unlink()
                except OSError: pass
                request.add_header('Authorization', 'Bearer '+self.token())
                return self._request(request)
            raise

    def post(self, path, payload):
        """JSON POST to a public OAuth endpoint; no gameplay data is uploaded."""
        url = self.base + '/api/v2/' + path.lstrip('/')
        body = json.dumps(payload).encode('utf-8')

        def send():
            request = urllib.request.Request(url, data=body, headers={
                'Authorization': 'Bearer ' + self.token(),
                'Accept': 'application/json',
                'Content-Type': 'application/json',
                'User-Agent': 'osu-tools/0.2 (personal lightweight CLI)'})
            return self._request(request)

        try:
            return send()
        except ApiError as exc:
            if 'HTTP 401 ' not in str(exc):
                raise
            self._token = None
            try:
                (cache_dir() / 'token.json').unlink()
            except OSError:
                pass
            return send()

    def official_score(self, score_id, mode):
        if mode not in ('osu', 'taiko', 'fruits', 'mania') or not 0 < int(score_id) < 2**63:
            raise ValueError('Invalid online score id or ruleset')
        return self.get(f'scores/{mode}/{int(score_id)}')

    def beatmap_attributes(self, beatmap_id, mode, mods=0):
        if mode not in ('osu', 'taiko', 'fruits', 'mania') or not 0 < int(beatmap_id) < 2**63:
            raise ValueError('Invalid beatmap id or ruleset')
        return self.post(f'beatmaps/{int(beatmap_id)}/attributes',
                         {'ruleset': mode, 'mods': int(mods)})

    def user(self, name, mode='osu'):
        return self.get('users/'+urllib.parse.quote(str(name), safe='')+'/'+mode,
                        {'key': 'id' if str(name).isdigit() else 'username'})

    def beatmap_for_checksum(self, checksum):
        return self.get('beatmaps/lookup', {'checksum': checksum})

    def beatmap_scores(self, beatmap_id, mode, *, legacy_only=False):
        params = {'mode': mode}
        if legacy_only:
            params['legacy_only'] = 1
        return self.get(f'beatmaps/{beatmap_id}/scores', params)

    def user_score(self, beatmap_id, user_id, mode, *, legacy_only=False):
        params = {'mode': mode}
        if legacy_only:
            params['legacy_only'] = 1
        return self.get(f'beatmaps/{beatmap_id}/scores/users/{user_id}', params)

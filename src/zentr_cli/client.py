"""Small service client: fixed origins, bounded reads, no redirect forwarding."""
import base64
import json
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

import httpx

ORIGINS = {name: f'https://{name}.zentr.dev' for name in
           ('api', 'status', 'convert', 'drop', 'auth', 'docs', 'hosting')}


class ZentrError(Exception):
    """An actionable error suitable for terminal output."""


def safe_url(value):
    p = urlsplit(value)
    if (p.scheme != 'https' or not p.hostname or p.username or p.password
            or p.port not in (None, 443)
            or not (p.hostname == 'zentr.dev' or p.hostname.endswith('.zentr.dev'))):
        raise ZentrError('Expected an HTTPS zentr.dev URL.')
    return value


def _authorization(token):
    if not isinstance(token, str) or not token.strip():
        raise ZentrError('Hosting needs you to be signed in to Zentr. Run zentr --login.')
    return {'Authorization': 'Bearer ' + token}


def encode(data):
    return base64.urlsafe_b64encode(data).decode().rstrip('=')


def decode(value):
    return base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True)


@contextmanager
def new_output(path):
    """Create exclusively; remove partial output if a transfer fails."""
    target = Path(path)
    with target.open('xb') as handle:
        try:
            yield handle
        except BaseException:
            handle.close()
            target.unlink(missing_ok=True)
            raise


class Client:
    def __init__(self, timeout=60, transport=None):
        self.http = httpx.Client(timeout=timeout, follow_redirects=False,
                                 headers={'User-Agent': 'zentr-cli/0.1.0'}, transport=transport)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.http.close()

    @contextmanager
    def stream(self, method, service, path, *, detail=False, **kwargs):
        with self.http.stream(method, ORIGINS[service] + path, **kwargs) as response:
            if not 200 <= response.status_code < 300:
                # Never echo response bodies or URLs: they may contain secrets.
                code = response.status_code
                hint = {401: 'Access token missing or expired.', 403: 'Access denied.',
                        404: 'Not found or expired.', 413: 'Upload is too large.',
                        429: 'Rate limited; try again later.'}.get(code, 'Service request failed.')
                message = self._error_message(response) if detail else None
                raise ZentrError(f'{service}: HTTP {code}. {message or hint}')
            yield response

    @staticmethod
    def _error_message(response):
        """Read only a bounded, explicit API error; never the raw response body."""
        try:
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                if len(body) > 4096:
                    return None
            data = json.loads(body)
        except (ValueError, UnicodeError, httpx.HTTPError):
            return None
        value = data.get('error') if isinstance(data, dict) else None
        if not isinstance(value, str):
            return None
        value = ''.join(c for c in value if c.isprintable()).strip()
        return value[:300] or None

    def request(self, method, service, path, *, raw=False, limit=8 * 1024 * 1024, **kwargs):
        with self.stream(method, service, path, **kwargs) as response:
            data = bytearray()
            for chunk in response.iter_bytes():
                data.extend(chunk)
                if len(data) > limit:
                    raise ZentrError('Service response exceeds the expected size.')
            if raw:
                return bytes(data)
            try:
                return json.loads(data)
            except (ValueError, UnicodeError) as exc:
                raise ZentrError(f'{service}: expected a JSON response.') from exc

    def services(self):
        data = self.request('GET', 'api', '/h/main')
        if isinstance(data, dict) and isinstance(data.get('data'), str):
            try:
                data = json.loads(decode(data['data']))
            except (ValueError, UnicodeError) as exc:
                raise ZentrError('Invalid service registry encoding.') from exc
        if not isinstance(data, list):
            raise ZentrError('Unexpected service registry format.')
        result = []
        for row in data:
            if not isinstance(row, dict) or not isinstance(row.get('name'), str) or not isinstance(row.get('url'), str):
                raise ZentrError('Invalid service registry entry.')
            result.append({'name': row['name'], 'url': safe_url(row['url'])})
        return result

    def status(self):
        return self.request('GET', 'status', '/api/status')

    def capabilities(self):
        result = self.request('GET', 'convert', '/api/capabilities')
        if not isinstance(result, dict):
            raise ZentrError('Unexpected conversion capabilities.')
        return result

    def convert(self, source, conversion, output, options):
        if not self.capabilities().get(conversion):
            raise ZentrError(f'Conversion unavailable: {conversion}. Run zentr convert formats.')
        if Path(source).resolve() == Path(output).resolve():
            raise ZentrError('Input and output must be different files.')
        # Opening output first prevents any upload when the destination exists.
        with Path(source).open('rb') as src, new_output(output) as dst:
            with self.stream('POST', 'convert', '/api/convert',
                             files={'file': (Path(source).name, src, 'application/octet-stream')},
                             data={'conversion': conversion, 'options': json.dumps(options)}) as response:
                for chunk in response.iter_bytes():
                    dst.write(chunk)
        return {'output': str(Path(output).resolve()), 'bytes': Path(output).stat().st_size}

    def hosting_config(self, token):
        result = self.request('GET', 'hosting', '/api/hosting/config',
                              headers=_authorization(token), detail=True)
        if not isinstance(result, dict):
            raise ZentrError('Unexpected Hosting configuration.')
        return result

    def hosting_projects(self, token):
        result = self.request('GET', 'hosting', '/api/hosting/projects',
                              headers=_authorization(token), detail=True)
        rows = result.get('projects') if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise ZentrError('Unexpected Hosting project list.')
        projects = []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('id'), str):
                raise ZentrError('Invalid Hosting project record.')
            projects.append(row)
        return projects

    def hosting_project(self, token, reference):
        if not isinstance(reference, str) or not reference.strip():
            raise ZentrError('Choose a Hosting project by name or address.')
        value = reference.strip()
        projects = self.hosting_projects(token)
        for project in projects:
            if project.get('id') == value:
                return project
        lowered = value.lower()
        for project in projects:
            if str(project.get('slug', '')).lower() == lowered:
                return project
        named = [p for p in projects if str(p.get('name', '')).lower() == lowered]
        if len(named) == 1:
            return named[0]
        if len(named) > 1:
            raise ZentrError('More than one project has that name. Use its address instead.')
        raise ZentrError('Hosting project not found. Run zentr hosting list.')

    def hosting_create(self, token, name, slug, framework='html', build_command='', output_directory='dist'):
        payload = {'name': name, 'slug': slug, 'type': 'static', 'framework': framework,
                   'sourceType': 'upload', 'buildCommand': build_command,
                   'outputDirectory': output_directory}
        result = self.request('POST', 'hosting', '/api/hosting/projects',
                              headers=_authorization(token), json=payload, detail=True)
        project = result.get('project') if isinstance(result, dict) else None
        if not isinstance(project, dict) or not isinstance(project.get('id'), str):
            raise ZentrError('Unexpected Hosting project response.')
        return project

    def hosting_deploy(self, token, project_id, archive, source=False):
        target = Path(archive).expanduser()
        if not target.is_file():
            raise ZentrError('ZIP file not found: ' + str(target))
        if target.suffix.lower() != '.zip':
            raise ZentrError('Hosting accepts a .zip archive of your website.')
        size = target.stat().st_size
        config = self.hosting_config(token)
        limits = config.get('uploadLimits')
        limit = limits.get('compressed') if isinstance(limits, dict) else None
        limit = limit if isinstance(limit, int) and limit > 0 else 8 * 1024 * 1024
        if size > limit:
            raise ZentrError(f'ZIP is larger than the current {limit // (1024 * 1024)} MiB Hosting limit.')
        headers = _authorization(token)
        headers.update({'Content-Type': 'application/zip',
                        'X-Upload-Mode': 'source' if source else 'prebuilt'})
        return self.request('POST', 'hosting',
                            f'/api/hosting/projects/{quote(project_id, safe="")}/upload',
                            headers=headers, content=target.read_bytes(), detail=True)

    def hosting_deployments(self, token, project_id):
        result = self.request('GET', 'hosting',
                              f'/api/hosting/projects/{quote(project_id, safe="")}/deployments',
                              headers=_authorization(token), detail=True)
        rows = result.get('deployments') if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise ZentrError('Unexpected Hosting release history.')
        return [row for row in rows if isinstance(row, dict)]

    def hosting_logs(self, token, deployment_id, severity='', search=''):
        query = urlencode({key: value for key, value in
                           (('severity', severity), ('search', search)) if value})
        path = f'/api/hosting/deployments/{quote(deployment_id, safe="")}/logs'
        result = self.request('GET', 'hosting', path + ('?' + query if query else ''),
                              headers=_authorization(token), detail=True)
        rows = result.get('logs') if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise ZentrError('Unexpected Hosting deployment logs.')
        return [row for row in rows if isinstance(row, dict)]

    def hosting_rollback(self, token, deployment_id):
        return self.request('POST', 'hosting',
                            f'/api/hosting/deployments/{quote(deployment_id, safe="")}/rollback',
                            headers=_authorization(token), json={}, detail=True)

    def hosting_pause(self, token, project_id, paused=True):
        return self.request('POST', 'hosting',
                            f'/api/hosting/projects/{quote(project_id, safe="")}/pause',
                            headers=_authorization(token), json={'paused': paused}, detail=True)

    def hosting_delete(self, token, project_id, confirm):
        return self.request('DELETE', 'hosting',
                            f'/api/hosting/projects/{quote(project_id, safe="")}',
                            headers=_authorization(token), json={'confirm': confirm}, detail=True)

    def hosting_usage(self, token):
        result = self.request('GET', 'hosting', '/api/hosting/usage',
                              headers=_authorization(token), detail=True)
        if not isinstance(result, dict):
            raise ZentrError('Unexpected Hosting usage response.')
        return result


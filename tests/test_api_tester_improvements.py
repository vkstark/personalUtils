"""
Behaviour tests for APITester against a local HTTP server (127.0.0.1 only).
"""
import http.server
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from tools.APITester import api_tester
from tools.APITester.api_tester import APITester


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _serve(self):
        length = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(length)
        self.server.seen.append((self.path, self.headers, body))
        self.server.routes.get(self.path, _ok)(self)

    do_GET = do_POST = _serve


def _reply(handler, body=b'', status=200, headers=()):
    handler.send_response(status)
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header('Content-Length', str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _ok(handler):
    _reply(handler, b'ok', headers=[('Content-Type', 'text/plain')])


@pytest.fixture
def start_server():
    """Factory for local servers; each records (path, headers, body) in .seen"""
    servers = []

    def start(routes=None):
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
        server.daemon_threads = True
        server.routes = routes or {}
        server.seen = []
        server.url = f'http://127.0.0.1:{server.server_port}'
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """Temp home (history file) and no proxy settings from the host"""
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('USERPROFILE', str(tmp_path))
    for name in ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy'):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def loopback_ok(monkeypatch):
    """Let the SSRF guard through so tests can talk to the local server"""
    monkeypatch.setattr(api_tester, '_ip_is_blocked', lambda ip: False)


def _run_cli(monkeypatch, *argv):
    """Run main() in-process and return its exit code"""
    monkeypatch.setattr(sys, 'argv', ['api_tester.py', *argv])
    with pytest.raises(SystemExit) as exc:
        api_tester.main()
    return exc.value.code


def _redirect_to(location):
    return lambda handler: _reply(handler, status=302, headers=[('Location', location)])


@pytest.mark.usefixtures('loopback_ok')
class TestRedirectCredentials:
    SECRETS = {'Authorization': 'Bearer SECRET', 'Cookie': 'sid=1', 'X-API-Key': 'K'}

    def test_credentials_not_sent_to_another_host(self, start_server, capsys):
        other = start_server()
        api = start_server({'/go': _redirect_to(other.url + '/landing')})

        result = APITester(colors=False).request(
            api.url + '/go', headers={**self.SECRETS, 'X-Trace': 'abc'})

        assert result['status'] == 200
        assert api.seen[0][1]['Authorization'] == 'Bearer SECRET'
        _, received, _ = other.seen[0]
        assert [name for name in self.SECRETS if name in received] == []
        assert received['X-Trace'] == 'abc'
        assert 'not forwarding' in capsys.readouterr().err

    def test_credentials_kept_on_same_host(self, start_server):
        api = start_server({'/go': _redirect_to('/landing')})

        APITester(colors=False).request(api.url + '/go', headers=dict(self.SECRETS))

        path, received, _ = api.seen[1]
        assert path == '/landing'
        assert received['Authorization'] == 'Bearer SECRET'

    @pytest.mark.parametrize('old,new,expected', [
        ('http://a.test/x', 'https://a.test/x', True),
        ('https://a.test/x', 'http://a.test/x', False),
        ('https://a.test/x', 'https://a.test:8443/x', False),
        ('https://a.test/x', 'https://a.test.evil.test/x', False),
    ])
    def test_origin_rules(self, old, new, expected):
        assert api_tester._same_origin(old, new) is expected


class TestAllowHost:
    def test_local_api_reachable_when_allowed(self, start_server, monkeypatch, capsys):
        url = start_server().url + '/api/users'

        assert _run_cli(monkeypatch, 'GET', url) == 1
        assert '--allow-host 127.0.0.1' in capsys.readouterr().out

        assert _run_cli(monkeypatch, 'GET', url, '--allow-host', '127.0.0.1') == 0
        assert 'Status: 200' in capsys.readouterr().out

    def test_only_the_named_host_is_allowed(self, start_server):
        """An allowed local API must not be able to bounce the request elsewhere"""
        inner = start_server()
        api = start_server({
            '/go': _redirect_to(f'http://localhost:{inner.server_port}/admin')})

        result = APITester(colors=False, allowed_hosts=['127.0.0.1']).request(api.url + '/go')

        assert result['success'] is False
        assert "'localhost'" in result['error']
        assert inner.seen == []

    def test_shared_address_space_is_internal(self):
        assert api_tester._ip_is_blocked('100.100.100.200')
        assert not api_tester._ip_is_blocked('93.184.216.34')

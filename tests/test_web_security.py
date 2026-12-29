"""Hardening tests: auth fail-closed, token channels, CSRF, proxy trust, upload cap."""
import hashlib
import io
import json
import logging
import threading
from configparser import ConfigParser
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from botamusique import interface, util
from botamusique.constants import load_lang
from botamusique.interface import ReverseProxied
from botamusique.localfiles import LocalFiles
from botamusique.media.cache import CachedItemWrapper, MusicCache
from botamusique.media.playlist import BasePlaylist, OneshotPlaylist
from botamusique.web_auth import WebAuthenticator, redact_sensitive_data


@pytest.fixture(autouse=True)
def load_english():
    load_lang("en_US")


def make_bot(tmp_path, **webinterface):
    root = tmp_path / 'music'
    root.mkdir(exist_ok=True)
    config = ConfigParser()
    base = {'webinterface': {'auth_method': 'token', 'upload_enabled': 'true',
                             'max_upload_file_size': '1K', 'max_attempts': '3',
                             'token_ttl': '604800', 'user': 'admin', 'password': 'x',
                             'access_address': 'http://localhost'},
            'bot': {'delete_allowed': 'true', 'username': 'bot', 'admin': 'id:7'},
            'commands': {'command_symbol': '!', 'requests_webinterface_access': 'web'}}
    base['webinterface'].update({k: str(v) for k, v in webinterface.items()})
    config.read_dict(base)
    settings = {}
    db = MagicMock()
    db.get.side_effect = lambda s, k, fallback=None: settings.get((s, k), fallback)
    db.set.side_effect = lambda s, k, v: settings.__setitem__((s, k), v)
    db.remove_option.side_effect = lambda s, k: settings.pop((s, k), None)
    db.items.side_effect = lambda s: [(k, v) for (sec, k), v in settings.items() if sec == s]
    db.has_option.side_effect = lambda s, k: (s, k) in settings
    music_db = MagicMock()
    bot = SimpleNamespace(music_folder=str(root), config=config, db=db,
                          music_db=music_db, cache=MagicMock(), playlist=MagicMock(),
                          is_proxied=False, is_admin=MagicMock(return_value=False))
    return bot, settings


def make_web(bot, *, with_proxy=False):
    if with_proxy:
        bot.is_proxied = True
    web = interface.WebInterface(bot)
    app = web.app

    def ping():
        return 'pong', 200

    app.add_url_rule('/ping', view_func=web.auth.requires_auth(ping), methods=['POST'])
    app.add_url_rule('/upload', view_func=web.auth.requires_auth(web.upload), methods=['POST'])
    app.config['TESTING'] = True
    if with_proxy:
        web.init_proxy()
    app.secret_key = 'test-secret'
    return web


def make_client(bot, *, with_proxy=False):
    return make_web(bot, with_proxy=with_proxy).app.test_client()


def grant_token(bot, settings, token='secrettoken', user='id:7'):
    import datetime
    settings[('web_token', util.hash_token(token))] = user
    settings[('user', user)] = json.dumps({
        'name': 'alice',
        'user_id': 7,
        'token': util.hash_token(token),
        'token_created': datetime.datetime.now().isoformat(),
    })
    settings[('privilege', 'web_access')] = json.dumps([user])


def login(client, token='secrettoken', origin='http://localhost'):
    return client.post('/ping', data={'token': token}, headers={'Origin': origin})


def proxy_login(client, headers, *, token='secrettoken',
                origin='https://music.example.com',
                base_url='http://music.example.com/', path='/ping',
                remote_addr=None):
    environ = {'REMOTE_ADDR': remote_addr} if remote_addr else {}
    return client.post(path, data={'token': token},
                       headers={'Origin': origin, **headers}, base_url=base_url,
                       environ_overrides=environ)


def test_unknown_auth_method_fails_closed(tmp_path):
    bot, settings = make_bot(tmp_path, auth_method='bogus')
    grant_token(bot, settings)
    client = make_client(bot)
    resp = client.post('/ping?token=secrettoken')
    assert resp.status_code == 403


def test_token_rejected_from_query_and_accepted_from_form_and_bearer_header(tmp_path):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    client = make_client(bot)
    assert client.post('/ping?token=secrettoken').status_code == 403
    # Form login is a browser flow and therefore requires a same-origin header.
    assert login(client).status_code == 200
    # A cookie-less Bearer API client does not need an Origin header.
    client2 = make_client(bot)
    r2 = client2.post('/ping', headers={'Authorization': 'Bearer secrettoken'})
    assert r2.status_code == 200


def test_token_form_login_without_origin_is_rejected(tmp_path):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    client = make_client(bot)
    assert client.post('/ping', data={'token': 'secrettoken'}).status_code == 403


def test_csrf_cross_origin_post_rejected(tmp_path):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    client = make_client(bot)
    assert login(client).status_code == 200
    # same-origin POST passes
    r_ok = client.post('/ping', headers={'Origin': 'http://localhost'})
    assert r_ok.status_code == 200
    # cross-origin POST rejected
    r_bad = client.post('/ping', headers={'Origin': 'https://evil.example'})
    assert r_bad.status_code == 403


def test_cross_origin_token_login_does_not_create_a_session(tmp_path):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    client = make_client(bot)
    response = client.post('/ping', data={'token': 'secrettoken'},
                           headers={'Origin': 'https://evil.example'})
    assert response.status_code == 403
    with client.session_transaction() as sess:
        assert 'user' not in sess


def test_csrf_null_missing_and_scheme_mismatch_are_rejected(tmp_path):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    client = make_client(bot)
    assert login(client).status_code == 200
    assert client.post('/ping', headers={'Origin': 'null'}).status_code == 403
    assert client.post('/ping').status_code == 403
    assert client.post('/ping', headers={'Origin': 'https://localhost'}).status_code == 403
    assert client.post('/ping', headers={'Origin': 'http://localhost:8080'}).status_code == 403


def test_reverse_proxied_ignores_headers_from_untrusted_peer():
    seen = {}

    def app(environ, start_response):
        seen['script_name'] = environ.get('SCRIPT_NAME', '')
        seen['remote'] = environ.get('REMOTE_ADDR', '')
        seen['scheme'] = environ.get('wsgi.url_scheme', '')
        start_response('200 OK', [])
        return [b'']

    wrapped = ReverseProxied(app, ('127.0.0.0/8', '::1'))
    env = {'REMOTE_ADDR': '203.0.113.5', 'PATH_INFO': '/myprefix/post',
           'HTTP_X_SCRIPT_NAME': '/myprefix', 'HTTP_X_REAL_IP': '10.0.0.9',
           'HTTP_X_SCHEME': 'https', 'HTTP_X_FORWARDED_SCHEME': 'https',
           'HTTP_X_FORWARDED_PROTO': 'https'}
    list(wrapped(env, lambda *a: None))
    assert seen['script_name'] == '' and seen['remote'] == '203.0.113.5' and seen['scheme'] == ''
    env2 = dict(env, REMOTE_ADDR='127.0.0.1')
    list(wrapped(env2, lambda *a: None))
    assert seen['script_name'] == '/myprefix' and seen['remote'] == '10.0.0.9' and seen['scheme'] == 'https'


def test_reverse_proxied_warns_once_when_ignoring_untrusted_headers(caplog):
    def app(environ, start_response):
        start_response('200 OK', [])
        return [b'']

    wrapped = ReverseProxied(app, ('127.0.0.0/8', '::1'))
    env = {'REMOTE_ADDR': '203.0.113.5', 'PATH_INFO': '/x',
           'HTTP_X_REAL_IP': '10.0.0.9', 'HTTP_X_FORWARDED_PROTO': 'https',
           'HTTP_X_FORWARDED_SCHEME': 'https'}
    with caplog.at_level('WARNING', logger='bot'):
        list(wrapped(dict(env), lambda *a: None))
        list(wrapped(dict(env), lambda *a: None))
    warnings = [r for r in caplog.records if 'trusted_proxies' in r.message]
    assert len(warnings) == 1  # warned once per peer, not per request
    assert '203.0.113.5' in warnings[0].message
    assert 'X-Forwarded-Proto' in warnings[0].message
    assert 'X-Forwarded-Scheme' in warnings[0].message


def test_reverse_proxied_warns_for_empty_untrusted_header(caplog):
    def app(environ, start_response):
        start_response('200 OK', [])
        return [b'']

    wrapped = ReverseProxied(app, ('127.0.0.0/8', '::1'))
    env = {'REMOTE_ADDR': '203.0.113.5', 'PATH_INFO': '/x',
           'HTTP_X_FORWARDED_PROTO': ''}
    with caplog.at_level('WARNING', logger='bot'):
        list(wrapped(env, lambda *a: None))
    warnings = [r for r in caplog.records if 'untrusted peer' in r.message]
    assert len(warnings) == 1


def test_reverse_proxied_invalid_scheme_warns_once_per_peer(caplog):
    def app(environ, start_response):
        start_response('200 OK', [])
        return [b'']

    wrapped = ReverseProxied(app, ('127.0.0.0/8', '::1'))
    env = {'REMOTE_ADDR': '127.0.0.1', 'PATH_INFO': '/x',
           'HTTP_X_FORWARDED_PROTO': 'https, http'}
    with caplog.at_level('WARNING', logger='bot'):
        list(wrapped(dict(env), lambda *a: None))
        list(wrapped(dict(env), lambda *a: None))
    warnings = [r for r in caplog.records if 'rejecting invalid' in r.message]
    assert len(warnings) == 1


@pytest.mark.parametrize('headers', [
    {'X-Scheme': 'https'},
    {'X-Forwarded-Proto': 'https'},
    {'X-Forwarded-Scheme': 'https'},
    {'X-Forwarded-Proto': 'https', 'X-Forwarded-Scheme': 'https'},
    {'X-Scheme': 'https', 'X-Forwarded-Proto': 'HTTPS',
     'X-Forwarded-Scheme': ' https '},
], ids=['legacy', 'proto', 'forwarded-scheme', 'npm-pair', 'normalized-agreement'])
def test_integrated_proxy_scheme_headers_accept_matching_https_origin(tmp_path, headers):
    bot, settings = make_bot(tmp_path, access_address='https://music.example.com')
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, headers)

    assert response.status_code == 200
    assert 'Secure' in response.headers.get('Set-Cookie', '')
    with client.session_transaction(base_url='https://music.example.com/') as sess:
        assert sess['user'] == 'id:7'
        assert 'token' in sess
        assert 'user_name' in sess


@pytest.mark.parametrize('header', [
    'X-Scheme', 'X-Forwarded-Proto', 'X-Forwarded-Scheme',
])
def test_integrated_proxy_ignores_untrusted_scheme_spoofing(tmp_path, header):
    bot, settings = make_bot(tmp_path, access_address='https://music.example.com')
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, {header: 'https'},
                           remote_addr='203.0.113.5')

    assert response.status_code == 403
    assert response.headers.get('Set-Cookie') is None
    with client.session_transaction(base_url='https://music.example.com/') as sess:
        assert 'user' not in sess


@pytest.mark.parametrize('headers', [
    {'X-Scheme': ''},
    {'X-Forwarded-Proto': 'https, http'},
    {'X-Scheme': 'https', 'X-Forwarded-Proto': 'http'},
], ids=['empty', 'malformed', 'conflicting'])
def test_integrated_proxy_untrusted_invalid_scheme_headers_are_ignored(
        tmp_path, headers):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, headers, origin='http://music.example.com',
                           remote_addr='203.0.113.5')

    assert response.status_code == 200
    with client.session_transaction(base_url='http://music.example.com/') as sess:
        assert sess['user'] == 'id:7'


@pytest.mark.parametrize('headers', [
    {'X-Scheme': ''},
    {'X-Forwarded-Proto': ''},
    {'X-Forwarded-Proto': '   '},
    {'X-Forwarded-Proto': 'ftp'},
    {'X-Forwarded-Proto': 'https, http'},
    {'X-Forwarded-Proto': 'https, https'},
    {'X-Forwarded-Proto': 'https https'},
    {'X-Scheme': 'https', 'X-Forwarded-Proto': 'http'},
    {'X-Forwarded-Scheme': 'https', 'X-Forwarded-Proto': 'http'},
], ids=['empty-legacy', 'empty-proto', 'whitespace', 'unknown', 'multiple-values',
        'duplicate-values', 'separate-values', 'legacy-conflict', 'alias-conflict'])
def test_integrated_proxy_invalid_scheme_headers_fail_closed(tmp_path, headers):
    bot, settings = make_bot(tmp_path, access_address='https://music.example.com')
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, headers)

    assert response.status_code == 400
    assert response.headers.get('Set-Cookie') is None
    with client.session_transaction(base_url='https://music.example.com/') as sess:
        assert 'user' not in sess
        assert 'token' not in sess


def test_integrated_proxy_invalid_scheme_is_rejected_on_get_before_routing(tmp_path):
    bot, _ = make_bot(tmp_path)
    client = make_client(bot, with_proxy=True)

    response = client.get('/ping', headers={'X-Forwarded-Proto': 'ftp'},
                          base_url='http://music.example.com/')

    assert response.status_code == 400
    assert response.headers.get('Set-Cookie') is None


def test_reverse_proxied_rejects_conflict_before_mutating_environ():
    called = []

    def app(environ, start_response):
        called.append(True)
        start_response('200 OK', [])
        return [b'']

    wrapped = ReverseProxied(app, ('127.0.0.0/8', '::1'))
    env = {'REMOTE_ADDR': '127.0.0.1', 'PATH_INFO': '/xana/ping',
           'SCRIPT_NAME': '', 'wsgi.url_scheme': 'http',
           'HTTP_X_SCRIPT_NAME': '/xana', 'HTTP_X_REAL_IP': '198.51.100.24',
           'HTTP_X_SCHEME': 'https', 'HTTP_X_FORWARDED_PROTO': 'http'}
    responses = []

    def start_response(status, headers):
        responses.append((status, headers))

    body = b''.join(wrapped(env, start_response))

    assert responses[0][0] == '400 Bad Request'
    assert b'Invalid or conflicting forwarded scheme headers' in body
    assert not called
    assert env['SCRIPT_NAME'] == ''
    assert env['PATH_INFO'] == '/xana/ping'
    assert env['REMOTE_ADDR'] == '127.0.0.1'
    assert env['wsgi.url_scheme'] == 'http'


def test_integrated_proxy_explicit_http_scheme_preserves_http_origin(tmp_path):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, {'X-Forwarded-Proto': 'http'},
                           origin='http://music.example.com')

    assert response.status_code == 200
    with client.session_transaction(base_url='http://music.example.com/') as sess:
        assert sess['user'] == 'id:7'


def test_integrated_proxy_referer_fallback_uses_corrected_scheme(tmp_path):
    bot, settings = make_bot(tmp_path, access_address='https://music.example.com')
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = client.post(
        '/ping', data={'token': 'secrettoken'},
        headers={'Referer': 'https://music.example.com/some/page',
                 'X-Forwarded-Proto': 'https'},
        base_url='http://music.example.com/',
    )

    assert response.status_code == 200
    with client.session_transaction(base_url='https://music.example.com/') as sess:
        assert sess['user'] == 'id:7'


@pytest.mark.parametrize(('base_url', 'origin', 'expected_status'), [
    ('http://music.example.com:8443/', 'https://music.example.com:8443', 200),
    ('http://music.example.com:8443/', 'https://music.example.com', 403),
    ('http://internal.example:8181/', 'https://music.example.com', 403),
], ids=['nondefault-port-match', 'port-mismatch', 'host-mismatch'])
def test_integrated_proxy_preserves_host_and_port_checks(
        tmp_path, base_url, origin, expected_status):
    bot, settings = make_bot(tmp_path, access_address='https://music.example.com')
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, {'X-Forwarded-Proto': 'https'},
                           origin=origin, base_url=base_url)

    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.headers.get('Set-Cookie') is not None
    else:
        assert response.headers.get('Set-Cookie') is None


@pytest.mark.parametrize(('base_url', 'origin'), [
    ('http://localhost/', 'http://localhost'),
    ('http://localhost:8181/', 'http://localhost:8181'),
    ('http://127.0.0.1:8181/', 'http://127.0.0.1:8181'),
], ids=['default-host', 'custom-host', 'configured-default'])
def test_integrated_proxy_without_scheme_headers_preserves_direct_origins(
        tmp_path, base_url, origin):
    bot, settings = make_bot(tmp_path, access_address='http://127.0.0.1:8181')
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, {}, origin=origin, base_url=base_url)

    assert response.status_code == 200


@pytest.mark.parametrize(('trusted', 'remote', 'expected_status'), [
    ('192.0.2.0/24', '192.0.2.10', 200),
    ('192.0.2.0/24', '198.51.100.10', 403),
    ('2001:db8::/32', '2001:db8::1', 200),
], ids=['ipv4-member', 'ipv4-nonmember', 'ipv6-member'])
def test_integrated_proxy_custom_trusted_cidrs(
        tmp_path, trusted, remote, expected_status):
    bot, settings = make_bot(tmp_path, access_address='https://music.example.com',
                             trusted_proxies=trusted)
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, {'X-Forwarded-Proto': 'https'},
                           remote_addr=remote)

    assert response.status_code == expected_status


def test_integrated_proxy_prefix_and_scheme_alias(tmp_path):
    bot, settings = make_bot(tmp_path, access_address='https://music.example.com/xana')
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, {
        'X-Forwarded-Proto': 'https', 'X-Script-Name': '/xana',
    }, path='/xana/ping')

    assert response.status_code == 200


def test_integrated_proxy_scheme_header_does_not_change_cookie_secure_flag(tmp_path):
    bot, settings = make_bot(tmp_path, access_address='http://localhost')
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    response = proxy_login(client, {'X-Forwarded-Proto': 'https'})

    assert response.status_code == 200
    assert client.application.config['SESSION_COOKIE_SECURE'] is False
    assert 'Secure' not in response.headers.get('Set-Cookie', '')


def test_integrated_proxy_client_ip_still_drives_ban_accounting(tmp_path):
    bot, settings = make_bot(tmp_path, access_address='https://music.example.com',
                             max_attempts=1)
    grant_token(bot, settings)
    web = make_web(bot, with_proxy=True)
    client = web.app.test_client()
    headers = {'X-Forwarded-Proto': 'https', 'X-Real-IP': '198.51.100.24'}

    proxy_login(client, headers, token='wrong')
    proxy_login(client, headers, token='wrong')

    assert web.auth.bad_access_count == {'198.51.100.24': 2}
    assert web.auth.banned_ip == ['198.51.100.24']
    assert proxy_login(client, headers).status_code == 403


def test_integrated_proxy_untrusted_real_ip_does_not_change_ban_identity(tmp_path):
    bot, settings = make_bot(tmp_path, max_attempts=1)
    grant_token(bot, settings)
    web = make_web(bot, with_proxy=True)
    client = web.app.test_client()

    proxy_login(client, {'X-Real-IP': '198.51.100.24'}, token='wrong',
                origin='http://music.example.com', remote_addr='203.0.113.5')

    assert web.auth.bad_access_count == {'203.0.113.5': 1}
    assert '198.51.100.24' not in web.auth.bad_access_count


def test_origin_rejection_log_redacts_hostnames_and_credentials(tmp_path, caplog):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    client = make_client(bot, with_proxy=True)

    with caplog.at_level('WARNING', logger='bot'):
        response = proxy_login(
            client, {}, origin='https://user:password@music.example.com'
        )

    assert response.status_code == 403
    message = '\n'.join(
        record.getMessage() for record in caplog.records if record.name == 'bot'
    )
    assert 'expected scheme=http port=80' in message
    assert 'received scheme=https port=443' in message
    assert 'host_match=True' in message
    assert 'music.example.com' not in message
    assert 'user:password' not in message
    assert 'secrettoken' not in message


def test_upload_over_max_size_returns_413_and_removes_file(tmp_path):
    bot, settings = make_bot(tmp_path)  # max_upload_file_size = 1K
    grant_token(bot, settings)
    client = make_client(bot)
    assert login(client).status_code == 200
    resp = client.post('/upload', data={'targetdir': 'X', 'file': (io.BytesIO(b'x' * 5000), 'a.wav', 'audio/wav')},
                       headers={'Origin': 'http://localhost'})
    assert resp.status_code == 413
    assert not [f for f in LocalFiles(bot.music_folder).root.rglob('*') if f.is_file()]


def test_password_hash_upgrade_legacy_sha1(tmp_path):
    salt = bytes(range(10))
    legacy_hash = hashlib.pbkdf2_hmac('sha1', b'pw', salt, 100000).hex()
    assert util.verify_password('pw', legacy_hash, salt.hex())
    assert util.is_legacy_password_hash('pw', legacy_hash, salt.hex())
    new_hash, new_salt = util.get_salted_password_hash('pw')
    assert util.verify_password('pw', new_hash, new_salt)
    assert not util.is_legacy_password_hash('pw', new_hash, new_salt)
    assert not util.verify_password('wrong', new_hash, new_salt)


def test_check_auth_rehashes_legacy_password(tmp_path):
    bot, settings = make_bot(tmp_path, auth_method='password')
    settings[('privilege', 'web_access')] = json.dumps(['alice'])
    salt = bytes(range(10))
    legacy = hashlib.pbkdf2_hmac('sha1', b'pw', salt, 100000).hex()
    settings[('user', 'alice')] = json.dumps({'password': legacy, 'salt': salt.hex()})
    auth = WebAuthenticator(bot)
    assert auth.check_auth('alice', 'pw') is True
    upgraded = json.loads(settings[('user', 'alice')])
    assert upgraded['salt'] != salt.hex()
    assert util.verify_password('pw', upgraded['password'], upgraded['salt'])
    assert not util.is_legacy_password_hash('pw', upgraded['password'], upgraded['salt'])


def test_session_cookie_attributes_follow_https_deployment(tmp_path):
    bot, _ = make_bot(tmp_path)
    client = make_client(bot)
    assert client.application.config['SESSION_COOKIE_HTTPONLY'] is True
    assert client.application.config['SESSION_COOKIE_SAMESITE'] == 'Lax'
    assert client.application.config['SESSION_COOKIE_SECURE'] is False

    secure_bot, _ = make_bot(tmp_path, access_address='https://localhost')
    secure_client = make_client(secure_bot)
    assert secure_client.application.config['SESSION_COOKIE_SECURE'] is True


def test_legacy_token_row_is_revoked_instead_of_accepted(tmp_path):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings, user='alice')
    client = make_client(bot)
    login(client)
    with client.session_transaction() as sess:
        assert 'user' not in sess
    assert ('web_token', util.hash_token('secrettoken')) not in settings


def test_payload_redaction_is_recursive():
    payload = {
        'token': 'secret',
        'nested': {'password': 'hunter2', 'safe': 'value'},
        'items': [{'authorization': 'Bearer secret'}],
    }
    redacted = redact_sensitive_data(payload)
    assert redacted['token'] == '<redacted>'
    assert redacted['nested']['password'] == '<redacted>'
    assert redacted['nested']['safe'] == 'value'
    assert redacted['items'][0]['authorization'] == '<redacted>'
    assert 'secret' not in str(redacted)
    assert 'hunter2' not in str(redacted)


def test_access_log_filter_redacts_legacy_query_credentials():
    record = logging.LogRecord(
        'werkzeug', logging.INFO, __file__, 1,
        'GET /?token=secrettoken&safe=value HTTP/1.1', (), None,
    )
    assert util.WebAccessRedactionFilter().filter(record)
    message = record.getMessage()
    assert 'secrettoken' not in message
    assert 'token=<redacted>' in message
    assert 'safe=value' in message


def test_token_form_login_posts_back_to_current_page(tmp_path):
    """Regression: the login form (action=".", method="post") posts to the page
    that rendered it. Those routes must accept POST, or routing answers 405
    before auth runs (broken since the form switched from GET to POST)."""
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    client = make_client(bot)

    resp = client.get("/")
    assert resp.status_code == 200
    assert b"token_input" in resp.data  # the login form

    resp = client.post(
        "/", data={"token": "secrettoken"}, headers={"Origin": "http://localhost"}
    )
    assert resp.status_code == 200
    assert "Set-Cookie" in resp.headers
    assert b"token_input" not in resp.data  # full UI, not the login form
    with client.session_transaction() as sess:
        assert sess["user"] == "id:7"


def test_post_on_readonly_page_still_csrf_guarded(tmp_path):
    """Allowing POST on read-only pages must not bypass the CSRF gate."""
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)

    # Authenticated session + cross-origin POST -> 403.
    client = make_client(bot)
    assert login(client).status_code == 200
    resp = client.post("/", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403

    # Cross-origin token submit -> 403 and no session minted.
    client2 = make_client(bot)
    resp = client2.post(
        "/", data={"token": "secrettoken"}, headers={"Origin": "https://evil.example"}
    )
    assert resp.status_code == 403
    with client2.session_transaction() as sess:
        assert "user" not in sess


# ---------------------------------------------------------------------------
# Concurrency: auth accounting and web handler playlist sequences
# ---------------------------------------------------------------------------


def run_concurrently(attempts, fn):
    barrier = threading.Barrier(attempts)

    def wrapped():
        barrier.wait()
        fn()

    threads = [threading.Thread(target=wrapped) for _ in range(attempts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)


def test_bad_token_accounting_is_exact_under_concurrency(tmp_path):
    bot, settings = make_bot(tmp_path, max_attempts=500)
    grant_token(bot, settings)
    web = make_web(bot)

    def attempt():
        login(web.app.test_client(), token="wrong")

    run_concurrently(20, attempt)

    # Every failed attempt must be counted exactly once; without the auth
    # lock, concurrent read-modify-write cycles lose increments.
    assert web.auth.bad_access_count == {"127.0.0.1": 20}
    assert web.auth.banned_ip == []


def test_bad_password_accounting_is_exact_under_concurrency(tmp_path):
    bot, _ = make_bot(tmp_path, auth_method="password", max_attempts=500)
    auth = WebAuthenticator(bot)

    def attempt():
        auth._bad_password_attempt("203.0.113.5", "alice")

    run_concurrently(20, attempt)

    assert auth.bad_access_count == {"203.0.113.5": 20}
    assert auth.banned_ip == []


def test_ban_is_recorded_once_under_concurrency(tmp_path):
    bot, settings = make_bot(tmp_path, max_attempts=3)
    grant_token(bot, settings)
    web = make_web(bot)

    def attempt():
        login(web.app.test_client(), token="wrong")

    run_concurrently(10, attempt)

    # The ban threshold was crossed and recorded exactly once (no duplicate
    # appends from racing requests); requests that arrived after the ban
    # abort before accounting, so the count is between threshold and attempts.
    assert web.auth.banned_ip == ["127.0.0.1"]
    assert 4 <= web.auth.bad_access_count["127.0.0.1"] <= 10
    # A banned client is rejected even with a valid token.
    assert login(web.app.test_client(), token="secrettoken").status_code == 403


def stub_bot_for_post(bot, tmp_path, monkeypatch):
    """Give a make_bot mock the real collaborators post() sequences need."""
    monkeypatch.setattr(BasePlaylist, "async_validate", lambda self: None)
    bot.send_channel_msg = lambda msg: None
    bot.is_pause = True
    bot.playhead = 0
    bot.volume_helper = SimpleNamespace(plain_volume_set=0.5)
    bot.get_version = lambda: "test"
    bot.config.set("bot", "tmp_folder", str(tmp_path))
    cache = MusicCache(bot.music_db, bot.db, bot.config, bot.music_folder)
    bot.cache = cache
    return cache


def add_radio_wrapper(cache, make_radio_item, url):
    item = make_radio_item(url=url)
    cache[item.id] = item
    return CachedItemWrapper(cache, item.id, item.type, "alice")


def test_mode_switch_action_swaps_playlist_and_retires_old(
    tmp_path, monkeypatch, make_radio_item
):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    cache = stub_bot_for_post(bot, tmp_path, monkeypatch)
    wrapper = add_radio_wrapper(cache, make_radio_item, "http://example.com/a")
    old = OneshotPlaylist(cache, bot.db, bot.music_db, bot.config, None)
    old.append(wrapper)
    bot.playlist = old
    web = make_web(bot)
    client = web.app.test_client()
    assert login(client).status_code == 200

    resp = client.post(
        "/post", data={"action": "repeat"}, headers={"Origin": "http://localhost"}
    )

    assert resp.status_code == 200
    assert bot.playlist is not old
    assert bot.playlist.mode == "repeat"
    assert old.retired is True
    assert list(bot.playlist) == [wrapper]


def test_delete_music_action_removes_requested_item(
    tmp_path, monkeypatch, make_radio_item
):
    bot, settings = make_bot(tmp_path)
    grant_token(bot, settings)
    cache = stub_bot_for_post(bot, tmp_path, monkeypatch)
    w1 = add_radio_wrapper(cache, make_radio_item, "http://example.com/a")
    w2 = add_radio_wrapper(cache, make_radio_item, "http://example.com/b")
    pl = OneshotPlaylist(cache, bot.db, bot.music_db, bot.config, None)
    pl.append(w1)
    pl.append(w2)
    bot.playlist = pl
    web = make_web(bot)
    client = web.app.test_client()
    assert login(client).status_code == 200

    resp = client.post(
        "/post", data={"delete_music": "0"}, headers={"Origin": "http://localhost"}
    )

    assert resp.status_code == 200
    assert list(pl) == [w2]
    assert w1.id not in cache  # last reference freed by remove()
    assert w2.id in cache

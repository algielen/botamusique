"""Hardening tests: auth fail-closed, token channels, CSRF, proxy trust, upload cap."""
import hashlib
import io
import json
import logging
from configparser import ConfigParser
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from botamusique import interface, util
from botamusique.constants import load_lang
from botamusique.interface import ReverseProxied
from botamusique.localfiles import LocalFiles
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


def make_client(bot):
    web = interface.WebInterface(bot)
    app = web.app

    def ping():
        return 'pong', 200

    app.add_url_rule('/ping', view_func=web.auth.requires_auth(ping), methods=['POST'])
    app.add_url_rule('/upload', view_func=web.auth.requires_auth(web.upload), methods=['POST'])
    app.config['TESTING'] = True
    app.secret_key = 'test-secret'
    return app.test_client()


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
           'HTTP_X_SCHEME': 'https'}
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
           'HTTP_X_REAL_IP': '10.0.0.9'}
    with caplog.at_level('WARNING', logger='bot'):
        list(wrapped(dict(env), lambda *a: None))
        list(wrapped(dict(env), lambda *a: None))
    warnings = [r for r in caplog.records if 'trusted_proxies' in r.message]
    assert len(warnings) == 1  # warned once per peer, not per request
    assert '203.0.113.5' in warnings[0].message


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

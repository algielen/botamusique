import io
import json
import zipfile
from configparser import ConfigParser
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from flask import Flask

from botamusique import interface
from botamusique.localfiles import LocalFiles
from botamusique.media.file import FileItem


@pytest.fixture
def local_web(tmp_path, monkeypatch):
    root = tmp_path / 'music'
    root.mkdir()
    config = ConfigParser()
    config.read_dict({'webinterface': {'upload_enabled': 'true'},
                      'bot': {'delete_allowed': 'true'}})
    settings = {}
    rows = []
    db = MagicMock()
    db.get.side_effect = lambda section, key, fallback=None: settings.get((section, key), fallback)
    db.set.side_effect = lambda section, key, value: settings.__setitem__((section, key), value)
    music_db = MagicMock()
    music_db.insert_music.side_effect = rows.append
    music_db.query_music.side_effect = lambda condition: rows.copy()
    bot = SimpleNamespace(music_folder=str(root), config=config, db=db, music_db=music_db,
                          cache=MagicMock(), playlist=MagicMock(),
                          is_admin=MagicMock(return_value=True))
    web_interface = interface.WebInterface(bot)  # ty: ignore[invalid-argument-type] -- SimpleNamespace test double for MumbleBot
    monkeypatch.setattr(FileItem, '_duration', lambda self: 10)
    app = Flask(__name__)
    app.add_url_rule('/upload', view_func=web_interface.upload, methods=['POST'])
    app.add_url_rule('/download', view_func=web_interface.download)
    app.add_url_rule('/library', view_func=web_interface.library, methods=['POST'])
    return app.test_client(), bot, rows, settings


def upload(client, folder='My music', name='Nice song.wav'):
    return client.post('/upload', data={'targetdir': folder,
                       'file': (io.BytesIO(b'RIFF audio bytes'), name, 'audio/wav')})


def test_upload_uses_generated_names_and_separate_folder_labels(local_web):
    client, bot, rows, settings = local_web
    assert upload(client).status_code == 200
    assert rows[0]['title'] == 'Nice song'
    assert 'Nice song' not in rows[0]['path']
    folders = json.loads(settings['library', 'folders'])
    assert folders['My music'].startswith('uploads/')
    assert upload(client).status_code == 200
    assert rows[0]['path'] != rows[1]['path']
    assert rows[0]['path'].rsplit('/', 1)[0] == rows[1]['path'].rsplit('/', 1)[0]
    for row in rows:
        with LocalFiles(bot.music_folder).open(row['path']) as source:
            assert source.read() == b'RIFF audio bytes'


@pytest.mark.parametrize('folder', ['../outside', '/outside', 'C:\\outside', 'new/nested'])
def test_upload_rejects_paths_without_changing_library(local_web, folder):
    client, bot, rows, settings = local_web
    assert upload(client, folder).status_code in (400, 403)
    assert rows == []
    assert settings == {}
    assert list(LocalFiles(bot.music_folder).root.iterdir()) == []


def test_existing_folders_are_selected_through_server_lookup(local_web):
    client, bot, rows, _ = local_web
    (LocalFiles(bot.music_folder).root / 'existing').mkdir()
    assert upload(client, 'existing').status_code == 200
    assert rows[0]['path'].startswith('existing/')


def test_unicode_upload_name_is_only_display_metadata(local_web):
    client, _, rows, _ = local_web
    assert upload(client, name='音楽.wav').status_code == 200
    assert rows[0]['title'] == '音楽'
    assert rows[0]['path'].endswith('.wav')
    assert '音楽' not in rows[0]['path']


def test_download_by_id_and_zip_use_display_names(local_web):
    client, _, rows, _ = local_web
    assert upload(client).status_code == 200
    response = client.get('/download', query_string={'id': rows[0]['id']})
    assert response.status_code == 200
    assert response.data == b'RIFF audio bytes'
    response.close()
    response = client.get('/download', query_string={
        'type': 'file', 'dir': 'My music', 'tags': '', 'keywords': ''})
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert archive.namelist()[0].startswith('Nice_song-')
        assert archive.read(archive.namelist()[0]) == b'RIFF audio bytes'
    response.close()


def test_untrusted_database_path_is_not_downloadable(local_web, tmp_path):
    client, _, rows, _ = local_web
    outside = tmp_path / 'secret.wav'
    outside.write_bytes(b'secret')
    rows.append({'id': 'test', 'path': str(outside), 'type': 'file', 'title': 'Secret'})
    assert client.get('/download?id=test').status_code == 403
    assert outside.read_bytes() == b'secret'


def test_invalid_bulk_delete_does_not_mutate_playlist_or_database(local_web, tmp_path):
    client, bot, _, _ = local_web
    outside = tmp_path / 'secret.wav'
    outside.write_bytes(b'secret')
    bot.music_db.query_music_count.return_value = 1
    bot.cache.dicts_to_items.return_value = [SimpleNamespace(type='file', path='../secret.wav', id='bad')]
    response = client.post('/library', data={'action': 'delete', 'type': 'file',
                           'dir': '.', 'tags': '', 'keywords': ''})
    assert response.status_code == 403
    bot.playlist.remove_by_id.assert_not_called()
    bot.cache.free_and_delete.assert_not_called()
    assert outside.read_bytes() == b'secret'


def test_non_admin_cannot_delete_even_when_legacy_flag_is_enabled(local_web):
    client, bot, _, _ = local_web
    bot.is_admin.return_value = False
    bot.music_db.query_music_count.return_value = 1
    response = client.post('/library', data={'action': 'delete', 'type': 'file',
                           'dir': '.', 'tags': '', 'keywords': ''})
    assert response.status_code == 403
    bot.playlist.remove_by_id.assert_not_called()
    bot.cache.free_and_delete.assert_not_called()


def test_existing_file_can_be_deleted_without_removing_its_folder(local_web):
    client, bot, rows, _ = local_web
    assert upload(client).status_code == 200
    item = SimpleNamespace(type='file', path=rows[0]['path'], id=rows[0]['id'])
    bot.music_db.query_music_count.return_value = 1
    bot.cache.dicts_to_items.return_value = [item]
    response = client.post('/library', data={'action': 'delete', 'type': 'file',
                           'dir': 'My music', 'tags': '', 'keywords': ''})
    assert response.status_code == 302
    assert not LocalFiles(bot.music_folder).root.joinpath(item.path).exists()
    assert LocalFiles(bot.music_folder).root.joinpath(item.path).parent.is_dir()
    bot.playlist.remove_by_id.assert_called_once_with(item.id)


def test_failed_upload_removes_partial_file(local_web, monkeypatch):
    from werkzeug.datastructures import FileStorage

    client, bot, rows, settings = local_web

    def fail_save(self, output):
        output.write(b'partial')
        raise OSError('Upload interrupted')

    monkeypatch.setattr(FileStorage, 'save', fail_save)
    assert upload(client).status_code == 403
    assert rows == []
    assert settings == {}
    assert not list(LocalFiles(bot.music_folder).root.rglob('*.wav'))


def test_generated_name_collision_never_overwrites(local_web, monkeypatch):
    client, bot, rows, _ = local_web
    monkeypatch.setattr(interface.uuid, 'uuid4', lambda: SimpleNamespace(hex='a' * 32))
    assert upload(client).status_code == 200
    assert upload(client).status_code == 409
    assert len(rows) == 1
    with LocalFiles(bot.music_folder).open(rows[0]['path']) as source:
        assert source.read() == b'RIFF audio bytes'


def test_cached_download_is_bounded_to_separate_cache_root(local_web, tmp_path):
    client, bot, rows, _ = local_web
    cache = tmp_path / 'cache'
    cache.mkdir()
    bot.cache.tmp_folder = str(cache)
    (cache / 'download').write_bytes(b'downloaded')
    rows.append({'type': 'url', 'id': 'cached', 'title': 'Cached', 'path': str(cache / 'download')})
    response = client.get('/download?id=cached')
    assert response.status_code == 200
    assert response.data == b'downloaded'
    response.close()
    rows[0]['path'] = str(tmp_path / 'secret')
    (tmp_path / 'secret').write_bytes(b'secret')
    assert client.get('/download?id=cached').status_code == 403


@pytest.fixture
def post_web(local_web, monkeypatch):
    client, bot, _rows, _settings = local_web
    app = client.application
    web = interface.WebInterface(bot)
    app.add_url_rule('/post', view_func=web.post, methods=['POST'])
    app.add_url_rule('/playlist', view_func=web.playlist, methods=['GET'])
    return client, bot


def test_post_add_radio_rejects_non_http_scheme(post_web):
    client, bot = post_web
    bot.cache.get_cached_wrapper_from_scrap.reset_mock()
    response = client.post('/post', data={'add_radio': 'file:///etc/passwd'})
    assert response.status_code == 400
    bot.cache.get_cached_wrapper_from_scrap.assert_not_called()


def test_post_add_url_rejects_non_http_scheme(post_web):
    client, bot = post_web
    bot.cache.get_cached_wrapper_from_scrap.reset_mock()
    response = client.post('/post', data={'add_url': 'ftp://example.com/x.mp3'})
    assert response.status_code == 400
    bot.cache.get_cached_wrapper_from_scrap.assert_not_called()


def test_post_add_radio_accepts_http_url(post_web):
    client, bot = post_web
    response = client.post('/post', data={'add_radio': 'http://example.com/stream'})
    assert response.status_code != 400
    assert bot.cache.get_cached_wrapper_from_scrap.called


def test_post_delete_music_rejects_bad_index(post_web):
    client, bot = post_web
    bot.playlist.__len__.return_value = 2
    for bad in ['abc', '99', '-1']:
        assert client.post('/post', data={'delete_music': bad}).status_code == 400


def test_playlist_rejects_non_numeric_range(post_web):
    client, bot = post_web
    bot.playlist.__len__.return_value = 5
    response = client.get('/playlist?range_from=abc&range_to=5')
    assert response.status_code == 400


def test_library_rejects_unknown_action(post_web):
    client, _bot = post_web
    response = client.post('/library', data={'action': 'drop'})
    assert response.status_code == 400


def test_upload_db_failure_removes_file_and_rolls_back_folder_label(local_web, monkeypatch):
    client, bot, rows, settings = local_web

    def fail_insert(music_dict):
        raise OSError('database is locked')

    monkeypatch.setattr(bot.music_db, 'insert_music', fail_insert)
    assert upload(client).status_code == 403
    # No orphaned file left behind for the next rescan, no DB row, no label.
    assert rows == []
    assert json.loads(settings[('library', 'folders')]) == {}
    root = LocalFiles(bot.music_folder).root
    assert not [f for f in root.rglob('*') if f.is_file()]  # only empty dirs may remain

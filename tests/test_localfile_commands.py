import json
import os
from configparser import ConfigParser
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from botamusique import command, constants


@pytest.fixture(autouse=True)
def load_english():
    constants.load_lang("en_US")


def test_local_play_selects_title_rather_than_storage_path(monkeypatch):
    bot = MagicMock()
    wrapper = MagicMock()
    bot.cache.get_cached_wrappers_from_dicts.return_value = [wrapper]
    monkeypatch.setattr(command, 'send_item_added_message', MagicMock())
    command.cmd_play_file(bot, 'listener', None, 'file', 'Public song name')
    condition = bot.music_db.query_music.call_args.args[0]
    assert 'title' in condition.sql()
    assert 'path' not in condition.sql()
    assert 'Public song name' in condition.filler
    bot.playlist.append.assert_called_once_with(wrapper)


def test_duplicate_titles_offer_selection_without_starting_playback(monkeypatch):
    bot = MagicMock()
    wrappers = [MagicMock(), MagicMock()]
    for index, wrapper in enumerate(wrappers):
        wrapper.to_dict.return_value = {'title': 'Same title', 'id': str(index)}
    bot.cache.get_cached_wrappers_from_dicts.return_value = wrappers
    send = MagicMock()
    monkeypatch.setattr(command, 'send_multi_lines', send)
    command.cmd_play_file(bot, 'listener', None, 'file', 'Same title')
    bot.playlist.append.assert_not_called()
    assert [item['id'] for item in command.song_shortlist] == ['0', '1']
    send.assert_called_once()


@pytest.fixture
def folder_listing(tmp_path, monkeypatch):
    constants.load_lang('en_US')
    bot = MagicMock()
    bot.music_folder = str(tmp_path / 'music')
    Path(bot.music_folder).mkdir()
    bot.db.get.return_value = '{}'
    send = MagicMock()
    monkeypatch.setattr(command, 'send_multi_lines', send)

    def run(pattern=''):
        send.reset_mock()
        bot.send_msg.reset_mock()
        command.cmd_list_dir(bot, 'listener', None, 'listdir', pattern)
        return ''.join(send.call_args.args[1]) if send.called else bot.send_msg.call_args.args[0]

    return bot, run


def test_list_dir_sorted_recursive_and_shortlist_populated(folder_listing):
    bot, run = folder_listing
    root = Path(bot.music_folder)
    (root / 'Zulu').mkdir()
    (root / 'Alpha' / 'Nested').mkdir(parents=True)
    (root / 'Alpha' / 'song.mp3').touch()
    output = run()
    assert output.index('(root) (.)') < output.index('Alpha</b>') < output.index('Alpha/Nested') < output.index('Zulu')
    assert '!sl' in output
    assert command.song_shortlist == [
        {'type': 'folder', 'path': '.'},
        {'type': 'folder', 'path': 'Alpha'},
        {'type': 'folder', 'path': 'Alpha/Nested'},
        {'type': 'folder', 'path': 'Zulu'},
    ]
    bot.playlist.append.assert_not_called()
    bot.playlist.extend.assert_not_called()
    bot.db.set.assert_not_called()


def test_list_dir_collapses_single_subdir_chain(folder_listing):
    bot, run = folder_listing
    root = Path(bot.music_folder)
    leaf = root / 'Marty Robbins' / 'Gunfighter Ballads And Trail Songs  Vols. 1 & 2'
    leaf.mkdir(parents=True)
    (leaf / 'song.mp3').touch()
    output = run()
    assert 'Marty Robbins/Gunfighter Ballads And Trail Songs  Vols. 1 &amp; 2' in output
    assert '<b>Marty Robbins</b>' not in output
    assert command.song_shortlist == [
        {'type': 'folder', 'path': '.'},
        {'type': 'folder', 'path': 'Marty Robbins/Gunfighter Ballads And Trail Songs  Vols. 1 & 2'},
    ]


def test_list_dir_keeps_folder_that_also_contains_files(folder_listing):
    bot, run = folder_listing
    root = Path(bot.music_folder)
    (root / 'Other' / 'Sub').mkdir(parents=True)
    (root / 'Other' / 'song.mp3').touch()
    output = run()
    assert '<b>Other</b>' in output
    assert 'Other/Sub' in output


def test_list_dir_names_subfolders_as_parent_subfolder(folder_listing):
    bot, run = folder_listing
    root = Path(bot.music_folder)
    (root / 'Marty Robbins' / 'Album One').mkdir(parents=True)
    (root / 'Marty Robbins' / 'Album Two').mkdir(parents=True)
    # A label on a subfolder must not hide the parent prefix.
    bot.db.get.return_value = json.dumps({'Album One': 'Marty Robbins/Album One'})
    output = run()
    assert '<b>Marty Robbins</b>' in output
    assert 'Marty Robbins/Album One' in output
    assert 'Marty Robbins/Album Two' in output
    assert '<b>Album One</b>' not in output
    assert [e['path'] for e in command.song_shortlist] == [
        '.',
        'Marty Robbins',
        'Marty Robbins/Album One',
        'Marty Robbins/Album Two',
    ]
    # Regex filters match the displayed parent/subfolder name.
    assert 'Marty Robbins/Album Two' in run('Album Two')
    assert 'Album One' not in run('Album Two')


def test_list_folder_labels_filter_and_escaping(folder_listing):
    bot, run = folder_listing
    root = Path(bot.music_folder)
    (root / 'generated').mkdir()
    (root / 'A&B').mkdir()
    bot.db.get.return_value = json.dumps({'<b>Public & label</b>': 'generated', 'Stale': 'missing'})
    output = run('Public')
    assert '&lt;b&gt;Public &amp; label&lt;/b&gt;' in output
    assert 'generated' not in output
    assert 'Stale' not in output
    assert '(root)' not in output
    assert 'A&amp;B' in run('^A&B$')
    assert run('public') == constants.tr_cli('no_folder')
    assert '(root)' in run(r'^\.$')


def test_list_folder_empty_library_and_invalid_regex(folder_listing):
    _, run = folder_listing
    assert '(root)' in run()
    output = run('(?P<na<me>x)')
    assert 'Invalid regex:' in output
    assert '<me>' not in output


@pytest.mark.parametrize('count,omitted', [(49, False), (50, True)])
def test_list_folder_pagination(folder_listing, count, omitted):
    bot, run = folder_listing
    for index in range(count):
        (Path(bot.music_folder) / f'folder{index:03}').mkdir()
    output = run()
    assert output.count('<li>') == command.ITEMS_PER_PAGE
    assert (constants.tr_cli('records_omitted') in output) is omitted
    # Pagination counts matching entries, rather than all enumerated folders.
    assert constants.tr_cli('records_omitted') not in run('folder000')


def test_list_folder_excludes_external_directory_link(folder_listing, tmp_path):
    bot, run = folder_listing
    outside = tmp_path / 'outside'
    (outside / 'secret').mkdir(parents=True)
    link = Path(bot.music_folder) / 'escape'
    try:
        os.symlink(outside, link, target_is_directory=True)
    except OSError:
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        else:
            pytest.skip('Directory symlinks unavailable')
    output = run()
    assert 'escape' not in output
    assert 'secret' not in output
    assert str(outside) not in output


def test_list_folder_registration_and_translation_fallback(monkeypatch):
    config = ConfigParser()
    config.read(Path(command.__file__).with_name('configuration.default.ini'))
    bot = MagicMock()
    bot.config = config
    command.register_all_commands(bot)
    bot.register_command.assert_any_call('list, ls', command.cmd_list)
    bot.register_command.assert_any_call('listdir, ld, lsd', command.cmd_list_dir)
    bot.register_command.assert_any_call('listfile, lf, lsf', command.cmd_list_file)
    bot.register_command.assert_any_call('listfolder', command.cmd_list_dir)
    config.set('commands', 'list_folder', 'folders')
    command.register_all_commands(bot)
    bot.register_command.assert_any_call('folders', command.cmd_list_dir)
    constants.load_lang('en_US')
    monkeypatch.setattr(constants, 'lang_dict', {'cli': {}})
    assert constants.tr_cli('list_folder_header') == 'Available folders:'
    assert 'listdir' in constants.tr_cli('help')
    assert '!lsf' in constants.tr_cli('help')


@pytest.fixture
def combined_listing(tmp_path, monkeypatch):
    constants.load_lang('en_US')
    bot = MagicMock()
    bot.music_folder = str(tmp_path / 'music')
    Path(bot.music_folder).mkdir()
    bot.db.get.return_value = '{}'
    bot.music_db.query_music.return_value = [
        {'type': 'file', 'id': '0', 'title': 'Song A', 'path': 'Alpha/song a.mp3'},
        {'type': 'file', 'id': '1', 'title': 'Song B', 'path': 'Zulu/song b.mp3'},
    ]
    send = MagicMock()
    monkeypatch.setattr(command, 'send_multi_lines', send)

    def run(pattern=''):
        send.reset_mock()
        bot.send_msg.reset_mock()
        command.cmd_list(bot, 'listener', None, 'list', pattern)
        return ''.join(send.call_args.args[1]) if send.called else bot.send_msg.call_args.args[0]

    return bot, run


def test_list_combines_dirs_and_files_with_continuous_numbering(combined_listing):
    bot, run = combined_listing
    root = Path(bot.music_folder)
    (root / 'Zulu').mkdir()
    (root / 'Alpha').mkdir()
    output = run()
    assert constants.tr_cli('list_folder_header') in output
    assert constants.tr_cli('list_file_header') in output
    assert 'Available folders and files' not in output
    # Folders numbered 1-3 (root first), files continue at 4-5.
    assert '<b>1</b> - <b>(root) (.)</b>' in output
    assert '<b>2</b> - <b>Alpha</b>' in output
    assert '<b>3</b> - <b>Zulu</b>' in output
    assert '<b>4</b> - <b>Song A</b> (Alpha/song a.mp3)' in output
    assert '<b>5</b> - <b>Song B</b> (Zulu/song b.mp3)' in output
    assert command.song_shortlist == [
        {'type': 'folder', 'path': '.'},
        {'type': 'folder', 'path': 'Alpha'},
        {'type': 'folder', 'path': 'Zulu'},
        {'type': 'file', 'id': '0', 'title': 'Song A', 'path': 'Alpha/song a.mp3'},
        {'type': 'file', 'id': '1', 'title': 'Song B', 'path': 'Zulu/song b.mp3'},
    ]


def test_list_pattern_filters_both_sections_and_no_match(combined_listing):
    bot, run = combined_listing
    (Path(bot.music_folder) / 'Zulu').mkdir()
    output = run('Zulu')
    assert 'Zulu' in output
    assert 'Song A' not in output
    assert run('nothing-matches-this') == constants.tr_cli('no_match')


def test_shortlist_plays_folder_contents(combined_listing, monkeypatch):
    bot, run = combined_listing
    root = Path(bot.music_folder)
    (root / 'Marty Robbins' / 'Albums').mkdir(parents=True)
    run()
    wrapper = MagicMock()
    bot.cache.get_cached_wrappers_from_dicts.return_value = [wrapper]
    send_channel = MagicMock()
    monkeypatch.setattr(command, 'send_multi_lines_in_channel', send_channel)
    command.cmd_shortlist(bot, 'listener', None, 'sl', '2')
    condition = bot.music_db.query_music.call_args.args[0]
    assert 'path' in condition.sql()
    assert 'Marty Robbins/Albums/%' in condition.filler
    bot.playlist.extend.assert_called_once_with([wrapper])
    assert '[folder]' in ''.join(send_channel.call_args.args[1])


def test_shortlist_and_list_escape_file_names(combined_listing, monkeypatch):
    bot, run = combined_listing
    bot.music_db.query_music.return_value = [
        {'type': 'file', 'id': '0', 'title': '<img src=x onerror=alert(1)>', 'path': 'a/<b>.mp3'},
    ]
    output = run()
    assert '<img src=x' not in output
    assert '&lt;img src=x onerror=alert(1)&gt;' in output
    assert 'a/&lt;b&gt;.mp3' in output

    wrapper = MagicMock()
    wrapper.item.return_value.type = 'file'
    wrapper.item.return_value.title = '<img src=x onerror=alert(1)>'
    bot.cache.get_cached_wrapper_from_scrap.return_value = wrapper
    send_channel = MagicMock()
    monkeypatch.setattr(command, 'send_multi_lines_in_channel', send_channel)
    monkeypatch.setattr(command, 'send_item_added_message', MagicMock())
    command.cmd_shortlist(bot, 'listener', None, 'sl', '*')
    sl_output = ''.join(send_channel.call_args.args[1])
    assert '<img src=x' not in sl_output
    assert '&lt;img src=x onerror=alert(1)&gt;' in sl_output


def test_shortlist_star_plays_folder_and_file_entries(combined_listing, monkeypatch):
    bot, run = combined_listing
    (Path(bot.music_folder) / 'Zulu').mkdir()
    run()
    wrapper = MagicMock()
    bot.cache.get_cached_wrappers_from_dicts.return_value = [wrapper]
    file_wrapper = MagicMock()
    bot.cache.get_cached_wrapper_from_scrap.return_value = file_wrapper
    send_channel = MagicMock()
    monkeypatch.setattr(command, 'send_multi_lines_in_channel', send_channel)
    monkeypatch.setattr(command, 'send_item_added_message', MagicMock())
    command.cmd_shortlist(bot, 'listener', None, 'sl', '*')
    # Folder entries (., Zulu) expand via path prefix; file entries go through scrap.
    assert bot.playlist.extend.call_count == 2
    assert bot.cache.get_cached_wrapper_from_scrap.call_count == 2


def test_play_file_multiple_matches_escapes_titles(monkeypatch):
    bot = MagicMock()
    hostile = '<img src=x onerror=alert(1)>'
    wrappers = [MagicMock(), MagicMock()]
    for index, wrapper in enumerate(wrappers):
        wrapper.to_dict.return_value = {'title': hostile, 'id': str(index)}
    bot.cache.get_cached_wrappers_from_dicts.return_value = wrappers
    send = MagicMock()
    monkeypatch.setattr(command, 'send_multi_lines', send)
    command.cmd_play_file(bot, 'listener', None, 'file', hostile)
    output = ''.join(send.call_args.args[1])
    assert '<img' not in output
    assert '&lt;img src=x onerror=alert(1)&gt;' in output


def test_url_ban_list_escapes_entries():
    bot = MagicMock()
    bot.db.items.return_value = [('<img src=x onerror=alert(1)>', None)]
    command.cmd_url_ban_list(bot, 'listener', None, 'urlbanlist', '')
    output = bot.send_msg.call_args.args[0]
    assert '<img' not in output
    assert '&lt;img src=x onerror=alert(1)&gt;' in output


def test_list_dir_rejects_overlong_regex(folder_listing):
    _bot, run = folder_listing
    output = run('a' * (command.MAX_USER_REGEX_LENGTH + 1))
    assert 'pattern too long' in output


def test_list_dir_regex_disabled_by_default_matches_literally(folder_listing):
    bot, run = folder_listing
    bot.config.getboolean.return_value = False
    root = Path(bot.music_folder)
    (root / 'A&B').mkdir()
    (root / 'aaaa').mkdir()
    # With regex disabled, '^A&B$' is a literal string and must not match 'A&B'.
    assert run('^A&B$') == constants.tr_cli('no_folder')
    assert 'A&amp;B' in run('A&B')
    # A hostile pattern is treated literally: no hang, no match.
    assert run('(a+)+$') == constants.tr_cli('no_folder')


def test_list_dir_regex_enabled_when_configured(folder_listing):
    bot, run = folder_listing
    bot.config.getboolean.return_value = True
    root = Path(bot.music_folder)
    (root / 'A&B').mkdir()
    assert 'A&amp;B' in run('^A&B$')


def test_list_dir_regex_timeout(folder_listing, monkeypatch):
    bot, run = folder_listing
    bot.config.getboolean.return_value = True
    monkeypatch.setattr(command, 'REGEX_MATCH_TIMEOUT', 0.05)
    (Path(bot.music_folder) / ('a' * 30 + '!')).mkdir()
    output = run('(a|aa)+$')
    assert 'timed out' in output


def test_skip_registers_next_alias():
    config = ConfigParser()
    config.read(Path(command.__file__).with_name('configuration.default.ini'))
    bot = MagicMock()
    bot.config = config
    command.register_all_commands(bot)
    bot.register_command.assert_any_call('skip, next', command.cmd_skip)

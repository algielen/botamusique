
import contextlib
import datetime
import json
import logging
import re
import secrets
from html import escape
from typing import Any

import regex
from pyradios import RadioBrowser

from botamusique import util
from botamusique.accounts import (
    ensure_account,
    find_login_account,
    revoke_account_tokens,
)
from botamusique.constants import commands
from botamusique.constants import tr_cli as tr
from botamusique.database import Condition, MusicDatabase, SettingsDatabase
from botamusique.identity import normalize_certificate_hash
from botamusique.localfiles import LocalFiles, UnsafePath, is_safe_dir
from botamusique.media import playlist
from botamusique.media.cache import CachedItemWrapper
from botamusique.media.url_from_playlist import get_playlist_info
from botamusique.mumble_html import escape_html, format_title_html
from botamusique.mumbleBot import MumbleBot
from botamusique.url_policy import URLPolicyError, canonicalize_url, check_url
from pymumble_py3 import pymumble_constants

log = logging.getLogger("bot")


def register_all_commands(bot: MumbleBot) -> None:
    bot.register_command(commands("add_from_shortlist", bot.config), cmd_shortlist)
    bot.register_command(commands("add_tag", bot.config), cmd_add_tag)
    bot.register_command(
        commands("change_user_password", bot.config),
        cmd_user_password,
        no_partial_match=True,
    )
    bot.register_command(commands("clear", bot.config), cmd_clear)
    bot.register_command(commands("current_music", bot.config), cmd_current_music)
    bot.register_command(
        commands("delete_from_library", bot.config), cmd_delete_from_library
    )
    bot.register_command(commands("ducking", bot.config), cmd_ducking)
    bot.register_command(
        commands("ducking_threshold", bot.config), cmd_ducking_threshold
    )
    bot.register_command(commands("ducking_volume", bot.config), cmd_ducking_volume)
    bot.register_command(commands("find_tagged", bot.config), cmd_find_tagged)
    bot.register_command(
        commands("help", bot.config),
        cmd_help,
        no_partial_match=False,
        access_outside_channel=True,
    )
    bot.register_command(
        commands("identity", bot.config),
        cmd_identity,
        no_partial_match=True,
        access_outside_channel=True,
    )
    bot.register_command(
        commands("joinme", bot.config), cmd_joinme, access_outside_channel=True
    )
    bot.register_command(commands("last", bot.config), cmd_last)
    bot.register_command(commands("list", bot.config), cmd_list)
    bot.register_command(commands("list_dir", bot.config), cmd_list_dir)
    bot.register_command(commands("list_file", bot.config), cmd_list_file)
    bot.register_command(commands("list_folder", bot.config), cmd_list_dir)
    bot.register_command(commands("mode", bot.config), cmd_mode)
    bot.register_command(commands("pause", bot.config), cmd_pause)
    bot.register_command(commands("play", bot.config), cmd_play)
    bot.register_command(commands("play_file", bot.config), cmd_play_file)
    bot.register_command(commands("play_file_match", bot.config), cmd_play_file_match)
    bot.register_command(commands("play_playlist", bot.config), cmd_play_playlist)
    bot.register_command(commands("play_radio", bot.config), cmd_play_radio)
    bot.register_command(commands("play_tag", bot.config), cmd_play_tags)
    bot.register_command(commands("play_url", bot.config), cmd_play_url)
    bot.register_command(commands("queue", bot.config), cmd_queue)
    bot.register_command(commands("random", bot.config), cmd_random)
    bot.register_command(commands("rb_play", bot.config), cmd_rb_play)
    bot.register_command(commands("rb_query", bot.config), cmd_rb_query)
    bot.register_command(commands("remove", bot.config), cmd_remove)
    bot.register_command(commands("remove_tag", bot.config), cmd_remove_tag)
    bot.register_command(commands("repeat", bot.config), cmd_repeat)
    bot.register_command(
        commands("requests_webinterface_access", bot.config), cmd_web_access
    )
    bot.register_command(
        commands("rescan", bot.config), cmd_refresh_cache, no_partial_match=True
    )
    bot.register_command(commands("search", bot.config), cmd_search_library)
    bot.register_command(commands("skip", bot.config), cmd_skip)
    bot.register_command(commands("stop", bot.config), cmd_stop)
    bot.register_command(commands("stop_and_getout", bot.config), cmd_stop_and_getout)
    bot.register_command(
        commands("version", bot.config), cmd_version, no_partial_match=True
    )
    bot.register_command(commands("volume", bot.config), cmd_volume)
    bot.register_command(commands("yt_play", bot.config), cmd_yt_play)
    bot.register_command(commands("yt_search", bot.config), cmd_yt_search)

    # admin command
    bot.register_command(
        commands("add_webinterface_user", bot.config), cmd_web_user_add, admin=True
    )
    bot.register_command(
        commands("drop_database", bot.config),
        cmd_drop_database,
        no_partial_match=True,
        admin=True,
    )
    bot.register_command(commands("kill", bot.config), cmd_kill, admin=True)
    bot.register_command(
        commands("list_webinterface_user", bot.config), cmd_web_user_list, admin=True
    )
    bot.register_command(
        commands("remove_webinterface_user", bot.config),
        cmd_web_user_remove,
        admin=True,
    )
    bot.register_command(commands("max_volume", bot.config), cmd_max_volume, admin=True)
    bot.register_command(
        commands("update", bot.config), cmd_update, no_partial_match=True, admin=True
    )
    bot.register_command(
        commands("url_ban", bot.config), cmd_url_ban, no_partial_match=True, admin=True
    )
    bot.register_command(
        commands("url_ban_list", bot.config),
        cmd_url_ban_list,
        no_partial_match=True,
        admin=True,
    )
    bot.register_command(
        commands("url_unban", bot.config),
        cmd_url_unban,
        no_partial_match=True,
        admin=True,
    )
    bot.register_command(
        commands("url_unwhitelist", bot.config),
        cmd_url_unwhitelist,
        no_partial_match=True,
        admin=True,
    )
    bot.register_command(
        commands("url_whitelist", bot.config),
        cmd_url_whitelist,
        no_partial_match=True,
        admin=True,
    )
    bot.register_command(
        commands("url_whitelist_list", bot.config),
        cmd_url_whitelist_list,
        no_partial_match=True,
        admin=True,
    )
    bot.register_command(
        commands("user_ban", bot.config),
        cmd_user_ban,
        no_partial_match=True,
        admin=True,
    )
    bot.register_command(
        commands("user_unban", bot.config),
        cmd_user_unban,
        no_partial_match=True,
        admin=True,
    )

    # Just for debug use
    bot.register_command("rtrms", cmd_real_time_rms, True)
    # bot.register_command('loop', cmd_loop_state, True)
    # bot.register_command('item', cmd_item, True)


def send_multi_lines(
    bot: MumbleBot, lines: list[str], text: Any, linebreak: str = "<br />"
) -> None:
    global log

    msg = ""
    br = ""
    for newline in lines:
        msg += br
        br = linebreak
        if bot.mumble.get_max_message_length() and (len(msg) + len(newline)) > (
            bot.mumble.get_max_message_length() - 4
        ):  # 4 == len("<br>")
            bot.send_msg(msg, text)
            msg = ""
        msg += newline

    bot.send_msg(msg, text)


def send_multi_lines_in_channel(
    bot: MumbleBot, lines: list[str], linebreak: str = "<br />"
) -> None:
    global log

    msg = ""
    br = ""
    for newline in lines:
        msg += br
        br = linebreak
        if bot.mumble.get_max_message_length() and (len(msg) + len(newline)) > (
            bot.mumble.get_max_message_length() - 4
        ):  # 4 == len("<br>")
            bot.send_channel_msg(msg)
            msg = ""
        msg += newline

    bot.send_channel_msg(msg)


def send_item_added_message(
    bot: MumbleBot, wrapper: CachedItemWrapper, index: int, text: Any
) -> None:
    if index == bot.playlist.current_index + 1:
        bot.send_msg(
            tr("file_added", item=wrapper.format_song_string())
            + tr("position_in_the_queue", position=tr("next_to_play")),
            text,
        )
    elif index == len(bot.playlist) - 1:
        bot.send_msg(
            tr("file_added", item=wrapper.format_song_string())
            + tr("position_in_the_queue", position=tr("last_song_on_the_queue")),
            text,
        )
    else:
        bot.send_msg(
            tr("file_added", item=wrapper.format_song_string())
            + tr("position_in_the_queue", position=f"{index + 1}/{len(bot.playlist)}."),
            text,
        )


# ---------------- Variables -----------------

ITEMS_PER_PAGE = 50
MAX_USER_REGEX_LENGTH = 512
REGEX_MATCH_TIMEOUT = 5.0  # seconds; watchdog for user-supplied patterns

song_shortlist = []


def _command_url_allowed(bot: MumbleBot, url: str, text: Any) -> bool:
    try:
        check_url(url, bot.config, bot.db)
    except URLPolicyError as error:
        if error.reason == "banned":
            bot.send_msg(tr("url_ban", url=escape(url)), text)
        else:
            bot.send_msg(tr("bad_url"), text)
        return False
    return True


def _remove_url_variants(bot: MumbleBot, section: str, url: str) -> None:
    canonical = canonicalize_url(url)
    for row in bot.db.items(section):
        if not isinstance(row, (list, tuple)) or not isinstance(row[0], str):
            continue
        stored = row[0]
        if stored == url or (
            canonical is not None and canonicalize_url(stored) == canonical
        ):
            bot.db.remove_option(section, stored)


def _remove_url_items(bot: MumbleBot, url: str) -> None:
    """Remove every cached/queued item whose URL canonicalizes to the ban."""
    canonical = canonicalize_url(url)
    ids = set()
    try:
        wrappers = list(bot.playlist)
    except TypeError:
        wrappers = []
    for wrapper in wrappers:
        try:
            item = wrapper.item()
            item_url = getattr(item, "url", "")
            if isinstance(item_url, str) and (
                item_url == url
                or (canonical is not None and canonicalize_url(item_url) == canonical)
            ):
                ids.add(wrapper.id)
        except Exception:
            continue
    try:
        cached_items = list(bot.cache.values())
    except (AttributeError, TypeError):
        cached_items = []
    for item in cached_items:
        item_url = getattr(item, "url", "")
        if isinstance(item_url, str) and (
            item_url == url
            or (canonical is not None and canonicalize_url(item_url) == canonical)
        ):
            ids.add(item.id)
    for item_id in ids:
        bot.playlist.remove_by_id(item_id)
        bot.cache.free_and_delete(item_id)


# ---------------- Commands ------------------


def cmd_joinme(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    bot.myself.move_in(bot.mumble.users[text.actor]["channel_id"], token=parameter)


def cmd_user_ban(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if parameter:
        target = bot.identity_from_name(parameter)
        if target is None or not target.key:
            bot.send_msg(tr("bad_parameter", command=command), text)
            return
        bot.db.set("user_ban", target.key, None)
        bot.send_msg(
            tr("user_ban_success", user=escape(target.name or target.key)), text
        )
    else:
        ban_list = "<ul>"
        for i in bot.db.items("user_ban"):
            ban_list += "<li>" + escape(i[0]) + "</li>"
        ban_list += "</ul>"
        bot.send_msg(tr("user_ban_list", list=ban_list), text)


def cmd_user_unban(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if not parameter:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return
    target = bot.identity_from_name(parameter)
    keys = {target.key} if target is not None and target.key else set()
    # Also remove a legacy row when the administrator uses its display name.
    for row in bot.db.items("user_ban"):
        if not isinstance(row, (list, tuple)) or not isinstance(row[0], str):
            continue
        entry = row[0]
        if entry == parameter or (
            target is not None and entry.casefold() == target.name.casefold()
        ):
            keys.add(entry)
    for key in keys:
        bot.db.remove_option("user_ban", key)
    if keys:
        bot.send_msg(tr("user_unban_success", user=escape(parameter)), text)
    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_url_ban(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    url = util.get_url_from_input(parameter)
    if not url:
        current = bot.playlist.current_item()
        if current is not None:
            item = current.item()
            candidate = getattr(item, "url", "")
            if isinstance(candidate, str) and candidate:
                url = candidate
    if not url:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return

    url = canonicalize_url(url) or url
    _remove_url_items(bot, url)
    _remove_url_variants(bot, "url_whitelist", url)
    _remove_url_variants(bot, "url_ban", url)
    bot.db.set("url_ban", url, None)
    bot.send_msg(tr("url_ban_success", url=escape(url)), text)


def cmd_url_ban_list(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    ban_list = "<ul>"
    for i in bot.db.items("url_ban"):
        ban_list += "<li>" + escape(i[0]) + "</li>"
    ban_list += "</ul>"

    bot.send_msg(tr("url_ban_list", list=ban_list), text)


def cmd_url_unban(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    url = util.get_url_from_input(parameter)
    if url:
        _remove_url_variants(bot, "url_ban", url)
        bot.send_msg(tr("url_unban_success", url=escape(url)), text)
    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_url_whitelist(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    url = util.get_url_from_input(parameter)
    if url:
        _remove_url_variants(bot, "url_ban", url)
        _remove_url_variants(bot, "url_whitelist", url)
        url = canonicalize_url(url) or url
        bot.db.set("url_whitelist", url, None)
        bot.send_msg(tr("url_whitelist_success", url=escape(url)), text)
    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_url_whitelist_list(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    ban_list = "<ul>"
    for i in bot.db.items("url_whitelist"):
        ban_list += "<li>" + escape(i[0]) + "</li>"
    ban_list += "</ul>"

    bot.send_msg(tr("url_whitelist_list", list=ban_list), text)


def cmd_url_unwhitelist(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    url = util.get_url_from_input(parameter)
    if url:
        _remove_url_variants(bot, "url_whitelist", url)
        bot.send_msg(tr("url_unwhitelist_success"), text)
    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_play(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    params = parameter.split()
    index = -1
    start_at = 0
    if len(params) > 0:
        if params[0].isdigit() and 1 <= int(params[0]) <= len(bot.playlist):
            index = int(params[0])
        else:
            bot.send_msg(tr("invalid_index", index=escape(parameter)), text)
            return

        if len(params) > 1:
            try:
                start_at = util.parse_time(params[1])
            except ValueError:
                bot.send_msg(tr("bad_parameter", command=command), text)
                return

    if len(bot.playlist) > 0:
        if index != -1:
            bot.play(int(index) - 1, start_at)

        elif bot.is_pause:
            bot.resume()
        else:
            current = bot.playlist.current_item()
            if current is not None:
                bot.send_msg(current.format_current_playing(), text)
    else:
        bot.is_pause = False
        bot.send_msg(tr("queue_empty"), text)


def cmd_pause(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    bot.pause()
    bot.send_channel_msg(tr("paused"))


def cmd_play_file(
    bot: MumbleBot,
    user: str,
    text: Any,
    command: str,
    parameter: str,
    do_not_refresh_cache: bool = False,
) -> None:
    global log, song_shortlist

    # Local files are selected by public title, never by a supplied filesystem path.
    music_wrappers = bot.cache.get_cached_wrappers_from_dicts(
        bot.music_db.query_music(
            Condition().and_equal("type", "file").and_equal("title", parameter)
        ),
        user,
    )
    if len(music_wrappers) > 1:
        song_shortlist = [wrapper.to_dict() for wrapper in music_wrappers]
        msgs = [tr("multiple_matches")]
        for index, match in enumerate(song_shortlist):
            msgs.append(f"<b>{index + 1}</b> - <b>{escape(match['title'])}</b>")
        msgs.append(tr("shortlist_instruction"))
        send_multi_lines(bot, msgs, text)
        return
    if music_wrappers:
        bot.playlist.append(music_wrappers[0])
        log.info("cmd: add to playlist: " + music_wrappers[0].format_debug_string())
        send_item_added_message(bot, music_wrappers[0], len(bot.playlist) - 1, text)
        return

    # Folder labels resolve through server-owned metadata and enumerated folders.
    registry = json.loads(bot.db.get("library", "folders", fallback="{}"))
    folders = set(LocalFiles(bot.music_folder).folders().values())
    folder = registry.get(parameter, parameter)
    music_wrappers = []
    if folder in folders:
        prefix = "" if folder == "." else folder + "/"
        music_wrappers = bot.cache.get_cached_wrappers_from_dicts(
            bot.music_db.query_music(
                Condition().and_equal("type", "file").and_like("path", prefix + "%")
            ),
            user,
        )
    if music_wrappers:
        msgs = [tr("multiple_file_added")]

        for music_wrapper in music_wrappers:
            log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
            msgs.append(
                f"<b>{escape(music_wrapper.item().title):s}</b> ({escape(music_wrapper.item().path):s})"
            )

        bot.playlist.extend(music_wrappers)

        send_multi_lines_in_channel(bot, msgs)
        return

    # try to do a partial match
    matches = bot.music_db.query_music(
        Condition()
        .and_equal("type", "file")
        .and_like("title", "%" + parameter + "%", case_sensitive=False)
    )
    if len(matches) == 1:
        music_wrapper = bot.cache.get_cached_wrapper_from_dict(matches[0], user)
        if music_wrapper is None:
            return
        bot.playlist.append(music_wrapper)
        log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
        send_item_added_message(bot, music_wrapper, len(bot.playlist) - 1, text)
        return
    elif len(matches) > 1:
        song_shortlist = matches
        msgs = [tr("multiple_matches")]
        for index, match in enumerate(matches):
            msgs.append(
                "<b>{:d}</b> - <b>{:s}</b> ({:s})".format(
                    index + 1, escape(match["title"]), escape(match["path"])
                )
            )
        msgs.append(tr("shortlist_instruction"))
        send_multi_lines(bot, msgs, text)
        return

    if do_not_refresh_cache:
        bot.send_msg(tr("no_file"), text)
    else:
        bot.cache.refresh_dir_cache()
        cmd_play_file(bot, user, text, command, parameter, do_not_refresh_cache=True)


def cmd_play_file_match(
    bot: MumbleBot,
    user: str,
    text: Any,
    command: str,
    parameter: str,
    do_not_refresh_cache: bool = False,
) -> None:
    global log

    if parameter:
        try:
            pattern = _compile_user_pattern(bot, text, parameter)
        except _PatternRejected:
            return
        file_dicts = bot.music_db.query_music(Condition().and_equal("type", "file"))
        msgs = [tr("multiple_file_added") + "<ul>"]
        try:
            count = 0
            music_wrappers = []
            for file_dict in file_dicts:
                file = file_dict["title"]
                if (match := _user_search(pattern, file)) and match[0]:
                    count += 1
                    music_wrapper = bot.cache.get_cached_wrapper(
                        bot.cache.dict_to_item(file_dict), user
                    )
                    if music_wrapper is None:
                        continue
                    music_wrappers.append(music_wrapper)
                    log.info(
                        "cmd: add to playlist: " + music_wrapper.format_debug_string()
                    )
                    msgs.append(
                        "<li><b>{}</b> ({})</li>".format(
                            escape(music_wrapper.item().title),
                            escape(file[: match.span()[0]])
                            + "<b style='color:pink'>"
                            + escape(file[match.span()[0] : match.span()[1]])
                            + "</b>"
                            + escape(file[match.span()[1] :]),
                        )
                    )

            if count != 0:
                msgs.append("</ul>")
                bot.playlist.extend(music_wrappers)
                send_multi_lines_in_channel(bot, msgs, "")
            else:
                if do_not_refresh_cache:
                    bot.send_msg(tr("no_file"), text)
                else:
                    bot.cache.refresh_dir_cache()
                    cmd_play_file_match(
                        bot, user, text, command, parameter, do_not_refresh_cache=True
                    )

        except _RegexTimeout:
            bot.send_msg(tr("pattern_timeout"), text)
        except re.error as e:
            msg = tr("wrong_pattern", error=escape(str(e)))
            bot.send_msg(msg, text)
    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_play_url(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    url = util.get_url_from_input(parameter)
    if url:
        if not _command_url_allowed(bot, url, text):
            return
        music_wrapper = bot.cache.get_cached_wrapper_from_scrap(
            type="url", url=url, user=user
        )
        bot.playlist.append(music_wrapper)

        log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
        send_item_added_message(bot, music_wrapper, len(bot.playlist) - 1, text)

        if len(bot.playlist) == 2:
            # If I am the second item on the playlist. (I am the next one!)
            bot.async_download_next()
    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_play_playlist(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    offset = 0  # if you want to start the playlist at a specific index
    with contextlib.suppress(ValueError):
        offset = int(parameter.split(" ")[-1])

    url = util.get_url_from_input(parameter)
    if url:
        if not _command_url_allowed(bot, url, text):
            return
        log.debug(f"cmd: fetching media info from playlist url {url}")
        items = get_playlist_info(
            url, bot.config, start_index=offset, user=user, settings_db=bot.db
        )
        if items:
            wrappers = [bot.cache.get_cached_wrapper_from_scrap(**item) for item in items]
            bot.playlist.extend(wrappers)
            for music in wrappers:
                log.info("cmd: add to playlist: " + music.format_debug_string())
        else:
            bot.send_msg(tr("playlist_fetching_failed"), text)
    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_play_radio(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if not parameter:
        all_radio = bot.config.items("radio")
        msg = tr("preconfigurated_radio")
        for i in all_radio:
            comment = ""
            if len(i[1].split(maxsplit=1)) == 2:
                comment = " - " + i[1].split(maxsplit=1)[1]
            msg += "<br />" + i[0] + comment
        bot.send_msg(msg, text)
    else:
        if bot.config.has_option("radio", parameter):
            parameter = bot.config.get("radio", parameter)
            parameter = parameter.split()[0]
        url = util.get_url_from_input(parameter)
        if url:
            if not _command_url_allowed(bot, url, text):
                return
            music_wrapper = bot.cache.get_cached_wrapper_from_scrap(
                type="radio", url=url, user=user
            )

            bot.playlist.append(music_wrapper)
            log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
            send_item_added_message(bot, music_wrapper, len(bot.playlist) - 1, text)
        else:
            bot.send_msg(tr("bad_url"), text)


def cmd_rb_query(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    log.info("cmd: Querying radio stations")
    if not parameter:
        log.debug("rbquery without parameter")
        msg = tr("rb_query_empty")
        bot.send_msg(msg, text)
    else:
        log.debug("cmd: Found query parameter: " + parameter)
        rb = RadioBrowser()
        rb_stations = rb.search(name=parameter, name_exact=False)
        msg = tr("rb_query_result")
        msg += "\n<table><tr><th>!rbplay ID</th><th>Station Name</th><th>Genre</th><th>Codec/Bitrate</th><th>Country</th></tr>"
        if not rb_stations:
            log.debug(f"cmd: No matches found for rbquery {parameter}")
            bot.send_msg(
                f"Radio-Browser found no matches for {escape(parameter)}", text
            )
        else:
            for s in rb_stations:
                station_id = s["stationuuid"]
                station_name = s["name"]
                country = s["countrycode"]
                codec = s["codec"]
                bitrate = s["bitrate"]
                genre = s["tags"]
                msg += f"<tr><td>{escape(station_id)}</td><td>{escape(station_name)}</td><td>{escape(genre)}</td><td>{escape(codec)}/{escape(str(bitrate))}</td><td>{escape(country)}</td></tr>"
            msg += "</table>"
            # Full message as html table
            if len(msg) <= 5000:
                bot.send_msg(msg, text)
            # Shorten message if message too long (stage I)
            else:
                log.debug("Result too long stage I")
                msg = tr("rb_query_result") + " (shortened L1)"
                msg += "\n<table><tr><th>!rbplay ID</th><th>Station Name</th></tr>"
                for s in rb_stations:
                    station_id = s["stationuuid"]
                    station_name = s["name"]
                    msg += f"<tr><td>{escape(station_id)}</td><td>{escape(station_name)}</td>"
                msg += "</table>"
                if len(msg) <= 5000:
                    bot.send_msg(msg, text)
                # Shorten message if message too long (stage II)
                else:
                    log.debug("Result too long stage II")
                    msg = tr("rb_query_result") + " (shortened L2)"
                    msg += "!rbplay ID - Station Name"
                    for s in rb_stations:
                        station_id = s["stationuuid"]
                        station_name = s["name"][:12]
                        msg += f"{escape(station_id)} - {escape(station_name)}"
                    if len(msg) <= 5000:
                        bot.send_msg(msg, text)
                    # Message still too long
                    else:
                        bot.send_msg(
                            "Query result too long to post (> 5000 characters), please try another query.",
                            text,
                        )


def cmd_rb_play(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    log.debug("cmd: Play a station by ID")
    if not parameter:
        log.debug("rbplay without parameter")
        msg = tr("rb_play_empty")
        bot.send_msg(msg, text)
    else:
        log.debug("cmd: Retreiving url for station ID " + parameter)
        rb = RadioBrowser()
        rstation = rb.station_by_uuid(parameter)
        stationname = rstation[0]["name"]
        country = rstation[0]["countrycode"]
        codec = rstation[0]["codec"]
        bitrate = rstation[0]["bitrate"]
        genre = rstation[0]["tags"]
        homepage = rstation[0]["homepage"]
        url = rstation[0]["url"]
        msg = "Radio station added to playlist:"

        msg += (
            "<table><tr><th>ID</th><th>Station Name</th><th>Genre</th><th>Codec/Bitrate</th><th>Country</th><th>Homepage</th></tr>"
            + f"<tr><td>{escape_html(parameter)}</td><td>{escape_html(stationname)}</td><td>{escape_html(genre)}</td><td>{escape_html(codec)}/{escape_html(bitrate)}</td><td>{escape_html(country)}</td><td>{escape_html(homepage)}</td></tr></table>"
        )
        log.debug(f"cmd: Added station to playlist {stationname}")
        bot.send_msg(msg, text)
        if url != "-1":
            url = util.get_url_from_input(url)
            if not url:
                bot.send_msg(tr("bad_url"), text)
                return
            if not _command_url_allowed(bot, url, text):
                return
            log.info("cmd: Found url: " + url)
            music_wrapper = bot.cache.get_cached_wrapper_from_scrap(
                type="radio", url=url, name=stationname, user=user
            )
            bot.playlist.append(music_wrapper)
            log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
            bot.async_download_next()
        else:
            log.info("cmd: No playable url found.")
            msg += "No playable url found for this station, please try another station."
            bot.send_msg(msg, text)


yt_last_result: list[list[str]] = []  # rows from util.youtube_search(): [url, title, uploader]
yt_last_page = 0  # TODO: if we keep adding global variables, we need to consider sealing all commands up into classes.


def cmd_yt_search(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log, yt_last_result, yt_last_page, song_shortlist
    item_per_page = 5

    if parameter:
        # if next page
        if parameter.startswith("-n"):
            yt_last_page += 1
            if len(yt_last_result) > yt_last_page * item_per_page:
                song_shortlist = [
                    {
                        "type": "url",
                        "url": "https://www.youtube.com/watch?v=" + result[0],
                        "title": result[1],
                    }
                    for result in yt_last_result[
                        yt_last_page * item_per_page : (yt_last_page * item_per_page)
                        + item_per_page
                    ]
                ]
                msg = _yt_format_result(
                    yt_last_result, yt_last_page * item_per_page, item_per_page
                )
                bot.send_msg(tr("yt_result", result_table=msg), text)
            else:
                bot.send_msg(tr("yt_no_more"), text)

        # if query
        else:
            results = util.youtube_search(parameter, bot.config)
            if results:
                yt_last_result = results
                yt_last_page = 0
                song_shortlist = [
                    {
                        "type": "url",
                        "url": "https://www.youtube.com/watch?v=" + result[0],
                    }
                    for result in results[0:item_per_page]
                ]
                msg = _yt_format_result(results, 0, item_per_page)
                bot.send_msg(tr("yt_result", result_table=msg), text)
            else:
                bot.send_msg(tr("yt_query_error"), text)
    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


def _yt_format_result(
    results: list[list[str]], start: int, count: int
) -> str:
    msg = '<table><tr><th width="10%">Index</th><th>Title</th><th width="20%">Uploader</th></tr>'
    for index, item in enumerate(results[start : start + count]):
        msg += f"<tr><td>{index + 1:d}</td><td>{escape(item[1])}</td><td>{escape(item[2])}</td></tr>"
    msg += "</table>"

    return msg


def cmd_yt_play(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log, yt_last_result, yt_last_page

    if parameter:
        results = util.youtube_search(parameter, bot.config)
        if results:
            yt_last_result = results
            yt_last_page = 0
            url = "https://www.youtube.com/watch?v=" + yt_last_result[0][0]
            cmd_play_url(bot, user, text, command, url)
        else:
            bot.send_msg(tr("yt_query_error"), text)
    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_help(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log
    bot.send_msg(tr("help"), text)
    if bot.is_admin(user, text):
        bot.send_msg(tr("admin_help"), text)


def cmd_stop(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if (
        bot.config.getboolean("bot", "clear_when_stop_in_oneshot")
        and bot.playlist.mode == "one-shot"
    ):
        cmd_clear(bot, user, text, command, parameter)
    else:
        bot.stop()
    bot.send_msg(tr("stopped"), text)


def cmd_clear(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    bot.clear()
    bot.send_msg(tr("cleared"), text)


def cmd_kill(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    bot.pause()
    bot.exit = True


def cmd_update(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    bot.mumble.users[text.actor].send_text_message(tr("start_updating"))
    msg = util.update()
    bot.mumble.users[text.actor].send_text_message(msg)


def cmd_stop_and_getout(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    bot.stop()
    if bot.playlist.mode == "one-shot":
        bot.playlist.clear()

    bot.join_channel()


def cmd_volume(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    # The volume is a percentage
    max_vol = min(int(bot.config.getfloat("bot", "max_volume") * 100), 100.0)
    if bot.db.has_option("bot", "max_volume"):
        max_vol = float(bot.db.get("bot", "max_volume")) * 100.0
    if parameter and parameter.isdigit() and 0 <= int(parameter) <= 100:
        if int(parameter) <= max_vol:
            vol = int(parameter)
            bot.send_msg(
                tr(
                    "change_volume",
                    volume=int(parameter),
                    user=bot.mumble.users[text.actor]["name"],
                ),
                text,
            )
        else:
            vol = max_vol
            bot.send_msg(tr("max_volume", max=int(vol)), text)
        bot.volume_helper.set_volume(float(vol) / 100.0)
        bot.db.set("bot", "volume", str(float(vol) / 100.0))
        log.info(f"cmd: volume set to {float(vol) / 100.0}")
    else:
        bot.send_msg(
            tr("current_volume", volume=int(bot.volume_helper.plain_volume_set * 100)),
            text,
        )


def cmd_max_volume(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if parameter and parameter.isdigit() and 0 <= int(parameter) <= 100:
        max_vol = float(parameter) / 100.0
        bot.db.set("bot", "max_volume", float(parameter) / 100.0)
        bot.send_msg(
            tr(
                "change_max_volume",
                max=parameter,
                user=bot.mumble.users[text.actor]["name"],
            ),
            text,
        )
        if int(bot.volume_helper.plain_volume_set) > max_vol:
            bot.volume_helper.set_volume(max_vol)
        log.info(f"cmd: max volume set to {max_vol}")
    else:
        max_vol = bot.config.getfloat("bot", "max_volume") * 100.0
        if bot.db.has_option("bot", "max_volume"):
            max_vol = bot.db.getfloat("bot", "max_volume") * 100.0
        bot.send_msg(tr("current_max_volume", max=int(max_vol)), text)


def cmd_ducking(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if parameter == "" or parameter == "on":
        bot.is_ducking = True
        bot.db.set("bot", "ducking", True)
        bot.mumble.callbacks.set_callback(
            pymumble_constants.PYMUMBLE_CLBK_SOUNDRECEIVED,
            bot.ducking_sound_received,
        )
        bot.mumble.set_receive_sound(True)
        log.info("cmd: ducking is on")
        msg = "Ducking on."
        bot.send_msg(msg, text)
    elif parameter == "off":
        bot.is_ducking = False
        bot.mumble.set_receive_sound(False)
        bot.db.set("bot", "ducking", False)
        msg = "Ducking off."
        log.info("cmd: ducking is off")
        bot.send_msg(msg, text)


def cmd_ducking_threshold(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if parameter and parameter.isdigit():
        bot.ducking_threshold = int(parameter)
        bot.db.set("bot", "ducking_threshold", str(bot.ducking_threshold))
        msg = f"Ducking threshold set to {bot.ducking_threshold}."
        bot.send_msg(msg, text)
    else:
        msg = f"Current ducking threshold is {bot.ducking_threshold}."
        bot.send_msg(msg, text)


def cmd_ducking_volume(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    # The volume is a percentage
    if parameter and parameter.isdigit() and 0 <= int(parameter) <= 100:
        bot.volume_helper.set_ducking_volume(float(parameter) / 100.0)
        bot.send_msg(
            tr(
                "change_ducking_volume",
                volume=parameter,
                user=bot.mumble.users[text.actor]["name"],
            ),
            text,
        )
        bot.db.set("bot", "ducking_volume", float(parameter) / 100.0)
        log.info(f"cmd: volume on ducking set to {parameter}")
    else:
        bot.send_msg(
            tr(
                "current_ducking_volume",
                volume=int(bot.volume_helper.plain_ducking_volume_set * 100),
            ),
            text,
        )


def cmd_current_music(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if len(bot.playlist) > 0:
        current = bot.playlist.current_item()
        if current is not None:
            bot.send_msg(current.format_current_playing(), text)
    else:
        bot.send_msg(tr("not_playing"), text)


def cmd_skip(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if not bot.is_pause:
        bot.interrupt()
    else:
        bot.playlist.next()
        bot.wait_for_ready = True

    if len(bot.playlist) == 0:
        bot.send_msg(tr("queue_empty"), text)


def cmd_last(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if len(bot.playlist) > 0:
        bot.interrupt()
        bot.playlist.point_to(len(bot.playlist) - 1 - 1)
    else:
        bot.send_msg(tr("queue_empty"), text)


def cmd_remove(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    # Allow to remove specific music into the queue with a number
    if parameter and parameter.isdigit() and 0 < int(parameter) <= len(bot.playlist):
        index = int(parameter) - 1

        if index == bot.playlist.current_index:
            removed = bot.playlist[index]
            bot.send_msg(tr("removing_item", item=escape(removed.format_title())), text)
            log.info("cmd: delete from playlist: " + removed.format_debug_string())

            # remove() steps current_index back itself; interrupt so the bot
            # advances to the item that took the removed one's place.
            bot.playlist.remove(index)
            if not bot.is_pause:
                bot.interrupt()
        else:
            bot.playlist.remove(index)

    else:
        bot.send_msg(tr("bad_parameter", command=command), text)


class _PatternRejected(Exception):
    """User-supplied pattern rejected (too long or invalid); message already sent."""


class _RegexTimeout(Exception):
    """User-supplied pattern exceeded REGEX_MATCH_TIMEOUT."""


def _compile_user_pattern(
    bot: MumbleBot, text: Any, parameter: str
) -> regex.Pattern | None:  # ty: ignore[invalid-type-form] -- the regex package ships no type stubs (no py.typed)
    """Compile the user-supplied filter. Interpreted as regex only when
    allow_user_regex is enabled; otherwise matched as a literal substring."""
    if not parameter:
        return None
    if len(parameter) > MAX_USER_REGEX_LENGTH:
        bot.send_msg(tr("wrong_pattern", error="pattern too long"), text)
        raise _PatternRejected
    if not bot.config.getboolean("bot", "allow_user_regex"):
        parameter = regex.escape(parameter)
    try:
        return regex.compile(parameter)
    except (re.error, regex.error) as error:
        bot.send_msg(tr("wrong_pattern", error=escape(str(error))), text)
        raise _PatternRejected from error


def _user_search(pattern: regex.Pattern, text: str) -> regex.Match | None:  # ty: ignore[invalid-type-form] -- the regex package ships no type stubs (no py.typed)
    """pattern.search with a hard timeout so a catastrophic user pattern
    cannot block the bot; raises _RegexTimeout on timeout."""
    try:
        return pattern.search(text, timeout=REGEX_MATCH_TIMEOUT)
    except TimeoutError as e:
        raise _RegexTimeout from e


def _collapse_single_subdir(local: LocalFiles, name: str) -> str:
    """Collapse chains where a directory's only content is a single subdirectory."""
    if name == ".":
        return name
    current = name
    while True:
        try:
            entries = local.scandir(current)
        except (OSError, UnsafePath):
            return current
        if len(entries) != 1:
            return current
        child, info = entries[0]
        if not is_safe_dir(info):
            return current
        current = f"{current}/{child}"


def _list_dir_entries(bot: MumbleBot) -> list[tuple[str, str]]:
    """Return sorted (path, label) pairs for folders, single-subdir chains collapsed."""
    local = LocalFiles(bot.music_folder)
    paths = {_collapse_single_subdir(local, path) for path in local.folders().values()}
    registry = json.loads(bot.db.get("library", "folders", fallback="{}"))
    aliases = {path: label for label, path in registry.items()}
    folders = []
    for path in paths:
        if path == ".":
            folders.append((path, "."))
        elif "/" in path:
            # Subfolders are always named parent/subfolder; a bare label
            # would not be explicit enough without the parent.
            folders.append((path, path))
        else:
            folders.append((path, aliases.get(path, path)))
    folders.sort(key=lambda entry: (entry[0] != ".", entry[1]))
    return folders


def cmd_list_dir(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global song_shortlist

    try:
        pattern = _compile_user_pattern(bot, text, parameter)
    except _PatternRejected:
        return

    folders = _list_dir_entries(bot)
    try:
        matches = [
            entry
            for entry in folders
            if pattern is None or _user_search(pattern, entry[1])
        ]
    except _RegexTimeout:
        bot.send_msg(tr("pattern_timeout"), text)
        return

    song_shortlist = [{"type": "folder", "path": path} for path, _ in matches]

    if not matches:
        bot.send_msg(tr("no_folder"), text)
        return

    msgs = [tr("list_folder_header") + "<ul>"]
    for index, (path, name) in enumerate(matches, start=1):
        if index > ITEMS_PER_PAGE:
            break
        label = tr("list_folder_root") + " (.)" if path == "." else name
        msgs.append(f"<li><b>{index}</b> - <b>{escape(label)}</b></li>")
    msgs.append("</ul>")
    if len(matches) > ITEMS_PER_PAGE:
        msgs.append(tr("records_omitted"))
    msgs.append(tr("list_dir_instruction"))
    send_multi_lines(bot, msgs, text, "")


def cmd_list(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global song_shortlist

    try:
        pattern = _compile_user_pattern(bot, text, parameter)
    except _PatternRejected:
        return

    try:
        dir_matches = [
            entry
            for entry in _list_dir_entries(bot)
            if pattern is None or _user_search(pattern, entry[1])
        ]

        files = bot.music_db.query_music(
            Condition().and_equal("type", "file").order_by("path")
        )
        file_matches = [
            file
            for file in files
            if pattern is None or _user_search(pattern, file["title"])
        ]
    except _RegexTimeout:
        bot.send_msg(tr("pattern_timeout"), text)
        return

    if not dir_matches and not file_matches:
        bot.send_msg(tr("no_match"), text)
        return

    song_shortlist = [{"type": "folder", "path": path} for path, _ in dir_matches]
    song_shortlist += file_matches

    msgs = []
    if dir_matches:
        msgs.append(tr("list_folder_header") + "<ul>")
        for index, (path, name) in enumerate(dir_matches[:ITEMS_PER_PAGE], start=1):
            label = tr("list_folder_root") + " (.)" if path == "." else name
            msgs.append(f"<li><b>{index}</b> - <b>{escape(label)}</b></li>")
        msgs.append("</ul>")
        if len(dir_matches) > ITEMS_PER_PAGE:
            msgs.append(tr("records_omitted"))
    if file_matches:
        msgs.append(tr("list_file_header") + "<ul>")
        for offset, file in enumerate(file_matches[:ITEMS_PER_PAGE]):
            index = len(dir_matches) + offset + 1
            msgs.append(
                "<li><b>{:d}</b> - <b>{:s}</b> ({:s})</li>".format(
                    index, escape(file["title"]), escape(file["path"])
                )
            )
        msgs.append("</ul>")
        if len(file_matches) > ITEMS_PER_PAGE:
            msgs.append(tr("records_omitted"))
    msgs.append(tr("shortlist_instruction"))
    send_multi_lines(bot, msgs, text, "")


def cmd_list_file(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global song_shortlist

    try:
        pattern = _compile_user_pattern(bot, text, parameter)
    except _PatternRejected:
        return

    files = bot.music_db.query_music(
        Condition().and_equal("type", "file").order_by("path")
    )

    song_shortlist = files

    msgs = [tr("multiple_file_found") + "<ul>"]
    try:
        count = 0
        for index, file in enumerate(files):
            if pattern is not None:
                match = _user_search(pattern, file["title"])
                if not match:
                    continue

            count += 1
            if count > ITEMS_PER_PAGE:
                break
            msgs.append(
                "<li><b>{:d}</b> - <b>{:s}</b> ({:s})</li>".format(
                    index + 1, escape(file["title"]), escape(file["path"])
                )
            )

        if count != 0:
            msgs.append("</ul>")
            if count > ITEMS_PER_PAGE:
                msgs.append(tr("records_omitted"))
            msgs.append(tr("shortlist_instruction"))
            send_multi_lines(bot, msgs, text, "")
        else:
            bot.send_msg(tr("no_file"), text)

    except _RegexTimeout:
        bot.send_msg(tr("pattern_timeout"), text)


def cmd_queue(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if len(bot.playlist) == 0:
        msg = tr("queue_empty")
        bot.send_msg(msg, text)
    else:
        msgs = [tr("queue_contents")]
        for i, music in enumerate(bot.playlist):
            tags = ""
            if len(music.item().tags) > 0:
                tags = "<sup>{}</sup>".format(
                    ", ".join(escape_html(tag) for tag in music.item().tags)
                )
            title = format_title_html(music.item())
            display_type = escape_html(music.display_type())
            if i == bot.playlist.current_index:
                newline = f"<b style='color:orange'>{i + 1} ({display_type}) {title} </b> {tags}"
            else:
                newline = f"<b>{i + 1}</b> ({display_type}) {title} {tags}"

            msgs.append(newline)

        send_multi_lines(bot, msgs, text)


def cmd_random(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    bot.interrupt()
    bot.playlist.randomize()


def cmd_repeat(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    repeat = 1
    if parameter:
        # Bound the string before int() as well as the resulting allocation.
        if not parameter.isdigit() or len(parameter) > 3:
            bot.send_msg(tr("bad_parameter", command=command), text)
            return
        repeat = int(parameter)
        if repeat < 1 or repeat > 100:
            bot.send_msg(tr("bad_parameter", command=command), text)
            return

    if music := bot.playlist.current_item():
        limit = playlist.max_playlist_items(bot.config)
        if len(bot.playlist) + repeat > limit:
            bot.send_msg(tr("playlist_full", max=limit), text)
            return
        try:
            for _ in range(repeat):
                bot.playlist.insert(bot.playlist.current_index + 1, music)
                log.info("bot: add to playlist: " + music.format_debug_string())
        except playlist.PlaylistFullError as error:
            bot.send_msg(tr("playlist_full", max=error.limit), text)
            return

        bot.send_channel_msg(
            tr("repeat", song=music.format_song_string(), n=str(repeat))
        )
    else:
        bot.send_msg(tr("queue_empty"), text)


def cmd_mode(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if not parameter:
        bot.send_msg(tr("current_mode", mode=bot.playlist.mode), text)
        return
    if parameter not in ["one-shot", "repeat", "random", "autoplay"]:
        bot.send_msg(tr("unknown_mode", mode=escape(parameter)), text)
    else:
        bot.db.set("playlist", "playback_mode", parameter)
        bot.playlist = playlist.get_playlist(
            parameter,
            bot.cache,
            bot.db,
            bot.music_db,
            bot.config,
            bot.send_channel_msg,
            bot.playlist,
        )
        log.info(f"command: playback mode changed to {parameter}.")
        bot.send_msg(
            tr(
                "change_mode",
                mode=bot.playlist.mode,
                user=bot.mumble.users[text.actor]["name"],
            ),
            text,
        )
        if parameter == "random":
            bot.interrupt()


def cmd_play_tags(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    if not parameter:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return

    msgs = [tr("multiple_file_added") + "<ul>"]
    count = 0

    tags = parameter.split(",")
    tags = [t.strip() for t in tags]
    music_wrappers = bot.cache.get_cached_wrappers_by_tags(tags, user)
    for music_wrapper in music_wrappers:
        count += 1
        log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
        msgs.append(
            "<li><b>{}</b> (<i>{}</i>)</li>".format(
                escape(music_wrapper.item().title),
                escape(", ".join(music_wrapper.item().tags)),
            )
        )

    if count != 0:
        msgs.append("</ul>")
        bot.playlist.extend(music_wrappers)
        send_multi_lines_in_channel(bot, msgs, "")
    else:
        bot.send_msg(tr("no_file"), text)


def cmd_add_tag(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    params = parameter.split(" ", 1)
    index = 0
    tags = []

    if len(params) == 2 and params[0].isdigit():
        index = params[0]
        tags = [t.strip() for t in params[1].split(",")]
    elif len(params) == 2 and params[0] == "*":
        index = "*"
        tags = [t.strip() for t in params[1].split(",")]
    else:
        index = str(bot.playlist.current_index + 1)
        tags = [t.strip() for t in parameter.split(",")]

    if tags[0]:
        if index.isdigit() and 1 <= int(index) <= len(bot.playlist):
            bot.playlist[int(index) - 1].add_tags(tags)
            log.info(
                f"cmd: add tags {', '.join(tags)} to song {bot.playlist[int(index) - 1].format_debug_string()}"
            )
            bot.send_msg(
                tr(
                    "added_tags",
                    tags=", ".join(escape(t) for t in tags),
                    song=escape(bot.playlist[int(index) - 1].format_title()),
                ),
                text,
            )
            return

        elif index == "*":
            for item in bot.playlist:
                item.add_tags(tags)
                log.info(
                    f"cmd: add tags {', '.join(tags)} to song {item.format_debug_string()}"
                )
            bot.send_msg(tr("added_tags_to_all", tags=escape(", ".join(tags))), text)
            return

    bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_remove_tag(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    params = parameter.split(" ", 1)
    index = 0
    tags = []

    if len(params) == 2 and params[0].isdigit():
        index = params[0]
        tags = [t.strip() for t in params[1].split(",")]
    elif len(params) == 2 and params[0] == "*":
        index = "*"
        tags = [t.strip() for t in params[1].split(",")]
    else:
        index = str(bot.playlist.current_index + 1)
        tags = [t.strip() for t in parameter.split(",")]

    if tags[0]:
        if index.isdigit() and 1 <= int(index) <= len(bot.playlist):
            if tags[0] != "*":
                bot.playlist[int(index) - 1].remove_tags(tags)
                log.info(
                    f"cmd: remove tags {', '.join(tags)} from song {bot.playlist[int(index) - 1].format_debug_string()}"
                )
                bot.send_msg(
                    tr(
                        "removed_tags",
                        tags=", ".join(escape(t) for t in tags),
                        song=escape(bot.playlist[int(index) - 1].format_title()),
                    ),
                    text,
                )
                return
            else:
                bot.playlist[int(index) - 1].clear_tags()
                log.info(
                    f"cmd: clear tags from song {bot.playlist[int(index) - 1].format_debug_string()}"
                )
                bot.send_msg(
                    tr(
                        "cleared_tags", song=escape(bot.playlist[int(index) - 1].format_title())
                    ),
                    text,
                )
                return

        elif index == "*":
            if tags[0] != "*":
                for item in bot.playlist:
                    item.remove_tags(tags)
                    log.info(
                        f"cmd: remove tags {', '.join(tags)} from song {item.format_debug_string()}"
                    )
                bot.send_msg(
                    tr("removed_tags_from_all", tags=escape(", ".join(tags))), text
                )
                return
            else:
                for item in bot.playlist:
                    item.clear_tags()
                    log.info(f"cmd: clear tags from song {item.format_debug_string()}")
                bot.send_msg(tr("cleared_tags_from_all"), text)
                return

    bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_find_tagged(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global song_shortlist

    if not parameter:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return

    msgs = [tr("multiple_file_found") + "<ul>"]
    count = 0

    tags = parameter.split(",")
    tags = [t.strip() for t in tags]

    music_dicts = bot.music_db.query_music_by_tags(tags)
    song_shortlist = music_dicts

    for i, music_dict in enumerate(music_dicts):
        item = bot.cache.dict_to_item(music_dict)
        count += 1
        if count > ITEMS_PER_PAGE:
            break
        msgs.append(
            "<li><b>{:d}</b> - <b>{}</b> (<i>{}</i>)</li>".format(
                i + 1, escape(item.title), escape(", ".join(item.tags))
            )
        )

    if count != 0:
        msgs.append("</ul>")
        if count > ITEMS_PER_PAGE:
            msgs.append(tr("records_omitted"))
        msgs.append(tr("shortlist_instruction"))
        send_multi_lines(bot, msgs, text, "")
    else:
        bot.send_msg(tr("no_file"), text)


def cmd_search_library(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global song_shortlist
    if not parameter:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return

    msgs = [tr("multiple_file_found") + "<ul>"]
    count = 0

    _keywords = parameter.split(" ")
    keywords = []
    for kw in _keywords:
        if kw:
            keywords.append(kw)

    music_dicts = bot.music_db.query_music_by_keywords(keywords)
    if music_dicts:
        items = bot.cache.dicts_to_items(music_dicts)
        song_shortlist = music_dicts

        if len(items) == 1:
            music_wrapper = bot.cache.get_cached_wrapper(items[0], user)
            if music_wrapper is None:
                return
            bot.playlist.append(music_wrapper)
            log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
            send_item_added_message(bot, music_wrapper, len(bot.playlist) - 1, text)
        else:
            for item in items:
                count += 1
                if count > ITEMS_PER_PAGE:
                    break
                if len(item.tags) > 0:
                    msgs.append(
                        "<li><b>{:d}</b> - [{}] <b>{}</b> (<i>{}</i>)</li>".format(
                            count,
                            item.display_type(),
                            escape(item.title),
                            escape(", ".join(item.tags)),
                        )
                    )
                else:
                    msgs.append(
                        f"<li><b>{count:d}</b> - [{item.display_type()}] <b>{escape(item.title)}</b> </li>"
                    )

            if count != 0:
                msgs.append("</ul>")
                if count > ITEMS_PER_PAGE:
                    msgs.append(tr("records_omitted"))
                msgs.append(tr("shortlist_instruction"))
                send_multi_lines(bot, msgs, text, "")
            else:
                bot.send_msg(tr("no_file"), text)
    else:
        bot.send_msg(tr("no_file"), text)


def _add_shortlist_entry(
    bot: MumbleBot, user: str, entry: dict, msgs: list[str] | None = None
) -> None:
    """Add one shortlist entry; folder entries expand to all files beneath them."""
    if entry.get("type") == "folder":
        folder = entry["path"]
        prefix = "" if folder == "." else folder + "/"
        music_wrappers = bot.cache.get_cached_wrappers_from_dicts(
            bot.music_db.query_music(
                Condition().and_equal("type", "file").and_like("path", prefix + "%")
            ),
            user,
        )
        for music_wrapper in music_wrappers:
            log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
        if music_wrappers:
            bot.playlist.extend(music_wrappers)
        if msgs is not None:
            msgs.append(
                f"<li>[folder] <b>{escape(folder)}</b> ({len(music_wrappers):d})</li>"
            )
        return
    entry["user"] = user
    music_wrapper = bot.cache.get_cached_wrapper_from_scrap(**entry)
    bot.playlist.append(music_wrapper)
    log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
    if msgs is not None:
        msgs.append(
            f"<li>[{escape(music_wrapper.item().type)}] <b>{escape(music_wrapper.item().title)}</b></li>"
        )


def cmd_shortlist(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global song_shortlist, log
    if parameter.strip() == "*":
        msgs = [tr("multiple_file_added") + "<ul>"]
        for entry in song_shortlist:
            _add_shortlist_entry(bot, user, entry, msgs)

        msgs.append("</ul>")
        send_multi_lines_in_channel(bot, msgs, "")
        return

    try:
        indexes = [int(i) for i in parameter.split(" ")]
    except ValueError:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return

    if len(indexes) > 1:
        msgs = [tr("multiple_file_added") + "<ul>"]
        for index in indexes:
            if 1 <= index <= len(song_shortlist):
                _add_shortlist_entry(bot, user, song_shortlist[index - 1], msgs)
            else:
                bot.send_msg(tr("bad_parameter", command=command), text)
                return

        msgs.append("</ul>")
        send_multi_lines_in_channel(bot, msgs, "")
        return
    elif len(indexes) == 1:
        index = indexes[0]
        if 1 <= index <= len(song_shortlist):
            entry = song_shortlist[index - 1]
            if entry.get("type") == "folder":
                msgs = [tr("multiple_file_added") + "<ul>"]
                _add_shortlist_entry(bot, user, entry, msgs)
                msgs.append("</ul>")
                send_multi_lines_in_channel(bot, msgs, "")
                return
            entry["user"] = user
            music_wrapper = bot.cache.get_cached_wrapper_from_scrap(**entry)
            bot.playlist.append(music_wrapper)
            log.info("cmd: add to playlist: " + music_wrapper.format_debug_string())
            send_item_added_message(bot, music_wrapper, len(bot.playlist) - 1, text)
            return

    bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_delete_from_library(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global song_shortlist, log

    # Deletion is destructive and is intentionally admin-only.  The legacy
    # delete_allowed flag must not turn a display-name login into permission.
    if not bot.is_admin(user, text):
        bot.mumble.users[text.actor].send_text_message(tr("not_admin"))
        return

    try:
        indexes = [int(i) for i in parameter.split(" ")]
    except ValueError:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return

    if len(indexes) > 1:
        msgs = [tr("multiple_file_added") + "<ul>"]
        count = 0
        for index in indexes:
            if 1 <= index <= len(song_shortlist):
                music_dict = song_shortlist[index - 1]
                if "id" in music_dict:
                    music_wrapper = bot.cache.get_cached_wrapper_by_id(
                        music_dict["id"], user
                    )
                    if music_wrapper is None:
                        continue
                    log.info(
                        "cmd: remove from library: "
                        + music_wrapper.format_debug_string()
                    )
                    msgs.append(
                        f"<li>[{escape(music_wrapper.item().type)}] <b>{escape(music_wrapper.item().title)}</b></li>"
                    )
                    bot.playlist.remove_by_id(music_dict["id"])
                    bot.cache.free_and_delete(music_dict["id"])
                    count += 1
            else:
                bot.send_msg(tr("bad_parameter", command=command), text)
                return

        if count == 0:
            bot.send_msg(tr("bad_parameter", command=command), text)
            return

        msgs.append("</ul>")
        send_multi_lines_in_channel(bot, msgs, "")
        return
    elif len(indexes) == 1:
        index = indexes[0]
        if 1 <= index <= len(song_shortlist):
            music_dict = song_shortlist[index - 1]
            if "id" in music_dict:
                music_wrapper = bot.cache.get_cached_wrapper_by_id(
                    music_dict["id"], user
                )
                if music_wrapper is None:
                    return
                bot.send_msg(
                    tr("file_deleted", item=music_wrapper.format_song_string()), text
                )
                log.info(
                    "cmd: remove from library: " + music_wrapper.format_debug_string()
                )
                bot.playlist.remove_by_id(music_dict["id"])
                bot.cache.free_and_delete(music_dict["id"])
                return

    bot.send_msg(tr("bad_parameter", command=command), text)


def cmd_drop_database(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log

    if bot.is_admin(user, text):
        bot.db.drop_table()
        bot.db = SettingsDatabase(bot.settings_db_path)
        bot.music_db.drop_table()
        bot.music_db = MusicDatabase(bot.settings_db_path)
        log.info("command: database dropped.")
        bot.send_msg(tr("database_dropped"), text)
    else:
        bot.mumble.users[text.actor].send_text_message(tr("not_admin"))


def cmd_refresh_cache(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    global log
    if bot.is_admin(user, text):
        bot.cache.build_dir_cache()
        log.info("command: Local file cache refreshed.")
        bot.send_msg(tr("cache_refreshed"), text)
    else:
        bot.mumble.users[text.actor].send_text_message(tr("not_admin"))


def _registered_requester(bot: MumbleBot, text: Any):
    """Return a registered requester, or None after rejecting the request."""
    identity = bot.identity_from_text(text)
    if not identity.registered or not identity.key:
        bot.send_msg(tr("web_access_needs_registration"), text)
        return None
    return identity


def cmd_web_access(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    auth_method = bot.config.get("webinterface", "auth_method")
    access_address = bot.config.get("webinterface", "access_address")

    if auth_method == "token":
        # Registration is mandatory for token issuance, even if an old config
        # file explicitly disabled the legacy registration option.
        identity = _registered_requester(bot, text)
        if identity is None:
            return
        try:
            account_key, user_dict = ensure_account(bot.db, identity)
        except ValueError:
            bot.send_msg(tr("bad_parameter", command=command), text)
            return
        revoke_account_tokens(bot.db, account_key)

        token = secrets.token_urlsafe(16)
        token_hash = util.hash_token(token)
        # Only the hash is persisted.  The plaintext token is sent in a private
        # Mumble message, never embedded in a URL, history entry, or referrer.
        user_dict["token"] = token_hash
        user_dict["token_created"] = str(datetime.datetime.now())
        user_dict["last_ip"] = ""
        bot.db.set("web_token", token_hash, account_key)
        bot.db.set("user", account_key, json.dumps(user_dict))
        bot.send_msg(tr("web_access_token", token=escape(token)), text)

    # The address never contains credentials.  Users submit the token through
    # the POST form (or use an Authorization: Bearer header for API clients).
    bot.send_msg(tr("webpage_address", address=escape(access_address, quote=True)), text)


def cmd_user_password(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    if not parameter:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return

    identity = _registered_requester(bot, text)
    if identity is None:
        return
    try:
        account_key, user_dict = ensure_account(bot.db, identity)
    except ValueError:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return
    # Changing the password also revokes tokens and sessions minted from them.
    revoke_account_tokens(bot.db, account_key)
    user_dict["password"], user_dict["salt"] = util.get_salted_password_hash(parameter)
    bot.db.set("user", account_key, json.dumps(user_dict))

    bot.send_msg(tr("user_password_set"), text)


def cmd_web_user_add(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    if not parameter:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return

    auth_method = bot.config.get("webinterface", "auth_method")

    if auth_method == "password":
        web_users = json.loads(bot.db.get("privilege", "web_access", fallback="[]"))
        account_key, _ = find_login_account(bot.db, parameter)
        account = account_key or parameter
        if account not in web_users:
            web_users.append(account)
        bot.db.set("privilege", "web_access", json.dumps(web_users))
        bot.send_msg(tr("web_user_list", users=", ".join(web_users)), text)
    else:
        bot.send_msg(tr("command_disabled", command=command), text)


def cmd_web_user_remove(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    if not parameter:
        bot.send_msg(tr("bad_parameter", command=command), text)
        return

    auth_method = bot.config.get("webinterface", "auth_method")

    if auth_method == "password":
        web_users = json.loads(bot.db.get("privilege", "web_access", fallback="[]"))
        account_key, _ = find_login_account(bot.db, parameter)
        accounts = {parameter, account_key} if account_key else {parameter}
        web_users = [user for user in web_users if user not in accounts]
        bot.db.set("privilege", "web_access", json.dumps(web_users))
        bot.send_msg(tr("web_user_list", users=", ".join(web_users)), text)
    else:
        bot.send_msg(tr("command_disabled", command=command), text)


def cmd_web_user_list(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    auth_method = bot.config.get("webinterface", "auth_method")

    if auth_method == "password":
        web_users = json.loads(bot.db.get("privilege", "web_access", fallback="[]"))
        bot.send_msg(tr("web_user_list", users=", ".join(web_users)), text)
    else:
        bot.send_msg(tr("command_disabled", command=command), text)


def cmd_identity(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    """Send the requesting user their own stable Mumble identity privately."""
    if parameter:
        bot.send_msg(tr("bad_parameter", command=escape_html(command)), text)
        return

    identity = bot.identity_from_text(text)
    certificate_hash = normalize_certificate_hash(identity.certificate_hash)
    if identity.registered:
        account_type = tr("identity_type_registered")
    elif certificate_hash:
        account_type = tr("identity_type_certificate")
    else:
        account_type = tr("identity_type_guest")

    stable_id = identity.key or tr("identity_unavailable")
    user_id = (
        str(identity.user_id)
        if identity.user_id is not None
        else tr("identity_not_provided")
    )
    message = tr(
        "identity_response",
        name=escape_html(identity.name or user or tr("identity_unknown")),
        stable_id=escape_html(stable_id),
        registered=tr("identity_yes") if identity.registered else tr("identity_no"),
        user_id=escape_html(user_id),
        certificate_hash=escape_html(certificate_hash or tr("identity_not_provided")),
        account_type=account_type,
        admin=tr("identity_yes") if bot.is_admin(user, identity) else tr("identity_no"),
    )
    if not identity.key:
        message += "<br />" + tr("identity_guest_help")
    bot.send_msg(message, text)


def cmd_version(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    bot.send_msg(tr("report_version", version=bot.get_version()), text)


# Just for debug use
def cmd_real_time_rms(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    bot._display_rms = not bot._display_rms


def cmd_loop_state(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    print(bot._loop_status)


def cmd_item(
    bot: MumbleBot, user: str, text: Any, command: str, parameter: str
) -> None:
    bot.playlist._debug_print()

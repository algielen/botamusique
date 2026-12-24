#!/usr/bin/env python3
import contextlib
import logging
import logging.handlers
import math
import os
import queue
import re
import signal
import ssl
import struct
import subprocess as sp
import sys
import threading
import time
import traceback
import types
from argparse import Namespace
from collections.abc import Callable
from configparser import ConfigParser
from html import escape
from typing import Any, cast

import audioop

from botamusique import util
from botamusique.constants import tr_cli as tr
from botamusique.database import MusicDatabase, SettingsDatabase
from botamusique.identity import UserIdentity
from botamusique.localfiles import (
    LocalFiles,
    UnsafePath,
    cache_location,
    subprocess_input,
)
from botamusique.media.cache import CachedItemWrapper, ItemNotCachedError, MusicCache
from botamusique.media.item import PreparationFailedError, ValidationFailedError
from botamusique.media.playlist import BasePlaylist, PlaylistFullError
from botamusique.media.url import URLItem
from botamusique.url_policy import URLPolicyError, check_url
from pymumble_py3.mumble import Mumble
from pymumble_py3.pymumble_constants import (
    MUMBLE_PERM_ENTER,
    MUMBLE_PERM_SPEAK,
    MUMBLE_PERM_TEXTMESSAGE,
    PYMUMBLE_CLBK_PERMISSIONDENIED,
    PYMUMBLE_CLBK_PERMISSIONQUERY,
    PYMUMBLE_CLBK_SOUNDRECEIVED,
    PYMUMBLE_CLBK_TEXTMESSAGERECEIVED,
    PYMUMBLE_CLBK_USERREMOVED,
    PYMUMBLE_CLBK_USERUPDATED,
    PYMUMBLE_CONN_STATE_FAILED,
)

# Live stream auto-reconnect policy: maximum consecutive quick failures before
# giving up on a broadcast, and how many seconds of audio must have played
# since the last launch for a failure to count as "not quick". A long playback
# followed by a failure usually means the stream URL expired, not that the
# stream is broken.
LIVE_MAX_CONSECUTIVE_RECONNECTS = 5
LIVE_RECONNECT_RESET_SECONDS = 30
# Quick stream failures after which an item switches from direct-URL
# streaming to yt-dlp pipe mode: raw media URLs handed to ffmpeg bypass
# yt-dlp's handling of source-specific behavior (e.g. YouTube PO tokens),
# and YouTube changes that behavior constantly. Pipe mode lets yt-dlp own
# it (project rule: YouTube behavior is yt-dlp's domain, not ours).
STREAM_PIPE_FALLBACK_ATTEMPTS = 3


class MumbleBot:
    version = "git"

    def __init__(
        self,
        args: Namespace,
        config: ConfigParser,
        settings_db: SettingsDatabase,
        music_db: MusicDatabase,
        cache: MusicCache,
        playlist: BasePlaylist,
        music_folder: str,
        settings_db_path: str,
        music_db_path: str,
    ) -> None:
        self.log = logging.getLogger("bot")
        self.log.info(f"bot: botamusique version {self.get_version()}, starting...")
        signal.signal(signal.SIGINT, self.ctrl_caught)
        self.cmd_handle = {}

        self.config = config
        self.db = settings_db
        self.music_db = music_db
        self.cache = cache
        self.playlist = playlist
        self.music_folder = music_folder
        self.settings_db_path = settings_db_path
        self.music_db_path = music_db_path

        self.stereo = self.config.getboolean("bot", "stereo")

        if args.channel:
            self.channel = args.channel
        else:
            self.channel = self.config.get("server", "channel")

        self.is_proxied = self.config.getboolean("webinterface", "is_web_proxified")

        # Flags to indicate the bot is exiting (Ctrl-C, or !kill)
        self.exit = False
        self.nb_exit = 0

        # Related to ffmpeg thread
        self.thread: sp.Popen[bytes] | None = None
        # yt-dlp feeder process when playing in pipe mode (stdout -> ffmpeg stdin)
        self._pipe_proc: sp.Popen[bytes] | None = None
        self._stderr_queue: queue.Queue[str] = queue.Queue()
        self.read_pcm_size = 0
        self.pcm_buffer_size = 0
        self.last_ffmpeg_err = ""

        # Play/pause status
        self.is_pause = False
        self.pause_at_id = ""
        self.playhead = -1  # current position in a song.
        self.song_start_at = -1
        self.wait_for_ready = False  # flag for the loop are waiting for download to complete in the other thread

        #
        self.on_interrupting = False

        # Live stream auto-reconnect state (see _try_relaunch_live).
        # live_reconnect_blocked is set by interrupt() on any user playback
        # intent (skip/stop/pause) and cleared at every launch.
        self.live_reconnect_blocked = False
        self._live_reconnect_attempts = 0

        host = args.host or self.config.get("server", "host")

        port = args.port or self.config.getint("server", "port")

        password = args.password or self.config.get("server", "password")

        if args.channel:
            self.channel = args.channel
        else:
            self.channel = self.config.get("server", "channel")

        if args.certificate:
            certificate = args.certificate
        else:
            certificate = util.solve_filepath(self.config.get("server", "certificate"))

        # TLS verification of the Mumble server certificate. Default is "off"
        # (historic behavior), which logs a loud warning below; "on" validates
        # the chain and hostname against the system store plus tls_ca_bundle;
        # "pin" skips chain validation but requires the tls_pinned_fingerprint
        # SHA-256 match, which suits self-signed servers.
        tls_verify = self.config.get("server", "tls_verify", fallback="off").strip().lower()
        if tls_verify not in ("off", "on", "pin"):
            self.log.warning(
                "Unknown tls_verify value %r in [server], falling back to \"off\".",
                tls_verify,
            )
            tls_verify = "off"
        verify_mode = ssl.CERT_REQUIRED if tls_verify == "on" else ssl.CERT_NONE
        ca_bundle = self.config.get("server", "tls_ca_bundle", fallback="").strip()
        tls_cafile = util.solve_filepath(ca_bundle) if ca_bundle else None
        if tls_verify == "on" and ca_bundle and not tls_cafile:
            self.log.warning("tls_ca_bundle %r could not be resolved; using the system trust store only.", ca_bundle)
        tls_server_name = self.config.get("server", "tls_server_name", fallback="").strip() or None
        pinned_fingerprint = self.config.get("server", "tls_pinned_fingerprint", fallback="").strip() or None
        if tls_verify == "pin" and not pinned_fingerprint:
            self.log.warning(
                "tls_verify = pin but tls_pinned_fingerprint is empty; "
                "falling back to \"off\"."
            )
            tls_verify = "off"
            verify_mode = ssl.CERT_NONE
            pinned_fingerprint = None
        if tls_verify == "off":
            self.log.warning(
                "TLS certificate verification is DISABLED for the Mumble server "
                "connection (tls_verify = off). The connection is encrypted but "
                "NOT authenticated and is vulnerable to man-in-the-middle "
                "attacks. Set tls_verify = on (optionally with tls_ca_bundle / "
                "tls_server_name) or tls_verify = pin with tls_pinned_fingerprint "
                "in the [server] section of configuration.ini."
            )

        if args.tokens:
            tokens = args.tokens
        else:
            tokens = self.config.get("server", "tokens")
            tokens = tokens.split(",")

        if args.user:
            self.username = args.user
        else:
            self.username = self.config.get("bot", "username")

        if args.bandwidth:
            self.bandwidth = args.bandwidth
        else:
            self.bandwidth = self.config.getint("bot", "bandwidth")

        self.mumble = Mumble(
            host,
            user=self.username,
            port=port,
            password=password,
            tokens=tokens,
            stereo=self.stereo,
            debug=self.config.getboolean("debug", "mumble_connection"),
            certfile=certificate,
            verify_mode=verify_mode,
            server_hostname=tls_server_name,
            cafile=tls_cafile,
            pinned_fingerprint=pinned_fingerprint,
        )
        self.mumble.callbacks.set_callback(
            PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, self.message_received
        )
        self.mumble.callbacks.set_callback(
            PYMUMBLE_CLBK_PERMISSIONDENIED, self.permission_denied
        )
        self.mumble.callbacks.set_callback(
            PYMUMBLE_CLBK_PERMISSIONQUERY, self.permission_query_received
        )

        self.mumble.set_codec_profile("audio")
        self.mumble.start()  # start the mumble thread
        self.mumble.is_ready()  # wait for the connection

        if self.mumble.connected >= PYMUMBLE_CONN_STATE_FAILED:
            exit()

        self.set_comment()
        self.set_avatar()
        self.myself.unmute()  # by sure the user is not muted
        self.join_channel()
        self.mumble.set_bandwidth(self.bandwidth)
        self._store_audio_bitrate()
        self.check_channel_permissions()

        bots = self.config.get("bot", "when_nobody_in_channel_ignore", fallback="")
        self.bots = set(bots.split(","))
        self._user_in_channel = self.get_user_count_in_channel()

        # ====== Volume ======
        self.volume_helper = util.VolumeHelper()

        max_vol = self.config.getfloat("bot", "max_volume")
        if self.db.has_option("bot", "max_volume"):
            max_vol = self.db.getfloat("bot", "max_volume")
        _volume = self.config.getfloat("bot", "volume")
        if self.db.has_option("bot", "volume"):
            _volume = self.db.getfloat("bot", "volume")
        _volume = min(_volume, max_vol)
        self.volume_helper.set_volume(_volume)

        self.is_ducking = False
        self.on_ducking = False
        self.ducking_release = time.time()
        self.last_volume_cycle_time = time.time()

        self._ducking_volume = 0
        _ducking_volume = self.config.getfloat("bot", "ducking_volume")
        _ducking_volume = self.db.getfloat(
            "bot", "ducking_volume", fallback=_ducking_volume
        )
        self.volume_helper.set_ducking_volume(_ducking_volume)

        self.ducking_threshold = self.config.getfloat("bot", "ducking_threshold")
        self.ducking_threshold = self.db.getfloat(
            "bot", "ducking_threshold", fallback=self.ducking_threshold
        )

        if (
            (not self.db.has_option("bot", "ducking")
            and self.config.getboolean("bot", "ducking"))
            or self.config.getboolean("bot", "ducking")
        ):
            self.is_ducking = True
            self.mumble.callbacks.set_callback(
                PYMUMBLE_CLBK_SOUNDRECEIVED, self.ducking_sound_received
            )
            self.mumble.set_receive_sound(True)

        assert self.config.get("bot", "when_nobody_in_channel") in [
            "pause",
            "pause_resume",
            "stop",
            "nothing",
            "",
        ], "Unknown action for when_nobody_in_channel"

        if self.config.get("bot", "when_nobody_in_channel") in [
            "pause",
            "pause_resume",
            "stop",
        ]:
            def user_change_callback(user, action) -> None:
                threading.Thread(
                    target=self.users_changed, args=(user, action), daemon=True
                ).start()
            self.mumble.callbacks.set_callback(
                PYMUMBLE_CLBK_USERREMOVED, user_change_callback
            )
            self.mumble.callbacks.set_callback(
                PYMUMBLE_CLBK_USERUPDATED, user_change_callback
            )

        # Debug use
        self._loop_status = "Idle"
        self._display_rms = False
        self._max_rms = 0

        self.redirect_ffmpeg_log = self.config.getboolean(
            "debug", "redirect_ffmpeg_log"
        )

    # Set the CTRL+C shortcut
    def ctrl_caught(self, signal: int, frame: types.FrameType | None) -> None:
        self.log.info(
            f"\nSIGINT caught, quitting, {2 - self.nb_exit} more to kill"
        )

        if self.nb_exit > 1:
            self.log.info("Forced Quit")
            sys.exit(0)
        self.nb_exit += 1

        self.exit = True

    def get_version(self) -> str:
        if self.version != "git":
            return self.version
        else:
            return util.get_snapshot_version()

    def register_command(
        self,
        cmd: str,
        handle: Callable[..., None],
        no_partial_match: bool = False,
        access_outside_channel: bool = False,
        admin: bool = False,
    ) -> None:
        cmds = cmd.split(",")
        for command in cmds:
            command = command.strip()
            if command:
                self.cmd_handle[command] = {
                    "handle": handle,
                    "partial_match": not no_partial_match,
                    "access_outside_channel": access_outside_channel,
                    "admin": admin,
                }
                self.log.debug("bot: command added: " + command)

    def _store_audio_bitrate(self) -> None:
        """Store the effective Mumble audio bitrate in the config so URL items
        can pick a matching audio quality (see URLItem._select_audio_format).

        A manually configured audio_bitrate always wins; 0 (the default)
        means auto-detect from the connected server.
        """
        if self.config.getint("bot", "audio_bitrate", fallback=0) != 0:
            return
        encoder = getattr(self.mumble.sound_output, "encoder", None)
        bitrate = getattr(encoder, "bitrate", None) or self.mumble.bandwidth
        if bitrate:
            self.config.set("bot", "audio_bitrate", str(int(bitrate)))
            self.log.info("bot: audio bitrate detected: %d bit/s", int(bitrate))

    def set_comment(self) -> None:
        self.myself.comment(self.config.get("bot", "comment"))

    def set_avatar(self) -> None:
        avatar_path = self.config.get("bot", "avatar")

        if avatar_path:
            with open(avatar_path, "rb") as avatar_file:
                self.myself.texture(avatar_file.read())
        else:
            self.myself.texture(b"")

    def join_channel(self) -> None:
        if self.channel:
            # pymumble annotates find_by_* as returning dict, but channels are
            # Channel objects (a dict subclass) with move_in() at runtime
            if "/" in self.channel:
                self.mumble.channels.find_by_tree(self.channel.split("/")).move_in()  # ty: ignore[missing-attribute]
            else:
                self.mumble.channels.find_by_name(self.channel).move_in()  # ty: ignore[missing-attribute]

    # =======================
    #       Permissions
    # =======================

    def check_channel_permissions(self) -> None:
        """Check that the bot has the permissions it needs in its current channel.

        Logs a warning and sends a channel message for each missing permission.
        This is called once after joining the channel on startup.
        """
        channel = self.mumble.channels[self.myself["channel_id"]]
        if channel.permissions is None:
            self.log.warning(
                "bot: could not verify channel permissions — no PermissionQuery received for channel '%s'",
                channel.get("name", channel["channel_id"]),
            )
            return

        required = {
            MUMBLE_PERM_ENTER: "Enter",
            MUMBLE_PERM_SPEAK: "Speak",
            MUMBLE_PERM_TEXTMESSAGE: "TextMessage",
        }
        missing = [
            name for perm, name in required.items() if not channel.has_permission(perm)
        ]
        if missing:
            channel_name = channel.get("name", str(channel["channel_id"]))
            warning = (
                f"bot: missing permissions in channel '{channel_name}': "
                + ", ".join(missing)
                + " — the bot may not function correctly."
            )
            self.log.warning(warning)
            # Can't send message if we lack TextMessage permission.
            with contextlib.suppress(Exception):
                self.send_channel_msg(
                    f"⚠ Missing permissions in this channel: {', '.join(missing)}. "
                    "The bot may not function correctly."
                )
        else:
            self.log.info(
                "bot: permission check passed for channel '%s'",
                channel.get("name", channel["channel_id"]),
            )

    def permission_denied(self, message: Any) -> None:
        """Called by pymumble when the server denies a permission."""
        deny_type = self.mumble.denial_type(message.type)
        if deny_type == "Permission":
            channel_name = ""
            if (
                message.HasField("channel_id")
                and message.channel_id in self.mumble.channels
            ):
                channel_name = f" in channel '{self.mumble.channels[message.channel_id].get('name', message.channel_id)}'"
            self.log.warning(
                "bot: permission denied%s — the bot lacks a required ACL permission.",
                channel_name,
            )
        else:
            self.log.warning(
                "bot: action denied by server (reason: %s): %s",
                deny_type,
                message.reason,
            )

    @property
    def myself(self) -> Any:
        """The bot's own user object; only available once connected."""
        myself = self.mumble.users.myself
        if myself is None:
            raise RuntimeError("bot is not connected to a mumble server")
        return myself

    def permission_query_received(self, channel: Any, permissions: int) -> None:
        """Called by pymumble when the server sends updated permissions for a channel."""
        if self.mumble.users.myself is None:  # we don't know yet
            return
        own_channel_id = self.mumble.users.myself.get("channel_id")
        if own_channel_id is not None and channel["channel_id"] == own_channel_id:
            # Permissions for our current channel were updated — re-check.
            self.check_channel_permissions()

    # =======================
    #         Message
    # =======================

    # All text send to the chat is analysed by this function
    def message_received(self, text: Any) -> None:
        raw_message = text.message.strip()
        message = re.sub(r"<.*?>", "", raw_message)
        if text.actor == 0:
            # Some server will send a welcome message to the bot once connected.
            # It doesn't have a valid "actor". Simply ignore it here.
            return

        identity = self.identity_from_text(text)
        # Keep the historical display-name behavior for chat/playlist metadata,
        # but never use this transformed name for authorization.
        user = identity.name
        if self.config.getboolean("commands", "split_username_at_space"):
            user = user.split()[0] if user.split() else user

        command_symbols = self.config.get("commands", "command_symbol")
        if match := re.match(
            rf"^[{re.escape(command_symbols)}](?P<command>\S+)(?:\s(?P<argument>.*))?",
            message,
        ):
            command = match.group("command").lower()
            argument = match.group("argument") or ""

            if not command:
                return

            # Arguments can contain passwords, channel tokens, and private URLs.
            # Keep them out of INFO logs; command handlers log non-sensitive
            # operational details themselves where needed.
            self.log.info(f'bot: received command "{command}" from {user}')

            # Anti stupid guy function
            if (
                not self.is_admin(user, identity)
                and not self.config.getboolean("bot", "allow_private_message")
                and text.session
            ):
                self.mumble.users[text.actor].send_text_message(tr("pm_not_allowed"))
                return

            if self.is_user_banned(identity):
                self.mumble.users[text.actor].send_text_message(tr("user_ban"))
                return

            if argument:
                input_url = util.get_url_from_input(argument)
                if input_url:
                    try:
                        check_url(input_url, self.config, getattr(self, "db", None))
                    except URLPolicyError as error:
                        message = (
                            tr("url_ban", url=escape(input_url))
                            if error.reason == "banned"
                            else tr("bad_url")
                        )
                        self.mumble.users[text.actor].send_text_message(message)
                        return

            command_exc = ""
            try:
                if command in self.cmd_handle:
                    command_exc = command
                else:
                    # try partial match
                    cmds = self.cmd_handle.keys()
                    matches = []
                    for cmd in cmds:
                        if (
                            cmd.startswith(command)
                            and self.cmd_handle[cmd]["partial_match"]
                        ):
                            matches.append(cmd)

                    if len(matches) == 1:
                        self.log.info(
                            f"bot: {command:s} matches {matches[0]:s}"
                        )
                        command_exc = matches[0]

                    elif len(matches) > 1:
                        self.mumble.users[text.actor].send_text_message(
                            tr("which_command", commands="<br>".join(matches))
                        )
                        return
                    else:
                        self.mumble.users[text.actor].send_text_message(
                            tr("bad_command", command=escape(command))
                        )
                        return

                if self.cmd_handle[command_exc]["admin"] and not self.is_admin(user, identity):
                    self.mumble.users[text.actor].send_text_message(tr("not_admin"))
                    return

                if (
                    not self.cmd_handle[command_exc]["access_outside_channel"]
                    and not self.is_admin(user, identity)
                    and not self.config.getboolean("bot", "allow_other_channel_message")
                    and self.mumble.users[text.actor]["channel_id"]
                    != self.myself["channel_id"]
                ):
                    self.mumble.users[text.actor].send_text_message(
                        tr("not_in_my_channel")
                    )
                    return

                self.cmd_handle[command_exc]["handle"](
                    self, user, text, command_exc, argument
                )
            except PlaylistFullError as error:
                self.send_msg(tr("playlist_full", max=error.limit), text)
            except Exception:
                error_traceback = traceback.format_exc()
                error = error_traceback.rstrip().split("\n")[-1]
                self.log.error(
                    f"bot: command {command_exc} failed with error: {error_traceback}\n"
                )
                self.send_msg(
                    tr(
                        "error_executing_command",
                        command=command_exc,
                        error=escape(str(error)),
                    ),
                    text,
                )

    def send_msg(self, msg: str, text: Any) -> None:
        msg = msg.encode("utf-8", "ignore").decode("utf-8")
        # text if the object message, contain information if direct message or channel message
        self.mumble.users[text.actor].send_text_message(msg)

    def send_channel_msg(self, msg: str) -> None:
        msg = msg.encode("utf-8", "ignore").decode("utf-8")
        own_channel = self.mumble.channels[self.myself["channel_id"]]
        own_channel.send_text_message(msg)

    def identity_from_text(self, text: Any) -> UserIdentity:
        """Return the stable identity of the actor of a Mumble message."""
        actor = getattr(text, "actor", None)
        users = getattr(self.mumble, "users", {})
        user = None
        with contextlib.suppress(AttributeError, TypeError, KeyError):
            user = users.get(actor)
        if user is None:
            try:
                user = users[actor]
            except (AttributeError, TypeError, KeyError):
                user = None
        return UserIdentity.from_mumble(user, actor if isinstance(actor, int) else None)

    def _connected_identities(self) -> list[UserIdentity]:
        users = getattr(self.mumble, "users", {})
        try:
            values = users.values()
            return [UserIdentity.from_mumble(user) for user in values]
        except (AttributeError, TypeError):
            return []

    def identity_from_name(self, name: str) -> UserIdentity | None:
        """Resolve a ban/admin target without accepting an ambiguous name."""
        parsed = UserIdentity.from_key(name)
        if parsed.key:
            return parsed
        matches = [
            identity
            for identity in self._connected_identities()
            if identity.key and identity.name.casefold() == name.strip().casefold()
        ]
        unique = {identity.key: identity for identity in matches}
        return next(iter(unique.values())) if len(unique) == 1 else None

    def _legacy_admin_matches(self, entry: str, identity: UserIdentity) -> bool:
        """Honor only an existing explicit mapping for a legacy admin name.

        A display name is not proof of identity.  Automatically creating a new
        mapping here would let a registered user claim an unused administrator
        name, so first-time legacy entries fail closed until the administrator
        configures a stable id:/cert: entry or supplies an explicit mapping.
        """
        if not identity.key or not (identity.registered or identity.certificate_hash):
            return False
        try:
            mapped = self.db.get("admin_identity", entry, fallback="")
        except (AttributeError, TypeError, KeyError):
            return False
        if not isinstance(mapped, str) or not mapped:
            return False
        # An existing mapping remains authoritative across display-name changes.
        return mapped == identity.key

    def is_admin(self, user: str, identity: Any = None) -> bool:
        """Check authorization using stable identity, never a bare display name."""
        if identity is None:
            candidate = UserIdentity.coerce(user)
        elif isinstance(identity, UserIdentity):
            candidate = identity
        elif hasattr(identity, "actor"):
            candidate = self.identity_from_text(identity)
        else:
            candidate = UserIdentity.coerce(identity)
        if candidate is None:
            return False

        entries = self.config.get("bot", "admin", fallback="").rstrip().split(";")
        for raw_entry in entries:
            entry = raw_entry.strip()
            if not entry:
                continue
            if entry.startswith(("id:", "cert:", "config:")):
                if candidate.key and entry == candidate.key:
                    return True
            elif self._legacy_admin_matches(entry, candidate):
                return True
        return False

    def is_user_banned(self, identity: UserIdentity) -> bool:
        """Check stable bans, migrating a matching legacy name ban when possible."""
        try:
            rows = self.db.items("user_ban")
        except (AttributeError, TypeError, KeyError):
            return False
        if not isinstance(rows, (list, tuple)):
            return False
        for row in rows:
            if not isinstance(row, (list, tuple)):
                continue
            entry = row[0].strip() if isinstance(row[0], str) else ""
            if not entry:
                continue
            if entry.startswith(("id:", "cert:")):
                if identity.key and entry == identity.key:
                    return True
                continue
            # Legacy rows are case-insensitive for compatibility.  Once the
            # user is seen, replace the mutable name with their stable key so a
            # later rename cannot evade the ban.
            if identity.name and entry.casefold() == identity.name.casefold():
                if identity.key:
                    self.db.remove_option("user_ban", entry)
                    self.db.set("user_ban", identity.key, None)
                return True
        return False

    # =======================
    #   Other Mumble Events
    # =======================

    def get_user_count_in_channel(self) -> int:
        # Get the channel, based on the channel id
        own_channel = self.mumble.channels[self.myself["channel_id"]]

        # Build set of unique usernames
        users = {user.get_property("name") for user in own_channel.get_users()}

        # Exclude all bots from the set of usernames
        users = users.difference(self.bots)

        # Return the number of elements in the set, as the final user count
        return len(users)

    def users_changed(self, user: Any, message: Any) -> None:
        # only check if there is one more user currently in the channel
        # else when the music is paused and somebody joins, music would start playing again
        user_count = self.get_user_count_in_channel()

        if user_count > self._user_in_channel and user_count == 2:
            if self.config.get("bot", "when_nobody_in_channel") == "pause_resume":
                self.resume()
            elif (
                self.config.get("bot", "when_nobody_in_channel") == "pause"
                and self.is_pause
            ):
                self.send_channel_msg(tr("auto_paused"))
        elif user_count == 1 and len(self.playlist) != 0:
            # if the bot is the only user left in the channel and the playlist isn't empty
            if self.config.get("bot", "when_nobody_in_channel") == "stop":
                self.log.info("bot: No user in my channel. Stop music now.")
                self.clear()
            else:
                self.log.info("bot: No user in my channel. Pause music now.")
                self.pause()

        self._user_in_channel = user_count

    # =======================
    #   Launch and Download
    # =======================

    def launch_music(
        self, music_wrapper: CachedItemWrapper, start_from: float = 0, announce: bool = True
    ) -> None:
        if not music_wrapper.is_ready():
            # The item's state changed concurrently (e.g. a background
            # validation re-detected that a live broadcast has ended):
            # nothing to play. The main loop will move on.
            self.log.warning(
                "bot: item not ready at launch, skipping: %s",
                music_wrapper.format_debug_string(),
            )
            return

        # Authoritative last check before ffmpeg/yt-dlp receives any remote
        # URL.  This covers restored items, radio, and secondary stream URLs.
        item = music_wrapper.item()
        candidates = [getattr(item, "url", "")]
        if isinstance(item, URLItem):
            candidates.append(item.stream_url)
        for candidate in candidates:
            if not isinstance(candidate, str) or not candidate:
                continue
            try:
                check_url(candidate, self.config, getattr(self, "db", None))
            except URLPolicyError as error:
                message = (
                    tr("url_ban", url=escape(candidate))
                    if error.reason == "banned"
                    else tr("bad_url")
                )
                self.send_channel_msg(message)
                self.playlist.remove_by_id(music_wrapper.id)
                self.cache.free_and_delete(music_wrapper.id)
                return

        self.live_reconnect_blocked = False
        self._pipe_proc = None

        uri = music_wrapper.uri()

        self.log.info("bot: play music " + music_wrapper.format_debug_string())

        if announce and self.config.getboolean("bot", "announce_current_music"):
            self.send_channel_msg(music_wrapper.format_current_playing())

        if self.config.getboolean("debug", "ffmpeg"):
            ffmpeg_debug = "debug"
        else:
            ffmpeg_debug = "warning"

        channels = 2 if self.stereo else 1
        self.pcm_buffer_size = 960 * channels

        source = None
        options = {}
        item = music_wrapper.item()
        stream_item = item if isinstance(item, URLItem) and item.prefers_stream() else None
        if item.type in ("file", "url") and stream_item is None:
            if item.type == "file":
                store, name = LocalFiles(self.music_folder), item.path
            else:
                store, name = cache_location(self.cache.tmp_folder, item.path)
            source = store.open(name)
            input_path, options = subprocess_input(source)
            uri = input_path or uri
        if stream_item is not None and stream_item.is_live:
            # Live broadcast: seeking is meaningless, always start at the
            # live edge.
            start_from = 0

        if stream_item is not None and stream_item.pipe_mode:
            # Fallback streaming: yt-dlp fetches the media (handling
            # source-specific behavior such as YouTube PO tokens) and writes
            # it to stdout; ffmpeg reads it from a pipe.
            self._launch_pipe_music(stream_item, start_from, channels, ffmpeg_debug)
            return

        command = ["ffmpeg", "-v", ffmpeg_debug, "-nostdin"]
        if stream_item is not None and stream_item.stream_headers:
            # Pass through the HTTP headers yt-dlp resolved (e.g. User-Agent).
            command += [
                "-headers",
                "".join(f"{k}: {v}\r\n" for k, v in stream_item.stream_headers.items()),
            ]
        if stream_item is not None:
            # Remote URL input: use input seeking (-ss before -i). Output
            # seeking would decode from the start (measured: 150s+ for a
            # 300s seek on a progressive URL, vs 0.5s with input seeking).
            # No -ss for live broadcasts (start_from is 0): seeking an HLS
            # live playlist only produces warnings.
            #
            # NOTE (project rule): handing raw media URLs to ffmpeg bypasses
            # yt-dlp's handling of source-specific behavior (YouTube PO
            # tokens, JS challenges, client rotation). YouTube changes this
            # constantly and we deliberately do not track it here — if this
            # path breaks for YouTube, prefer updating yt-dlp or the
            # pipe-mode fallback (URLItem.pipe_mode) over YouTube-specific
            # workarounds in this file.
            if start_from > 0:
                command += ["-ss", f"{start_from:f}"]
            # Do not let a remote playlist redirect ffmpeg to local files or
            # other non-network protocols.  IP egress filtering still belongs
            # at the deployment proxy when the opt-in policy is not enough.
            command += ["-protocol_whitelist", "http,https,tcp,tls,crypto"]
            command += ["-i", uri]
        else:
            command += ["-i", uri, "-ss", f"{start_from:f}"]
        command += [
            "-ac",
            str(channels),
            "-f",
            "s16le",
            "-ar",
            "48000",
            "-",
        ]
        self.log.debug("bot: execute ffmpeg command: " + " ".join(command))

        self._stderr_queue = queue.Queue()
        try:
            # cast: the **options unpacking prevents ty from resolving Popen's
            # overloads (it infers Popen[str]); stdout is binary at runtime
            self.thread = cast(sp.Popen[bytes], sp.Popen(
                command,
                stdout=sp.PIPE,
                stderr=sp.PIPE if self.redirect_ffmpeg_log else None,
                bufsize=self.pcm_buffer_size,
                **options,
            ))
        except BaseException:
            if source:
                source.close()
            raise
        if source:
            # Retain the Windows no-delete-sharing handle for the whole playback.
            def release_input(proc, stream):
                try:
                    proc.wait()
                finally:
                    stream.close()

            threading.Thread(
                target=release_input, args=(self.thread, source), daemon=True
            ).start()
        if self.redirect_ffmpeg_log:
            th = threading.Thread(
                target=self._drain_stderr, args=(self.thread,), daemon=True
            )
            th.start()

    def _launch_pipe_music(self, item: URLItem, start_from: float, channels: int,
                           ffmpeg_debug: str) -> None:
        """Launch playback in yt-dlp pipe mode (fallback for direct-URL
        streaming): yt-dlp fetches the media — handling source-specific
        behavior such as YouTube PO tokens and JS challenges itself — and
        writes it to stdout; ffmpeg reads it from a pipe.

        A pipe cannot seek, so a VOD resume from the playhead decodes from
        the start and discards up to the playhead (output -ss). The cost is
        downloading the first start_from seconds through yt-dlp — acceptable
        for a fallback; late resumes normally resume from the hybrid cache
        file instead (see _try_relaunch_stream). Live broadcasts always
        start at the live edge (start_from is 0).
        """
        ydl_cmd = [sys.executable, "-m", "yt_dlp", "-o", "-",
                   "--no-playlist", "--no-progress"]
        if item.audio_format_id:
            # Bitrate-matched format chosen at validation time.
            ydl_cmd += ["-f", item.audio_format_id]
        cookie = self.config.get("youtube_dl", "cookie_file", fallback="")
        if cookie:
            ydl_cmd += ["--cookies", cookie]
        user_agent = self.config.get("youtube_dl", "user_agent", fallback="")
        if user_agent:
            ydl_cmd += ["--user-agent", user_agent]
        ydl_cmd.append(item.url)

        self.log.info("bot: launching yt-dlp pipe for %s", item.format_debug_string())
        self._pipe_proc = sp.Popen(
            ydl_cmd, stdout=sp.PIPE, stderr=sp.PIPE, bufsize=0,
        )
        threading.Thread(
            target=self._drain_pipe_stderr, args=(self._pipe_proc,), daemon=True
        ).start()

        # ffmpeg reads the media from yt-dlp's stdout (pipe:0). No -nostdin:
        # stdin is the media pipe here, not a command channel.
        command = ["ffmpeg", "-v", ffmpeg_debug, "-i", "pipe:0"]
        if not item.is_live and start_from > 0:
            # Output seeking on a pipe: decode from the start and discard up
            # to the playhead (verified working; --download-sections on the
            # yt-dlp side fails for m4a because its muxer needs seekable
            # output).
            command += ["-ss", f"{start_from:f}"]
        command += ["-ac", str(channels), "-f", "s16le", "-ar", "48000", "-"]
        self.log.debug("bot: execute ffmpeg command: " + " ".join(command))
        self._stderr_queue = queue.Queue()
        self.thread = sp.Popen(
            command,
            stdin=self._pipe_proc.stdout,
            stdout=sp.PIPE,
            stderr=sp.PIPE if self.redirect_ffmpeg_log else None,
            bufsize=self.pcm_buffer_size,
        )
        if self.redirect_ffmpeg_log:
            th = threading.Thread(
                target=self._drain_stderr, args=(self.thread,), daemon=True
            )
            th.start()

    def _drain_pipe_stderr(self, proc: sp.Popen) -> None:
        """Log yt-dlp's stderr (pipe mode) at debug level."""
        if proc.stderr is not None:
            for line in proc.stderr:
                self.log.debug("yt-dlp: " + line.decode(errors="replace").rstrip())

    def _kill_playback(self) -> None:
        """Kill the current ffmpeg process and any yt-dlp pipe feeder."""
        if self._pipe_proc is not None:
            with contextlib.suppress(Exception):
                self._pipe_proc.kill()
            self._pipe_proc = None
        if self.thread is not None:
            with contextlib.suppress(Exception):
                self.thread.kill()
            self.thread = None

    def _drain_stderr(self, proc: sp.Popen) -> None:
        if proc.stderr is not None:
            for line in proc.stderr:
                self._stderr_queue.put(line.decode(errors="replace"))

    def _current_stream_item(self) -> CachedItemWrapper | None:
        """Current playlist item if it is a stream item eligible for reconnect.

        Never calls playlist.current_item() while nothing has started
        (current_index == -1): OneshotPlaylist.current_item() sets
        current_index to 0 as a side effect, and the main loop's next() then
        deletes the freshly added item in one-shot mode (one-shot semantics:
        next() removes the "finished" current item) and frees it from the
        cache, crashing the command thread with ItemNotCachedError.
        """
        if self.wait_for_ready or self.live_reconnect_blocked:
            return None
        if not (0 <= self.playlist.current_index < len(self.playlist)):
            return None
        current = self.playlist.current_item()
        if current is not None and self._is_stream_item(current):
            return current
        return None

    @staticmethod
    def _is_stream_item(music_wrapper: CachedItemWrapper) -> bool:
        try:
            item = music_wrapper.item()
        except ItemNotCachedError:
            return False
        return isinstance(item, URLItem) and (item.is_live or item.stream_vod or item.pipe_mode)

    def _try_relaunch_stream(self, music_wrapper: CachedItemWrapper) -> bool:
        """Try to keep playing a streamed item whose ffmpeg process died.

        Re-resolves the stream URL (stream URLs expire, e.g. YouTube's after
        ~6 hours) and relaunches ffmpeg on the same item: live broadcasts
        rejoin at the live edge, VOD streams resume from the current
        playhead (from the local file if the hybrid cache download finished).
        Returns True if the stream was relaunched. On permanent failure
        (broadcast ended, unreachable, or too many consecutive quick
        failures) the item is removed from the playlist and library, the user
        is notified, and False is returned. Returns False without side
        effects when a VOD stream simply played to its end (natural track
        end), so the normal next-song logic takes over.
        """
        item = music_wrapper.item()
        if not isinstance(item, URLItem):
            return False

        if not item.is_live and item.duration and self.playhead >= item.duration - 2:
            # Played to the end of the media: natural track end, not a failure.
            return False

        # If audio actually played since the last launch, the failure is
        # likely an expired URL rather than a broken stream: reset the counter.
        channels = 2 if self.stereo else 1
        reset_bytes = LIVE_RECONNECT_RESET_SECONDS * 48000 * channels * 2
        if self.read_pcm_size >= reset_bytes:
            self._live_reconnect_attempts = 0
        self._live_reconnect_attempts += 1
        if self._live_reconnect_attempts > LIVE_MAX_CONSECUTIVE_RECONNECTS:
            self.log.error(
                "bot: stream %s failed %d times in a row, giving up",
                item.format_debug_string(),
                self._live_reconnect_attempts,
            )
            self.send_channel_msg(tr(
                "live_ended" if item.is_live else "unable_play",
                item=escape(item.format_title()),
            ))
            self.playlist.remove_by_id(music_wrapper.id)
            self.cache.free_and_delete(music_wrapper.id)
            self._live_reconnect_attempts = 0
            return False

        if (self._live_reconnect_attempts >= STREAM_PIPE_FALLBACK_ATTEMPTS
                and not item.pipe_mode):
            # Direct-URL streaming keeps failing (e.g. YouTube now 403s the
            # raw URLs): hand the media fetch to yt-dlp via pipe mode, which
            # handles source-specific behavior itself (project rule).
            self.log.info("bot: direct stream failed %d times, switching to "
                          "yt-dlp pipe mode: %s",
                          self._live_reconnect_attempts, item.format_debug_string())
            item.pipe_mode = True
            item.stream_vod = False
            item.stream_url = ""
            item.stream_headers = {}

        if item.pipe_mode:
            # Pipe mode: yt-dlp fetches the media at launch, nothing to
            # re-resolve. VOD resumes from the playhead via output -ss
            # discard; live restarts at the live edge.
            start_from = 0.0 if item.is_live else self.playhead
            refresh = None
        elif item.is_live:
            start_from = 0.0
            refresh = item.refresh_live_stream
        elif os.path.exists(item.path):
            # Hybrid cache download finished: resume from the local file,
            # no re-resolution needed.
            start_from = self.playhead
            refresh = None
        else:
            start_from = self.playhead
            refresh = item.refresh_stream_url

        if refresh is not None:
            try:
                refresh()
            except PreparationFailedError as e:
                self.log.info("bot: stream ended: %s", item.format_debug_string())
                if e.msg:
                    self.send_channel_msg(e.msg)
                self.playlist.remove_by_id(music_wrapper.id)
                self.cache.free_and_delete(music_wrapper.id)
                self._live_reconnect_attempts = 0
                return False

        # The user may have skipped/stopped while we were re-resolving:
        # do not override their intent.
        if (
            self.live_reconnect_blocked
            or self.wait_for_ready
            or self.playlist.current_item() is not music_wrapper
        ):
            return False

        self.log.info("bot: relaunching stream %s", item.format_debug_string())
        self.read_pcm_size = 0
        self.song_start_at = -1
        self.playhead = start_from
        self.last_ffmpeg_err = ""
        # Do not re-announce "Playing ..." on reconnects: same track.
        self.launch_music(music_wrapper, start_from, announce=False)
        return True

    def async_download_next(self) -> None:
        # Function start if the next music isn't ready
        # Do nothing in case the next music is already downloaded
        self.log.debug("bot: Async download next asked ")
        while next_item := self.playlist.next_item():
            # usually, all validation will be done when adding to the list.
            # however, for performance consideration, youtube playlist won't be validate when added.
            # the validation has to be done here.
            try:
                if not next_item.is_ready():
                    self.async_download(next_item)

                break
            except ValidationFailedError as e:
                if e.msg:
                    self.send_channel_msg(e.msg)
                self.playlist.remove_by_id(next_item.id)
                self.cache.free_and_delete(next_item.id)

    def async_download(self, item: CachedItemWrapper) -> threading.Thread:
        th = threading.Thread(
            target=self._download, name="Prepare-" + item.id[:7], args=(item,)
        )
        self.log.info(
            f"bot: start preparing item in thread: {item.format_debug_string()}"
        )
        th.daemon = True
        th.start()
        return th

    def start_download(self, item: CachedItemWrapper) -> None:
        if not item.is_ready():
            self.log.info("bot: current music isn't ready, start downloading.")
            self.async_download(item)
            self.send_channel_msg(tr("download_in_progress", item=escape(item.format_title())))

    def _download(self, item: CachedItemWrapper) -> bool:
        ver = item.version
        try:
            item.validate()
            if item.is_ready():
                return True
        except ValidationFailedError as e:
            if e.msg:
                self.send_channel_msg(e.msg)
            self.playlist.remove_by_id(item.id)
            self.cache.free_and_delete(item.id)
            return False

        try:
            item.prepare()
            if item.version > ver:
                self.playlist.version += 1
            return True
        except PreparationFailedError as e:
            if e.msg:
                self.send_channel_msg(e.msg)
            return False

    # =======================
    #          Loop
    # =======================

    # Main loop of the Bot
    def loop(self) -> None:
        while not self.exit and self.mumble.is_alive():
            while (
                self.thread
                and self.mumble.sound_output.get_buffer_size() > 0.5
                and not self.exit
            ):
                # If the buffer isn't empty, I cannot send new music part, so I wait
                self._loop_status = (
                    f"Wait for buffer {self.mumble.sound_output.get_buffer_size():.3f}"
                )
                time.sleep(0.01)

            raw_music = None
            if self.thread:
                # I get raw from ffmpeg thread
                # move playhead forward
                self._loop_status = "Reading raw"
                if self.song_start_at == -1:
                    self.song_start_at = time.time() - self.playhead
                self.playhead = time.time() - self.song_start_at

                stdout = self.thread.stdout
                raw_music = (
                    stdout.read(self.pcm_buffer_size) if stdout is not None else b""
                )
                self.read_pcm_size += len(raw_music)

                if self.redirect_ffmpeg_log:
                    try:
                        self.last_ffmpeg_err = self._stderr_queue.get_nowait()
                        self.log.debug("ffmpeg: " + self.last_ffmpeg_err.strip("\n"))
                    except queue.Empty:
                        pass

                if raw_music:
                    # Adjust the volume and send it to mumble
                    self.volume_cycle()

                    if (
                        not self.on_interrupting
                        and len(raw_music) == self.pcm_buffer_size
                    ):
                        self.mumble.sound_output.add_sound(
                            audioop.mul(raw_music, 2, self.volume_helper.real_volume)
                        )
                    elif self.read_pcm_size == 0:
                        self.mumble.sound_output.add_sound(
                            audioop.mul(
                                self._fadeout(raw_music, self.stereo, fadein=True),
                                2,
                                self.volume_helper.real_volume,
                            )
                        )
                    elif self.on_interrupting or len(raw_music) < self.pcm_buffer_size:
                        self.mumble.sound_output.add_sound(
                            audioop.mul(
                                self._fadeout(raw_music, self.stereo, fadein=False),
                                2,
                                self.volume_helper.real_volume,
                            )
                        )
                        self._kill_playback()
                        time.sleep(0.1)
                        self.on_interrupting = False
                else:
                    time.sleep(0.1)
            else:
                time.sleep(0.1)

            if not self.is_pause and not raw_music:
                # ffmpeg is gone (or was never started): release it and any
                # yt-dlp pipe feeder before deciding what to do next.
                self._kill_playback()
                # bot is not paused, but ffmpeg thread has gone.
                # indicate that last song has finished, or the bot just resumed from pause, or something is wrong.
                stream_attempted = False
                current = self._current_stream_item()
                if current is not None:
                    # A streamed item's ffmpeg died (broadcast ended, stream
                    # URL expired, network hiccup): try to re-resolve the
                    # stream and keep playing the same item.
                    stream_attempted = True
                    if self._try_relaunch_stream(current):
                        continue
                    # Permanent failure or natural track end: clear stale
                    # error state and fall through to the normal next-song
                    # logic (the item was already removed and the user
                    # notified on permanent failure).
                    self.last_ffmpeg_err = ""

                if (
                    not stream_attempted
                    and self.read_pcm_size < self.pcm_buffer_size
                    and self.playlist.current_index != -1
                    and self.last_ffmpeg_err
                ):
                    current = self.playlist.current_item()
                    if current is not None:
                        self.log.error(
                            "bot: cannot play music %s", current.format_debug_string()
                        )
                        self.log.error(
                            "bot: with ffmpeg error: %s", self.last_ffmpeg_err
                        )
                        self.last_ffmpeg_err = ""

                        self.send_channel_msg(
                            tr("unable_play", item=escape(current.format_title()))
                        )
                        self.playlist.remove_by_id(current.id)
                        self.cache.free_and_delete(current.id)

                # move to the next song.
                if (
                    not self.wait_for_ready
                ):  # if wait_for_ready flag is not true, move to the next song.
                    if self.playlist.next():
                        current = self.playlist.current_item()
                        if current is not None:
                            self.log.debug(
                                f"bot: next into the song: {current.format_debug_string()}"
                            )
                            try:
                                self.start_download(current)
                                self.wait_for_ready = True

                                self.song_start_at = -1
                                self.playhead = 0

                            except ValidationFailedError as e:
                                if e.msg:
                                    self.send_channel_msg(e.msg)
                                self.playlist.remove_by_id(current.id)
                                self.cache.free_and_delete(current.id)
                    else:
                        self._loop_status = "Empty queue"
                else:
                    # if wait_for_ready flag is true, means the pointer is already
                    # pointing to target song. start playing
                    current = self.playlist.current_item()
                    if current:
                        if current.is_ready():
                            self.wait_for_ready = False
                            self.read_pcm_size = 0

                            try:
                                self.launch_music(current, self.playhead)
                            except OSError, UnsafePath:
                                self.log.exception("bot: unable to open media safely")
                                self.send_channel_msg(
                                    tr("unable_play", item=escape(current.format_title()))
                                )
                                self.playlist.remove_by_id(current.id)
                                continue
                            self.last_volume_cycle_time = time.time()
                            self.async_download_next()
                        elif current.is_failed():
                            self.playlist.remove_by_id(current.id)
                            self.wait_for_ready = False
                        else:
                            self._loop_status = "Wait for the next item to be ready"
                    else:
                        self.wait_for_ready = False

        while self.mumble.sound_output.get_buffer_size() > 0 and self.mumble.is_alive():
            # Empty the buffer before exit
            time.sleep(0.01)
        time.sleep(0.5)

        if self.exit:
            self._loop_status = "exited"
            if self.config.getboolean("bot", "save_playlist") and self.config.get(
                "bot", "save_music_library"
            ):
                self.log.info("bot: save playlist into database")
                self.playlist.save()

    def volume_cycle(self) -> None:
        delta = time.time() - self.last_volume_cycle_time

        if self.on_ducking and self.ducking_release < time.time():
            self.on_ducking = False
            self._max_rms = 0

        if delta > 0.001:
            if self.is_ducking and self.on_ducking:
                self.volume_helper.real_volume = (
                    self.volume_helper.real_volume
                    - self.volume_helper.ducking_volume_set
                ) * math.exp(-delta / 0.2) + self.volume_helper.ducking_volume_set
            else:
                self.volume_helper.real_volume = self.volume_helper.volume_set - (
                    self.volume_helper.volume_set - self.volume_helper.real_volume
                ) * math.exp(-delta / 0.5)

            self.last_volume_cycle_time = time.time()

    def ducking_sound_received(self, user: Any, sound: Any) -> None:
        rms = audioop.rms(sound.pcm, 2)
        self._max_rms = max(rms, self._max_rms)
        if self._display_rms:
            if rms < self.ducking_threshold:
                print(
                    f"{rms:6d}/{self._max_rms:6d}  " + "-" * int(rms / 200), end="\r"
                )
            else:
                print(
                    f"{rms:6d}/{self._max_rms:6d}  "
                    + "-" * int(self.ducking_threshold / 200)
                    + "+" * int((rms - self.ducking_threshold) / 200),
                    end="\r",
                )

        if rms > self.ducking_threshold:
            if self.on_ducking is False:
                self.log.debug("bot: ducking triggered")
                self.on_ducking = True
            self.ducking_release = time.time() + 1  # ducking release after 1s

    def _fadeout(
        self, _pcm_data: bytes, stereo: bool = False, fadein: bool = False
    ) -> bytes:
        pcm_data = bytearray(_pcm_data)
        if stereo:
            if not fadein:
                mask = [math.exp(-x / 60) for x in range(0, int(len(pcm_data) / 4))]
            else:
                mask = [
                    math.exp(-x / 60)
                    for x in reversed(range(0, int(len(pcm_data) / 4)))
                ]

            for i in range(int(len(pcm_data) / 4)):
                pcm_data[4 * i : 4 * i + 2] = struct.pack(
                    "<h",
                    round(
                        struct.unpack("<h", pcm_data[4 * i : 4 * i + 2])[0] * mask[i]
                    ),
                )
                pcm_data[4 * i + 2 : 4 * i + 4] = struct.pack(
                    "<h",
                    round(
                        struct.unpack("<h", pcm_data[4 * i + 2 : 4 * i + 4])[0]
                        * mask[i]
                    ),
                )
        else:
            if not fadein:
                mask = [math.exp(-x / 60) for x in range(0, int(len(pcm_data) / 2))]
            else:
                mask = [
                    math.exp(-x / 60)
                    for x in reversed(range(0, int(len(pcm_data) / 2)))
                ]

            for i in range(int(len(pcm_data) / 2)):
                pcm_data[2 * i : 2 * i + 2] = struct.pack(
                    "<h",
                    round(
                        struct.unpack("<h", pcm_data[2 * i : 2 * i + 2])[0] * mask[i]
                    ),
                )

        return bytes(pcm_data) + bytes(len(pcm_data))

    # =======================
    #      Play Control
    # =======================

    def play(self, index: int = -1, start_at: float = 0) -> None:
        if not self.is_pause:
            self.interrupt()

        if index != -1:
            self.playlist.point_to(index)

        current = self.playlist.current_item()

        if current is not None:
            self.start_download(current)
        self.is_pause = False
        self.wait_for_ready = True
        self.song_start_at = -1
        self.playhead = start_at

    def clear(self) -> None:
        # Kill the ffmpeg thread and empty the playlist
        self.interrupt()
        self.playlist.clear()
        self.wait_for_ready = False
        self.log.info("bot: music stopped. playlist trashed.")

    def stop(self) -> None:
        self.interrupt()
        self.is_pause = True
        if len(self.playlist) > 0:
            self.wait_for_ready = True
        else:
            self.wait_for_ready = False
        self.log.info("bot: music stopped.")

    def interrupt(self) -> None:
        # Any user playback intent (skip/stop/pause) blocks live auto-reconnect
        # until the next launch.
        self.live_reconnect_blocked = True
        # Kill the ffmpeg thread
        if self.thread:
            self.on_interrupting = True

            time.sleep(0.1)
            self.song_start_at = -1
            self.read_pcm_size = 0

    def pause(self) -> None:
        # Kill the ffmpeg thread
        self.interrupt()
        self.is_pause = True
        self.song_start_at = -1
        if len(self.playlist) > 0:
            current = self.playlist.current_item()
            if current is not None:
                self.pause_at_id = current.id
            self.log.info(f"bot: music paused at {self.playhead:.2f} seconds.")

    def resume(self) -> None:
        self.is_pause = False
        if self.playlist.current_index == -1:
            self.playlist.next()
            self.playhead = 0
            return

        music_wrapper = self.playlist.current_item()

        if (
            not music_wrapper
            or music_wrapper.id != self.pause_at_id
            or not music_wrapper.is_ready()
        ):
            self.playhead = 0
            return

        self.wait_for_ready = True
        self.pause_at_id = ""

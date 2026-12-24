import contextlib
import hashlib
import logging
import platform
import select
import socket
import ssl
import struct
import sys
import threading
import time
from typing import Any, TypedDict

import pymumble_py3.blobs as blobs
import pymumble_py3.callbacks as callbacks
import pymumble_py3.channels as channels
import pymumble_py3.commands as commands
import pymumble_py3.mumble_pb2 as mumble_pb2
import pymumble_py3.soundoutput as soundoutput
import pymumble_py3.tools as tools
import pymumble_py3.users as users
from pymumble_py3.errors import (
    CodecNotSupportedError,
    ConnectionRejectedError,
)
from pymumble_py3.pymumble_constants import (
    PYMUMBLE_AUDIO_PER_PACKET,
    PYMUMBLE_AUDIO_TYPE_OPUS,
    PYMUMBLE_AUDIO_TYPE_OPUS_PROFILE,
    PYMUMBLE_AUDIO_TYPE_PING,
    PYMUMBLE_BANDWIDTH,
    PYMUMBLE_CLBK_ACLRECEIVED,
    PYMUMBLE_CLBK_CONNECTED,
    PYMUMBLE_CLBK_CONTEXTACTIONRECEIVED,
    PYMUMBLE_CLBK_DISCONNECTED,
    PYMUMBLE_CLBK_PERMISSIONDENIED,
    PYMUMBLE_CLBK_PERMISSIONQUERY,
    PYMUMBLE_CLBK_SOUNDRECEIVED,
    PYMUMBLE_CLBK_TEXTMESSAGERECEIVED,
    PYMUMBLE_CMD_LINKCHANNEL,
    PYMUMBLE_CMD_MODUSERSTATE,
    PYMUMBLE_CMD_MOVE,
    PYMUMBLE_CMD_QUERYACL,
    PYMUMBLE_CMD_REMOVEUSER,
    PYMUMBLE_CMD_TEXTMESSAGE,
    PYMUMBLE_CMD_TEXTPRIVATEMESSAGE,
    PYMUMBLE_CMD_UNLINKCHANNEL,
    PYMUMBLE_CMD_UPDATEACL,
    PYMUMBLE_CMD_UPDATECHANNEL,
    PYMUMBLE_CONN_STATE_AUTHENTICATING,
    PYMUMBLE_CONN_STATE_CONNECTED,
    PYMUMBLE_CONN_STATE_FAILED,
    PYMUMBLE_CONN_STATE_NOT_CONNECTED,
    PYMUMBLE_CONNECTION_RETRY_INTERVAL,
    PYMUMBLE_LOOP_RATE,
    PYMUMBLE_MSG_TYPES_ACL,
    PYMUMBLE_MSG_TYPES_AUTHENTICATE,
    PYMUMBLE_MSG_TYPES_BANLIST,
    PYMUMBLE_MSG_TYPES_CHANNELREMOVE,
    PYMUMBLE_MSG_TYPES_CHANNELSTATE,
    PYMUMBLE_MSG_TYPES_CODECVERSION,
    PYMUMBLE_MSG_TYPES_CONTEXTACTION,
    PYMUMBLE_MSG_TYPES_CONTEXTACTIONMODIFY,
    PYMUMBLE_MSG_TYPES_CRYPTSETUP,
    PYMUMBLE_MSG_TYPES_PERMISSIONDENIED,
    PYMUMBLE_MSG_TYPES_PERMISSIONQUERY,
    PYMUMBLE_MSG_TYPES_PING,
    PYMUMBLE_MSG_TYPES_QUERYUSERS,
    PYMUMBLE_MSG_TYPES_REJECT,
    PYMUMBLE_MSG_TYPES_REQUESTBLOB,
    PYMUMBLE_MSG_TYPES_SERVERCONFIG,
    PYMUMBLE_MSG_TYPES_SERVERSYNC,
    PYMUMBLE_MSG_TYPES_TEXTMESSAGE,
    PYMUMBLE_MSG_TYPES_UDPTUNNEL,
    PYMUMBLE_MSG_TYPES_USERLIST,
    PYMUMBLE_MSG_TYPES_USERREMOVE,
    PYMUMBLE_MSG_TYPES_USERSTATE,
    PYMUMBLE_MSG_TYPES_USERSTATS,
    PYMUMBLE_MSG_TYPES_VERSION,
    PYMUMBLE_MSG_TYPES_VOICETARGET,
    PYMUMBLE_OS_STRING,
    PYMUMBLE_OS_VERSION_STRING,
    PYMUMBLE_PING_DELAY,
    PYMUMBLE_PROTOCOL_VERSION,
    PYMUMBLE_READ_BUFFER_SIZE,
    PYMUMBLE_VERSION_STRING,
)


class PingStats(TypedDict):
    """Keepalive statistics. Typed per key: a plain dict literal widens all
    values through the numeric tower (int → float), which made the int fields
    (nb, timestamps) look like floats to type checkers."""

    last_rcv: int
    time_send: int
    nb: int
    avg: float
    var: float


def _wrap_socket(
    sock: socket.socket,
    keyfile: str | None = None,
    certfile: str | None = None,
    verify_mode: ssl.VerifyMode = ssl.CERT_NONE,
    server_hostname: str | None = None,
    cafile: str | None = None,
    capath: str | None = None,
) -> ssl.SSLSocket:
    ssl_context = ssl.create_default_context()
    ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
    if certfile:
        ssl_context.load_cert_chain(certfile, keyfile)
    if cafile or capath:
        ssl_context.load_verify_locations(cafile=cafile, capath=capath)
    ssl_context.check_hostname = (verify_mode != ssl.CERT_NONE) and (
        server_hostname is not None
    )
    ssl_context.verify_mode = verify_mode
    return ssl_context.wrap_socket(sock, server_hostname=server_hostname)


def _normalize_fingerprint(fingerprint: str) -> str:
    return fingerprint.strip().lower().replace(":", "").replace(" ", "")


def check_pinned_fingerprint(ssl_sock: ssl.SSLSocket, expected_fingerprint: str) -> None:
    """Verify the peer certificate's SHA-256 fingerprint against the pinned value.

    Raises ssl.SSLError when the peer certificate is missing or the
    fingerprint does not match.
    """
    der = ssl_sock.getpeercert(binary_form=True)
    if der is None:
        raise ssl.SSLError("Pinned fingerprint set but the peer presented no certificate")
    digest = hashlib.sha256(der).hexdigest()
    if digest != _normalize_fingerprint(expected_fingerprint):
        raise ssl.SSLError(
            f"Peer certificate fingerprint {digest} does not match "
            f"the pinned {_normalize_fingerprint(expected_fingerprint)}"
        )


class Mumble(threading.Thread):
    """
    Mumble client library main object.
    basically a thread
    """

    def __init__(
        self,
        host: str,
        user: str,
        port: int = 64738,
        password: str = "",
        certfile: str | None = None,
        keyfile: str | None = None,
        reconnect: bool = False,
        tokens: list[str] | None = None,
        stereo: bool = False,
        debug: bool = False,
        client_type: int = 0,
        verify_mode: ssl.VerifyMode = ssl.CERT_NONE,
        server_hostname: str | None = None,
        cafile: str | None = None,
        capath: str | None = None,
        pinned_fingerprint: str | None = None,
    ) -> None:
        """
        host=mumble server hostname or address
        port=mumble server port
        user=user to use for the connection
        password=password for the connection
        certfile=client certificate to authenticate the connection
        keyfile=private key associated with the client certificate
        reconnect=if True, try to reconnect if disconnected
        tokens=channel access tokens as a list of strings
        stereo=enable stereo transmission
        debug=if True, send debugging messages (lot of...) to the stdout
        client_type=if 1, flag connection as bot
        verify_mode=ssl.CERT_NONE (default, INSECURE: no certificate checks) or
            ssl.CERT_REQUIRED to validate the server certificate chain and hostname
        server_hostname=hostname to verify the certificate against (defaults to
            host when verify_mode requires it); needed when host is an IP
            address whose certificate carries only DNS SANs
        cafile/capath=optional PEM CA bundle / CA directory to trust in addition
            to the system store (e.g. a self-signed Mumble server certificate)
        pinned_fingerprint=optional SHA-256 hex fingerprint of the expected peer
            certificate; when set, the connection fails unless it matches
        """
        # TODO: use UDP audio
        threading.Thread.__init__(self)

        if tokens is None:
            tokens = []
        self.Log = logging.getLogger(
            "PyMumble"
        )  # logging object for errors and debugging
        if debug:
            self.Log.setLevel(logging.DEBUG)
        else:
            self.Log.setLevel(logging.ERROR)

        ch = logging.StreamHandler()
        ch.setLevel(logging.DEBUG)
        formatter = logging.Formatter("%(asctime)s-%(name)s-%(levelname)s-%(message)s")
        ch.setFormatter(formatter)
        self.Log.addHandler(ch)

        self.parent_thread = (
            threading.current_thread()
        )  # main thread of the calling application
        self.mumble_thread = None  # thread of the mumble client library

        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.certfile = certfile
        self.keyfile = keyfile
        self.reconnect = reconnect
        self.tokens = tokens
        self.__opus_profile = PYMUMBLE_AUDIO_TYPE_OPUS_PROFILE
        self.stereo = stereo
        self.client_type = client_type
        self.verify_mode = verify_mode
        self.server_hostname = server_hostname
        self.cafile = cafile
        self.capath = capath
        self.pinned_fingerprint = pinned_fingerprint
        if verify_mode == ssl.CERT_NONE and not pinned_fingerprint:
            self.Log.warning(
                "TLS certificate verification is DISABLED (verify_mode=CERT_NONE): "
                "the connection to %s:%s is encrypted but NOT authenticated and is "
                "vulnerable to man-in-the-middle attacks. Pass verify_mode="
                "ssl.CERT_REQUIRED (with cafile/server_hostname as needed) or set "
                "pinned_fingerprint to authenticate the server.",
                self.host,
                self.port,
            )

        if stereo:
            self.Log.debug("Working in STEREO mode.")
        else:
            self.Log.debug("Working in MONO mode.")

        self.receive_sound = (
            False  # set to True to treat incoming audio, otherwise it is simply ignored
        )

        self.loop_rate = PYMUMBLE_LOOP_RATE

        self.application = PYMUMBLE_VERSION_STRING

        self.callbacks = callbacks.CallBacks()  # callbacks management

        self.ready_lock = (
            threading.Lock()
        )  # released when the connection is fully established with the server
        self.ready_lock.acquire()

        self.positional = None

    def init_connection(self) -> None:
        """Initialize variables that are local to a connection, (needed if the client automatically reconnect)"""
        self.ready_lock.acquire(
            False
        )  # reacquire the ready-lock in case of reconnection

        self.connected = PYMUMBLE_CONN_STATE_NOT_CONNECTED
        self.control_socket: ssl.SSLSocket | None = None
        self.media_socket = None  # Not implemented - for UDP media

        self.bandwidth = PYMUMBLE_BANDWIDTH  # reset the outgoing bandwidth to it's default before connecting
        self.server_max_bandwidth = None
        self.udp_active = False

        # defaults according to https://wiki.mumble.info/wiki/Murmur.ini
        self.server_allow_html = True
        self.server_max_message_length = 5000
        self.server_max_image_message_length = 131072

        self.users = users.Users(
            self, self.callbacks
        )  # contains the server's connected users information
        self.channels = channels.Channels(
            self, self.callbacks
        )  # contains the server's channels information
        self.blobs = blobs.Blobs(self)  # manage the blob objects
        self.sound_output = soundoutput.SoundOutput(
            self,
            PYMUMBLE_AUDIO_PER_PACKET,
            self.bandwidth,
            stereo=self.stereo,
            opus_profile=self.__opus_profile,
        )  # manage the outgoing sounds

        self.commands = (
            commands.Commands()
        )  # manage commands sent between the main and the mumble threads

        self.receive_buffer = b""  # initialize the control connection input buffer
        self.ping_stats: PingStats = {
            "last_rcv": 0,
            "time_send": 0,
            "nb": 0,
            "avg": 40.0,
            "var": 0.0,
        }  # Set / reset ping stats

    def run(self) -> None:
        """Connect to the server and start the loop in its thread.  Retry if requested"""
        self.mumble_thread = threading.current_thread()

        # loop if auto-reconnect is requested
        while True:
            self.init_connection()  # reset the connection-specific object members

            if (
                self.connect() >= PYMUMBLE_CONN_STATE_FAILED
            ):  # some error occurred, exit here
                self.ready_lock.release()
                if not self.reconnect or not self.parent_thread.is_alive():
                    raise ConnectionRejectedError(
                        "Connection error with the Mumble (murmur) Server"
                    )
                else:
                    time.sleep(PYMUMBLE_CONNECTION_RETRY_INTERVAL)
                    continue

            try:
                self.loop()
            except OSError:
                self.connected = PYMUMBLE_CONN_STATE_NOT_CONNECTED

            if not self.reconnect or not self.parent_thread.is_alive():
                self.callbacks(PYMUMBLE_CLBK_DISCONNECTED)
                break

            self.callbacks(PYMUMBLE_CLBK_DISCONNECTED)
            time.sleep(PYMUMBLE_CONNECTION_RETRY_INTERVAL)

    def connect(self) -> int:
        """Connect to the server"""
        try:
            # Get IPv4/IPv6 server address
            server_info = socket.getaddrinfo(
                self.host, self.port, type=socket.SOCK_STREAM
            )

            # Connect the SSL tunnel
            self.Log.debug(
                "connecting to %s (%s) on port %i.",
                self.host,
                server_info[0][1],
                self.port,
            )
            std_sock = socket.socket(server_info[0][0], socket.SOCK_STREAM)
            std_sock.settimeout(10)
        except OSError:
            logging.error("Failed to connect : ", exc_info=True)
            self.connected = PYMUMBLE_CONN_STATE_FAILED
            return self.connected

        # verify_mode defaults to CERT_NONE for backward compatibility; callers
        # that need an authenticated connection must pass verify_mode (and
        # server_hostname when host is an IP address) or pinned_fingerprint.
        hostname = self.server_hostname
        if hostname is None and self.verify_mode != ssl.CERT_NONE:
            hostname = self.host
        self.control_socket = _wrap_socket(
            std_sock,
            self.keyfile,
            self.certfile,
            verify_mode=self.verify_mode,
            server_hostname=hostname,
            cafile=self.cafile,
            capath=self.capath,
        )
        try:
            self.control_socket.connect((self.host, self.port))
            if self.pinned_fingerprint:
                check_pinned_fingerprint(self.control_socket, self.pinned_fingerprint)
            self.control_socket.setblocking(False)

            # Perform the Mumble authentication
            version = mumble_pb2.Version()
            if PYMUMBLE_PROTOCOL_VERSION[2] > 255:
                version.version_v1 = (
                    (PYMUMBLE_PROTOCOL_VERSION[0] << 16)
                    + (PYMUMBLE_PROTOCOL_VERSION[1] << 8)
                    + 255
                )
            else:
                version.version_v1 = (
                    (PYMUMBLE_PROTOCOL_VERSION[0] << 16)
                    + (PYMUMBLE_PROTOCOL_VERSION[1] << 8)
                    + (PYMUMBLE_PROTOCOL_VERSION[2])
                )
            version.version_v2 = (
                (PYMUMBLE_PROTOCOL_VERSION[0] << 48)
                + (PYMUMBLE_PROTOCOL_VERSION[1] << 32)
                + (PYMUMBLE_PROTOCOL_VERSION[2] << 16)
            )
            version.release = self.application
            version.os = PYMUMBLE_OS_STRING
            version.os_version = PYMUMBLE_OS_VERSION_STRING % (
                sys.version,
                platform.system(),
                platform.release(),
            )
            self.Log.debug("sending: version: %s", version)
            self.send_message(PYMUMBLE_MSG_TYPES_VERSION, version)

            authenticate = mumble_pb2.Authenticate()
            authenticate.username = self.user
            authenticate.password = self.password
            authenticate.tokens.extend(self.tokens)
            authenticate.opus = True
            authenticate.client_type = self.client_type
            # Never log credentials: redact password and tokens.
            self.Log.debug(
                "sending: authenticate: username=%s password=<redacted> tokens=<redacted> opus=%s",
                self.user,
                authenticate.opus,
            )
            self.send_message(PYMUMBLE_MSG_TYPES_AUTHENTICATE, authenticate)
        except ssl.SSLCertVerificationError as e:
            self.Log.error(
                "TLS certificate verification failed for %s:%s: %s. "
                "If the server uses a self-signed certificate, trust it via "
                "cafile or pin it with pinned_fingerprint.",
                self.host,
                self.port,
                e,
            )
            if self.control_socket is not None:
                self.control_socket.close()
                self.control_socket = None
            self.connected = PYMUMBLE_CONN_STATE_FAILED
            return self.connected
        except ssl.SSLError as e:
            self.Log.error(
                "TLS error connecting to %s:%s: %s. If pinned_fingerprint is set, "
                "the server certificate fingerprint did not match.",
                self.host,
                self.port,
                e,
            )
            if self.control_socket is not None:
                self.control_socket.close()
                self.control_socket = None
            self.connected = PYMUMBLE_CONN_STATE_FAILED
            return self.connected
        except OSError:
            logging.error("Failed to connect : ", exc_info=True)
            self.connected = PYMUMBLE_CONN_STATE_FAILED
            return self.connected

        self.connected = PYMUMBLE_CONN_STATE_AUTHENTICATING
        return self.connected

    def loop(self) -> None:
        """
        Main loop
        waiting for a message from the server for maximum self.loop_rate time
        take care of sending the ping
        take care of sending the queued commands to the server
        check on every iteration for outgoing sound
        check for disconnection
        """
        self.Log.debug("entering loop")
        self.exit = False

        last_ping = time.time()  # keep track of the last ping time

        # loop as long as the connection and the parent thread are alive
        while (
            self.connected
            not in (PYMUMBLE_CONN_STATE_NOT_CONNECTED, PYMUMBLE_CONN_STATE_FAILED)
            and self.parent_thread.is_alive()
            and not self.exit
        ):
            if (
                last_ping + PYMUMBLE_PING_DELAY <= time.time()
            ):  # when it is time, send the ping
                self.ping()
                last_ping = time.time()

            if self.connected == PYMUMBLE_CONN_STATE_CONNECTED:
                while self.commands.is_cmd():
                    self.treat_command(
                        self.commands.pop_cmd()
                    )  # send the commands coming from the application to the server

                if self.sound_output:
                    self.sound_output.send_audio()  # send outgoing audio if available

            # Invariant: loop() is only entered after a successful connect()
            # (run() performs init_connection() -> connect() -> loop() in a
            # single thread, and every control_socket = None assignment lives
            # in a connect() failure path that also sets connected = FAILED,
            # which exits the loop). Verified against a live server including
            # a forced disconnect/reconnect cycle (tmp/verify_h2.py).
            assert self.control_socket is not None
            (rlist, _wlist, xlist) = select.select(
                [self.control_socket], [], [self.control_socket], self.loop_rate
            )  # wait for a socket activity

            if (
                self.control_socket in rlist
            ):  # something to be read on the control socket
                self.read_control_messages()
            elif self.control_socket in xlist:  # socket was closed
                if self.control_socket is not None:
                    self.control_socket.close()
                self.connected = PYMUMBLE_CONN_STATE_NOT_CONNECTED

    def ping(self) -> None:
        """Send the keepalive through available channels"""
        ping = mumble_pb2.Ping()
        ping.timestamp = int(time.time())
        ping.tcp_ping_avg = self.ping_stats["avg"]
        ping.tcp_ping_var = self.ping_stats["var"]
        ping.tcp_packets = self.ping_stats["nb"]

        self.Log.debug("sending: ping: %s", ping)
        self.send_message(PYMUMBLE_MSG_TYPES_PING, ping)
        self.ping_stats["time_send"] = int(time.time() * 1000)
        self.Log.debug(self.ping_stats["last_rcv"])
        if self.ping_stats["last_rcv"] != 0 and int(
            time.time() * 1000
        ) > self.ping_stats["last_rcv"] + (60 * 1000):
            self.Log.debug("Ping too long ! Disconnected ?")
            self.connected = PYMUMBLE_CONN_STATE_NOT_CONNECTED

    def ping_response(self, mess: Any) -> None:
        self.ping_stats["last_rcv"] = int(time.time() * 1000)
        ping = int(time.time() * 1000) - self.ping_stats["time_send"]
        old_avg = self.ping_stats["avg"]
        nb = self.ping_stats["nb"]
        new_avg = ((self.ping_stats["avg"] * nb) + ping) / (nb + 1)

        with contextlib.suppress(ZeroDivisionError):
            self.ping_stats["var"] = (
                self.ping_stats["var"]
                + pow(old_avg - new_avg, 2)
                + (1 / nb) * pow(ping - new_avg, 2)
            )

        self.ping_stats["avg"] = new_avg
        self.ping_stats["nb"] += 1

    def send_message(self, type: int, message: Any) -> None:
        """Send a control message to the server"""
        packet = (
            struct.pack("!HL", type, message.ByteSize()) + message.SerializeToString()
        )
        if self.control_socket is None:
            raise OSError("Not connected to a server")

        while len(packet) > 0:
            self.Log.debug("sending message")
            sent = self.control_socket.send(packet)
            if sent < 0:
                raise OSError("Server socket error")
            packet = packet[sent:]

    def read_control_messages(self) -> None:
        """Read control messages coming from the server"""
        # from tools import tohex  # for debugging

        if self.control_socket is None:
            raise OSError("Not connected to a server")
        try:
            buffer = self.control_socket.recv(PYMUMBLE_READ_BUFFER_SIZE)
            self.receive_buffer += buffer
        except OSError:
            pass

        while len(self.receive_buffer) >= 6:  # header is present (type + length)
            self.Log.debug("read control connection")
            header = self.receive_buffer[0:6]

            if len(header) < 6:
                break

            (type, size) = struct.unpack("!HL", header)  # decode header

            if len(self.receive_buffer) < size + 6:  # if not length data, read further
                break

            # self.Log.debug("message received : " + tohex(self.receive_buffer[0:size+6]))  # for debugging

            message = self.receive_buffer[6 : size + 6]  # get the control message
            self.receive_buffer = self.receive_buffer[
                size + 6 :
            ]  # remove from the buffer the read part

            self.dispatch_control_message(type, message)

    def dispatch_control_message(self, type: int, message: bytes) -> None:
        """Dispatch control messages based on their type"""
        self.Log.debug("dispatch control message")
        if (
            type == PYMUMBLE_MSG_TYPES_UDPTUNNEL
        ):  # audio encapsulated in control message
            if self.sound_output:
                try:
                    self.sound_received(message)
                except (
                    IndexError,
                    struct.error,
                    tools.InvalidVarInt,
                    TypeError,
                    ValueError,
                    OverflowError,
                ) as error:
                    # A malformed datagram is isolated to that datagram; it
                    # must not terminate the control/reconnect thread.
                    self.Log.warning("ignoring malformed audio packet: %s", error)

        elif type == PYMUMBLE_MSG_TYPES_VERSION:
            mess = mumble_pb2.Version()
            mess.ParseFromString(message)
            self.Log.debug("message: Version : %s", mess)

        elif type == PYMUMBLE_MSG_TYPES_AUTHENTICATE:
            mess = mumble_pb2.Authenticate()
            mess.ParseFromString(message)
            self.Log.debug("message: Authenticate : %s", mess)

        elif type == PYMUMBLE_MSG_TYPES_PING:
            mess = mumble_pb2.Ping()
            mess.ParseFromString(message)
            self.Log.debug("message: Ping : %s", mess)
            self.ping_response(mess)

        elif type == PYMUMBLE_MSG_TYPES_REJECT:
            mess = mumble_pb2.Reject()
            mess.ParseFromString(message)
            self.Log.debug("message: reject : %s", mess)
            self.connected = PYMUMBLE_CONN_STATE_FAILED
            self.ready_lock.release()
            raise ConnectionRejectedError(mess.reason)

        elif (
            type == PYMUMBLE_MSG_TYPES_SERVERSYNC
        ):  # this message finish the connection process
            mess = mumble_pb2.ServerSync()
            mess.ParseFromString(message)
            self.Log.debug("message: serversync : %s", mess)
            self.users.set_myself(mess.session)
            self.server_max_bandwidth = mess.max_bandwidth
            self.set_bandwidth(mess.max_bandwidth)

            if self.connected == PYMUMBLE_CONN_STATE_AUTHENTICATING:
                self.connected = PYMUMBLE_CONN_STATE_CONNECTED
                self.ready_lock.release()  # release the ready-lock
                self.callbacks(PYMUMBLE_CLBK_CONNECTED)

        elif type == PYMUMBLE_MSG_TYPES_CHANNELREMOVE:
            mess = mumble_pb2.ChannelRemove()
            mess.ParseFromString(message)
            self.Log.debug("message: ChannelRemove : %s", mess)

            self.channels.remove(mess.channel_id)

        elif type == PYMUMBLE_MSG_TYPES_CHANNELSTATE:
            mess = mumble_pb2.ChannelState()
            mess.ParseFromString(message)
            self.Log.debug("message: channelstate : %s", mess)

            self.channels.update(mess)

        elif type == PYMUMBLE_MSG_TYPES_USERREMOVE:
            mess = mumble_pb2.UserRemove()
            mess.ParseFromString(message)
            self.Log.debug("message: UserRemove : %s", mess)

            self.users.remove(mess)

        elif type == PYMUMBLE_MSG_TYPES_USERSTATE:
            mess = mumble_pb2.UserState()
            mess.ParseFromString(message)
            self.Log.debug("message: userstate : %s", mess)

            self.users.update(mess)

        elif type == PYMUMBLE_MSG_TYPES_BANLIST:
            mess = mumble_pb2.BanList()
            mess.ParseFromString(message)
            self.Log.debug("message: BanList : %s", mess)

        elif type == PYMUMBLE_MSG_TYPES_TEXTMESSAGE:
            mess = mumble_pb2.TextMessage()
            mess.ParseFromString(message)
            # Message bodies can contain passwords and channel tokens.
            self.Log.debug("message: TextMessage from actor %s", mess.actor)

            self.callbacks(PYMUMBLE_CLBK_TEXTMESSAGERECEIVED, mess)

        elif type == PYMUMBLE_MSG_TYPES_PERMISSIONDENIED:
            mess = mumble_pb2.PermissionDenied()
            mess.ParseFromString(message)
            self.Log.debug("message: PermissionDenied : %s", mess)

            self.callbacks(PYMUMBLE_CLBK_PERMISSIONDENIED, mess)

        elif type == PYMUMBLE_MSG_TYPES_ACL:
            mess = mumble_pb2.ACL()
            mess.ParseFromString(message)
            self.Log.debug("message: ACL : %s", mess)
            if mess.channel_id in self.channels:
                self.channels[mess.channel_id].update_acl(mess)
                self.callbacks(PYMUMBLE_CLBK_ACLRECEIVED, mess)
            else:
                self.Log.warning(
                    "ignoring ACL for unknown channel %s", mess.channel_id
                )

        elif type == PYMUMBLE_MSG_TYPES_QUERYUSERS:
            mess = mumble_pb2.QueryUsers()
            mess.ParseFromString(message)
            self.Log.debug("message: QueryUsers : %s", mess)

        elif type == PYMUMBLE_MSG_TYPES_CRYPTSETUP:
            mess = mumble_pb2.CryptSetup()
            mess.ParseFromString(message)
            self.Log.debug("message: CryptSetup : %s", mess)
            self.ping()

        elif type == PYMUMBLE_MSG_TYPES_CONTEXTACTIONMODIFY:
            mess = mumble_pb2.ContextActionModify()
            mess.ParseFromString(message)
            self.Log.debug("message: ContextActionModify : %s", mess)

            self.callbacks(PYMUMBLE_CLBK_CONTEXTACTIONRECEIVED, mess)

        elif type == PYMUMBLE_MSG_TYPES_CONTEXTACTION:
            mess = mumble_pb2.ContextAction()
            mess.ParseFromString(message)
            self.Log.debug("message: ContextAction : %s", mess)

        elif type == PYMUMBLE_MSG_TYPES_USERLIST:
            mess = mumble_pb2.UserList()
            mess.ParseFromString(message)
            self.Log.debug("message: UserList : %s", mess)

        elif type == PYMUMBLE_MSG_TYPES_VOICETARGET:
            mess = mumble_pb2.VoiceTarget()
            mess.ParseFromString(message)
            self.Log.debug("message: VoiceTarget : %s", mess)

        elif type == PYMUMBLE_MSG_TYPES_PERMISSIONQUERY:
            mess = mumble_pb2.PermissionQuery()
            mess.ParseFromString(message)
            self.Log.debug("message: PermissionQuery : %s", mess)
            if mess.HasField("channel_id") and mess.channel_id in self.channels:
                self.channels[mess.channel_id].update_permissions(mess.permissions)
                self.callbacks(
                    PYMUMBLE_CLBK_PERMISSIONQUERY,
                    self.channels[mess.channel_id],
                    mess.permissions,
                )

        elif type == PYMUMBLE_MSG_TYPES_CODECVERSION:
            mess = mumble_pb2.CodecVersion()
            mess.ParseFromString(message)
            self.Log.debug("message: CodecVersion : %s", mess)
            if self.sound_output:
                self.sound_output.set_default_codec(mess)

        elif type == PYMUMBLE_MSG_TYPES_USERSTATS:
            mess = mumble_pb2.UserStats()
            mess.ParseFromString(message)
            self.Log.debug("message: UserStats : %s", mess)

        elif type == PYMUMBLE_MSG_TYPES_REQUESTBLOB:
            mess = mumble_pb2.RequestBlob()
            mess.ParseFromString(message)
            self.Log.debug("message: RequestBlob : %s", mess)

        elif type == PYMUMBLE_MSG_TYPES_SERVERCONFIG:
            mess = mumble_pb2.ServerConfig()
            mess.ParseFromString(message)
            self.Log.debug("message: ServerConfig : %s", mess)
            for line in str(mess).split("\n"):
                items = line.split(":")
                if len(items) != 2:
                    continue
                if items[0] == "allow_html":
                    self.server_allow_html = items[1].strip() == "true"
                elif items[0] == "message_length":
                    self.server_max_message_length = int(items[1].strip())
                elif items[0] == "image_message_length":
                    self.server_max_image_message_length = int(items[1].strip())

    def set_bandwidth(self, bandwidth: int) -> None:
        """Set the total allowed outgoing bandwidth"""
        if (
            self.server_max_bandwidth is not None
            and bandwidth > self.server_max_bandwidth
        ):
            self.bandwidth = self.server_max_bandwidth
        else:
            self.bandwidth = bandwidth

        if self.sound_output:
            self.sound_output.set_bandwidth(
                self.bandwidth
            )  # communicate the update to the outgoing audio manager

    def sound_received(self, message: bytes) -> None:
        """Manage a received sound message"""
        # from tools import tohex  # for debugging

        pos = 0

        # self.Log.debug("sound packet : " + tohex(message))  # for debugging
        (header,) = struct.unpack("!B", bytes([message[pos]]))  # extract the header
        type = (header & 0b11100000) >> 5
        target = header & 0b00011111
        pos += 1

        if type == PYMUMBLE_AUDIO_TYPE_PING:
            return

        session = tools.VarInt()  # decode session id
        pos += session.decode(message[pos : pos + 10])

        sequence = tools.VarInt()  # decode sequence number
        pos += sequence.decode(message[pos : pos + 10])

        self.Log.debug(
            "audio packet received from %i, sequence %i, type:%i, target:%i, length:%i",
            session.value,
            sequence.value,
            type,
            target,
            len(message),
        )

        terminator = False  # set to true if it's the last 10 ms audio frame for the packet (used with CELT codec)
        while (
            pos < len(message)
        ) and not terminator:  # get the audio frames one by one
            if type == PYMUMBLE_AUDIO_TYPE_OPUS:
                size = tools.VarInt()  # OPUS use varint for the frame length

                pos += size.decode(message[pos : pos + 10])
                size = size.value

                if not (size & 0x2000):  # terminator is 0x2000 in the resulting int.
                    terminator = True  # should actually always be 0 as OPUS can use variable length audio frames

                size &= 0x1FFF  # isolate the size from the terminator
            else:
                (header,) = struct.unpack(
                    "!B", message[pos : pos + 1]
                )  # CELT length and terminator is encoded in a 1 byte int
                if not (header & 0b10000000):
                    terminator = True
                size = header & 0b01111111
                pos += 1

            self.Log.debug(
                "Audio frame : time:%f, last:%s, size:%i, type:%i, target:%i, pos:%i",
                time.time(),
                str(terminator),
                size,
                type,
                target,
                pos - 1,
            )

            if size > 0:
                try:
                    if session.value not in self.users:
                        self.Log.warning(
                            f"Received audio for unknown session: {session.value}"
                        )
                        return

                    if self.users[session.value].sound is None:
                        self.Log.warning(
                            f"User {session.value} has no sound queue initialized."
                        )
                        return

                    newsound = self.users[session.value].sound.add(
                        message[pos : pos + size], sequence.value, type, target
                    )  # add the sound to the user's sound queue

                    if (
                        newsound is None
                    ):  # In case audio have been disable for specific users
                        return

                    self.callbacks(
                        PYMUMBLE_CLBK_SOUNDRECEIVED, self.users[session.value], newsound
                    )

                    sequence.value += round(newsound.duration / 1000 * 10)  # add 1 sequence per 10ms of audio

                    self.Log.debug(
                        "Audio frame : time:%f last:%s, size:%i, uncompressed:%i, type:%i, target:%i",
                        time.time(),
                        str(terminator),
                        size,
                        newsound.size,
                        type,
                        target,
                    )
                except CodecNotSupportedError as msg:
                    print(msg)
                except KeyError:  # sound received after user removed
                    pass

                #            if len(message) - pos < size:
                #                raise InvalidFormatError("Invalid audio frame size")

            pos += size  # go further in the packet, after the audio frame
        # TODO: get position info

    def set_application_string(self, string: str) -> None:
        """Set the application name, that can be viewed by other clients on the server"""
        self.application = string

    def set_loop_rate(self, rate: float) -> None:
        """Set the current main loop rate (pause per iteration)"""
        self.loop_rate = rate

    def get_loop_rate(self) -> float:
        """Get the current main loop rate (pause per iteration)"""
        return self.loop_rate

    def set_codec_profile(self, profile: str) -> None:
        """set the audio profile"""
        if profile in ["audio", "voip", "restricted_lowdelay"]:
            self.__opus_profile = profile
        else:
            raise ValueError("Unknown profile: " + str(profile))

    def get_codec_profile(self) -> str:
        """return the audio profile string"""
        return self.__opus_profile

    def set_receive_sound(self, value: bool) -> None:
        """Enable or disable the management of incoming sounds"""
        if value:
            self.receive_sound = True
        else:
            self.receive_sound = False

    def is_ready(self) -> None:
        """Wait for the connection to be fully completed.  To be used in the main thread"""
        self.ready_lock.acquire()
        self.ready_lock.release()

    def execute_command(self, cmd: Any, blocking: bool = True) -> Any:
        """Create a command to be sent to the server.  To be used in the main thread"""
        self.is_ready()

        lock = self.commands.new_cmd(cmd)
        if blocking and self.mumble_thread is not threading.current_thread():
            lock.acquire()
            lock.release()

        return lock

    # TODO: manage a timeout for blocking commands.  Currently, no command actually waits for the server to execute
    # The result of these commands should actually be checked against incoming server updates

    def treat_command(self, cmd: Any) -> None:
        """Send the awaiting commands to the server.  Used in the pymumble thread."""
        if cmd.cmd == PYMUMBLE_CMD_MOVE:
            userstate = mumble_pb2.UserState()
            userstate.session = cmd.parameters["session"]
            userstate.channel_id = cmd.parameters["channel_id"]
            self.Log.debug("Moving to channel")
            self.send_message(PYMUMBLE_MSG_TYPES_USERSTATE, userstate)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_CMD_TEXTMESSAGE:
            textmessage = mumble_pb2.TextMessage()
            textmessage.session.append(cmd.parameters["session"])
            textmessage.channel_id.append(cmd.parameters["channel_id"])
            textmessage.message = cmd.parameters["message"]
            self.send_message(PYMUMBLE_MSG_TYPES_TEXTMESSAGE, textmessage)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_CMD_TEXTPRIVATEMESSAGE:
            textprivatemessage = mumble_pb2.TextMessage()
            textprivatemessage.session.append(cmd.parameters["session"])
            textprivatemessage.message = cmd.parameters["message"]
            self.send_message(PYMUMBLE_MSG_TYPES_TEXTMESSAGE, textprivatemessage)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_MSG_TYPES_CHANNELSTATE:
            channelstate = mumble_pb2.ChannelState()
            channelstate.parent = cmd.parameters["parent"]
            channelstate.name = cmd.parameters["name"]
            channelstate.temporary = cmd.parameters["temporary"]
            self.send_message(PYMUMBLE_MSG_TYPES_CHANNELSTATE, channelstate)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_MSG_TYPES_CHANNELREMOVE:
            channelremove = mumble_pb2.ChannelRemove()
            channelremove.channel_id = cmd.parameters["channel_id"]
            self.send_message(PYMUMBLE_MSG_TYPES_CHANNELREMOVE, channelremove)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_CMD_UPDATECHANNEL:
            channelstate = mumble_pb2.ChannelState()
            for key, value in cmd.parameters.items():
                setattr(channelstate, key, value)
            self.send_message(PYMUMBLE_MSG_TYPES_CHANNELSTATE, channelstate)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_CMD_LINKCHANNEL:
            channelstate = mumble_pb2.ChannelState()
            channelstate.channel_id = cmd.parameters["channel_id"]
            channelstate.links_add.append(cmd.parameters["add_id"])
            self.send_message(PYMUMBLE_MSG_TYPES_CHANNELSTATE, channelstate)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_CMD_UNLINKCHANNEL:
            channelstate = mumble_pb2.ChannelState()
            channelstate.channel_id = cmd.parameters["channel_id"]
            for remove_id in cmd.parameters["remove_ids"]:
                channelstate.links_remove.append(remove_id)
            self.send_message(PYMUMBLE_MSG_TYPES_CHANNELSTATE, channelstate)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_MSG_TYPES_VOICETARGET:
            textvoicetarget = mumble_pb2.VoiceTarget()
            textvoicetarget.id = cmd.parameters["id"]
            targets = []
            if cmd.parameters["id"] == 1:
                voicetarget = mumble_pb2.VoiceTarget.Target()
                voicetarget.channel_id = cmd.parameters["targets"][0]
                targets.append(voicetarget)
            else:
                for target in cmd.parameters["targets"]:
                    voicetarget = mumble_pb2.VoiceTarget.Target()
                    voicetarget.session.append(target)
                    targets.append(voicetarget)
            textvoicetarget.targets.extend(targets)
            self.send_message(PYMUMBLE_MSG_TYPES_VOICETARGET, textvoicetarget)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_CMD_MODUSERSTATE:
            userstate = mumble_pb2.UserState()
            userstate.session = cmd.parameters["session"]

            if "mute" in cmd.parameters:
                userstate.mute = cmd.parameters["mute"]
            if "self_mute" in cmd.parameters:
                userstate.self_mute = cmd.parameters["self_mute"]
            if "deaf" in cmd.parameters:
                userstate.deaf = cmd.parameters["deaf"]
            if "self_deaf" in cmd.parameters:
                userstate.self_deaf = cmd.parameters["self_deaf"]
            if "suppress" in cmd.parameters:
                userstate.suppress = cmd.parameters["suppress"]
            if "recording" in cmd.parameters:
                userstate.recording = cmd.parameters["recording"]
            if "comment" in cmd.parameters:
                userstate.comment = cmd.parameters["comment"]
            if "texture" in cmd.parameters:
                userstate.texture = cmd.parameters["texture"]
            if "user_id" in cmd.parameters:
                userstate.user_id = cmd.parameters["user_id"]
            if "plugin_context" in cmd.parameters:
                userstate.plugin_context = cmd.parameters["plugin_context"]
            if "listening_channel_add" in cmd.parameters:
                userstate.listening_channel_add.extend(
                    cmd.parameters["listening_channel_add"]
                )
            if "listening_channel_remove" in cmd.parameters:
                userstate.listening_channel_remove.extend(
                    cmd.parameters["listening_channel_remove"]
                )

            self.send_message(PYMUMBLE_MSG_TYPES_USERSTATE, userstate)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_CMD_REMOVEUSER:
            userremove = mumble_pb2.UserRemove()
            userremove.session = cmd.parameters["session"]
            userremove.reason = cmd.parameters["reason"]
            userremove.ban = cmd.parameters["ban"]
            self.send_message(PYMUMBLE_MSG_TYPES_USERREMOVE, userremove)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_CMD_QUERYACL:
            acl = mumble_pb2.ACL()
            acl.channel_id = cmd.parameters["channel_id"]
            acl.query = True
            self.send_message(PYMUMBLE_MSG_TYPES_ACL, acl)
            cmd.response = True
            self.commands.answer(cmd)
        elif cmd.cmd == PYMUMBLE_CMD_UPDATEACL:
            acl = mumble_pb2.ACL()
            acl.channel_id = cmd.parameters["channel_id"]
            acl.inherit_acls = cmd.parameters["inherit_acls"]

            for msg_group in cmd.parameters["chan_group"]:
                chan_group = mumble_pb2.ACL.ChanGroup()
                chan_group.name = msg_group["name"]
                if msg_group["inherited"] is not None:
                    chan_group.inherited = msg_group["inherited"]
                if msg_group["inherit"] is not None:
                    chan_group.inherit = msg_group["inherit"]
                if msg_group["inheritable"] is not None:
                    chan_group.inheritable = msg_group["inheritable"]
                for add_id in msg_group["add"]:
                    chan_group.add.append(add_id)
                for remove_id in msg_group["remove"]:
                    chan_group.remove.append(remove_id)
                acl.groups.append(chan_group)

            for msg_acl in cmd.parameters["chan_acl"]:
                chan_acl = mumble_pb2.ACL.ChanACL()
                if msg_acl["apply_here"] is not None:
                    chan_acl.apply_here = msg_acl["apply_here"]
                if msg_acl["apply_subs"] is not None:
                    chan_acl.apply_subs = msg_acl["apply_subs"]
                if msg_acl["inherited"] is not None:
                    chan_acl.inherited = msg_acl["inherited"]
                if msg_acl["user_id"] is not None:
                    chan_acl.user_id = msg_acl["user_id"]
                if msg_acl["group"] is not None:
                    chan_acl.group = msg_acl["group"]
                if msg_acl["grant"] is not None:
                    chan_acl.grant = msg_acl["grant"]
                if msg_acl["deny"] is not None:
                    chan_acl.deny = msg_acl["deny"]

                if not chan_acl.inherited:
                    acl.acls.append(chan_acl)

            acl.query = False
            self.send_message(PYMUMBLE_MSG_TYPES_ACL, acl)
            cmd.response = True
            self.commands.answer(cmd)

    def get_max_message_length(self) -> int:
        return self.server_max_message_length

    def get_max_image_length(self) -> int:
        return self.server_max_image_message_length

    def my_channel(self) -> dict[str, Any]:
        myself = self.users.myself
        if myself is None:
            raise RuntimeError("Not connected to a server")
        return self.channels[myself["channel_id"]]

    def denial_type(self, n: int) -> str:
        return mumble_pb2.PermissionDenied.DenyType.Name(n)

    def stop(self) -> None:
        self.reconnect = None
        self.exit = True
        self.callbacks.shutdown()
        if self.control_socket is not None:
            self.control_socket.close()

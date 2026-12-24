#!/usr/bin/python3

import datetime
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import traceback
import zipfile
from configparser import ConfigParser
from importlib import reload
from typing import Any, BinaryIO

import requests
import yt_dlp as youtube_dl
import yt_dlp.version  # explicit: code below accesses youtube_dl.version.__version__

from botamusique.database import SettingsDatabase
from botamusique.localfiles import LocalFiles, UnsafePath, is_reparse
from botamusique.url_policy import canonicalize_url

YT_PKG_NAME = "yt-dlp"

log = logging.getLogger("bot")
_QUERY_SECRET_RE = re.compile(
    r"([?&](?:token|password|passwd|secret|code)=)[^&\s\"']+",
    flags=re.IGNORECASE,
)


class WebAccessRedactionFilter(logging.Filter):
    """Redact credentials from request lines before they reach access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        record.msg = _QUERY_SECRET_RE.sub(
            lambda match: match.group(1) + "<redacted>", message
        )
        record.args = ()
        return True


def solve_filepath(path: str) -> str:
    if not path:
        return ""

    # isabs (not path[0] == "/"): Windows drive-letter (C:\...) and UNC
    # paths are absolute too; treating them as relative joined them onto the
    # module directory and sent downloads to a mangled path.
    if os.path.isabs(path) or os.path.exists(path):
        return path
    else:
        mydir = os.path.dirname(os.path.realpath(__file__))
        return mydir + "/" + path


# - zips files
# - returns the absolute path of the created zip file
# - zip file will be in the applications tmp folder (according to configuration)
# - format of the filename itself = prefix_hash.zip
#       - prefix can be controlled by the caller
#       - hash is a sha1 of the string representation of the directories' contents (which are
#           zipped)
def zipdir(
    files: list[str],
    temp_folder: str,
    config: ConfigParser,
    zipname_prefix: str | None = None,
) -> str:
    zipname = temp_folder
    if zipname_prefix and "../" not in zipname_prefix:
        zipname += zipname_prefix.strip().replace("/", "_") + "_"

    _hash = hashlib.sha1(str(files).encode()).hexdigest()
    zipname += _hash + ".zip"

    if os.path.exists(zipname):
        return zipname

    zipf = zipfile.ZipFile(zipname, "w", zipfile.ZIP_DEFLATED)

    for file_to_add in files:
        if not os.access(file_to_add, os.R_OK):
            continue
        if file_to_add in config.get("bot", "ignored_files"):
            continue

        add_file_as = os.path.basename(file_to_add)
        zipf.write(file_to_add, add_file_as)

    zipf.close()
    return zipname


def get_user_ban(settings_db: SettingsDatabase) -> str:
    res = "List of ban hash"
    for i in settings_db.items("user_ban"):
        res += "<br/>" + i[0]
    return res


def update() -> str:
    log.info(f"update: upgrading {YT_PKG_NAME}")

    version_before = youtube_dl.version.__version__

    uv = shutil.which("uv")
    if uv:
        cmd = [uv, "pip", "install", "--upgrade", YT_PKG_NAME]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", YT_PKG_NAME]

    subprocess.check_call(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    reload(youtube_dl)
    version_after = youtube_dl.version.__version__

    if version_after != version_before:
        return f"{YT_PKG_NAME} updated: {version_before} → {version_after}"
    return f"{YT_PKG_NAME} is already up-to-date ({version_after})"


class Dir:
    def __init__(self, path: str) -> None:
        self.name = os.path.basename(path.strip("/"))
        self.fullpath = path
        self.subdirs: dict[str, Dir] = {}
        self.files: list[str] = []

    def add_file(self, file: str) -> bool:
        if file.startswith(self.name + "/"):
            file = file.replace(self.name + "/", "", 1)

        if "/" in file:
            # This file is in a subdir
            subdir = file.split("/")[0]
            if subdir in self.subdirs:
                self.subdirs[subdir].add_file(file)
            else:
                self.subdirs[subdir] = Dir(os.path.join(self.fullpath, subdir))
                self.subdirs[subdir].add_file(file)
        else:
            self.files.append(file)
        return True

    def get_subdirs(self, path: str | None = None) -> list[str] | dict[str, Dir]:
        subdirs: list[str] | dict[str, Dir] = []
        if path and path != "" and path != "./":
            subdir = path.split("/")[0]
            if subdir in self.subdirs:
                searchpath = "/".join(path.split("/")[1::])
                subdirs = self.subdirs[subdir].get_subdirs(searchpath)
                subdirs = [os.path.join(subdir, subsubdir) for subsubdir in subdirs]
        else:
            subdirs = self.subdirs

        return subdirs

    def get_subdirs_recursively(self, path: str | None = None) -> list[str]:
        subdirs: list[str] = []
        if path and path != "" and path != "./":
            subdir = path.split("/")[0]
            if subdir in self.subdirs:
                searchpath = "/".join(path.split("/")[1::])
                subdirs = self.subdirs[subdir].get_subdirs_recursively(searchpath)
        else:
            subdirs = list(self.subdirs.keys())

            for key, val in self.subdirs.items():
                subdirs.extend(
                    key + "/" + subdir for subdir in val.get_subdirs_recursively()
                )

        subdirs.sort()
        return subdirs

    def get_files(self, path: str | None = None) -> list[str]:
        files: list[str] = []
        if path and path != "" and path != "./":
            subdir = path.split("/")[0]
            if subdir in self.subdirs:
                searchpath = "/".join(path.split("/")[1::])
                files = self.subdirs[subdir].get_files(searchpath)
        else:
            files = self.files

        return files

    def get_files_recursively(self, path: str | None = None) -> list[str]:
        files: list[str] = []
        if path and path != "" and path != "./":
            subdir = path.split("/")[0]
            if subdir in self.subdirs:
                searchpath = "/".join(path.split("/")[1::])
                files = self.subdirs[subdir].get_files_recursively(searchpath)
        else:
            files = self.files

            for key, val in self.subdirs.items():
                files.extend(
                    key + "/" + file for file in val.get_files_recursively()
                )

        return files

    def render_text(self, ident: int = 0) -> None:
        print("{}{}/".format(" " * (ident * 4), self.name))
        for val in self.subdirs.values():
            val.render_text(ident + 1)
        for file in self.files:
            print("{}{}".format(" " * (ident + 1) * 4, file))


# Parse the html from the message to get the URL


def get_url_from_input(string: str) -> str:
    string = string.strip()
    if not (string.startswith("http") or string.startswith("HTTP")):
        res = re.search('href="(.+?)"', string, flags=re.IGNORECASE)
        if res:
            string = res.group(1)
        else:
            return ""

    if match := re.search("(http|https)://(\\S*)?/(\\S*)", string, flags=re.IGNORECASE):
        url = match[1].lower() + "://" + match[2].lower() + "/" + match[3]
        # https://github.com/mumble-voip/mumble/issues/4999
        return html.unescape(url)
    else:
        return ""


def youtube_search(query: str, config: ConfigParser) -> list[list[str]]:
    global log

    try:
        cookie_file = config.get("youtube_dl", "cookie_file")
        cookie = parse_cookie_file(cookie_file) if cookie_file else {}
        r = requests.get(
            "https://www.youtube.com/results",
            cookies=cookie,
            params={"search_query": query},
            timeout=5,
        )
        result_json_match = re.findall(r">var ytInitialData = (.*?);</script>", r.text)

        if not len(result_json_match):
            log.error("util: can not interpret youtube search web page")
            return []

        result_big_json = json.loads(result_json_match[0])
        results = []
        try:
            for item in result_big_json["contents"]["twoColumnSearchResultsRenderer"][
                "primaryContents"
            ]["sectionListRenderer"]["contents"][0]["itemSectionRenderer"]["contents"]:
                if "videoRenderer" not in item:
                    continue
                video_info = item["videoRenderer"]
                title = video_info["title"]["runs"][0]["text"]
                video_id = video_info["videoId"]
                uploader = video_info["ownerText"]["runs"][0]["text"]
                results.append([video_id, title, uploader])
        except json.JSONDecodeError, KeyError:
            log.error("util: can not interpret youtube search web page")
            return []

        return results

    except (
        requests.exceptions.ConnectionError,
        requests.exceptions.HTTPError,
        requests.exceptions.Timeout,
    ):
        error_traceback = traceback.format_exc().split("During")[0]
        log.error(f"util: youtube query failed with error:\n {error_traceback}")
        return []


def get_media_duration(path: str, **popen_options) -> float:
    command = (
        "ffprobe",
        "-v",
        "quiet",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        path,
    )
    process = subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_options
    )
    stdout, stderr = process.communicate()

    try:
        if not stderr:
            return float(stdout)
        else:
            return 0
    except ValueError:
        return 0


def parse_time(human: str) -> float:
    if match := re.search(
        "(?:(\\d\\d):)?(?:(\\d\\d):)?(\\d+(?:\\.\\d*)?)", human, flags=re.IGNORECASE
    ):
        if match[1] is None and match[2] is None:
            return float(match[3])
        elif match[2] is None:
            return float(match[3]) + 60 * int(match[1])
        else:
            return float(match[3]) + 60 * int(match[2]) + 3600 * int(match[1])
    else:
        raise ValueError("Invalid time string given.")


def format_time(seconds: float) -> str:
    hours = seconds // 3600
    seconds = seconds % 3600
    minutes = seconds // 60
    seconds = seconds % 60
    return f"{hours:d}:{minutes:02d}:{seconds:02d}"


def parse_file_size(human: str) -> int:
    units = {
        "B": 1,
        "KB": 1024,
        "MB": 1024 * 1024,
        "GB": 1024 * 1024 * 1024,
        "TB": 1024 * 1024 * 1024 * 1024,
        "K": 1024,
        "M": 1024 * 1024,
        "G": 1024 * 1024 * 1024,
        "T": 1024 * 1024 * 1024 * 1024,
    }
    if match := re.search(
        "(\\d+(?:\\.\\d*)?)\\s*([A-Za-z]+)", human, flags=re.IGNORECASE
    ):
        num = float(match[1])
        unit = match[2].upper()
        if unit in units:
            return int(num * units[unit])

    raise ValueError("Invalid file size given.")


def hash_token(token: str) -> str:
    """Hash a web access token for storage/lookup.

    Tokens are high-entropy random strings (secrets.token_urlsafe), so a plain
    fast hash is sufficient: there is nothing to brute-force, and no salt is
    needed. Storing only the hash means a leaked settings DB does not yield
    usable bearer tokens.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def is_token_expired(user_dict: dict[str, Any], ttl_seconds: int) -> bool:
    """Return True if the user's web token is older than ttl_seconds.

    ttl_seconds <= 0 disables expiry. A missing/unparseable creation timestamp
    is treated as expired (fail closed)."""
    if ttl_seconds <= 0:
        return False

    created = user_dict.get("token_created")
    if not created:
        return True
    try:
        created_dt = datetime.datetime.fromisoformat(created)
    except ValueError, TypeError:
        return True

    return (datetime.datetime.now() - created_dt) > datetime.timedelta(
        seconds=ttl_seconds
    )


def get_salted_password_hash(password: str) -> tuple[str, str]:
    salt = os.urandom(16)
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 600000)

    return hashed.hex(), salt.hex()


def verify_password(password: str, salted_hash: str, salt: str) -> bool:
    """Constant-time verify. Accepts the current PBKDF2-HMAC-SHA256/600k hashes
    and legacy PBKDF2-HMAC-SHA1/100k hashes (rehashed on next login)."""
    hashed = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytearray.fromhex(salt), 600000
    )
    if hmac.compare_digest(hashed.hex(), salted_hash):
        return True
    legacy = hashlib.pbkdf2_hmac(
        "sha1", password.encode("utf-8"), bytearray.fromhex(salt), 100000
    )
    return hmac.compare_digest(legacy.hex(), salted_hash)


def is_legacy_password_hash(password: str, salted_hash: str, salt: str) -> bool:
    """True when the stored hash matches only the legacy SHA1/100k parameters."""
    hashed = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytearray.fromhex(salt), 600000
    )
    if hmac.compare_digest(hashed.hex(), salted_hash):
        return False
    legacy = hashlib.pbkdf2_hmac(
        "sha1", password.encode("utf-8"), bytearray.fromhex(salt), 100000
    )
    return hmac.compare_digest(legacy.hex(), salted_hash)


def get_supported_language() -> list[Any]:
    root_dir = os.path.dirname(__file__)
    lang_files = os.listdir(os.path.join(root_dir, "lang"))
    lang_list = []
    for lang_file in lang_files:
        match = re.search("([a-z]{2}_[A-Z]{2})\\.json", lang_file)
        if match:
            lang_list.append(match[1])

    return lang_list


def set_logging_formatter(handler: logging.Handler, logging_level: int) -> None:
    if logging_level == logging.DEBUG:
        formatter = logging.Formatter(
            "[%(asctime)s] > [%(threadName)s] > [%(filename)s:%(lineno)d] %(message)s"
        )
    else:
        formatter = logging.Formatter(
            "[%(asctime)s %(levelname)s] %(message)s", "%b %d %H:%M:%S"
        )

    handler.setFormatter(formatter)


def get_snapshot_version() -> str:
    wd = os.getcwd()
    root_dir = os.path.dirname(__file__)
    os.chdir(root_dir)

    git_ver: str | None = None
    if os.path.exists(os.path.join(root_dir, ".git")):
        try:
            ret = subprocess.check_output(["git", "describe", "--tags"]).strip()
            git_ver = ret.decode("utf-8")
        except FileNotFoundError, subprocess.CalledProcessError:
            try:
                with open(os.path.join(root_dir, ".git/refs/heads/master")) as f:
                    git_ver = "g" + f.read()[:7]
            except FileNotFoundError:
                pass

    os.chdir(wd)

    if git_ver:
        return git_ver

    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as pkg_version

    try:
        ver = pkg_version("botamusique")
    except PackageNotFoundError:
        return "unknown"

    commit = os.environ.get("GIT_COMMIT", "")
    if commit:
        ver = f"{ver} ({commit[:7]})"
    return ver


class LoggerIOWrapper(io.TextIOWrapper):
    def __init__(
        self,
        logger: logging.Logger,
        logging_level: int,
        fallback_io_buffer: BinaryIO,
    ) -> None:
        super().__init__(fallback_io_buffer, write_through=True)
        self.logger = logger
        self.logging_level = logging_level

    def write(self, text: str | bytes) -> int:
        if isinstance(text, bytes):
            msg = text.decode("utf-8").rstrip()
            self.logger.log(self.logging_level, msg)
            return super().write(msg + "\n")
        else:
            self.logger.log(self.logging_level, text.rstrip())
            return super().write(text + "\n")


class VolumeHelper:
    def __init__(
        self, plain_volume: float = 0, ducking_plain_volume: float = 0
    ) -> None:
        self.plain_volume_set: float = 0
        self.plain_ducking_volume_set: float = 0
        self.volume_set: float = 0
        self.ducking_volume_set: float = 0

        self.real_volume: float = 0

        self.set_volume(plain_volume)
        self.set_ducking_volume(ducking_plain_volume)

    def set_volume(self, plain_volume: float) -> None:
        self.volume_set = self._convert_volume(plain_volume)
        self.plain_volume_set = plain_volume

    def set_ducking_volume(self, plain_volume: float) -> None:
        self.ducking_volume_set = self._convert_volume(plain_volume)
        self.plain_ducking_volume_set = plain_volume

    def _convert_volume(self, volume: float) -> float:
        if volume == 0:
            return 0

        # convert input of 0~1 into -35~5 dB
        dB = -35 + volume * 40

        # Some dirty trick to stretch the function, to make to be 0 when input is -35 dB
        return (10 ** (dB / 20) - 10 ** (-35 / 20)) / (1 - 10 ** (-35 / 20))


def _list_cache_files(path: str) -> list[tuple[float, int, str]]:
    """All regular files under path as (mtime, size, relative_name), enumerated
    through pinned directories so a swapped directory or junction cannot
    redirect the listing."""
    store = LocalFiles(path)
    files = []
    try:
        for folder, entries in store.walk():
            for name, info in entries:
                if (stat.S_ISREG(info.st_mode) and not stat.S_ISLNK(info.st_mode)
                        and info.st_nlink == 1 and not is_reparse(info)):
                    relative = name if folder == '.' else folder + '/' + name
                    files.append((info.st_mtime, info.st_size, relative))
    except FileNotFoundError:
        return []
    return files


def get_size_folder(path: str) -> int:
    global log

    folder_size = sum(size for _mtime, size, _name in _list_cache_files(path))
    return int(folder_size / (1024 * 1024))


def clear_tmp_folder(path: str, size: int) -> None:
    global log

    if size == -1:
        return
    store = LocalFiles(path)
    all_files = _list_cache_files(path)
    if size == 0:
        to_remove = all_files
    else:
        if int(sum(f[1] for f in all_files) / (1024 * 1024)) <= size:
            return
        all_files.sort(key=lambda x: x[0])
        size_tp = 0
        to_remove = []
        for idx, file in enumerate(all_files):
            size_tp += file[1]
            if int(size_tp / (1024 * 1024)) > size:
                log.info("Cleaning tmp folder")
                to_remove = all_files[:idx + 1]
                break
    for _mtime, _size, relative in to_remove:
        log.debug("Removing " + relative)
        try:
            store.delete(relative)
        except (FileNotFoundError, OSError, UnsafePath):
            continue


def check_extra_config(
    config: ConfigParser, template: ConfigParser
) -> list[tuple[str, str]]:
    extra: list[tuple[str, str]] = []

    for key in config.sections():
        if key in ["radio"]:
            continue
        for opt in config.options(key):
            if not template.has_option(key, opt):
                extra.append((key, opt))

    return extra


def parse_cookie_file(cookiefile: str) -> dict[str, str]:
    # https://stackoverflow.com/a/54659484/1584825

    cookies = {}
    with open(cookiefile) as fp:
        for line in fp:
            if not re.match(r"^#", line):
                lineFields = line.strip().split("\t")
                cookies[lineFields[5]] = lineFields[6]
    return cookies

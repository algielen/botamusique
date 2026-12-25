import base64
import hashlib
import os
from html import escape
from io import BytesIO
from typing import Any

import mutagen
import mutagen.flac
from PIL import Image

from botamusique import util
from botamusique.constants import tr_cli as tr
from botamusique.image_policy import ArtworkRejected, decode_base64_limited, open_image
from botamusique.localfiles import LocalFiles, UnsafePath, subprocess_input
from botamusique.media.item import BaseItem, ValidationFailedError

'''
type : file
    id
    path
    title
    artist
    duration
    thumbnail
    user
'''


class FileItem(BaseItem):
    def __init__(self, path: str, music_folder: str):
        super().__init__()
        self.type = "file"
        self.path = path
        self.title = ""
        self.artist = ""
        self.thumbnail = None
        self.music_folder = music_folder
        self.id = self.generate_id(path)
        try:
            exists = os.path.exists(self.uri())
        except (OSError, UnsafePath):
            self.ready = 'failed'
            exists = False
        if exists:
            self._get_info_from_tag()
            self.ready = "yes"
            self.duration = self._duration()
        self.keywords = self.title + " " + self.artist

    @classmethod
    def from_dict(cls, d: dict[str, Any], music_folder: str) -> FileItem:
        instance = cls.__new__(cls)
        BaseItem.__init__(instance)
        instance._load_base_from_dict(d)
        instance.type = "file"
        instance.artist = d['artist']
        instance.thumbnail = d['thumbnail']
        instance.music_folder = music_folder
        try:
            instance.validate()
        except ValidationFailedError:
            instance.ready = "failed"
        return instance

    @staticmethod
    def generate_id(path: str) -> str:
        return hashlib.md5(path.encode()).hexdigest()

    def uri(self) -> str:
        return LocalFiles(self.music_folder).path(self.path)

    def _duration(self):
        with LocalFiles(self.music_folder).open(self.path) as source:
            path, options = subprocess_input(source)
            return util.get_media_duration(path or self.uri(), **options)

    def is_ready(self) -> bool:
        return self.ready == 'yes'

    def validate(self) -> bool:
        try:
            with LocalFiles(self.music_folder).open(self.path):
                pass
        except (OSError, UnsafePath) as e:
            self.log.info(
                f"file: music file missed for {self.format_debug_string()}")
            raise ValidationFailedError(tr('file_missed', file=escape(self.path))) from e

        if self.duration == 0:
            self.duration = self._duration()
            self.version += 1  # 0 -> 1, notify the wrapper to save me
        self.ready = "yes"
        return True

    def _get_info_from_tag(self) -> None:
        path, file_name_ext = os.path.split(self.uri())
        file_name, ext = os.path.splitext(file_name_ext)

        assert path is not None and file_name is not None

        try:
            im = None
            path_thumbnail = os.path.join(path, file_name + ".jpg")

            if os.path.isfile(path_thumbnail) and not os.path.islink(path_thumbnail):
                with LocalFiles(self.music_folder).open(os.path.relpath(path_thumbnail, self.music_folder).replace(os.sep, '/')) as image_source:
                    im = open_image(image_source)
            else:
                path_thumbnail = os.path.join(path, "cover.jpg")
                if os.path.isfile(path_thumbnail) and not os.path.islink(path_thumbnail):
                    with LocalFiles(self.music_folder).open(os.path.relpath(path_thumbnail, self.music_folder).replace(os.sep, '/')) as image_source:
                        im = open_image(image_source)

            if ext == ".mp3":
                with LocalFiles(self.music_folder).open(self.path) as source:
                    tags = mutagen.File(source)
                if 'TIT2' in tags:
                    self.title = tags['TIT2'].text[0]
                if 'TPE1' in tags:  # artist
                    self.artist = tags['TPE1'].text[0]

                if im is None and "APIC:" in tags:
                    im = open_image(tags["APIC:"].data)

            elif ext == ".m4a" or ext == ".m4b" or ext == ".mp4" or ext == ".m4p":
                with LocalFiles(self.music_folder).open(self.path) as source:
                    tags = mutagen.File(source)
                if '©nam' in tags:
                    self.title = tags['©nam'][0]
                if '©ART' in tags:  # artist
                    self.artist = tags['©ART'][0]

                if im is None and "covr" in tags:
                    im = open_image(tags["covr"][0])

            elif ext == ".opus":
                with LocalFiles(self.music_folder).open(self.path) as source:
                    tags = mutagen.File(source)
                if 'title' in tags:
                    self.title = tags['title'][0]
                if 'artist' in tags:
                    self.artist = tags['artist'][0]

                if im is None and 'metadata_block_picture' in tags:
                    pic_as_base64 = tags['metadata_block_picture'][0]
                    picture_data = decode_base64_limited(pic_as_base64)
                    as_flac_picture = mutagen.flac.Picture(picture_data)
                    im = open_image(as_flac_picture.data)

            elif ext == ".flac":
                with LocalFiles(self.music_folder).open(self.path) as source:
                    tags = mutagen.File(source)
                if 'title' in tags:
                    self.title = tags['title'][0]
                if 'artist' in tags:
                    self.artist = tags['artist'][0]

                if im is None:
                    for flac_picture in tags.pictures:
                        if flac_picture.type == 3:
                            im = open_image(flac_picture.data)

            if im:
                self.thumbnail = self._prepare_thumbnail(im)
                im.close()
        except ArtworkRejected as error:
            self.log.warning("file: artwork rejected: %s", error)
        except Exception:
            # Missing or malformed optional metadata must not prevent playback.
            pass

        if not self.title:
            self.title = file_name

    @staticmethod
    def _prepare_thumbnail(im: Image.Image) -> str:
        im.thumbnail((100, 100), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        im = im.convert('RGB')
        im.save(buffer, format="JPEG")
        return base64.b64encode(buffer.getvalue()).decode('utf-8')

    def to_dict(self) -> dict[str, Any]:
        dict = super().to_dict()
        dict['type'] = 'file'
        dict['path'] = self.path
        dict['title'] = self.title
        dict['artist'] = self.artist
        dict['thumbnail'] = self.thumbnail
        return dict

    def format_debug_string(self) -> str:
        return f"[file] {self.format_title()} ({self.path})"

    def format_song_string(self, user: str) -> str:
        return tr("file_item",
                  title=escape(self.title),
                  artist=escape(self.artist) if self.artist else '??',
                  user=escape(user)
                  )

    def format_current_playing(self, user: str) -> str:
        display = tr("now_playing", item=self.format_song_string(user))
        if self.thumbnail:
            thumbnail_html = '<img width="80" src="data:image/jpge;base64,' + \
                             self.thumbnail + '"/>'
            display += "<br />" + thumbnail_html

        return display

    def format_title(self) -> str:
        title = self.title if self.title else self.path
        if self.artist:
            return self.artist + " - " + title
        else:
            return title

    def display_type(self) -> str:
        return tr("file")

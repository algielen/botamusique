"""Anchored tmp-cache cleanup (util.clear_tmp_folder / get_size_folder)."""
import os
from configparser import ConfigParser

import pytest

from botamusique.util import clear_tmp_folder, get_size_folder, zipdir

MB = 1024 * 1024


def _make(store_root, name, content=b'x', age=0):
    path = store_root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if age:
        old = path.stat().st_atime - age
        os.utime(path, (old, old))
    return path


def test_size_zero_clears_all_files(tmp_path):
    _make(tmp_path, 'a.bin', b'x' * 10)
    _make(tmp_path, 'sub/b.bin', b'y' * 20)
    assert get_size_folder(str(tmp_path)) == 0  # bytes < 1 MB
    clear_tmp_folder(str(tmp_path), 0)
    assert list(tmp_path.rglob('*.*')) == []
    # directories are kept
    assert (tmp_path / 'sub').is_dir()


def test_size_minus_one_keeps_everything(tmp_path):
    _make(tmp_path, 'a.bin', b'x' * 10)
    clear_tmp_folder(str(tmp_path), -1)
    assert (tmp_path / 'a.bin').exists()


def test_oversized_cache_deletes_oldest_until_under_limit(tmp_path):
    _make(tmp_path, 'old.bin', b'x' * (2 * MB), age=100)
    _make(tmp_path, 'mid.bin', b'x' * (2 * MB), age=50)
    _make(tmp_path, 'new.bin', b'x' * (2 * MB), age=0)
    clear_tmp_folder(str(tmp_path), 3)  # 3 MB limit, 6 MB present
    assert not (tmp_path / 'old.bin').exists()
    assert not (tmp_path / 'mid.bin').exists()
    assert (tmp_path / 'new.bin').exists()


def test_under_limit_keeps_everything(tmp_path):
    _make(tmp_path, 'a.bin', b'x' * MB)
    clear_tmp_folder(str(tmp_path), 10)
    assert (tmp_path / 'a.bin').exists()


def test_symlinked_file_is_not_counted_or_deleted(tmp_path):
    target = tmp_path / 'target.bin'
    target.write_bytes(b'real')
    os.symlink(target, tmp_path / 'link.bin')
    store_root = tmp_path / 'cache'
    store_root.mkdir()
    os.symlink(target, store_root / 'link.bin')
    _make(store_root, 'real.bin', b'x' * 10)
    # link must not be counted (lstat) nor deleted through (store.delete rejects links)
    assert get_size_folder(str(store_root)) == 0
    clear_tmp_folder(str(store_root), 0)
    assert target.read_bytes() == b'real'
    assert (store_root / 'real.bin').exists() is False


@pytest.mark.skipif(os.name == 'nt', reason='POSIX symlink race')
def test_cleanup_cannot_be_redirected_by_a_swapped_directory(tmp_path, monkeypatch):
    root = tmp_path / 'cache'
    (root / 'sub').mkdir(parents=True)
    _make(root, 'sub/old.bin', b'x' * (2 * MB), age=100)
    outside = tmp_path / 'outside'
    outside.mkdir()
    victim = outside / 'victim.bin'
    victim.write_bytes(b'do not delete')

    from botamusique import util
    original_walk = util.LocalFiles.walk

    def racing_walk(self):
        # After the first (root) listing, swap 'sub' for a symlink to outside.
        first = True
        for rel, entries in original_walk(self):
            if first:
                first = False
                (root / 'sub').rename(root / 'old-sub')
                (root / 'sub').symlink_to(outside, target_is_directory=True)
            yield rel, entries

    monkeypatch.setattr(util.LocalFiles, 'walk', racing_walk)
    clear_tmp_folder(str(root), 0)
    # The pinned walk still saw the original 'sub'; the outside victim is untouched.
    assert victim.read_bytes() == b'do not delete'


def test_solve_filepath_returns_absolute_missing_path_unchanged(tmp_path):
    """An absolute path must be returned unchanged even when it does not exist yet.

    Regression: the old `path[0] == '/'` check treated Windows drive-letter
    paths (C:\\...) as relative and joined them onto the module directory, so
    downloads landed in a mangled path (observed as src/.../media/C#/...)
    while item.path kept the unsanitized colon path and never matched.

    solve_filepath lives in botamusique.util only; media.cache imports it
    from there (consolidated duplicate, handover A5).
    """
    from botamusique.media import cache as cache_module
    from botamusique.util import solve_filepath as util_solve_filepath

    assert cache_module.solve_filepath is util_solve_filepath

    missing = str(tmp_path / 'does-not-exist' / 'downloads')
    assert os.path.isabs(missing)
    assert not os.path.exists(missing)
    assert util_solve_filepath(missing) == missing


def test_zipdir_places_archive_inside_tmp_folder_without_trailing_separator(tmp_path):
    """Regression: zipdir built the archive path by concatenation, so a
    tmp_folder without a trailing separator put the ZIP next to the cache
    directory instead of inside it."""
    config = ConfigParser()
    config.add_section("bot")
    config.set("bot", "ignored_files", "")
    target = tmp_path / "track.mp3"
    target.write_bytes(b"audio")
    result = zipdir([str(target)], str(tmp_path), config, zipname_prefix="album")
    assert os.path.dirname(result) == str(tmp_path)
    assert os.path.basename(result).startswith("album_")
    assert result.endswith(".zip")
    assert os.path.exists(result)

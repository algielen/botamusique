import os
import subprocess
import sys

import pytest

from botamusique.localfiles import LocalFiles, UnsafePath, subprocess_input


@pytest.mark.parametrize('name', ['', '..', '../outside', 'a/../outside', '/outside',
                                 'C:/outside', 'C:outside', '//server/share',
                                 'a\\outside', 'a//b', './a', 'a:stream', 'a\x00b', '.. /file', 'a./file'])
def test_rejects_nonrelative_names(tmp_path, name):
    store = LocalFiles(tmp_path)
    with pytest.raises(UnsafePath):
        store.open(name, create=True)


def test_create_read_delete_and_collision(tmp_path):
    store = LocalFiles(tmp_path)
    with store.open('folder/song.mp3', create=True) as output:
        output.write(b'music')
    with pytest.raises(FileExistsError):
        store.open('folder/song.mp3', create=True)
    with store.open('folder/song.mp3') as source:
        assert source.read() == b'music'
    store.delete('folder/song.mp3')
    assert not (tmp_path / 'folder/song.mp3').exists()


def make_link(target, link, directory=False):
    try:
        os.symlink(target, link, target_is_directory=directory)
    except OSError:
        if os.name == 'nt' and directory:
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            pytest.skip('Creating symlinks requires OS privileges')


def test_linked_directory_is_not_scanned_or_used(tmp_path):
    root = tmp_path / 'music'
    root.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.mp3').write_bytes(b'secret')
    make_link(outside, root / 'escape', directory=True)
    store = LocalFiles(root)
    assert 'escape' not in store.folders().values()
    for operation in [lambda: store.open('escape/secret.mp3'),
                      lambda: store.open('escape/new.mp3', create=True),
                      lambda: store.delete('escape/secret.mp3')]:
        with pytest.raises((OSError, UnsafePath)):
            operation()
    assert (outside / 'secret.mp3').read_bytes() == b'secret'
    assert not (outside / 'new.mp3').exists()


def test_even_links_inside_root_are_rejected(tmp_path):
    (tmp_path / 'actual').mkdir()
    make_link(tmp_path / 'actual', tmp_path / 'alias', directory=True)
    with pytest.raises((OSError, UnsafePath)):
        LocalFiles(tmp_path).open('alias/song.mp3', create=True)


def test_linked_root_is_rejected(tmp_path):
    (tmp_path / 'actual').mkdir()
    make_link(tmp_path / 'actual', tmp_path / 'alias', directory=True)
    with pytest.raises((OSError, UnsafePath)):
        LocalFiles(tmp_path / 'alias').open('song.mp3', create=True)


def test_linked_file_is_never_read_or_overwritten(tmp_path):
    (tmp_path / 'target.mp3').write_bytes(b'original')
    make_link(tmp_path / 'target.mp3', tmp_path / 'alias.mp3')
    store = LocalFiles(tmp_path)
    with pytest.raises((OSError, UnsafePath)):
        store.open('alias.mp3')
    with pytest.raises((OSError, UnsafePath)):
        store.open('alias.mp3', create=True)
    assert (tmp_path / 'target.mp3').read_bytes() == b'original'


def test_hardlinked_file_is_rejected(tmp_path):
    (tmp_path / 'target.mp3').write_bytes(b'original')
    os.link(tmp_path / 'target.mp3', tmp_path / 'alias.mp3')
    with pytest.raises(UnsafePath):
        LocalFiles(tmp_path).open('alias.mp3')


def test_subprocess_reads_the_secured_open_file(tmp_path):
    store = LocalFiles(tmp_path)
    with store.open('song.mp3', create=True) as output:
        output.write(b'music')
    with store.open('song.mp3') as source:
        name, options = subprocess_input(source)
        result = subprocess.run([sys.executable, '-c',
                                 'import sys; print(open(sys.argv[1], "rb").read().decode())',
                                 name or store.path('song.mp3')],
                                check=True, capture_output=True, **options)
    assert result.stdout.strip() == b'music'


@pytest.mark.skipif(os.name != 'nt', reason='Windows handle sharing semantics')
def test_windows_pins_parent_and_file_against_replacement(tmp_path):
    store = LocalFiles(tmp_path)
    with store.open('folder/song.mp3', create=True) as output:
        output.write(b'music')
    with store.parent('folder/song.mp3'):
        with pytest.raises(OSError):
            (tmp_path / 'folder').rename(tmp_path / 'moved')
    with store.open('folder/song.mp3'):
        with pytest.raises(OSError):
            (tmp_path / 'folder').rename(tmp_path / 'moved')
        with pytest.raises(OSError):
            (tmp_path / 'folder/song.mp3').write_bytes(b'changed')
        with pytest.raises(OSError):
            (tmp_path / 'folder/song.mp3').unlink()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX directory descriptor semantics')
def test_parent_replacement_cannot_redirect_an_open_operation(tmp_path, monkeypatch):
    root = tmp_path / 'music'
    (root / 'folder').mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    original_open = os.open

    def racing_open(path, flags, *args, **kwargs):
        if path == 'song.mp3':
            (root / 'folder').rename(root / 'old-folder')
            (root / 'folder').symlink_to(outside, target_is_directory=True)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, 'open', racing_open)
    with LocalFiles(root).open('folder/song.mp3', create=True) as output:
        output.write(b'music')
    assert not (outside / 'song.mp3').exists()
    assert (root / 'old-folder/song.mp3').read_bytes() == b'music'


def test_walk_lists_nested_dirs_and_files_anchored(tmp_path):
    root = tmp_path / 'music'
    (root / 'a' / 'b').mkdir(parents=True)
    (root / 'a' / 'song.mp3').write_bytes(b'x')
    (root / 'a' / 'b' / 'deep.mp3').write_bytes(b'y')
    (root / 'top.mp3').write_bytes(b'z')
    store = LocalFiles(root)
    seen = {rel: sorted(name for name, _ in entries) for rel, entries in store.walk()}
    assert seen == {'.': ['a', 'top.mp3'], 'a': ['b', 'song.mp3'], 'a/b': ['deep.mp3']}
    assert set(store.folders().values()) == {'.', 'a', 'a/b'}
    assert sorted(store.listdir('a')) == ['b', 'song.mp3']
    assert store.stat('a/b/deep.mp3').st_size == 1


def test_walk_skips_linked_directories(tmp_path):
    root = tmp_path / 'music'
    root.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.mp3').write_bytes(b'secret')
    make_link(outside, root / 'escape', directory=True)
    store = LocalFiles(root)
    seen = [rel for rel, _ in store.walk()]
    assert seen == ['.']
    assert 'escape' not in store.folders().values()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX directory descriptor semantics')
def test_walk_cannot_be_redirected_by_a_replaced_directory(tmp_path, monkeypatch):
    root = tmp_path / 'music'
    (root / 'folder').mkdir(parents=True)
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'secret.mp3').write_bytes(b'secret')
    store = LocalFiles(root)
    original_listdir = os.listdir

    def racing_listdir(fd, *args, **kwargs):
        names = original_listdir(fd, *args, **kwargs)
        if names == ['folder']:
            (root / 'folder').rename(root / 'old-folder')
            (root / 'folder').symlink_to(outside, target_is_directory=True)
        return names

    monkeypatch.setattr(os, 'listdir', racing_listdir)
    seen = [rel for rel, _ in store.walk()]
    # 'folder' was swapped for a symlink during the root listing; the anchored
    # walk refuses to follow it (no-follow open/stat), so only the root is
    # yielded and nothing from outside is enumerated.
    assert seen == ['.']
    assert (outside / 'secret.mp3').read_bytes() == b'secret'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX directory descriptor semantics')
def test_delete_detects_leaf_replaced_between_open_and_unlink(tmp_path, monkeypatch):
    store = LocalFiles(tmp_path)
    with store.open('song.mp3', create=True) as output:
        output.write(b'music')
    original_open = os.open
    original_unlink = os.unlink

    def racing_unlink(path, *args, **kwargs):
        # Attacker renames a different file over the leaf before the unlink.
        os.rename(tmp_path / 'song.mp3', tmp_path / 'moved.mp3')
        (tmp_path / 'song.mp3').write_bytes(b'attacker')
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, 'unlink', racing_unlink)
    with pytest.raises(UnsafePath):
        store.delete('song.mp3')
    # The validated inode was not the one unlinked: it is still linked.
    assert (tmp_path / 'moved.mp3').read_bytes() == b'music'


@pytest.mark.skipif(os.name != 'nt', reason='Windows delete-by-handle semantics')
def test_windows_delete_removes_exactly_the_opened_file(tmp_path):
    store = LocalFiles(tmp_path)
    with store.open('song.mp3', create=True) as output:
        output.write(b'music')
    store.delete('song.mp3')
    assert not (tmp_path / 'song.mp3').exists()
    with pytest.raises(FileNotFoundError):
        store.delete('song.mp3')
    (tmp_path / 'dir').mkdir()
    with pytest.raises(UnsafePath):
        store.delete('dir')


@pytest.mark.skipif(os.name != 'nt', reason='Windows junction handling')
def test_windows_delete_rejects_junction_leaf(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'victim.mp3').write_bytes(b'victim')
    make_link(outside / 'victim.mp3', tmp_path / 'link.mp3')
    store = LocalFiles(tmp_path)
    with pytest.raises((OSError, UnsafePath)):
        store.delete('link.mp3')
    assert (outside / 'victim.mp3').read_bytes() == b'victim'


@pytest.mark.skipif(os.name != 'nt', reason='Windows ancestor pinning')
def test_windows_open_retains_ancestor_pin_until_close(tmp_path):
    store = LocalFiles(tmp_path)
    with store.open('folder/song.mp3', create=True) as output:
        output.write(b'music')
    source = store.open('folder/song.mp3')
    try:
        # While the file is open, the pinned ancestors cannot be renamed or
        # converted to reparse points — ffmpeg reopens the path by name.
        with pytest.raises(OSError):
            (tmp_path / 'folder').rename(tmp_path / 'moved')
        assert source.read() == b'music'
    finally:
        source.close()
    # After close the pin is released.
    (tmp_path / 'folder').rename(tmp_path / 'moved')
    assert (tmp_path / 'moved' / 'song.mp3').exists()


def test_opened_file_remains_usable_as_stream(tmp_path):
    store = LocalFiles(tmp_path)
    with store.open('song.mp3', create=True) as output:
        output.write(b'music')
    with store.open('song.mp3') as source:
        assert source.fileno() >= 0
        assert source.read() == b'music'

"""Local media storage. Names from requests are never filesystem capabilities."""

import ctypes
import hashlib
import os
import stat
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path, PureWindowsPath

FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_DIRECTORY = 0x10

# Windows API constants
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_DELETE_ACCESS = 0x00010000
_FILE_READ_ATTRIBUTES = 0x0080
_FILE_SHARE_READ = 0x00000001
_OPEN_EXISTING = 3
_CREATE_ALWAYS = 1
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_DISPOSITION_INFO_EX = 21
FILE_DISPOSITION_DELETE = 0x00000001
FILE_DISPOSITION_POSIX_SEMANTICS = 0x00000002


def _windows_api():
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    kernel.GetFileInformationByHandle.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                  wintypes.LPVOID, wintypes.DWORD]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    return kernel


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ('dwFileAttributes', wintypes.DWORD),
        ('ftCreationTime', wintypes.FILETIME),
        ('ftLastAccessTime', wintypes.FILETIME),
        ('ftLastWriteTime', wintypes.FILETIME),
        ('dwVolumeSerialNumber', wintypes.DWORD),
        ('nFileSizeHigh', wintypes.DWORD),
        ('nFileSizeLow', wintypes.DWORD),
        ('nNumberOfLinks', wintypes.DWORD),
        ('nFileIndexHigh', wintypes.DWORD),
        ('nFileIndexLow', wintypes.DWORD),
    ]


class _FileDispositionInfoEx(ctypes.Structure):
    _fields_ = [('flags', wintypes.DWORD)]


class UnsafePath(ValueError):
    pass


def relative_parts(name: str) -> list[str]:
    if not isinstance(name, str) or not name or '\x00' in name or '\\' in name:
        raise UnsafePath('Invalid relative name')
    if name.startswith('/') or PureWindowsPath(name).drive:
        raise UnsafePath('Absolute paths are forbidden')
    parts = name.split('/')
    if any(p in ('', '.', '..') or ':' in p or p.rstrip(' .') != p for p in parts):
        raise UnsafePath('Invalid path component')
    return parts


def _check(path):
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or is_reparse(info):
        raise UnsafePath('Links and reparse points are forbidden')
    return info


def is_reparse(info) -> bool:
    return bool(getattr(info, 'st_file_attributes', 0) & FILE_ATTRIBUTE_REPARSE_POINT)


def is_safe_dir(info) -> bool:
    """True for a plain directory: not a link, not a reparse point."""
    return (stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            and not is_reparse(info))


class _Pin:
    """A pinned directory chain: a POSIX directory fd, or Windows
    deny-write/delete handles that keep the ancestors from being renamed
    or converted into reparse points while held."""

    def __init__(self):
        self.fd = None
        self.handles = []
        self.kernel = None

    def release(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        if self.handles:
            # Invariant: handles are only ever populated on Windows, where self.kernel
            # is set at the same time (see _open_chain); ty cannot correlate the two.
            for handle in reversed(self.handles):
                self.kernel.CloseHandle(handle)  # ty: ignore[missing-union-attribute]
            self.handles = []


class PinnedFile:
    """File object that keeps its Windows ancestor pin alive until close().

    On Windows a subprocess reopens the media path by name, so the ancestor
    pinning handles must outlive LocalFiles.open(); they are released when
    the file is closed (the bot holds the input open for the whole playback).
    """

    def __init__(self, fileobj, pin):
        self._fileobj = fileobj
        self._pin = pin

    def __getattr__(self, item):
        return getattr(self._fileobj, item)

    def close(self):
        try:
            self._fileobj.close()
        finally:
            self._pin.release()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class LocalFiles:

    def __init__(self, root: str | Path):
        self.root = Path(os.path.abspath(root))

    def path(self, name: str) -> str:
        parts = relative_parts(name)
        # Inspect the configured root's ancestors too; resolve() would hide links.
        current = Path(self.root.anchor)
        for part in (*self.root.parts[1:], *parts):
            current /= part
            try:
                _check(current)
            except FileNotFoundError:
                continue
        return str(self.root.joinpath(*parts))

    def _open_chain(self, parts, create=False):
        """Open and pin the directory chain root/parts (each verified to be a
        plain directory). Returns the _Pin: on POSIX the dir fd of the last
        component, on Windows the deny-write/delete handles for the chain."""
        pin = _Pin()
        if os.name == 'nt':
            kernel = _windows_api()
            pin.kernel = kernel
            current = Path(self.root.anchor)
            try:
                for part in (*self.root.parts[1:], *parts):
                    current /= part
                    if create and not current.exists():
                        current.mkdir()
                    handle = kernel.CreateFileW(str(current), _GENERIC_READ, _FILE_SHARE_READ,
                                                None, _OPEN_EXISTING,
                                                _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT, None)
                    if handle == wintypes.HANDLE(-1).value:
                        raise ctypes.WinError(ctypes.get_last_error())
                    pin.handles.append(handle)
                    info = _check(current)
                    if not stat.S_ISDIR(info.st_mode):
                        raise UnsafePath('Expected a directory')
                return pin
            except BaseException:
                pin.release()
                raise
        else:
            fd = os.open(self.root.anchor, os.O_RDONLY | os.O_DIRECTORY)
            pin.fd = fd
            try:
                for part in (*self.root.parts[1:], *parts):
                    if create:
                        try:
                            os.mkdir(part, dir_fd=fd)
                        except FileExistsError:
                            pass
                    new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    os.close(fd)
                    fd = new
                    pin.fd = fd
                return pin
            except BaseException:
                pin.release()
                raise

    @contextmanager
    def parent(self, name, create=False):
        """Pin parent directories; POSIX operations use no-follow directory FDs."""
        parts = relative_parts(name)
        pin = self._open_chain(parts[:-1], create=create)
        try:
            if os.name == 'nt':
                yield None, str(self.root.joinpath(*parts))
            else:
                yield pin.fd, parts[-1]
        finally:
            pin.release()

    def open(self, name, create=False):
        parts = relative_parts(name)
        pin = self._open_chain(parts[:-1], create=create)
        leaf = parts[-1]
        fd = None
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL if create else os.O_RDONLY
            if os.name == 'nt':
                import msvcrt
                kernel = _windows_api()
                path = str(self.root.joinpath(*parts))
                handle = kernel.CreateFileW(path, _GENERIC_WRITE if create else _GENERIC_READ,
                                            _FILE_SHARE_READ, None, _CREATE_ALWAYS if create else _OPEN_EXISTING,
                                            _FILE_FLAG_OPEN_REPARSE_POINT, None)
                if handle == wintypes.HANDLE(-1).value:
                    error = ctypes.get_last_error()
                    if error in (80, 183):
                        raise FileExistsError(path)
                    raise ctypes.WinError(error)
                try:
                    fd = msvcrt.open_osfhandle(handle, flags & (os.O_RDONLY | os.O_WRONLY) | os.O_BINARY)
                except BaseException:
                    kernel.CloseHandle(handle)
                    raise
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or is_reparse(info)):
                    raise UnsafePath('Only regular files with one hard link are allowed')
                fileobj = os.fdopen(fd, 'wb' if create else 'rb')
                fd = None
                # Retain the ancestor pin until the file is closed: ffmpeg
                # reopens the media path by name for the whole playback.
                return PinnedFile(fileobj, pin)
            else:
                # leaf is validated by relative_parts (no absolute/traversal/link
                # components) and opened relative to the pinned dir FD with
                # O_NOFOLLOW, so it cannot escape the root.
                # codeql[py/path-injection]
                fd = os.open(leaf, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=pin.fd)
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or is_reparse(info)):
                    raise UnsafePath('Only regular files with one hard link are allowed')
                fileobj = os.fdopen(fd, 'wb' if create else 'rb')
                fd = None
                pin.release()
                return fileobj
        except BaseException:
            if fd is not None:
                os.close(fd)
            pin.release()
            raise

    def delete(self, name):
        """Delete one regular file, validated on the exact inode that is removed.

        POSIX: open the leaf no-follow via the pinned parent FD, validate by
        fstat, unlinkat; a post-unlink fstat detects a leaf replaced between
        open and unlink. Windows: delete by handle (FILE_DISPOSITION_INFO_EX
        with POSIX semantics), which removes exactly the opened inode.
        """
        parts = relative_parts(name)
        pin = self._open_chain(parts[:-1])
        leaf = parts[-1]
        try:
            if pin.fd is not None:
                # leaf sanitized by relative_parts, opened via pinned dir FD with O_NOFOLLOW
                # O_NOFOLLOW/O_NONBLOCK/dir_fd are POSIX-only; this path only runs on
                # Linux (ty checks against the Windows os stubs on dev machines).
                # codeql[py/path-injection]
                fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=pin.fd)  # ty: ignore[missing-attribute]
                try:
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                            or is_reparse(info)):
                        raise UnsafePath('Only regular files may be deleted')
                    os.unlink(leaf, dir_fd=pin.fd)
                    if os.fstat(fd).st_nlink != 0:
                        # The directory entry was replaced between open and
                        # unlink; the validated inode is still linked.
                        raise UnsafePath('Directory entry was replaced before deletion')
                finally:
                    os.close(fd)
            else:
                self._delete_by_handle(str(self.root.joinpath(*parts)))
        finally:
            pin.release()

    def _delete_by_handle(self, path):
        kernel = _windows_api()
        handle = kernel.CreateFileW(path, _DELETE_ACCESS | _FILE_READ_ATTRIBUTES,
                                   _FILE_SHARE_READ, None, _OPEN_EXISTING,
                                   _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS, None)
        if handle == wintypes.HANDLE(-1).value:
            error = ctypes.get_last_error()
            if error == 2:
                raise FileNotFoundError(path)
            raise ctypes.WinError(error)
        try:
            info = _BY_HANDLE_FILE_INFORMATION()
            if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
                raise ctypes.WinError(ctypes.get_last_error())
            if (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY
                    or info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT
                    or info.nNumberOfLinks != 1):
                raise UnsafePath('Only regular files with one hard link may be deleted')
            # Delete-by-handle: marks exactly this opened inode for deletion,
            # which completes when the handle closes (a renamed replacement
            # cannot be unlinked instead, closing the validate-then-unlink race).
            disposition = _FileDispositionInfoEx(
                FILE_DISPOSITION_DELETE | FILE_DISPOSITION_POSIX_SEMANTICS)
            if not kernel.SetFileInformationByHandle(
                    handle, FILE_DISPOSITION_INFO_EX, ctypes.byref(disposition),
                    ctypes.sizeof(disposition)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(handle)

    def scandir(self, name='.'):
        """List (entry_name, lstat_info) of one directory with the whole chain pinned."""
        parts = [] if name in ('.', '') else relative_parts(name)
        pin = self._open_chain(parts)
        try:
            if pin.fd is not None:
                return [(entry, os.stat(entry, dir_fd=pin.fd, follow_symlinks=False))
                        for entry in os.listdir(pin.fd)]
            path = str(self.root.joinpath(*parts)) if parts else str(self.root)
            # DirEntry.stat() does not fill st_nlink on Windows; lstat does.
            return [(entry.name, os.lstat(os.path.join(path, entry.name)))
                    for entry in os.scandir(path)]
        finally:
            pin.release()

    def listdir(self, name='.') -> list[str]:
        return [entry for entry, _ in self.scandir(name)]

    def walk(self):
        """Yield (relative_posix_dir, entries) for every directory, each
        enumerated while its directory chain is pinned."""
        yield from self._walk([])

    def _walk(self, parts):
        rel = '/'.join(parts) if parts else '.'
        try:
            entries = self.scandir(rel)
        except (OSError, UnsafePath):
            # The directory vanished or is no longer a plain directory (e.g.
            # replaced by a link mid-walk): skip this subtree safely.
            return
        yield rel, entries
        for entry, info in entries:
            if is_safe_dir(info):
                yield from self._walk(parts + [entry])

    def stat(self, name):
        """lstat of one entry with the parent chain pinned."""
        parts = relative_parts(name)
        pin = self._open_chain(parts[:-1])
        leaf = parts[-1]
        try:
            if pin.fd is not None:
                return os.stat(leaf, dir_fd=pin.fd, follow_symlinks=False)
            return _check(str(self.root.joinpath(*parts)))
        finally:
            pin.release()

    def folders(self) -> dict[str, str]:
        result = {folder_id('.'): '.'}
        for rel, _ in self.walk():
            if rel != '.':
                result[folder_id(rel)] = rel
        return result


def folder_id(name):
    return hashlib.sha256(name.encode()).hexdigest()


def subprocess_input(stream):
    if os.name == 'nt':
        return None, {}
    prefix = '/proc/self/fd' if os.path.isdir('/proc/self/fd') else '/dev/fd'
    return f'{prefix}/{stream.fileno()}', {'pass_fds': (stream.fileno(),)}


def cache_location(root, path):
    """Convert an internal cached-download path to a bounded storage reference."""
    root = os.path.abspath(root)
    path = os.path.abspath(path)
    try:
        contained = os.path.commonpath([root, path]) == root
    except ValueError:
        contained = False
    if not contained:
        raise UnsafePath('Download is outside the cache')
    relative = os.path.relpath(path, root).replace(os.sep, '/')
    relative_parts(relative)
    return LocalFiles(root), relative

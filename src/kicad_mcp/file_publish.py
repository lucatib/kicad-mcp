"""Publish complete output files without weakening destination access controls.

Staging beside the destination lets us publish a complete file atomically.
A rename installs the staged file with its own metadata. For example, a file
created with mode 0644 could replace a private 0600 report. Preserving access
requires checking ownership and ACLs as well as mode bits, so we leave the
original in place if the platform cannot verify equivalent access controls.
"""

from __future__ import annotations

import ctypes
import errno
import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path


def _supports_private_directories(platform: str, version: tuple[int, ...]) -> bool:
    # These CPython security releases made mkdir(mode=0o700) create a private DACL.
    minimum = {(3, 10): 15, (3, 11): 10, (3, 12): 4}
    return platform != "win32" or version[2] >= minimum.get(version[:2], 0)


def _windows_has_acls(directory: Path) -> bool:
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    volume_path = kernel.GetVolumePathNameW
    volume_path.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    volume_path.restype = wintypes.BOOL
    volume_information = kernel.GetVolumeInformationW
    volume_information.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, wintypes.DWORD,
    ]
    volume_information.restype = wintypes.BOOL
    parent = str(directory.resolve(strict=True))
    root = ctypes.create_unicode_buffer(max(260, len(parent) + 2))
    if not volume_path(parent, root, len(root)):
        raise ctypes.WinError(ctypes.get_last_error())
    flags = wintypes.DWORD()
    if not volume_information(root, None, 0, None, None, ctypes.byref(flags), None, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return bool(flags.value & 0x8)  # FILE_PERSISTENT_ACLS


def private_mkdtemp(*, prefix: str, directory: Path | None = None) -> Path:
    """Keep output private while KiCad or the editor is writing it."""
    parent = Path(tempfile.gettempdir()) if directory is None else directory
    if sys.platform == "win32":
        if not _supports_private_directories(sys.platform, sys.version_info[:3]):
            raise OSError("Private staging on Windows requires Python 3.10.15, 3.11.10, 3.12.4, or newer.")
        if not _windows_has_acls(parent):
            raise PermissionError("Private staging requires a volume that enforces ACLs.")
    folder = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    if os.name == "posix":
        try:
            info = folder.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
                raise PermissionError("The staging directory does not have private permissions.")
            # An inherited macOS ACL can grant access even with mode 0700.
            if sys.platform == "darwin" and _macos_acl(ctypes.CDLL(None, use_errno=True), folder) is not None:
                raise PermissionError("The staging directory inherited a macOS ACL. Choose a different folder.")
        except OSError:
            with suppress(OSError):
                folder.rmdir()
            raise
    return folder


@contextmanager
def private_staging(*, prefix: str, directory: Path):
    folder = private_mkdtemp(prefix=prefix, directory=directory)
    try:
        yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _linux_access(path: Path) -> dict[str, bytes]:
    return {key: os.getxattr(path, key) for key in os.listxattr(path)
            if key.startswith(("system.", "security."))}


def _macos_acl(libc, path: Path) -> bytes | None:
    get = libc.acl_get_file
    get.argtypes = [ctypes.c_char_p, ctypes.c_int]
    get.restype = ctypes.c_void_p
    size = libc.acl_size
    size.argtypes = [ctypes.c_void_p]
    size.restype = ctypes.c_ssize_t
    # The binary representation retains flags that the text formatter omits.
    copy = libc.acl_copy_ext
    copy.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ssize_t]
    copy.restype = ctypes.c_ssize_t
    free = libc.acl_free
    free.argtypes = [ctypes.c_void_p]
    free.restype = ctypes.c_int

    acl = get(os.fsencode(path), 0x100)  # ACL_TYPE_EXTENDED
    if not acl:
        error = ctypes.get_errno()
        if error == errno.ENOENT:
            path.stat()  # Distinguish an absent ACL from a missing file.
            return None
        raise OSError(error, "Could not inspect the destination ACL", str(path))

    try:
        length = size(acl)
        if length <= 0:
            error = ctypes.get_errno()
            raise OSError(error, "Could not compare the destination ACL", str(path))
        buffer = ctypes.create_string_buffer(length)
        if copy(buffer, acl, length) != length:
            error = ctypes.get_errno()
            raise OSError(error, "Could not serialize the destination ACL", str(path))
        return buffer.raw
    finally:
        free(acl)


def _copy_macos_acl(source: Path, staged: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    expected = _macos_acl(libc, source)
    copy_acl = libc.copyfile
    copy_acl.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint]
    copy_acl.restype = ctypes.c_int
    if copy_acl(os.fsencode(source), os.fsencode(staged), None, 1) != 0:  # COPYFILE_ACL
        error = ctypes.get_errno()
        raise OSError(error, "Could not copy the destination ACL", str(source))
    if _macos_acl(libc, staged) != expected:
        raise PermissionError(f"Could not preserve the complete ACL on {source.name}.")


def _copy_posix_access(source: Path, staged: Path, info: os.stat_result) -> None:
    if not os.access(source, os.W_OK):
        raise PermissionError(f"{source.name} is read-only.")
    mode = stat.S_IMODE(info.st_mode)
    if mode & ~0o777:
        raise PermissionError(f"Cannot replace {source.name} with special permission bits.")
    fresh = staged.stat()
    if (fresh.st_uid, fresh.st_gid) != (info.st_uid, info.st_gid):
        os.chown(staged, info.st_uid, info.st_gid)
    os.chmod(staged, mode)
    if sys.platform.startswith("linux"):
        expected = _linux_access(source)
        # A new payload cannot inherit an executable capability or integrity signature.
        if {"security.capability", "security.ima", "security.evm"} & expected.keys():
            raise PermissionError(f"Cannot preserve access controls for {source.name}.")
        current = _linux_access(staged)
        for key in current.keys() - expected.keys():
            os.removexattr(staged, key)
        for key, value in expected.items():
            if current.get(key) != value:
                os.setxattr(staged, key, value)
        if _linux_access(staged) != expected:
            raise PermissionError(f"Could not preserve access attributes on {source.name}.")
    elif sys.platform == "darwin":
        _copy_macos_acl(source, staged)
    else:
        raise PermissionError(f"Cannot preserve ACLs on {sys.platform}.")
    actual = staged.stat()
    if (actual.st_uid, actual.st_gid, stat.S_IMODE(actual.st_mode)) != (info.st_uid, info.st_gid, mode):
        raise PermissionError(f"Could not preserve ownership and mode on {source.name}.")


def _copy_windows_access(source: Path, staged: Path) -> None:
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    get = security.GetFileSecurityW
    get.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    get.restype = wintypes.BOOL
    set_security = security.SetFileSecurityW
    set_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
    set_security.restype = wintypes.BOOL
    basic_fields = 0x17  # Owner, primary group, DACL and mandatory integrity label.
    # Resource attributes and central policy can restrict access on managed
    # shares. Verify those fields too, even if setting them requires privileges.
    access_fields = basic_fields | 0x20 | 0x40

    def descriptor(path: Path, fields: int) -> bytes:
        size = wintypes.DWORD()
        get(str(path), fields, None, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(size.value)
        if not get(str(path), fields, buffer, size.value, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.raw[:size.value]

    expected_access = descriptor(source, access_fields)
    expected = descriptor(source, basic_fields)
    if descriptor(staged, basic_fields) != expected:
        protected = int.from_bytes(expected[2:4], "little") & 0x1000  # SE_DACL_PROTECTED
        inheritance = 0x80000000 if protected else 0x20000000
        if not set_security(str(staged), basic_fields | inheritance, ctypes.create_string_buffer(expected)):
            raise ctypes.WinError(ctypes.get_last_error())
    if descriptor(staged, access_fields) != expected_access or descriptor(source, access_fields) != expected_access:
        raise PermissionError(f"Could not verify the security descriptor on {source.name}.")


def _publish_new_file(staged: Path, destination: Path) -> None:
    """Publish a complete file only if the destination is still free."""
    if sys.platform == "win32":
        # Windows rename already refuses to overwrite an existing entry.
        staged.rename(destination)
        return

    try:
        # A POSIX rename could overwrite a file created after the existence
        # check. A hard link publishes the staged bytes only if the name is free.
        os.link(staged, destination)
        return
    except OSError as exc:
        if exc.errno not in (errno.ENOTSUP, errno.ENOSYS, errno.EPERM):
            raise
        # Where hard links are unavailable, an exclusive rename keeps the
        # same guarantee without writing partial output to the destination.
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            rename = libc.renameat2
            rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            status = rename(-100, os.fsencode(staged), -100, os.fsencode(destination), 1)  # AT_FDCWD, RENAME_NOREPLACE
        elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
            rename = libc.renamex_np
            rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            rename.restype = ctypes.c_int
            status = rename(os.fsencode(staged), os.fsencode(destination), 4)  # RENAME_EXCL
        else:
            raise
        if status != 0:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), str(destination)) from exc


def publish_file(staged: Path, destination: Path) -> None:
    """Publish a staged file with the last verified destination access controls.

    Callers should avoid concurrent out-of-band writes to the destination.
    The metadata check and final rename are separate filesystem operations.
    """
    try:
        info = destination.lstat()
    except FileNotFoundError:
        _publish_new_file(staged, destination)
        return
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError(f"{destination.name} is not a regular output file.")
    if sys.platform == "win32":
        # Even identical security descriptors cannot preserve per-file encryption.
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_ENCRYPTED:
            raise PermissionError(f"{destination.name} is EFS-encrypted. Choose another destination.")
        if not os.access(destination, os.W_OK):
            raise PermissionError(f"{destination.name} is read-only.")
        _copy_windows_access(destination, staged)
    else:
        _copy_posix_access(destination, staged, info)
    latest = destination.lstat()
    if (latest.st_dev, latest.st_ino, latest.st_ctime_ns) != (info.st_dev, info.st_ino, info.st_ctime_ns):
        raise PermissionError(f"{destination.name} changed during publication. Retry.")
    staged.replace(destination)

"""Publish complete output files without weakening destination access controls."""

from __future__ import annotations

import ctypes
import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


def _supports_private_directories(platform: str, version: tuple[int, ...]) -> bool:
    # These CPython security releases made mkdir(mode=0o700) create a private DACL.
    minimum = {(3, 10): 15, (3, 11): 10, (3, 12): 4}
    return platform != "win32" or version[2] >= minimum.get(version[:2], 0)


def private_mkdtemp(*, prefix: str, directory: Path | None = None) -> Path:
    if not _supports_private_directories(sys.platform, sys.version_info[:3]):
        raise OSError("Private staging on Windows requires Python 3.10.15, 3.11.10, 3.12.4, or newer.")
    return Path(tempfile.mkdtemp(prefix=prefix, dir=directory))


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
        copy_acl = ctypes.CDLL(None, use_errno=True).copyfile
        copy_acl.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint]
        copy_acl.restype = ctypes.c_int
        if copy_acl(os.fsencode(source), os.fsencode(staged), None, 1) != 0:  # COPYFILE_ACL
            error = ctypes.get_errno()
            raise OSError(error, "Could not copy the destination ACL", str(source))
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
    fields = 0x17  # Owner, primary group, DACL and mandatory integrity label.

    def descriptor(path: Path) -> bytes:
        size = wintypes.DWORD()
        get(str(path), fields, None, 0, ctypes.byref(size))
        if not size.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buffer = ctypes.create_string_buffer(size.value)
        if not get(str(path), fields, buffer, size.value, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.raw[:size.value]

    expected = descriptor(source)
    if descriptor(staged) != expected:
        protected = int.from_bytes(expected[2:4], "little") & 0x1000  # SE_DACL_PROTECTED
        inheritance = 0x80000000 if protected else 0x20000000
        if not set_security(str(staged), fields | inheritance, ctypes.create_string_buffer(expected)):
            raise ctypes.WinError(ctypes.get_last_error())
    if descriptor(staged) != expected:
        raise PermissionError(f"Could not preserve the security descriptor on {source.name}.")


def publish_file(staged: Path, destination: Path) -> None:
    """Publish a staged file, preserving access or refusing the replacement."""
    try:
        info = destination.lstat()
    except FileNotFoundError:
        # Both operations fail if another writer claims this name first.
        if sys.platform == "win32":
            staged.rename(destination)
        else:
            os.link(staged, destination)
        return
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError(f"{destination.name} is not a regular output file.")
    if sys.platform == "win32":
        if not os.access(destination, os.W_OK):
            raise PermissionError(f"{destination.name} is read-only.")
        _copy_windows_access(destination, staged)
    else:
        _copy_posix_access(destination, staged, info)
    latest = destination.lstat()
    if (latest.st_dev, latest.st_ino, latest.st_ctime_ns) != (info.st_dev, info.st_ino, info.st_ctime_ns):
        raise PermissionError(f"{destination.name} changed during publication. Retry.")
    staged.replace(destination)

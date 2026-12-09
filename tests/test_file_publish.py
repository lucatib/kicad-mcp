import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_mcp import file_publish


@pytest.mark.parametrize(
    ("version", "supported"),
    [((3, 10, 14), False), ((3, 10, 15), True), ((3, 11, 9), False), ((3, 11, 10), True),
     ((3, 12, 3), False), ((3, 12, 4), True), ((3, 13, 0), True)],
)
def test_windows_private_directory_support_matches_cpython_backports(version, supported):
    assert file_publish._supports_private_directories("win32", version) == supported


@pytest.mark.skipif(os.name != "posix", reason="checks POSIX symlinks")
def test_publish_refuses_symlink_destination(tmp_path):
    target = tmp_path / "target"
    target.write_text("unchanged")
    output = tmp_path / "output"
    output.symlink_to(target)
    staged = tmp_path / "staged"
    staged.write_text("new")

    with pytest.raises(PermissionError, match="regular output"):
        file_publish.publish_file(staged, output)

    assert target.read_text() == "unchanged"
    assert output.is_symlink()


@pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("setfacl"),
                    reason="requires Linux POSIX ACL tooling")
def test_publish_preserves_named_acl_ownership_and_mode(tmp_path):
    output = tmp_path / "output"
    output.write_text("old")
    try:
        subprocess.run(["setfacl", "-m", "u:65534:r--", str(output)], check=True, capture_output=True)
    except subprocess.CalledProcessError:
        pytest.skip("test filesystem does not support POSIX ACLs")
    acl = os.getxattr(output, "system.posix_acl_access")
    old = output.stat()
    staged = tmp_path / "staged"
    staged.write_text("new")

    file_publish.publish_file(staged, output)

    assert output.read_text() == "new"
    assert os.getxattr(output, "system.posix_acl_access") == acl
    assert (output.stat().st_uid, output.stat().st_gid, stat.S_IMODE(output.stat().st_mode)) == (
        old.st_uid, old.st_gid, stat.S_IMODE(old.st_mode),
    )


def test_windows_staging_refuses_a_volume_without_acls(tmp_path, monkeypatch):
    monkeypatch.setattr(file_publish.sys, "platform", "win32")
    monkeypatch.setattr(file_publish, "_supports_private_directories", lambda *args: True)
    monkeypatch.setattr(file_publish, "_windows_has_acls", lambda path: False)
    with pytest.raises(PermissionError, match="volume that enforces ACLs"):
        file_publish.private_mkdtemp(prefix="test-", directory=tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="checks Linux renameat2")
def test_new_output_on_linux_when_hard_links_are_unavailable(tmp_path, monkeypatch):
    import errno

    staged = tmp_path / "staged"
    staged.write_text("new")
    output = tmp_path / "output"

    def no_links(*args):
        raise OSError(errno.EPERM, "hard links unavailable")

    monkeypatch.setattr(file_publish.os, "link", no_links)
    file_publish.publish_file(staged, output)
    assert output.read_text() == "new"
    assert not staged.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="checks Linux renameat2")
def test_new_output_fallback_does_not_replace_another_writer(tmp_path, monkeypatch):
    import errno

    staged = tmp_path / "staged"
    staged.write_text("new")
    output = tmp_path / "output"

    def claimed_then_no_links(*args):
        output.write_text("other writer")
        raise OSError(errno.EPERM, "hard links unavailable")

    monkeypatch.setattr(file_publish.os, "link", claimed_then_no_links)
    with pytest.raises(FileExistsError):
        file_publish.publish_file(staged, output)
    assert output.read_text() == "other writer"


def test_macos_declines_if_copied_acl_differs(tmp_path, monkeypatch):
    source = tmp_path / "existing"
    staged = tmp_path / "staged"
    acls = {1: b"\x00\x00\x00\x02", 2: b"\x00\x10\x00\x02"}

    def copy_ext(buffer, acl, length):
        assert length == len(acls[acl])
        buffer.raw = acls[acl]
        return length

    libc = SimpleNamespace(
        acl_get_file=lambda path, kind: 1 if path == os.fsencode(source) else 2,
        acl_size=lambda acl: len(acls[acl]),
        acl_copy_ext=copy_ext,
        acl_free=lambda acl: 0,
        copyfile=lambda *args: 0,
    )
    monkeypatch.setattr(file_publish.ctypes, "CDLL", lambda *args, **kwargs: libc)

    with pytest.raises(PermissionError, match="complete ACL"):
        file_publish._copy_macos_acl(source, staged)


@pytest.mark.skipif(os.name != "posix", reason="checks POSIX staging permissions")
def test_macos_staging_refuses_an_inherited_acl(tmp_path, monkeypatch):
    monkeypatch.setattr(file_publish.sys, "platform", "darwin")
    monkeypatch.setattr(file_publish, "_macos_acl", lambda native, path: b"inherited ACL")

    with pytest.raises(PermissionError, match="inherited a macOS ACL"):
        file_publish.private_mkdtemp(prefix="test-", directory=tmp_path)

    assert not list(tmp_path.iterdir())


def test_windows_publish_refuses_an_efs_encrypted_destination(tmp_path, monkeypatch):
    source = tmp_path / "staged"
    source.write_text("new")
    output = tmp_path / "output"
    output.write_text("old")
    encrypted = SimpleNamespace(st_mode=stat.S_IFREG | 0o600,
                                st_file_attributes=stat.FILE_ATTRIBUTE_ENCRYPTED)
    monkeypatch.setattr(file_publish.sys, "platform", "win32")
    monkeypatch.setattr(Path, "lstat", lambda *args: encrypted)

    with pytest.raises(PermissionError, match="EFS-encrypted"):
        file_publish.publish_file(source, output)

    assert output.read_text() == "old"


@pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS ACL tooling")
def test_macos_staging_refuses_an_acl_inherited_from_the_parent(tmp_path):
    subprocess.run(["chmod", "+a", "everyone allow list,search,directory_inherit", str(tmp_path)],
                   check=True, capture_output=True)
    try:
        with pytest.raises(PermissionError, match="inherited a macOS ACL"):
            file_publish.private_mkdtemp(prefix="test-", directory=tmp_path)
        assert not list(tmp_path.iterdir())
    finally:
        subprocess.run(["chmod", "-N", str(tmp_path)], check=True, capture_output=True)

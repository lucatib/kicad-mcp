import os
import shutil
import stat
import subprocess
import sys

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
    from types import SimpleNamespace

    source = tmp_path / "existing"
    staged = tmp_path / "staged"

    def copy_acl(*args):
        return 0

    libc = SimpleNamespace(copyfile=copy_acl)
    monkeypatch.setattr(file_publish.ctypes, "CDLL", lambda *args, **kwargs: libc)
    monkeypatch.setattr(file_publish, "_macos_acl", lambda native, path: path.name.encode())

    with pytest.raises(PermissionError, match="complete ACL"):
        file_publish._copy_macos_acl(source, staged)

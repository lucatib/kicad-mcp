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

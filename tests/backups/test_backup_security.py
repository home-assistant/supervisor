"""Security tests for backup tar extraction."""

import io
from pathlib import Path
import tarfile

import pytest
from securetar import SecureTarFile

from supervisor.apps.app import App
from supervisor.backups.backup import Backup
from supervisor.backups.const import BackupType
from supervisor.backups.utils import backup_tar_filter
from supervisor.const import Folder
from supervisor.coresys import CoreSys
from supervisor.exceptions import BackupInvalidError


def _create_tar_gz(
    path: Path,
    members: list[tarfile.TarInfo],
    file_data: dict[str, bytes] | None = None,
) -> None:
    """Create a tar.gz file with specified members."""
    if file_data is None:
        file_data = {}
    with tarfile.open(path, "w:gz") as tar:
        for info in members:
            data = file_data.get(info.name)
            if data is not None:
                tar.addfile(info, io.BytesIO(data))
            else:
                tar.addfile(info)


def test_path_traversal_rejected(tmp_path: Path):
    """Test that path traversal in member names is rejected."""
    traversal_info = tarfile.TarInfo(name="../../etc/passwd")
    traversal_info.size = 9
    tar_path = tmp_path / "test.tar.gz"
    _create_tar_gz(tar_path, [traversal_info], {"../../etc/passwd": b"malicious"})

    dest = tmp_path / "out"
    dest.mkdir()
    with (
        tarfile.open(tar_path, "r:gz") as tar,
        pytest.raises(tarfile.OutsideDestinationError),
    ):
        tar.extractall(path=dest, filter=backup_tar_filter)


def test_symlink_write_through_rejected(tmp_path: Path):
    """Test that writing through a symlink to outside destination is rejected.

    The tar filter's realpath check follows already-extracted symlinks on disk,
    catching write-through attacks even without explicit link target validation.
    """
    # Symlink pointing outside, then a file entry writing through it
    link_info = tarfile.TarInfo(name="escape")
    link_info.type = tarfile.SYMTYPE
    link_info.linkname = "../outside"
    file_info = tarfile.TarInfo(name="escape/evil.py")
    file_info.size = 9
    tar_path = tmp_path / "test.tar.gz"
    _create_tar_gz(
        tar_path,
        [link_info, file_info],
        {"escape/evil.py": b"malicious"},
    )

    dest = tmp_path / "out"
    dest.mkdir()
    with (
        tarfile.open(tar_path, "r:gz") as tar,
        pytest.raises(tarfile.OutsideDestinationError),
    ):
        tar.extractall(path=dest, filter=backup_tar_filter)

    # The evil file must not exist outside the destination
    assert not (tmp_path / "outside" / "evil.py").exists()


def test_absolute_name_stripped_and_extracted(tmp_path: Path):
    """Test that absolute member names have leading / stripped and extract safely."""
    info = tarfile.TarInfo(name="/etc/test.conf")
    info.size = 5
    tar_path = tmp_path / "test.tar.gz"
    _create_tar_gz(tar_path, [info], {"/etc/test.conf": b"hello"})

    dest = tmp_path / "out"
    dest.mkdir()
    with tarfile.open(tar_path, "r:gz") as tar:
        tar.extractall(path=dest, filter=backup_tar_filter)

    # Extracted inside destination with leading / stripped
    assert (dest / "etc" / "test.conf").read_text() == "hello"


def test_valid_backup_with_internal_symlinks(tmp_path: Path):
    """Test that valid backups with internal relative symlinks extract correctly."""
    dir_info = tarfile.TarInfo(name="subdir")
    dir_info.type = tarfile.DIRTYPE
    dir_info.mode = 0o755

    file_info = tarfile.TarInfo(name="subdir/config.yaml")
    file_info.size = 11

    link_info = tarfile.TarInfo(name="config_link")
    link_info.type = tarfile.SYMTYPE
    link_info.linkname = "subdir/config.yaml"

    tar_path = tmp_path / "test.tar.gz"
    _create_tar_gz(
        tar_path,
        [dir_info, file_info, link_info],
        {"subdir/config.yaml": b"key: value\n"},
    )

    dest = tmp_path / "out"
    dest.mkdir()
    with tarfile.open(tar_path, "r:gz") as tar:
        tar.extractall(path=dest, filter=backup_tar_filter)

    assert (dest / "subdir" / "config.yaml").read_text() == "key: value\n"
    assert (dest / "config_link").is_symlink()
    assert (dest / "config_link").read_text() == "key: value\n"


def test_uid_gid_preserved(tmp_path: Path):
    """Test that the backup filter preserves file ownership."""
    info = tarfile.TarInfo(name="owned_file.txt")
    info.size = 5
    info.uid = 1000
    info.gid = 1000
    tar_path = tmp_path / "test.tar.gz"
    _create_tar_gz(tar_path, [info], {"owned_file.txt": b"hello"})

    dest = tmp_path / "out"
    dest.mkdir()
    with tarfile.open(tar_path, "r:gz") as tar:
        # Extract member via filter only (don't actually extract, just check
        # the filter preserves uid/gid)
        for member in tar:
            filtered = backup_tar_filter(member, str(dest))
            assert filtered.uid == 1000
            assert filtered.gid == 1000


@pytest.mark.parametrize(
    "member_name",
    [
        pytest.param("../../etc/passwd", id="parent"),
        pytest.param("./ssl/../../ssl.tar.gz", id="nested_parent"),
    ],
)
async def test_backup_open_rejects_path_traversal(
    coresys: CoreSys, tmp_path: Path, member_name: str
):
    """Test that Backup.open() raises BackupInvalidError for path traversal."""
    tar_path = tmp_path / "malicious.tar"
    traversal_info = tarfile.TarInfo(name=member_name)
    traversal_info.size = 9
    with tarfile.open(tar_path, "w:") as tar:
        tar.addfile(traversal_info, io.BytesIO(b"malicious"))

    backup = Backup(coresys, tar_path, "test", None)
    with pytest.raises(BackupInvalidError):
        async with backup.open(None):
            pass

    assert list(tmp_path.iterdir()) == [tar_path]


async def test_folder_restore_ignores_symlink_member(
    coresys: CoreSys, tmp_supervisor_data: Path
):
    """Test that an inner tar stored as a symlink in the backup is not followed."""
    leaked_info = tarfile.TarInfo(name="leaked.txt")
    leaked_info.size = 6
    secret = tmp_supervisor_data / "secret.tar.gz"
    _create_tar_gz(secret, [leaked_info], {"leaked.txt": b"secret"})
    (existing := coresys.config.path_share / "existing.txt").write_text("keep")

    link_info = tarfile.TarInfo(name="./share.tar.gz")
    link_info.type = tarfile.SYMTYPE
    link_info.linkname = secret.as_posix()
    backup_tar_path = tmp_supervisor_data / "backup.tar"
    with tarfile.open(backup_tar_path, "w:") as outer_tar:
        outer_tar.addfile(link_info)

    backup = Backup(coresys, backup_tar_path, "test", None)
    backup.new("test", "2025-01-01", BackupType.PARTIAL, compressed=True)
    async with backup.open(None):
        assert await backup.restore_folders([Folder.SHARE]) is False

    assert existing.read_text() == "keep"
    assert not (coresys.config.path_share / "leaked.txt").exists()


async def test_homeassistant_restore_rejects_path_traversal(
    coresys: CoreSys, tmp_supervisor_data: Path
):
    """Test that Home Assistant restore raises BackupInvalidError for path traversal."""
    tar_path = tmp_supervisor_data / "homeassistant.tar.gz"
    traversal_info = tarfile.TarInfo(name="../../etc/passwd")
    traversal_info.size = 9
    _create_tar_gz(tar_path, [traversal_info], {"../../etc/passwd": b"malicious"})

    tar_file = SecureTarFile(tar_path, gzip=True)
    with pytest.raises(BackupInvalidError):
        await coresys.homeassistant.restore(tar_file)


async def test_app_restore_rejects_path_traversal(
    coresys: CoreSys, install_app_ssh: App, tmp_supervisor_data: Path
):
    """Test that app restore raises BackupInvalidError for path traversal."""
    tar_path = tmp_supervisor_data / "addon.tar.gz"
    traversal_info = tarfile.TarInfo(name="../../etc/passwd")
    traversal_info.size = 9
    _create_tar_gz(tar_path, [traversal_info], {"../../etc/passwd": b"malicious"})

    tar_file = SecureTarFile(tar_path, gzip=True)
    with pytest.raises(BackupInvalidError):
        await install_app_ssh.restore(tar_file)


async def test_app_restore_rejects_symlink_escape(
    coresys: CoreSys, install_app_ssh: App, tmp_supervisor_data: Path
):
    """Test that app restore raises BackupInvalidError for symlink escape."""
    link_info = tarfile.TarInfo(name="escape")
    link_info.type = tarfile.SYMTYPE
    link_info.linkname = "../outside"
    file_info = tarfile.TarInfo(name="escape/evil.py")
    file_info.size = 9

    tar_path = tmp_supervisor_data / "addon.tar.gz"
    _create_tar_gz(
        tar_path,
        [link_info, file_info],
        {"escape/evil.py": b"malicious"},
    )

    tar_file = SecureTarFile(tar_path, gzip=True)
    with pytest.raises(BackupInvalidError):
        await install_app_ssh.restore(tar_file)


async def test_folder_restore_rejects_path_traversal(
    coresys: CoreSys, tmp_supervisor_data: Path
):
    """Test that folder restore rejects path traversal in backup tar."""
    traversal_info = tarfile.TarInfo(name="../../etc/passwd")
    traversal_info.size = 9

    # Create backup with a malicious share folder tar inside
    backup_tar_path = tmp_supervisor_data / "backup.tar"
    with tarfile.open(backup_tar_path, "w:") as outer_tar:
        share_tar_path = tmp_supervisor_data / "share.tar.gz"
        _create_tar_gz(
            share_tar_path, [traversal_info], {"../../etc/passwd": b"malicious"}
        )
        outer_tar.add(share_tar_path, arcname="./share.tar.gz")

    backup = Backup(coresys, backup_tar_path, "test", None)
    backup.new("test", "2025-01-01", BackupType.PARTIAL, compressed=True)
    async with backup.open(None):
        assert await backup.restore_folders([Folder.SHARE]) is False


async def test_folder_restore_rejects_symlink_escape(
    coresys: CoreSys, tmp_supervisor_data: Path
):
    """Test that folder restore rejects symlink escape in backup tar."""
    link_info = tarfile.TarInfo(name="escape")
    link_info.type = tarfile.SYMTYPE
    link_info.linkname = "../outside"
    file_info = tarfile.TarInfo(name="escape/evil.py")
    file_info.size = 9

    # Create backup with a malicious share folder tar inside
    backup_tar_path = tmp_supervisor_data / "backup.tar"
    with tarfile.open(backup_tar_path, "w:") as outer_tar:
        share_tar_path = tmp_supervisor_data / "share.tar.gz"
        _create_tar_gz(
            share_tar_path,
            [link_info, file_info],
            {"escape/evil.py": b"malicious"},
        )
        outer_tar.add(share_tar_path, arcname="./share.tar.gz")

    backup = Backup(coresys, backup_tar_path, "test", None)
    backup.new("test", "2025-01-01", BackupType.PARTIAL, compressed=True)
    async with backup.open(None):
        assert await backup.restore_folders([Folder.SHARE]) is False


@pytest.mark.parametrize(
    "member_name",
    [
        pytest.param("./ssl.tar.gz", id="dot_prefix"),
        pytest.param("/ssl.tar.gz", id="leading_slash"),
    ],
)
async def test_backup_open_normalizes_member_names(
    coresys: CoreSys, tmp_supervisor_data: Path, member_name: str
):
    """Test outer member names are normalized when indexing inner tars.

    Backups created before the securetar archive writer prefix inner tar
    names with "./", and the tar filter strips leading slashes.
    """
    cert_info = tarfile.TarInfo(name="cert.pem")
    cert_info.size = 3
    inner_tar = tmp_supervisor_data / "ssl.tar.gz"
    _create_tar_gz(inner_tar, [cert_info], {"cert.pem": b"ssl"})

    backup_tar_path = tmp_supervisor_data / "backup.tar"
    with tarfile.open(backup_tar_path, "w:") as outer_tar:
        outer_tar.add(inner_tar, arcname=member_name)

    backup = Backup(coresys, backup_tar_path, "test", None)
    backup.new("test", "2025-01-01", BackupType.PARTIAL, compressed=True)
    async with backup.open(None):
        assert await backup.restore_folders([Folder.SSL]) is True

    assert (coresys.config.path_ssl / "cert.pem").read_bytes() == b"ssl"


def _link(name: str, link_type: bytes, target: str) -> tarfile.TarInfo:
    """Create a link member."""
    info = tarfile.TarInfo(name=name)
    info.type = link_type
    info.linkname = target
    return info


def _file(name: str, data: bytes) -> tarfile.TarInfo:
    """Create a regular file member."""
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    return info


@pytest.mark.parametrize(
    ("links", "error"),
    [
        pytest.param(
            [_link("hl", tarfile.LNKTYPE, "../victim")],
            tarfile.LinkOutsideDestinationError,
            id="relative",
        ),
        pytest.param(
            [_link("hl", tarfile.LNKTYPE, "/victim")],
            tarfile.AbsoluteLinkError,
            id="absolute",
        ),
        pytest.param(
            [
                _link("sym", tarfile.SYMTYPE, "../victim"),
                _link("hl", tarfile.LNKTYPE, "sym"),
            ],
            tarfile.LinkOutsideDestinationError,
            id="through_symlink",
        ),
    ],
)
def test_hardlink_outside_rejected(
    tmp_path: Path, links: list[tarfile.TarInfo], error: type[tarfile.FilterError]
) -> None:
    """Test that a hard link to outside the destination is rejected.

    A regular file of the same name would otherwise overwrite the link target.
    """
    victim = tmp_path / "victim"
    victim.write_text("original")
    tar_path = tmp_path / "test.tar.gz"
    _create_tar_gz(
        tar_path, [*links, _file("hl", b"overwritten")], {"hl": b"overwritten"}
    )

    dest = tmp_path / "out"
    dest.mkdir()
    with tarfile.open(tar_path, "r:gz") as tar, pytest.raises(error):
        tar.extractall(path=dest, filter=backup_tar_filter)

    assert victim.read_text() == "original"
    assert not (dest / "hl").exists()


def test_hardlink_parent_through_symlink_stays_inside(tmp_path: Path) -> None:
    """Test that a hard link target is normalized before it is checked and used.

    As given, dir/../victim leaves the destination through the symlink, while
    its normalized form is a file inside of the destination.
    """
    victim = tmp_path / "victim"
    victim.write_text("original")
    tar_path = tmp_path / "test.tar.gz"
    _create_tar_gz(
        tar_path,
        [
            _file("victim", b"inside"),
            _link("dir", tarfile.SYMTYPE, "."),
            _link("hl", tarfile.LNKTYPE, "dir/../victim"),
            _file("hl", b"overwritten"),
        ],
        {"victim": b"inside", "hl": b"overwritten"},
    )

    dest = tmp_path / "out"
    dest.mkdir()
    with tarfile.open(tar_path, "r:gz") as tar:
        tar.extractall(path=dest, filter=backup_tar_filter)

    assert victim.read_text() == "original"
    assert (dest / "victim").read_text() == "overwritten"


def test_internal_hardlink_and_outside_symlink_kept(tmp_path: Path) -> None:
    """Test that links found in regular backups still extract."""
    tar_path = tmp_path / "test.tar.gz"
    _create_tar_gz(
        tar_path,
        [
            _file("dir/file", b"content"),
            _link("hardlink", tarfile.LNKTYPE, "dir/file"),
            _link("absolute", tarfile.SYMTYPE, "/media/disk"),
            _link("parent", tarfile.SYMTYPE, "../elsewhere"),
        ],
        {"dir/file": b"content"},
    )

    dest = tmp_path / "out"
    dest.mkdir()
    with tarfile.open(tar_path, "r:gz") as tar:
        tar.extractall(path=dest, filter=backup_tar_filter)

    assert (dest / "hardlink").samefile(dest / "dir" / "file")
    assert (dest / "absolute").readlink() == Path("/media/disk")
    assert (dest / "parent").readlink() == Path("../elsewhere")


@pytest.mark.parametrize(
    ("name", "member_type"),
    [
        pytest.param("addon.json", tarfile.SYMTYPE, id="addon_json_symlink"),
        pytest.param("image.tar", tarfile.SYMTYPE, id="image_tar_symlink"),
        pytest.param("apparmor.txt", tarfile.SYMTYPE, id="apparmor_txt_symlink"),
        pytest.param("data", tarfile.SYMTYPE, id="data_symlink"),
        pytest.param("config", tarfile.SYMTYPE, id="config_symlink"),
        pytest.param("addon.json", tarfile.FIFOTYPE, id="addon_json_fifo"),
        pytest.param("addon.json", tarfile.DIRTYPE, id="addon_json_folder"),
        pytest.param("data", tarfile.REGTYPE, id="data_file"),
    ],
)
async def test_app_restore_rejects_unexpected_entry(
    install_app_ssh: App,
    tmp_supervisor_data: Path,
    tmp_path: Path,
    name: str,
    member_type: bytes,
) -> None:
    """Test that app restore rejects an entry it reads having the wrong type."""
    outside = tmp_path / "outside"
    outside.mkdir()
    tar_path = tmp_supervisor_data / "addon.tar.gz"
    _create_tar_gz(tar_path, [_link(name, member_type, str(outside))])

    tar_file = SecureTarFile(tar_path, gzip=True)
    with pytest.raises(BackupInvalidError, match=f"Backup entry {name} must be"):
        await install_app_ssh.restore(tar_file)


async def test_app_restore_rejects_hardlink_outside(
    install_app_ssh: App, tmp_supervisor_data: Path
) -> None:
    """Test that app restore rejects a hard link to outside the temp folder."""
    (tmp_supervisor_data / "victim").write_text("original")
    tar_path = tmp_supervisor_data / "addon.tar.gz"
    _create_tar_gz(tar_path, [_link("data/hl", tarfile.LNKTYPE, "../../victim")])

    tar_file = SecureTarFile(tar_path, gzip=True)
    with pytest.raises(BackupInvalidError):
        await install_app_ssh.restore(tar_file)


@pytest.mark.parametrize("name", ["data", "homeassistant.json"])
async def test_homeassistant_restore_keeps_symlink_entry(
    coresys: CoreSys, tmp_supervisor_data: Path, tmp_path: Path, name: str
) -> None:
    """Test that Home Assistant restore does not follow a symlink named like an entry it reads.

    Old backups have the config folder at the root, which may hold such a symlink.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "leaked.txt").write_text("secret")
    tar_path = tmp_supervisor_data / "homeassistant.tar.gz"
    _create_tar_gz(tar_path, [_link(name, tarfile.SYMTYPE, str(outside))])

    tar_file = SecureTarFile(tar_path, gzip=True)
    await coresys.homeassistant.restore(tar_file)

    restored = coresys.config.path_homeassistant / name
    assert restored.is_symlink()
    assert restored.readlink() == outside
    assert not (coresys.config.path_homeassistant / "leaked.txt").exists()


METADATA = b'{"port": 9999}'


@pytest.mark.parametrize(
    ("member_type", "size", "port"),
    [
        pytest.param(tarfile.REGTYPE, len(METADATA), 9999, id="file_applied"),
        pytest.param(tarfile.SYMTYPE, 0, 8123, id="symlink_ignored"),
    ],
)
async def test_homeassistant_restore_metadata_only_from_file(
    coresys: CoreSys,
    tmp_supervisor_data: Path,
    tmp_path: Path,
    member_type: bytes,
    size: int,
    port: int,
) -> None:
    """Test that Home Assistant restore reads metadata from a regular file only."""
    coresys.homeassistant.api_port = 8123
    outside = tmp_path / "metadata.json"
    outside.write_bytes(METADATA)
    data_dir = tarfile.TarInfo(name="data")
    data_dir.type = tarfile.DIRTYPE
    data_dir.mode = 0o755
    meta = _link("homeassistant.json", member_type, str(outside))
    meta.size = size
    tar_path = tmp_supervisor_data / "homeassistant.tar.gz"
    _create_tar_gz(tar_path, [data_dir, meta], {"homeassistant.json": METADATA})

    tar_file = SecureTarFile(tar_path, gzip=True)
    await coresys.homeassistant.restore(tar_file)

    assert coresys.homeassistant.api_port == port


async def test_homeassistant_restore_rejects_hardlink_outside(
    coresys: CoreSys, tmp_supervisor_data: Path
) -> None:
    """Test that Home Assistant restore rejects a hard link to outside the temp folder."""
    victim = tmp_supervisor_data / "victim"
    victim.write_text("original")
    tar_path = tmp_supervisor_data / "homeassistant.tar.gz"
    _create_tar_gz(
        tar_path,
        [_link("hl", tarfile.LNKTYPE, "../../victim"), _file("hl", b"overwritten")],
        {"hl": b"overwritten"},
    )

    tar_file = SecureTarFile(tar_path, gzip=True)
    with pytest.raises(BackupInvalidError):
        await coresys.homeassistant.restore(tar_file)

    assert victim.read_text() == "original"


async def test_folder_restore_rejects_hardlink_outside(
    coresys: CoreSys, tmp_supervisor_data: Path
) -> None:
    """Test that folder restore rejects a hard link to outside the folder."""
    victim = tmp_supervisor_data / "victim"
    victim.write_text("original")

    backup_tar_path = tmp_supervisor_data / "backup.tar"
    with tarfile.open(backup_tar_path, "w:") as outer_tar:
        share_tar_path = tmp_supervisor_data / "share.tar.gz"
        _create_tar_gz(
            share_tar_path,
            [_link("hl", tarfile.LNKTYPE, "../victim"), _file("hl", b"overwritten")],
            {"hl": b"overwritten"},
        )
        outer_tar.add(share_tar_path, arcname="./share.tar.gz")

    backup = Backup(coresys, backup_tar_path, "test", None)
    backup.new("test", "2025-01-01", BackupType.PARTIAL, compressed=True)
    async with backup.open(None):
        assert await backup.restore_folders([Folder.SHARE]) is False

    assert victim.read_text() == "original"

"""Tests for harden_ssh.sh run with dash (/bin/sh) AND BusyBox ash.

Every run uses ROOT=<temp dir> and mocked killall/nohup/sync binaries on PATH so
no host process is ever signalled and nothing outside the temp root is modified.
"""

from __future__ import annotations

import base64
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

UNLOCK_DIR = Path(__file__).resolve().parents[1]
HARDEN_SH = UNLOCK_DIR / "harden_ssh.sh"

SHELLS = [["/bin/sh"], ["busybox", "ash"]]


def sh_shells():
    out = [pytest.param(["/bin/sh"], id="bin-sh-dash")]
    if shutil.which("busybox"):
        out.append(pytest.param(["busybox", "ash"], id="busybox-ash"))
    return out


def ecdsa_line(tag: bytes = b"key-a", comment: str = "test-key") -> str:
    blob = base64.b64encode(b"ecdsa-test-blob-" + tag).decode("ascii")
    return f"ecdsa-sha2-nistp256 {blob} {comment}"


def rsa_line() -> str:
    blob = base64.b64encode(b"rsa-test-blob").decode("ascii")
    return f"ssh-rsa {blob} rsa-test-key"


def ed25519_line() -> str:
    blob = base64.b64encode(b"ed25519-test-blob").decode("ascii")
    return f"ssh-ed25519 {blob} ed25519-test-key"


def snapshot_tree(root: Path) -> dict:
    snap = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        st = p.lstat()
        if p.is_symlink():
            snap[rel] = ("symlink", st.st_mode, os.readlink(p), st.st_mtime_ns)
        elif p.is_dir():
            snap[rel] = ("dir", st.st_mode, None, st.st_mtime_ns)
        else:
            snap[rel] = ("file", st.st_mode, p.read_bytes(), st.st_mtime_ns)
    return snap


def make_mock_bin(tmp_path: Path) -> Path:
    mock_bin = tmp_path / "mock-bin"
    mock_bin.mkdir(exist_ok=True)
    for name, body in (
        ("killall", '#!/bin/sh\nprintf "killall %s\\n" "$@" >> "$KILLALL_LOG"\nexit 0\n'),
        ("nohup", '#!/bin/sh\nprintf "%s\\n" "$@" >> "$NOHUP_LOG"\nexit 0\n'),
        ("sync", "#!/bin/sh\nexit 0\n"),
    ):
        p = mock_bin / name
        p.write_text(body, encoding="utf-8")
        os.chmod(p, 0o755)
    return mock_bin


def make_speaker_root(
    base: Path,
    *,
    with_host_key: bool = True,
    with_start: bool = True,
    with_restart: bool = False,
    with_authorized: bool = False,
) -> Path:
    root = base / "speaker-root"
    (root / "usr" / "bin").mkdir(parents=True)
    (root / "data" / "ssh").mkdir(parents=True)
    (root / "etc").mkdir(parents=True)

    im = root / "usr" / "bin" / "insert_modules.sh"
    im.write_text(
        '#!/bin/sh\ninsmod /lib/kernel/modules/aml_sdio.ko\nLD_LIBRARY_PATH=/lib:/system/lib\n',
        encoding="utf-8",
    )
    os.chmod(im, 0o755)

    # Placeholder passwd content with 'x' field (no hashes); must never be touched.
    (root / "etc" / "passwd").write_text("root:x:0:0:root:/data/root:/bin/sh\n", encoding="utf-8")

    if with_host_key:
        (root / "data" / "ssh" / "dropbear_ecdsa_host_key").write_bytes(bytes(range(1, 65)))
        os.chmod(root / "data" / "ssh" / "dropbear_ecdsa_host_key", 0o600)
    if with_start:
        st = root / "data" / "ssh" / "start_ssh.sh"
        st.write_text("#!/bin/sh\n/system/usr/bin/sshd -R -p 2222 -B -E\n", encoding="utf-8")
        os.chmod(st, 0o755)
    if with_restart:
        rs = root / "data" / "ssh" / "restart_secure.sh"
        rs.write_text("#!/bin/sh\n# ORIGINAL_RESTART_SCRIPT_SENTINEL\nkillall sshd\n", encoding="utf-8")
        os.chmod(rs, 0o755)
    if with_authorized:
        ak = root / "data" / "ssh" / "authorized_keys"
        ak.write_text(ecdsa_line(b"existing", "existing") + "\n", encoding="utf-8")
        os.chmod(ak, 0o600)
    return root


def run_harden(
    tmp_path: Path,
    shell: list[str],
    root: Path,
    args: list[str] | None = None,
    extra_env: dict | None = None,
) -> subprocess.CompletedProcess:
    mock_bin = make_mock_bin(tmp_path)
    tmp_dir = tmp_path / "script-tmp"
    tmp_dir.mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "ROOT": str(root),
            "TMPDIR": str(tmp_dir),
            "PATH": str(mock_bin) + os.pathsep + env.get("PATH", ""),
            "NOHUP_LOG": str(tmp_path / "nohup.log"),
            "KILLALL_LOG": str(tmp_path / "killall.log"),
            "LC_ALL": "C",
        }
    )
    if extra_env:
        env.update(extra_env)
    cmd = shell + [str(HARDEN_SH)] + (args or [])
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
    # Confirm no temp files leaked inside TMPDIR or root.
    leftovers = list(tmp_dir.glob(".harden_ssh_*"))
    assert leftovers == [], f"Temp files leaked: {leftovers}"
    return proc


def backup_dirs(root: Path) -> list[Path]:
    return sorted((root / "data" / "ssh").glob("backup-*"))


@pytest.mark.parametrize("shell", sh_shells())
def test_apply_hardens_keys_script_and_hook_preserving_inodes(tmp_path: Path, shell: list[str]) -> None:
    root = make_speaker_root(tmp_path, with_restart=True)
    key_file = tmp_path / "pubkeys.txt"
    k1 = ecdsa_line(b"key-1", "pc-ecdsa")
    k2 = ecdsa_line(b"key-2", "second-ecdsa")
    key_file.write_text(f"# comment line\n\n{k1}\n{k2}\n", encoding="utf-8")

    im_path = root / "usr" / "bin" / "insert_modules.sh"
    st_path = root / "data" / "ssh" / "start_ssh.sh"
    passwd_before = (root / "etc" / "passwd").read_bytes()
    im_ino_before = im_path.stat().st_ino
    st_ino_before = st_path.stat().st_ino

    proc = run_harden(tmp_path, shell, root, ["--pubkey-file", str(key_file)])
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"

    # start_ssh.sh contains -s and NOT -B, with /.ssh copy logic.
    start_txt = st_path.read_text(encoding="utf-8")
    assert "-s" in start_txt
    assert "-B" not in start_txt
    assert "-w" not in start_txt
    assert "mkdir -p /.ssh" in start_txt
    assert "chmod 700 /.ssh" in start_txt
    assert "cp /data/ssh/authorized_keys /.ssh/authorized_keys" in start_txt
    assert "chmod 600 /.ssh/authorized_keys" in start_txt
    assert "/system/usr/bin/sshd -R -r /data/ssh/dropbear_ecdsa_host_key -s -p 2222 -E >> /data/ssh/dropbear.log 2>&1" in start_txt
    # stable-channel gate bypass: property workspace must be unset only for the sshd child
    assert "unset ANDROID_PROPERTY_WORKSPACE" in start_txt
    assert start_txt.index("unset ANDROID_PROPERTY_WORKSPACE") < start_txt.index(
        "/system/usr/bin/sshd -R -r"
    )
    assert stat.S_IMODE(st_path.stat().st_mode) == 0o755
    assert st_path.stat().st_ino == st_ino_before  # in-place write preserved inode

    # Persistent and ramfs authorized_keys have correct modes and contents.
    ak_path = root / "data" / "ssh" / "authorized_keys"
    ak_txt = ak_path.read_text(encoding="utf-8")
    assert k1 in ak_txt and k2 in ak_txt
    assert stat.S_IMODE(ak_path.stat().st_mode) == 0o600
    assert (root / ".ssh" / "authorized_keys").read_text(encoding="utf-8") == ak_txt
    assert stat.S_IMODE((root / ".ssh" / "authorized_keys").stat().st_mode) == 0o600
    assert stat.S_IMODE((root / ".ssh").stat().st_mode) == 0o700

    # insert_modules.sh hook present once, inode preserved (overlay upper safe).
    im_txt = im_path.read_text(encoding="utf-8")
    assert im_txt.count("sh /data/ssh/start_ssh.sh &") == 1
    assert im_txt.startswith("#!/bin/sh\ninsmod")  # original lines preserved
    assert im_path.stat().st_ino == im_ino_before
    assert stat.S_IMODE(im_path.stat().st_mode) == 0o755

    # Backups contain original files.
    bks = backup_dirs(root)
    assert len(bks) == 1
    bk = bks[0]
    assert "-B" in (bk / "start_ssh.sh").read_text(encoding="utf-8")
    assert "LD_LIBRARY_PATH=/lib:/system/lib" in (bk / "insert_modules.sh").read_text(encoding="utf-8")
    assert (bk / "restart_secure.sh").exists()  # restart_secure.sh backed up when present
    assert (bk / "missing.txt").exists()

    # /etc/passwd untouched.
    assert (root / "etc" / "passwd").read_bytes() == passwd_before

    # Second run is idempotent for insert_modules.sh and replaces authorized_keys.
    key_file2 = tmp_path / "pubkeys2.txt"
    k_new = ecdsa_line(b"key-new", "replacement")
    key_file2.write_text(k_new + "\n", encoding="utf-8")
    proc2 = run_harden(tmp_path, shell, root, ["--pubkey-file", str(key_file2)])
    assert proc2.returncode == 0, proc2.stderr
    assert im_path.read_text(encoding="utf-8").count("sh /data/ssh/start_ssh.sh &") == 1
    assert im_path.stat().st_ino == im_ino_before
    assert ak_path.read_text(encoding="utf-8").strip() == k_new
    assert len(backup_dirs(root)) == 2  # each apply made a fresh backup dir


@pytest.mark.parametrize("shell", sh_shells())
def test_revert_restores_all_originals_and_removes_created_files(tmp_path: Path, shell: list[str]) -> None:
    root = make_speaker_root(
        tmp_path,
        with_start=True,
        with_restart=False,      # did NOT exist originally
        with_authorized=False,   # did NOT exist originally
    )
    im_orig = (root / "usr" / "bin" / "insert_modules.sh").read_bytes()
    st_orig = (root / "data" / "ssh" / "start_ssh.sh").read_bytes()
    key_file = tmp_path / "pub.txt"
    key_file.write_text(ecdsa_line(b"revert-test") + "\n", encoding="utf-8")

    proc = run_harden(tmp_path, shell, root, ["--pubkey-file", str(key_file)])
    assert proc.returncode == 0, proc.stderr
    bks = backup_dirs(root)
    assert len(bks) == 1
    bk = bks[0]
    assert (root / "data" / "ssh" / "restart_secure.sh").exists()  # created by script

    # --dry-run --revert changes nothing.
    before_dry = snapshot_tree(root)
    proc_dry = run_harden(tmp_path, shell, root, ["--revert", str(bk), "--dry-run"])
    assert proc_dry.returncode == 0
    assert snapshot_tree(root) == before_dry

    # Real revert restores exact bytes and removes newly-created files.
    proc_rev = run_harden(tmp_path, shell, root, ["--revert", str(bk)])
    assert proc_rev.returncode == 0, proc_rev.stderr
    assert (root / "usr" / "bin" / "insert_modules.sh").read_bytes() == im_orig
    assert (root / "data" / "ssh" / "start_ssh.sh").read_bytes() == st_orig
    assert not (root / "data" / "ssh" / "restart_secure.sh").exists()
    assert not (root / "data" / "ssh" / "authorized_keys").exists()


@pytest.mark.parametrize("shell", sh_shells())
def test_revert_restores_previous_authorized_keys_and_restart_script(tmp_path: Path, shell: list[str]) -> None:
    root = make_speaker_root(tmp_path, with_authorized=True, with_restart=True)
    orig_ak = (root / "data" / "ssh" / "authorized_keys").read_bytes()
    orig_rs = (root / "data" / "ssh" / "restart_secure.sh").read_bytes()
    key_file = tmp_path / "pub.txt"
    key_file.write_text(ecdsa_line(b"new-one") + "\n", encoding="utf-8")

    assert run_harden(tmp_path, shell, root, ["--pubkey-file", str(key_file)]).returncode == 0
    bk = backup_dirs(root)[0]
    assert run_harden(tmp_path, shell, root, ["--revert", str(bk)]).returncode == 0
    assert (root / "data" / "ssh" / "authorized_keys").read_bytes() == orig_ak
    assert (root / "data" / "ssh" / "restart_secure.sh").read_bytes() == orig_rs


@pytest.mark.parametrize("shell", sh_shells())
def test_dry_run_changes_nothing_on_disk(tmp_path: Path, shell: list[str]) -> None:
    root = make_speaker_root(tmp_path)
    key_file = tmp_path / "pub.txt"
    key_file.write_text(ecdsa_line() + "\n", encoding="utf-8")
    before = snapshot_tree(root)
    proc = run_harden(tmp_path, shell, root, ["--pubkey-file", str(key_file), "--dry-run", "--restart"])
    assert proc.returncode == 0, proc.stderr
    assert "dry-run" in proc.stdout
    assert snapshot_tree(root) == before


@pytest.mark.parametrize("shell", sh_shells())
@pytest.mark.parametrize(
    "content,expect_msg",
    [
        (lambda: ed25519_line(), "Ed25519"),
        (lambda: f"sk-ecdsa-sha2-nistp256@openssh.com {base64.b64encode(b'skblob').decode()} sk\n", "sk-"),
        (lambda: 'command="touch /tmp/x" ' + rsa_line(), "options"),
        (lambda: "ecdsa-sha2-nistp256 short_bad_chars!!! comment\n", "base64"),
        (lambda: "# only comments\n\n", "No public keys"),
    ],
)
def test_rejects_bad_keys_without_touching_disk(tmp_path: Path, shell: list[str], content, expect_msg: str) -> None:
    root = make_speaker_root(tmp_path)
    key_file = tmp_path / "bad_keys.pub"
    key_file.write_text(content() + "\n", encoding="utf-8")
    before = snapshot_tree(root)
    proc = run_harden(tmp_path, shell, root, ["--pubkey-file", str(key_file)])
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert expect_msg.lower() in combined.lower()
    assert "ssh-keygen -t ecdsa" in combined or expect_msg in ("base64", "No public keys")
    assert snapshot_tree(root) == before


@pytest.mark.parametrize("shell", sh_shells())
def test_rsa_allowed_with_warning_and_crlf_supported(tmp_path: Path, shell: list[str]) -> None:
    root = make_speaker_root(tmp_path)
    key_file = tmp_path / "rsa.pub"
    # CRLF line endings (Windows Notepad edited pubkey file) must work.
    key_file.write_bytes((rsa_line() + "\r\n").encode("utf-8"))
    proc = run_harden(tmp_path, shell, root, ["--pubkey-file", str(key_file)])
    assert proc.returncode == 0, proc.stderr
    assert "+ssh-rsa" in proc.stdout
    assert "ssh-rsa" in (root / "data" / "ssh" / "authorized_keys").read_text(encoding="utf-8")


@pytest.mark.parametrize("shell", sh_shells())
def test_real_ssh_keygen_ecdsa_accepted_and_ed25519_rejected(tmp_path: Path, shell: list[str]) -> None:
    if not shutil.which("ssh-keygen"):
        pytest.skip("ssh-keygen not installed")
    root = make_speaker_root(tmp_path)

    ec_key = tmp_path / "gen_ecdsa"
    subprocess.run(["ssh-keygen", "-q", "-t", "ecdsa", "-b", "256", "-f", str(ec_key), "-N", "", "-C", "ecdsa-test"], check=True)
    ec_pub = Path(str(ec_key) + ".pub")
    proc = run_harden(tmp_path, shell, root, ["--pubkey-file", str(ec_pub)])
    assert proc.returncode == 0, proc.stderr
    assert (root / "data" / "ssh" / "authorized_keys").read_text(encoding="utf-8").strip() == ec_pub.read_text(encoding="utf-8").strip()

    ed_key = tmp_path / "gen_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-f", str(ed_key), "-N", "", "-C", "ed-test"], check=True)
    ed_pub = Path(str(ed_key) + ".pub")
    proc2 = run_harden(tmp_path, shell, root, ["--pubkey-file", str(ed_pub)])
    assert proc2.returncode != 0
    assert "Ed25519" in (proc2.stdout + proc2.stderr)


@pytest.mark.parametrize("shell", sh_shells())
def test_custom_port_validation_and_existing_keys_default(tmp_path: Path, shell: list[str]) -> None:
    root = make_speaker_root(tmp_path, with_authorized=True)
    # Uses existing data/ssh/authorized_keys when --pubkey-file omitted; custom port.
    proc = run_harden(tmp_path, shell, root, ["--port", "2223"])
    assert proc.returncode == 0, proc.stderr
    assert "-p 2223 -E" in (root / "data" / "ssh" / "start_ssh.sh").read_text(encoding="utf-8")

    for bad_port in ("abc", "0", "65536", "0999"):
        before = snapshot_tree(root)
        p = run_harden(tmp_path, shell, root, ["--port", bad_port])
        assert p.returncode != 0
        assert snapshot_tree(root) == before


@pytest.mark.parametrize("shell", sh_shells())
def test_restart_is_detached_via_mock_nohup(tmp_path: Path, shell: list[str]) -> None:
    root = make_speaker_root(tmp_path)
    key_file = tmp_path / "pub.txt"
    key_file.write_text(ecdsa_line() + "\n", encoding="utf-8")
    proc = run_harden(tmp_path, shell, root, ["--pubkey-file", str(key_file), "--restart"])
    assert proc.returncode == 0, proc.stderr
    nohup_log = tmp_path / "nohup.log"
    assert nohup_log.exists()
    logged = nohup_log.read_text(encoding="utf-8")
    assert "restart_secure.sh" in logged
    # Real killall must never have been called by script synchronously (mock logs empty or absent).
    killall_log = tmp_path / "killall.log"
    assert not killall_log.exists() or killall_log.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("shell", sh_shells())
def test_missing_host_key_generates_via_sshd_keys_or_fails_cleanly(tmp_path: Path, shell: list[str]) -> None:
    # Case A: mock /system/usr/bin/sshd_keys exists -> generates host key.
    root = make_speaker_root(tmp_path, with_host_key=False)
    sbin = root / "system" / "usr" / "bin"
    sbin.mkdir(parents=True)
    sshd_keys = sbin / "sshd_keys"
    sshd_keys.write_text(
        '#!/bin/sh\n# Mock sshd_keys: last arg is path after -f\nwhile [ $# -gt 0 ]; do\n'
        '  if [ "$1" = "-f" ]; then shift; target="$1"; fi\n  shift\ndone\n'
        'printf "mock-ecdsa-hostkey" > "$target"\nexit 0\n',
        encoding="utf-8",
    )
    os.chmod(sshd_keys, 0o755)
    key_file = tmp_path / "pub.txt"
    key_file.write_text(ecdsa_line() + "\n", encoding="utf-8")
    proc = run_harden(tmp_path, shell, root, ["--pubkey-file", str(key_file)])
    assert proc.returncode == 0, proc.stderr
    hk = root / "data" / "ssh" / "dropbear_ecdsa_host_key"
    assert hk.read_bytes() == b"mock-ecdsa-hostkey"
    assert stat.S_IMODE(hk.stat().st_mode) == 0o600

    # Case B: no host key and no sshd_keys -> clean failure with dropbearkey guidance,
    # start_ssh.sh NOT modified.
    case_b_dir = tmp_path / "caseb"
    case_b_dir.mkdir()
    root2 = make_speaker_root(case_b_dir, with_host_key=False)
    key_file2 = case_b_dir / "pub.txt"
    key_file2.write_text(ecdsa_line() + "\n", encoding="utf-8")
    before = snapshot_tree(root2)
    proc2 = run_harden(case_b_dir, shell, root2, ["--pubkey-file", str(key_file2)])
    assert proc2.returncode != 0
    assert "dropbearkey" in (proc2.stdout + proc2.stderr)
    assert snapshot_tree(root2) == before

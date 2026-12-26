"""Host installer for the optional T3 Desktop SSH runtime. Linux binaries run only in the VM."""
import contextlib
import fcntl
import hashlib
import os
import plistlib
import stat
import subprocess as sp
import tempfile
from pathlib import Path

# Official Linux arm64 archives, pinned to the release size and SHA256SUMS.
T3_RELEASES = {
    "0.1.17": (184026724, "16e3f22dcad0a3263d8c8908961ab085a7ccdfcbc69abd9400f262a7def0f931"),
    "0.1.18": (181999740, "2ca70437fa3e5ab01db0c9f97a8d4a8e9cd5f774815522816536f1ba6ed09bb5"),
}


def desktop_version(requested=None):
    version = requested
    if not version:
        for root in [Path.home() / "Applications", Path("/Applications")]:
            for app in ("T3 Code.app", "T3 Code (Beta).app"):
                info = root / app / "Contents/Info.plist"
                if info.is_file():
                    version = plistlib.loads(info.read_bytes())["CFBundleShortVersionString"]
                    break
            if version:
                break
    if not version:
        version = "0.1.18"
    if version not in T3_RELEASES:
        raise ValueError("No pinned Linux release for this T3 Desktop version. Update Grafton or choose --runtime-version.")
    return version


def verify_t3(file, version):
    size, digest = T3_RELEASES[version]
    info = os.fstat(file.fileno())
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
            or info.st_mode & 0o077 or info.st_size != size):
        raise ValueError("Unsafe or incomplete T3 release cache entry")
    file.seek(0)
    if hashlib.file_digest(file, "sha256").hexdigest() != digest:
        raise ValueError("T3 package checksum mismatch. No package transferred.")
    file.seek(0)


@contextlib.contextmanager
def linux_t3_release(root, version):
    cache = root / ".runtimes"
    cache.mkdir(mode=0o700, exist_ok=True)
    info = cache.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Expected a private runtime cache directory")
    archive = cache / ("t3-" + version + "-linux-arm64.tar.gz")
    with (cache / ".download.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if not os.path.lexists(archive):
            url = f"https://github.com/pingdotgg/t3code/releases/download/v{version}/{archive.name}"
            with tempfile.NamedTemporaryFile(dir=cache, delete=False) as stage:
                try:
                    sp.run(["/usr/bin/curl", "--disable", "-fsSL", "--proto", "=https",
                            "--proto-redir", "=https", "--max-redirs", "5",
                            "--max-filesize", str(T3_RELEASES[version][0]),
                            "--connect-timeout", "15", "--max-time", "200", url],
                           stdin=sp.DEVNULL, stdout=stage, check=True, timeout=210)
                    verify_t3(stage, version)
                    os.replace(stage.name, archive)
                finally:
                    Path(stage.name).unlink(missing_ok=True)
        fd = os.open(archive, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        verify_t3(file, version)
        yield file


def provision_t3(root, name, version, guest, script, generation):
    def step(action, package=sp.DEVNULL, *, retry_transfer=False):
        # No guest output, shell command, path or network target is ever returned
        # to the host interpreter. The archive is extracted only in the VM.
        pin = (T3_RELEASES[version][1],) if action == "install" else ()
        result = sp.run(guest("/bin/sh", "-c", script, "grafton-node", action, version, name, *pin),
                        stdin=package, stdout=sp.DEVNULL, stderr=sp.DEVNULL,
                        env=dict(os.environ, GRAFTON_CLIENT_GENERATION=generation),
                        timeout=120 if action == "install" else 60)
        if result.returncode == 72 and action == "probe":
            return False
        if result.returncode == 76 and action == "install" and retry_transfer:
            return False
        if result.returncode:
            errors = {70: "Expected the managed Linux arm64 guest",
                      71: "Incomplete or incompatible guest T3 runtime. Existing files were preserved.",
                      73: "The installed guest runtime did not report the expected version",
                      74: "The guest T3 environment could not be named",
                      75: "The guest T3 server could not register /workspace",
                      76: "Guest T3 archive checksum mismatch. The transfer was discarded.",
                      77: "Could not stage the T3 archive. Check available space in the VM.",
                      78: "Could not extract the verified T3 archive in the VM"}
            raise ValueError(errors.get(result.returncode, f"Guest T3 {action} failed (exit {result.returncode})"))
        return True

    if not step("probe"):
        with linux_t3_release(root, version) as archive:
            # A stream can end early even after the host read the complete file.
            # Retry once only after the failed process exited before extraction
            # and a fresh probe confirms the same VM still has no runtime.
            if not step("install", archive, retry_transfer=True) and not step("probe"):
                verify_t3(archive, version)
                step("install", archive)
    step("register")

import hashlib
import json
import platform
import shutil
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path
import utils

VERSIONS_NDJSON_URL = (
    "https://raw.githubusercontent.com/astral-sh/versions/main/v1/python-build-standalone.ndjson"
)
RUNTIMES_DIR = utils.pim_home() / "runtimes"


def prune_runtime(py_root: Path) -> None:
    """Remove pip, ensurepip, IDLE, and stdlib tests from an extracted runtime."""
    # POSIX uses lib/pythonX.Y/, Windows uses Lib/
    lib_dirs = list(py_root.glob("lib/python3.*")) + [py_root / "Lib"]

    for lib in lib_dirs:
        if not lib.is_dir():
            continue
        for rel in ("ensurepip", "idlelib", "test"):
            shutil.rmtree(lib / rel, ignore_errors=True)
        for pip_item in (lib / "site-packages").glob("pip*"):
            if pip_item.is_dir():
                shutil.rmtree(pip_item, ignore_errors=True)
            else:
                pip_item.unlink(missing_ok=True)

    # Remove POSIX wrapper scripts in bin/
    bin_dir = py_root / "bin"
    if bin_dir.is_dir():
        for script in list(bin_dir.glob("pip*")) + list(bin_dir.glob("idle*")):
            script.unlink(missing_ok=True)


def get_target_triple() -> str:
    """Returns the system details in same format as in the file name will have it."""
    sys_name = platform.system().lower()
    machine = platform.machine().lower()

    mapping = {
        ("linux", "x86_64"): "x86_64-unknown-linux-gnu",
        ("linux", "aarch64"): "aarch64-unknown-linux-gnu",
        ("darwin", "arm64"): "aarch64-apple-darwin",
        ("darwin", "x86_64"): "x86_64-apple-darwin",
        ("windows", "amd64"): "x86_64-pc-windows-msvc",
        ("windows", "x86_64"): "x86_64-pc-windows-msvc",
    }
    try:
        return mapping[(sys_name, machine)]
    except KeyError:
        raise RuntimeError(f"Unsupported platform: {sys_name}/{machine}")


def find_release(version_spec: str) -> tuple[str, str, str]:
    """Return (filename, expected_sha256, download_url) for any current or historical version."""
    freethreaded = version_spec.endswith("t")
    version_prefix = version_spec.removesuffix("t")
    allow_prerelease = any(tag in version_prefix for tag in ("a", "b", "rc"))

    target = get_target_triple()
    expected_variant = (
        "freethreaded+install_only_stripped" if freethreaded else "install_only_stripped"
    )

    print(f"Looking for version {version_spec}")

    with urllib.request.urlopen(VERSIONS_NDJSON_URL) as resp:
        for raw_line in resp:
            if not raw_line.strip():
                continue

            entry = json.loads(raw_line)
            # entry["version"] looks like "3.10.22+20261015" or "3.16.0a2+20261124"
            py_version = entry["version"].split("+", 1)[0]

            if not allow_prerelease and any(tag in py_version for tag in ("a", "b", "rc")):
                continue

            if py_version != version_prefix and not py_version.startswith(f"{version_prefix}."):
                continue

            for artifact in entry.get("artifacts", []):
                if (
                    artifact.get("platform") == target
                    and artifact.get("variant") == expected_variant
                ):
                    url = artifact["url"]
                    filename = urllib.parse.unquote(url.rsplit("/", 1)[-1])
                    return filename, artifact["sha256"], url

    raise ValueError(f"No {expected_variant} build found for Python {version_spec} ({target})")

def _render_progress(label: str, downloaded: int, total: int, width: int = 28) -> None:
    mb = 1024 * 1024
    if total > 0:
        ratio = min(downloaded / total, 1.0)
        filled = int(width * ratio)
        bar = "█" * filled + "░" * (width - filled)
        line = f"\r{label} [{bar}] {ratio * 100:5.1f}% ({downloaded / mb:.1f}/{total / mb:.1f} MB)"
    else:
        line = f"\r{label} {downloaded / mb:.1f} MB"
    sys.stdout.write(line)
    sys.stdout.flush()


def download_python(version_spec: str) -> str:
    freethreaded = version_spec.endswith("t")
    filename, expected_sha256, url = find_release(version_spec)
    exact_version = filename.removeprefix("cpython-").split("+", 1)[0]
    print(f"Downloading {exact_version}")
    if freethreaded:
        exact_version += "t"

    dest_dir = RUNTIMES_DIR / exact_version
    if dest_dir.exists():
        print(f"Python {exact_version} already installed at {dest_dir}")
        return dest_dir

    RUNTIMES_DIR.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(dir=RUNTIMES_DIR, prefix=".tmp-") as tmp:
        tmp_path = Path(tmp)
        tarball_path = tmp_path / filename

        hasher = hashlib.sha256()
        downloaded = 0
        label = f"Python {exact_version}"

        with urllib.request.urlopen(url) as resp, open(tarball_path, "wb") as out:
            total_bytes = int(resp.headers.get("Content-Length", 0))
            while chunk := resp.read(1024 * 64):
                out.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)
                _render_progress(label, downloaded, total_bytes)
        sys.stdout.write("\n")

        actual_sha256 = hasher.hexdigest()
        if actual_sha256 != expected_sha256:
            raise RuntimeError(
                f"SHA-256 mismatch for {filename}: expected {expected_sha256}, got {actual_sha256}"
            )

        print(f"Extracting and pruning Python {exact_version}...")
        extract_dir = tmp_path / "extracted"
        with tarfile.open(tarball_path, "r:gz") as tar:
            tar.extractall(extract_dir, filter="data")

        extracted_py = extract_dir / "python"
        prune_runtime(extracted_py)
        extracted_py.rename(dest_dir)

    return exact_version


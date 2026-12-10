from __future__ import annotations

import configparser
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
import time
from typing import Any
import zipfile

from packaging.markers import default_environment, prepare_environment
from packaging.metadata import Metadata
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import Tag, compatible_tags, cpython_tags, parse_tag
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from packaging.version import InvalidVersion, Version
import requests

import utils

PIM_DIR: Path = Path.home() / ".pim"
PACKAGES_DIR: Path = PIM_DIR / "packages"
PYPI_SIMPLE_URL: str = "https://pypi.org/simple"


@dataclass(frozen=True)
class CachedPackage:
    """Represents an already-extracted wheel stored in ~/.pim/packages/."""

    name: str
    version: str
    tag: str
    root_dir: Path
    metadata: dict[str, Any]


@dataclass(frozen=True)
class SelectedWheel:
    """Represents a resolved PyPI wheel artifact ready for download."""

    name: str
    version: str
    tag: str
    filename: str
    url: str
    sha256: str
    size: int
    file_entry: dict[str, Any]


@dataclass
class TransferState:
    """Mutable progress state for a single package in the live display."""

    label: str
    total_bytes: int = 0
    downloaded_bytes: int = 0
    start_time: float = field(default_factory=time.monotonic)
    status: str = "queued"  


class PacmanProgressDisplay:
    """Thread-safe multi-row progress renderer styled after Arch Linux's pacman."""

    def __init__(self, bar_width: int = 24) -> None:
        self.bar_width: int = bar_width
        self._lock: threading.Lock = threading.Lock()
        self._items: dict[str, TransferState] = {}
        self._order: list[str] = []
        self._rendered_lines: int = 0
        self._is_tty: bool = sys.stdout.isatty()

    def register(self, key: str, label: str, total_bytes: int = 0, status: str = "queued") -> None:
        """Add or reset a package row in the progress table."""
        with self._lock:
            if key not in self._items:
                self._order.append(key)
            self._items[key] = TransferState(
                label=label,
                total_bytes=total_bytes,
                start_time=time.monotonic(),
                status=status,
            )
            self._redraw_locked()

    def update(
        self,
        key: str,
        *,
        downloaded: int | None = None,
        total: int | None = None,
        status: str | None = None,
    ) -> None:
        """Update byte counts or status for a package row and redraw."""
        with self._lock:
            item = self._items.get(key)
            if item is None:
                return
            if total is not None and total > 0:
                item.total_bytes = total
            if downloaded is not None:
                item.downloaded_bytes = downloaded
            if status is not None:
                if status == "downloading" and item.status != "downloading":
                    item.start_time = time.monotonic()
                item.status = status
            self._redraw_locked()

    @staticmethod
    def _format_size(num_bytes: int) -> str:
        """Format bytes into compact KiB/MiB strings like pacman."""
        if num_bytes <= 0:
            return "   0.0 B"
        units = ("B", "KiB", "MiB", "GiB")
        val = float(num_bytes)
        for unit in units:
            if val < 1024.0 or unit == units[-1]:
                return f"{val:6.1f} {unit}"
            val /= 1024.0
        return f"{val:6.1f} GiB"

    def _format_row(self, item: TransferState) -> str:
        """Render a single pacman-style status line."""
        name_col = f" {item.label:<26}"

        if item.status == "cached":
            bar = "#" * self.bar_width
            return f"{name_col} {'cached':>10} {'--':>11} 00:00 [{bar}] 100%"

        if item.status == "error":
            bar = "!" * self.bar_width
            return f"{name_col} {'failed':>10} {'--':>11} 00:00 [{bar}] ERR"

        elapsed = max(time.monotonic() - item.start_time, 1e-3)
        speed = item.downloaded_bytes / elapsed
        mins, secs = divmod(int(elapsed), 60)
        timer = f"{mins:02d}:{secs:02d}"

        size_str = self._format_size(item.total_bytes or item.downloaded_bytes)
        speed_str = f"{self._format_size(int(speed)).strip()}/s"

        if item.status == "done":
            pct = 100
            filled = self.bar_width
        elif item.total_bytes > 0:
            ratio = min(item.downloaded_bytes / item.total_bytes, 1.0)
            pct = int(ratio * 100)
            filled = int(self.bar_width * ratio)
        else:
            pct = 0
            filled = 0

        bar = "#" * filled + "-" * (self.bar_width - filled)
        return f"{name_col} {size_str:>10} {speed_str:>11} {timer} [{bar}] {pct:3d}%"

    def _redraw_locked(self) -> None:
        """Redraw all tracked rows in place on TTY terminals."""
        if not self._order:
            return

        lines = [self._format_row(self._items[k]) for k in self._order]

        if self._is_tty:
            if self._rendered_lines > 0:
                sys.stdout.write(f"\033[{self._rendered_lines}A")
            for line in lines:
                sys.stdout.write(f"\r\033[2K{line}\n")
            sys.stdout.flush()
            self._rendered_lines = len(lines)
        else:
            for k in self._order:
                item = self._items[k]
                if item.status in {"cached", "done", "error"}:
                    sys.stdout.write(self._format_row(item) + "\n")
            sys.stdout.flush()


class PyPIClient:
    """Thread-safe PyPI Simple Repository JSON client with per-thread sessions."""

    def __init__(self, index_url: str = PYPI_SIMPLE_URL) -> None:
        self.index_url: str = index_url.rstrip("/")
        self._local: threading.local = threading.local()
        self._index_cache: dict[str, dict[str, Any]] = {}
        self._cache_lock: threading.Lock = threading.Lock()

    def session(self) -> requests.Session:
        """Return a persistent requests.Session bound to the current worker thread."""
        sess: requests.Session | None = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"Accept": "application/vnd.pypi.simple.v1+json"})
            self._local.session = sess
        return sess

    def get_project_index(self, package_name: str) -> dict[str, Any]:
        """Fetch and cache the PEP 691 Simple JSON payload for a normalized package."""
        normalized = canonicalize_name(package_name, validate=True)

        with self._cache_lock:
            cached = self._index_cache.get(normalized)
            if cached is not None:
                return cached

        url = f"{self.index_url}/{normalized}/"
        resp = self.session().get(url, timeout=15)
        resp.raise_for_status()
        payload: dict[str, Any] = resp.json()

        with self._cache_lock:
            self._index_cache[normalized] = payload
        return payload


def parse_runtime_version(runtime_str: str) -> tuple[int, int, int, bool]:
    """Parse a pim runtime string like '3.14.10t' into (major, minor, patch, freethreaded)."""
    freethreaded = runtime_str.endswith("t")
    clean = runtime_str.removesuffix("t")
    parts = [int(p) for p in clean.split(".")]
    major = parts[0] if len(parts) > 0 else 3
    minor = parts[1] if len(parts) > 1 else 12
    patch = parts[2] if len(parts) > 2 else 0
    return major, minor, patch, freethreaded


def build_target_tags(major: int, minor: int, freethreaded: bool) -> list[Tag]:
    """Build priority-ordered compatibility tags for the target CPython runtime."""
    py_ver = (major, minor)
    interp = f"cp{major}{minor}"

    if freethreaded:
        abi = f"{interp}t"
    elif py_ver < (3, 8):
        abi = f"{interp}m"
    else:
        abi = interp

    return [
        *cpython_tags(python_version=py_ver, abis=[abi]),
        *compatible_tags(python_version=py_ver, interpreter=interp),
    ]


def build_marker_environment(major: int, minor: int, patch: int) -> dict[str, Any]:
    """Construct a PEP 508 environment dict targeting the project's configured runtime."""
    env: dict[str, Any] = dict(default_environment())
    env["python_version"] = f"{major}.{minor}"
    env["python_full_version"] = f"{major}.{minor}.{patch}"
    env["implementation_version"] = f"{major}.{minor}.{patch}"
    return env


def parse_package_input(package_spec: str, version: str | None = None) -> tuple[str, set[str], SpecifierSet]:
    """Parse 'pkg[extra]>=1.0' + optional explicit version into (name, extras, SpecifierSet)."""
    req = Requirement(package_spec)
    norm_name = canonicalize_name(req.name, validate=True)
    specifier = req.specifier

    if version is not None:
        clean_ver = version.strip()
        if re.match(r"^[0-9]", clean_ver):
            specifier = specifier & SpecifierSet(f"=={clean_ver}")
        else:
            specifier = specifier & SpecifierSet(clean_ver)

    return norm_name, set(req.extras), specifier


def find_cached_package(
    name: str,
    specifier: SpecifierSet,
    supported_tags: list[Tag],
    packages_dir: Path = PACKAGES_DIR,
) -> CachedPackage | None:
    """Check ~/.pim/packages/<name>/ for an already-installed compatible wheel."""
    pkg_dir = packages_dir / name
    if not pkg_dir.is_dir():
        return None

    tag_rank: dict[str, int] = {str(t): idx for idx, t in enumerate(supported_tags)}
    allow_prereleases = bool(specifier.prereleases)

    candidates: list[tuple[Version, Path]] = []
    for ver_dir in pkg_dir.iterdir():
        if not ver_dir.is_dir():
            continue
        try:
            parsed_ver = Version(ver_dir.name)
        except InvalidVersion:
            continue
        if parsed_ver in specifier or (
            allow_prereleases and specifier.contains(parsed_ver, prereleases=True)
        ):
            candidates.append((parsed_ver, ver_dir))

    candidates.sort(key=lambda pair: pair[0], reverse=True)

    for parsed_ver, ver_dir in candidates:
        best_rank = len(tag_rank)
        best_tag_dir: Path | None = None

        for tag_dir in ver_dir.iterdir():
            meta_file = tag_dir / "pkg-metadata.json"
            if not tag_dir.is_dir() or not meta_file.is_file():
                continue

            for expanded_tag in parse_tag(tag_dir.name):
                rank = tag_rank.get(str(expanded_tag))
                if rank is not None and rank < best_rank:
                    best_rank = rank
                    best_tag_dir = tag_dir

        if best_tag_dir is not None:
            meta_data = json.loads((best_tag_dir / "pkg-metadata.json").read_text(encoding="utf-8"))
            return CachedPackage(
                name=name,
                version=str(parsed_ver),
                tag=best_tag_dir.name,
                root_dir=best_tag_dir,
                metadata=meta_data,
            )

    return None


def select_best_wheel(
    index_data: dict[str, Any],
    specifier: SpecifierSet,
    supported_tags: list[Tag],
    target_py_version: Version,
) -> SelectedWheel:
    """Select the highest-versioned compatible wheel (latest stable when specifier is empty)."""
    rank_map: dict[Tag, int] = {tag: idx for idx, tag in enumerate(supported_tags)}
    allow_prereleases = bool(specifier.prereleases)

    compatible_by_version: dict[Version, tuple[int, str, dict[str, Any]]] = {}

    for entry in index_data.get("files", []):
        filename: str = entry.get("filename", "")
        if not filename.endswith(".whl") or entry.get("yanked"):
            continue

        req_py: str | None = entry.get("requires-python")
        if req_py:
            try:
                if not SpecifierSet(req_py).contains(target_py_version, prereleases=True):
                    continue
            except Exception:
                pass

        try:
            _, version, _, wheel_tags = parse_wheel_filename(filename)
        except InvalidWheelFilename:
            continue

        if (version.is_prerelease or version.is_devrelease) and not allow_prereleases:
            continue

        if not specifier.contains(version, prereleases=allow_prereleases):
            continue

        best_entry_rank = len(supported_tags)
        best_tag_str = ""
        for tag in wheel_tags:
            r = rank_map.get(tag)
            if r is not None and r < best_entry_rank:
                best_entry_rank = r
                best_tag_str = str(tag)

        if best_entry_rank < len(supported_tags):
            prev = compatible_by_version.get(version)
            if prev is None or best_entry_rank < prev[0]:
                stem_parts = filename.removesuffix(".whl").split("-")
                tag_dir_name = "-".join(stem_parts[-3:]) if len(stem_parts) >= 3 else best_tag_str
                compatible_by_version[version] = (best_entry_rank, tag_dir_name, entry)

    if not compatible_by_version:
        raise ValueError(
            f"No compatible wheel found for {index_data.get('name')} matching '{specifier or 'latest'}'"
        )

    latest_version = max(compatible_by_version.keys())
    _, tag_dir_name, chosen = compatible_by_version[latest_version]
    sha256 = (chosen.get("hashes") or {}).get("sha256", "")

    return SelectedWheel(
        name=canonicalize_name(index_data["name"]),
        version=str(latest_version),
        tag=tag_dir_name,
        filename=chosen["filename"],
        url=chosen["url"],
        sha256=sha256,
        size=int(chosen.get("size") or 0),
        file_entry=chosen,
    )


def fetch_wheel_metadata(wheel: SelectedWheel, client: PyPIClient) -> Metadata:
    """Fetch and parse core METADATA via PEP 658/714 sidecar or wheel ZIP fallback."""
    meta_info = wheel.file_entry.get("core-metadata") or wheel.file_entry.get(
        "data-dist-info-metadata"
    )

    if meta_info:
        resp = client.session().get(f"{wheel.url}.metadata", timeout=15)
        resp.raise_for_status()
        raw_bytes = resp.content

        if isinstance(meta_info, dict) and (expected_sha := meta_info.get("sha256")):
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if actual_sha != expected_sha:
                raise RuntimeError(f"Metadata SHA-256 mismatch for {wheel.filename}")

        return Metadata.from_email(raw_bytes.decode("utf-8"), validate=False)

    resp = client.session().get(wheel.url, timeout=30)
    resp.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        for member in zf.namelist():
            if member.endswith(".dist-info/METADATA"):
                return Metadata.from_email(zf.read(member).decode("utf-8"), validate=False)

    raise RuntimeError(f"No METADATA found inside {wheel.filename}")


def _write_console_scripts(entry_points_text: str, bin_dir: Path) -> None:
    """Generate executable console_scripts wrappers inside bin_dir."""
    parser = configparser.ConfigParser()
    parser.read_string(entry_points_text)

    if not parser.has_section("console_scripts"):
        return

    bin_dir.mkdir(parents=True, exist_ok=True)
    for script_name, target in parser.items("console_scripts"):
        module_part, _, attr_part = target.strip().partition(":")
        if not module_part or not attr_part:
            continue

        call_expr = f"{attr_part}()"
        wrapper = (
            "#!/usr/bin/env python3\n"
            "import sys\n"
            f"from {module_part} import {attr_part.split('.')[0]}\n"
            f"if __name__ == '__main__':\n"
            f"    sys.exit({call_expr})\n"
        )
        script_path = bin_dir / script_name
        script_path.write_text(wrapper, encoding="utf-8")
        script_path.chmod(0o755)


def _safe_extract_member(zf: zipfile.ZipFile, member: zipfile.ZipInfo, dest_path: Path, base_dir: Path) -> None:
    """Safely extract a single zip member while guarding against path traversal."""
    resolved_base = base_dir.resolve()
    resolved_dest = dest_path.resolve()
    if not resolved_dest.is_relative_to(resolved_base):
        raise RuntimeError(f"Unsafe path in wheel archive: {member.filename}")

    if member.is_dir():
        resolved_dest.mkdir(parents=True, exist_ok=True)
        return

    resolved_dest.parent.mkdir(parents=True, exist_ok=True)
    with zf.open(member, "r") as src, open(resolved_dest, "wb") as dst:
        shutil.copyfileobj(src, dst)


def download_and_extract_wheel(
    wheel: SelectedWheel,
    metadata: Metadata,
    client: PyPIClient,
    display: PacmanProgressDisplay,
    packages_dir: Path = PACKAGES_DIR,
) -> CachedPackage:
    """Download a wheel with live progress, verify SHA-256, and extract atomically."""
    key = f"{wheel.name}@{wheel.version}"
    target_dir = packages_dir / wheel.name / wheel.version / wheel.tag
    target_dir.parent.mkdir(parents=True, exist_ok=True)

    display.update(key, total=wheel.size, status="downloading")

    try:
        with tempfile.TemporaryDirectory(dir=target_dir.parent, prefix=".tmp-") as tmp:
            tmp_path = Path(tmp)
            whl_path = tmp_path / wheel.filename
            stage_dir = tmp_path / "unpacked"
            site_packages_dir = stage_dir / "site-packages"
            bin_dir = stage_dir / "bin"
            include_dir = stage_dir / "include"
            site_packages_dir.mkdir(parents=True, exist_ok=True)

            hasher = hashlib.sha256()
            downloaded = 0

            with client.session().get(wheel.url, stream=True, timeout=60) as resp:
                resp.raise_for_status()
                header_size = int(resp.headers.get("Content-Length", 0))
                if header_size > 0:
                    display.update(key, total=header_size)

                with open(whl_path, "wb") as out:
                    for chunk in resp.iter_content(chunk_size=1024 * 64):
                        if not chunk:
                            continue
                        out.write(chunk)
                        hasher.update(chunk)
                        downloaded += len(chunk)
                        display.update(key, downloaded=downloaded)

            if wheel.sha256:
                actual_sha = hasher.hexdigest()
                if actual_sha != wheel.sha256:
                    raise RuntimeError(
                        f"SHA-256 mismatch for {wheel.filename}: expected {wheel.sha256}, got {actual_sha}"
                    )

            display.update(key, status="extracting")

            with zipfile.ZipFile(whl_path, "r") as zf:
                for member in zf.infolist():
                    rel = Path(member.filename)
                    parts = rel.parts
                    if not parts:
                        continue

                    if parts[0].endswith(".data") and len(parts) >= 2:
                        sub_bucket = parts[1]
                        inner_rel = Path(*parts[2:]) if len(parts) > 2 else Path()
                        if sub_bucket in {"purelib", "platlib"} and inner_rel.parts:
                            _safe_extract_member(
                                zf, member, site_packages_dir / inner_rel, site_packages_dir
                            )
                        elif sub_bucket == "scripts" and inner_rel.parts:
                            dest = bin_dir / inner_rel
                            _safe_extract_member(zf, member, dest, bin_dir)
                            if dest.is_file():
                                dest.chmod(0o755)
                        elif sub_bucket == "headers" and inner_rel.parts:
                            _safe_extract_member(
                                zf,
                                member,
                                include_dir / wheel.name / inner_rel,
                                include_dir,
                            )
                    else:
                        _safe_extract_member(zf, member, site_packages_dir / rel, site_packages_dir)
                        if len(parts) == 2 and parts[0].endswith(".dist-info") and parts[1] == "entry_points.txt":
                            ep_text = zf.read(member).decode("utf-8")
                            _write_console_scripts(ep_text, bin_dir)

            pkg_meta = {
                "name": wheel.name,
                "version": wheel.version,
                "tag": wheel.tag,
                "sha256": wheel.sha256,
                "requires_python": str(metadata.requires_python) if metadata.requires_python else None,
                "provides_extra": list(metadata.provides_extra or []),
                "requires_dist": [str(r) for r in (metadata.requires_dist or [])],
            }
            (stage_dir / "pkg-metadata.json").write_text(
                json.dumps(pkg_meta, indent=2) + "\n",
                encoding="utf-8",
            )

            if target_dir.exists():
                shutil.rmtree(target_dir)
            stage_dir.rename(target_dir)

        display.update(key, status="done")
        return CachedPackage(
            name=wheel.name,
            version=wheel.version,
            tag=wheel.tag,
            root_dir=target_dir,
            metadata=pkg_meta,
        )
    except Exception:
        display.update(key, status="error")
        raise


def _evaluate_requires_dist(
    raw_requires_dist: list[str],
    active_extras: set[str],
    base_env: dict[str, Any],
) -> list[Requirement]:
    """Filter raw Requires-Dist strings against the target runtime and active extras."""
    prepared = prepare_environment({**base_env, "extra": active_extras})
    active: list[Requirement] = []
    seen: set[Requirement] = set()

    for raw in raw_requires_dist:
        dep = Requirement(raw)
        if dep.marker is None or dep.marker.evaluate_prepared(prepared):
            if dep not in seen:
                seen.add(dep)
                active.append(dep)

    return active


def _format_package_key(name: str, extras: set[str]) -> str:
    """Format a canonical package name with sorted extras if any are active."""
    if not extras:
        return name
    return f"{name}[{','.join(sorted(extras))}]"


def _update_pim_json(
    pim_data: dict[str, Any],
    resolved_packages: dict[str, CachedPackage],
    extras_map: dict[str, set[str]],
    root_name: str,
) -> None:
    """Record all resolved packages (root and transitive dependencies) in pim.json."""
    packages: list[dict[str, str]] = pim_data.setdefault("packages", [])

    # Index existing entries in pim.json by canonical package name
    existing_by_name: dict[str, dict[str, str]] = {}
    for entry in packages:
        if not entry:
            continue
        raw_key = next(iter(entry.keys()))
        norm_name = canonicalize_name(Requirement(raw_key).name)
        existing_by_name[norm_name] = entry

    # Write the requested package first, followed by transitive dependencies sorted by name
    ordered_names = [root_name] + sorted(
        name for name in resolved_packages if name != root_name
    )

    for pkg_name in ordered_names:
        pkg = resolved_packages[pkg_name]
        active_extras = set(extras_map.get(pkg_name, set()))

        existing_entry = existing_by_name.get(pkg_name)
        if existing_entry is not None:
            old_key = next(iter(existing_entry.keys()))
            old_extras = set(Requirement(old_key).extras)
            new_key = _format_package_key(pkg.name, old_extras | active_extras)
            existing_entry.clear()
            existing_entry[new_key] = pkg.version
        else:
            new_key = _format_package_key(pkg.name, active_extras)
            new_entry = {new_key: pkg.version}
            packages.append(new_entry)
            existing_by_name[pkg_name] = new_entry

    pim_path = Path.cwd() / "pim.json"
    if pim_path.is_file():
        pim_path.write_text(json.dumps(pim_data, indent=4) + "\n", encoding="utf-8")


def install_package(
    package_spec: str,
    version: str | None = None,
    max_workers: int = 8,
) -> list[CachedPackage]:
    """Resolve and install a package (and its dependencies) into ~/.pim/packages/.

    Args:
        package_spec: Package name with optional extras/specifiers (e.g. 'numpy' or 'selfgraph[kuzu]').
        version: Optional version or specifier string; defaults to latest stable release if None.
        max_workers: Maximum concurrent worker threads for metadata and wheel downloads.

    Returns:
        List of CachedPackage entries for the root package and all resolved dependencies.
    """
    pim_data: dict[str, Any] = utils.get_pim_data()
    runtime_str: str = pim_data.get("python", "3.14.10t")

    major, minor, patch, freethreaded = parse_runtime_version(runtime_str)
    target_py = Version(f"{major}.{minor}.{patch}")
    supported_tags = build_target_tags(major, minor, freethreaded)
    marker_env = build_marker_environment(major, minor, patch)

    root_name, root_extras, root_spec = parse_package_input(package_spec, version)
    manifest_key = (
        f"{root_name}[{','.join(sorted(root_extras))}]" if root_extras else root_name
    )

    print(f":: Resolving {manifest_key} for Python {runtime_str}...")

    client = PyPIClient()
    display = PacmanProgressDisplay()
    state_lock = threading.Lock()

    constraints: dict[str, SpecifierSet] = {root_name: root_spec}
    extras_map: dict[str, set[str]] = {root_name: set(root_extras)}
    processed_signatures: set[tuple[str, str, tuple[str, ...]]] = set()
    resolved_packages: dict[str, CachedPackage] = {}
    in_flight: dict[Future[tuple[CachedPackage, list[Requirement]]], str] = {}

    def process_node(
        pkg_name: str, spec: SpecifierSet, extras: set[str]
    ) -> tuple[CachedPackage, list[Requirement]]:
        cached = find_cached_package(pkg_name, spec, supported_tags)
        if cached is not None:
            row_key = f"{cached.name}@{cached.version}"
            display.register(row_key, f"{cached.name}-{cached.version}", status="cached")
            raw_deps: list[str] = cached.metadata.get("requires_dist", [])
            child_reqs = _evaluate_requires_dist(raw_deps, extras, marker_env)
            return cached, child_reqs

        index_data = client.get_project_index(pkg_name)
        wheel = select_best_wheel(index_data, spec, supported_tags, target_py)

        exact_cached = find_cached_package(
            wheel.name, SpecifierSet(f"=={wheel.version}"), supported_tags
        )
        if exact_cached is not None:
            row_key = f"{exact_cached.name}@{exact_cached.version}"
            display.register(row_key, f"{exact_cached.name}-{exact_cached.version}", status="cached")
            raw_deps = exact_cached.metadata.get("requires_dist", [])
            child_reqs = _evaluate_requires_dist(raw_deps, extras, marker_env)
            return exact_cached, child_reqs

        row_key = f"{wheel.name}@{wheel.version}"
        display.register(
            row_key, f"{wheel.name}-{wheel.version}", total_bytes=wheel.size, status="queued"
        )

        metadata = fetch_wheel_metadata(wheel, client)
        raw_deps = [str(r) for r in (metadata.requires_dist or [])]
        child_reqs = _evaluate_requires_dist(raw_deps, extras, marker_env)

        installed = download_and_extract_wheel(wheel, metadata, client, display)
        return installed, child_reqs

    def schedule_if_needed(executor: ThreadPoolExecutor, pkg_name: str) -> None:
        with state_lock:
            spec = constraints[pkg_name]
            extras = extras_map[pkg_name]
            sig = (pkg_name, str(spec), tuple(sorted(extras)))
            if sig in processed_signatures:
                return
            processed_signatures.add(sig)
            fut = executor.submit(process_node, pkg_name, spec, set(extras))
            in_flight[fut] = pkg_name

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        schedule_if_needed(executor, root_name)

        while in_flight:
            done_futures = list(as_completed(in_flight))
            for fut in done_futures:
                pkg_name = in_flight.pop(fut)
                installed_pkg, child_reqs = fut.result()

                with state_lock:
                    resolved_packages[pkg_name] = installed_pkg

                for req in child_reqs:
                    child_name = canonicalize_name(req.name)
                    with state_lock:
                        prev_spec = constraints.get(child_name, SpecifierSet())
                        prev_extras = extras_map.get(child_name, set())
                        constraints[child_name] = prev_spec & req.specifier
                        extras_map[child_name] = prev_extras | set(req.extras)
                    schedule_if_needed(executor, child_name)

    _update_pim_json(pim_data, resolved_packages, extras_map, root_name)

    return list(resolved_packages.values())

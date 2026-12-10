from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from modules.pkg import (
    PACKAGES_DIR,
    PIM_DIR,
    build_target_tags,
    find_cached_package,
    parse_runtime_version,
)
import utils

RUNTIMES_DIR: Path = PIM_DIR / "runtimes"


def get_runtime_paths(runtime_str: str, runtimes_dir: Path = RUNTIMES_DIR) -> tuple[Path, Path]:
    """Return (python_executable, runtime_bin_dir) for an installed pim runtime."""
    runtime_root = runtimes_dir / runtime_str
    if os.name == "nt":
        python_bin = runtime_root / "python.exe"
        bin_dir = runtime_root
    else:
        python_bin = runtime_root / "bin" / "python3"
        bin_dir = runtime_root / "bin"

    if not python_bin.is_file():
        raise FileNotFoundError(
            f"Python runtime '{runtime_str}' is not installed at {python_bin}"
        )

    return python_bin, bin_dir


def resolve_environment_paths(
    pim_data: dict[str, Any],
    packages_dir: Path = PACKAGES_DIR,
) -> tuple[list[Path], list[Path]]:
    """Resolve site-packages and bin directories for all packages declared in pim.json."""
    runtime_str: str = pim_data.get("python", "")
    major, minor, _, freethreaded = parse_runtime_version(runtime_str)
    supported_tags = build_target_tags(major, minor, freethreaded)

    site_paths: list[Path] = []
    bin_paths: list[Path] = []

    for entry in pim_data.get("packages", []):
        if not entry:
            continue
        raw_key, version_str = next(iter(entry.items()))
        pkg_name = canonicalize_name(Requirement(raw_key).name)

        cached = find_cached_package(
            pkg_name,
            SpecifierSet(f"=={version_str}"),
            supported_tags,
            packages_dir=packages_dir,
        )
        if cached is None:
            raise FileNotFoundError(
                f"Package '{pkg_name}=={version_str}' is not cached in {packages_dir}. "
                "Install it first before running."
            )

        site_dir = cached.root_dir / "site-packages"
        if site_dir.is_dir():
            site_paths.append(site_dir)

        pkg_bin = cached.root_dir / "bin"
        if pkg_bin.is_dir():
            bin_paths.append(pkg_bin)

    return site_paths, bin_paths


def run_project(extra_args: list[str] | None = None) -> int:
    """Execute pim.json's 'main' entry point using the configured runtime and packages."""
    pim_data: dict[str, Any] = utils.get_pim_data()

    runtime_str: str | None = pim_data.get("python")
    if not runtime_str:
        raise ValueError("Missing 'python' version field in pim.json")

    main_entry: str | None = pim_data.get("main")
    if not main_entry:
        raise ValueError("Missing 'main' entry point field in pim.json")

    main_path = (Path.cwd() / main_entry).resolve()
    if not main_path.is_file():
        raise FileNotFoundError(f"Entry point '{main_entry}' not found at {main_path}")

    python_bin, runtime_bin_dir = get_runtime_paths(runtime_str)
    site_paths, pkg_bin_paths = resolve_environment_paths(pim_data)

    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(str(p) for p in site_paths)

    all_bins = [str(runtime_bin_dir), *(str(p) for p in pkg_bin_paths)]
    existing_path = env.get("PATH", "")
    env["PATH"] = os.pathsep.join([*all_bins, existing_path]) if existing_path else os.pathsep.join(all_bins)

    cmd = [str(python_bin), str(main_path), *(extra_args or [])]

    if os.name == "nt":
        return subprocess.run(cmd, env=env).returncode

    # Replace the pim process directly on POSIX so signals and TTY pass straight through
    os.execvpe(str(python_bin), cmd, env)

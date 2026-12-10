import json
import typer
import modules
import utils
import os

app = typer.Typer(
    name="pim",
    help="High-performance, environmentless Python package and runtime manager.",
    no_args_is_help=True,
)

# Sub-command groups
py_app = typer.Typer(
    help="Manage standalone Python interpreter installations.",
    no_args_is_help=True,
)
pkg_app = typer.Typer(
    help="Inspect and query PyPI package metadata globally.",
    no_args_is_help=True,
)

app.add_typer(py_app, name="py")
app.add_typer(pkg_app, name="pkg")


# --- Root Commands ---


@app.command()
def init():
    """Initialize a fresh workspace manifest and select a Python version."""
    modules.init()


@app.command()
def add(package: str, version: str = ""):
    """Add a package dependency to the project context."""
    if version == "":
        installed = modules.install_package(package)
    else:
        installed = modules.install_package(package, version)
    for pkg in installed:
        print(f"Ready: {pkg.name}=={pkg.version} ({pkg.tag}) -> {pkg.root_dir}")


@app.command()
def remove():
    """Remove a package dependency from the project configuration."""
    print("remove not implemented")


@app.command()
def sync():
    """Align the physical cache and environment state with the manifest file."""
    print("sync not implemented")


@app.command()
def tidy():
    """Scan project source files to prune or add dependencies automatically."""
    print("tidy not implemented")


@app.command()
def clear():
    """Clear local workspace configuration states and target environment links."""
    print("clear not implemented")


@app.command()
def run(script: str = ""):
    """Execute a Python script using dynamic, environmentless injection."""
    modules.run_project()


@app.command()
def tool():
    """Execute an installed package command-line utility directly."""
    print("tool not implemented")


@app.command()
def cache():
    """Audit and manage storage states of global package caches."""
    print("cache not implemented")


# --- `py` Subcommands ---


@py_app.command("search")
def py_search():
    """Search for available remote CPython runtime versions."""
    print("py search not implemented")


@py_app.command("versions")
def py_versions():
    """List all Python interpreter versions downloaded locally."""
    paths = utils.get_installed_versions_paths()
    for i in paths.keys():
        print(i)


@py_app.command("use")
def py_use():
    """Switch the current project workspace to a specific Python version."""
    versions = list( utils.get_installed_versions_paths().keys() )
    versions.append("Download new version")

    selected = utils.select_input(versions)
    final_version = selected
    if selected == "Download new version":
        version = input("Enter Version to download: ")
        final_version = modules.download_python(version)

    if "pim.json" in os.listdir():
        config = utils.get_pim_data()
        config['python'] = final_version

        with open("pim.json", "w", encoding="utf-8") as file:
            json.dump(config, file, indent=4, ensure_ascii=False)
    else:
        print("Do pim init first to create a pim project")




@py_app.command("download")
def py_download(version: str):
    """Download and cache a portable standalone CPython runtime version."""
    modules.download_python(version)


# TODO: Look at this later on
# @py_app.command("status")
# def py_status():
#     """Display full configuration diagnostics for the active runtime."""
#
#     """
#         Stuff like:
#         Resolved:    3.15.0t → NOT INSTALLED (run `pim py download 3.15t`)
#         Shell Hook:  .envrc stale (missing `lxml` — run `pim sync`)
#
#     """
#
#     print("py status not implemented")


# --- `pkg` Subcommands ---


@pkg_app.command("search")
def pkg_search():
    """Perform a rapid local fuzzy search against PyPI package names."""
    print("pkg search not implemented")


@pkg_app.command("info")
def pkg_info():
    """Display comprehensive metadata and caching status for a package."""
    print("pkg info not implemented")


if __name__ == "__main__":
    app()


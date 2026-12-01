from pathlib import Path
from typing import Any
from simple_term_menu import TerminalMenu

def pim_home() -> Path:
    return Path.home() / ".pim"

def get_installed_versions_paths():
    path = pim_home() / "runtimes"
    versions = {i.name: i / "bin" / ( "python" + ".".join(i.name.split(".")[0:2]) ) for i in path.iterdir()}
    return versions

def select_input(options: list[str]) -> str:
    print("Press / to filter")
    terminal_menu = TerminalMenu(options)
    option_index = terminal_menu.show()
    return options[option_index]

# TODO: Delete this
if __name__ == "__main__":
    print(select_input(["hello", "bye", "good"]))



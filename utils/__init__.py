from pathlib import Path
from typing import Any
from simple_term_menu import TerminalMenu
import json

def pim_home() -> Path:
    """
        Returns the path to the pim data store
    """
    return Path.home() / ".pim"

def get_installed_versions_paths():
    """
        Dictionary of installed versions: Path by checking the .pim/runtimes/
    """
    path = pim_home() / "runtimes"
    versions = {i.name: i / "bin" / ( "python" + ".".join(i.name.split(".")[0:2]) ) for i in path.iterdir()}
    return versions

def select_input(options: list[str]) -> str:
    """
        Termianl menu to get input
    """
    print("Press / to filter")
    terminal_menu = TerminalMenu(options)
    option_index = terminal_menu.show()
    return options[option_index]

def version_comparator(version_string: str, version) -> bool:
    return False

# TODO: Delete this
if __name__ == "__main__":
    print(select_input(["hello", "bye", "good"]))


def get_pim_data() -> dict:
    with open("pim.json", "r", encoding="utf-8") as file:
        config = json.load(file)
    return config

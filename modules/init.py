import os
from pathlib import Path
import warnings
import json
import utils
from .py_download import download_python

def init():
    """
        Initializes a pim project by creating a pim.json
    """
    cwd = Path( os.getcwd() )
    if (cwd / "pim.json").exists():
        print("A pim has been already been init here")
    else:
        # TODO: Ensure valid python versions used
        versions = list( utils.get_installed_versions_paths().keys() )
        versions.append("Download new version")

        selected = utils.select_input(versions)
        version = selected
        if selected == "Download new version":
            version = input("Enter Version to download: ")
            version = download_python(version)

        main = input("Entry point [Default: main.py]: ")
        if main == "":
            main  = "main.py"

        while not create_file(path=cwd, filename=main):
            main = input("Entry point [Default: main.py]: ")
            if main == "":
                main  = "main.py"

        config = {
                    "python": version,
                    "version": "0.0.0",
                    "main": main,
                    "scripts": { },
                    "packages": [ ],
                }
        with open("pim.json", "w", encoding="utf-8") as file:
            json.dump(config, file, indent=4, ensure_ascii=False)


def create_file(path: Path, filename: str) -> bool:
    """
        Safely creates a file and returns whether file was created or not
        :param path: The base path of the file
        :param filename: The name of the file??
    """
    with warnings.catch_warnings():
        warnings.simplefilter("error", SyntaxWarning)
        try:
            s = path / filename
            if s.exists():
                return True
            s.touch()
            return True
        except (SyntaxError, SyntaxWarning) as e:
            print("Invalid Input")
            # TODO: Add verbosity for this
            print("Caught:", type(e), e)
            return False

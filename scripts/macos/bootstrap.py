"""Start the project main.py inside the Dock app process."""

from __future__ import annotations

import os
import site
import sys


def main() -> None:
    project = os.environ["RESONANCE_PROJECT"]
    venv_python = os.environ["RESONANCE_PYTHON"]

    # Video decode workers spawn this interpreter. It must be the venv
    # python, not the Dock executable (that one always opens the player).
    sys.executable = venv_python
    os.chdir(project)

    resources = os.path.dirname(os.path.abspath(__file__))
    sys.path = [p for p in sys.path if os.path.abspath(p or ".") != resources]
    sys.path.insert(0, project)

    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    site_packages = os.path.join(project, ".venv", "lib", f"python{version}", "site-packages")
    if os.path.isdir(site_packages):
        site.addsitedir(site_packages)

    # The Dock process needed PYTHONHOME to find the standard library.
    # Children must be a normal venv interpreter, so drop it before main.
    os.environ.pop("PYTHONHOME", None)
    os.environ.pop("PYTHONNOUSERSITE", None)

    if os.environ.get("RESONANCE_SELFTEST") == "1":
        import PyQt6.QtWidgets  # noqa: F401

        print("selftest-ok", sys.executable, flush=True)
        return

    main_py = os.path.join(project, "main.py")
    sys.argv = [main_py, *sys.argv[1:]]
    import runpy

    runpy.run_path(main_py, run_name="__main__")


if __name__ == "__main__":
    main()

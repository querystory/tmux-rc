"""What `uvx tmux-rc` installs: the wheel, built by way of the sdist as a release is."""
import os
import re
import subprocess
from pathlib import Path
from zipfile import ZipFile

import openbus

ROOT = Path(__file__).parents[1]


def test_wheel_ships_the_app_and_nothing_else(tmp_path):
    subprocess.run(["uv", "build", "-q", "-o", tmp_path, ROOT], check=True)
    built, = tmp_path.glob(f"*-{openbus.__version__}-py3-none-any.whl")
    info = built.name.removesuffix("-py3-none-any.whl") + ".dist-info/"
    with ZipFile(built) as wheel:
        names = set(wheel.namelist())
        readme = wheel.read(info + "METADATA").decode().partition("\n\n")[2]
    source = subprocess.check_output(
        ["git", "ls-files", "-coz", "--exclude-standard", "openbus", "web"], cwd=ROOT, text=True)
    app = {re.sub("^web/", "openbus/web/", f) for f in source.split("\0")[:-1]}
    assert {n for n in names if not n.startswith(info)} == app
    assert info + "licenses/LICENSE" in names
    # PyPI has the README but none of the files around it.
    assert "](https://github.com/querystory/tmux-rc/blob/main/docs/scratch.md)" in readme
    assert not re.findall(r'\]\((?!https?:)[^)]*|src="(?!https:)[^"]*', readme)


def test_the_installed_command_runs(tmp_path):
    """Not editable: a wheel of its own, built now (uv's cache misses an edited source file),
    with the locked dependencies. A setting that stops the daemon doesn't hide the version."""
    said = subprocess.check_output(
        ["uv", "run", "-q", "--isolated", "--no-editable", "--no-dev", "--locked",
         "--refresh-package", "tmux-rc", "--project", ROOT, "tmux-rc", "--version"],
        cwd=tmp_path, text=True, env={**os.environ, "TMUXRC_LOG_LEVEL": "invalid"})
    assert said == f"tmux-rc {openbus.__version__}\n"

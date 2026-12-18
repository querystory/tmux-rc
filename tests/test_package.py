"""What `uvx openbus` installs: the wheel, built by way of the sdist as a release is."""
import re
import subprocess
from pathlib import Path
from zipfile import ZipFile

import openbus

ROOT = Path(__file__).parents[1]


def test_the_wheel_is_the_app_and_runs(tmp_path):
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
    # Its own commands, with the locked dependencies, so no upstream release fails this. A
    # setting that stops the daemon doesn't hide the version.
    venv, locked = tmp_path / "venv", tmp_path / "locked.txt"
    for args in (["export", "--locked", "--no-emit-project", "--no-hashes", "-o", locked],
                 ["venv", venv],
                 ["pip", "install", "--python", venv, "-c", locked, built]):
        subprocess.run(["uv", "-q", *args], cwd=ROOT, check=True)
    for command in ("openbus", "tmux-rc"):
        said = subprocess.check_output([venv / "bin" / command, "--version"], cwd=tmp_path,
                                       text=True, env={"TMUXRC_LOG_LEVEL": "invalid"})
        assert said == f"openbus {openbus.__version__}\n"

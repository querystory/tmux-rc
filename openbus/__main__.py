"""The openbus command, also installed as tmux-rc. `--version` answers before the daemon is
imported, so it still works with a setting that stops the import."""
import sys

from . import __version__


def main() -> None:
    if sys.argv[1:2] == ["--version"]:
        print(f"openbus {__version__}")  # noqa: T201 - the command's output
        return
    from .server import main as daemon  # noqa: PLC0415 - reads the settings as it loads
    daemon()


if __name__ == "__main__":
    main()

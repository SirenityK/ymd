from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("ymd")
except PackageNotFoundError:
    __version__ = "0+unknown"


class YmdError(Exception):
    """An error whose message is meant for the user."""

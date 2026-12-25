import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from ymd import completions
from ymd.cli import SHELLS, parse_args


def test_accepts_positionals_around_options():
    args = parse_args(["download", "u1", "-o", "lib", "u2", "--jobs", "3", "u3"])
    assert args.urls == ["u1", "u2", "u3"]
    assert (args.library, args.jobs) == (Path("lib"), 3)
    assert parse_args(["lyrics", "a", "--force", "b"]).paths == [Path("a"), Path("b")]


def test_comma_lists():
    args = parse_args(["download", "--release-types", "single,ep", "--release-types", "album"])
    assert args.release_types == ["single", "ep", "album"]
    assert args.lyrics_order == ["unison", "lrclib", "ytmusic"]
    args = parse_args(["lyrics", "x", "--lyrics-order", "lrclib,unison"])
    assert args.lyrics_order == ["lrclib", "unison"]
    assert parse_args(["download"]).release_types == []


@pytest.mark.parametrize("argv", [
    [], ["download", "--jobs", "0"], ["download", "--jobs", "17"], ["download", "--format", "mp3"],
    ["download", "--release-types", "single,nope"], ["download", "--unknown"], ["lyrics"],
])
def test_rejects_bad_arguments(argv):
    with pytest.raises(SystemExit) as error:
        parse_args(argv)
    assert error.value.code == 2


def test_environment_defaults(monkeypatch):
    monkeypatch.setenv("YMD_LIBRARY", "/music")
    monkeypatch.setenv("YMD_COOKIES", "/cookies.txt")
    args = parse_args(["download"])
    assert (args.library, args.cookies) == (Path("/music"), Path("/cookies.txt"))


def test_source_default(monkeypatch, capsys):
    monkeypatch.delenv("YMD_SOURCE", raising=False)
    assert parse_args(["download"]).source == "song"
    monkeypatch.setenv("YMD_SOURCE", "upload")
    assert parse_args(["download"]).source == "upload"
    assert parse_args(["download", "--source", "song"]).source == "song"
    monkeypatch.setenv("YMD_SOURCE", "nope")
    with pytest.raises(SystemExit):
        parse_args(["download"])
    assert "YMD_SOURCE" in capsys.readouterr().err


def test_parsing_loads_no_heavy_modules():
    code = (
        "import sys; from ymd.cli import parse_args; parse_args(['download', 'x']);"
        "print([m for m in ('yt_dlp', 'requests', 'mutagen', 'shtab', 'questionary')"
        " if m in sys.modules])"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "[]"


@pytest.mark.parametrize("shell", SHELLS)
def test_completions_are_static_and_complete(shell, monkeypatch):
    monkeypatch.setenv("YMD_LIBRARY", "/private/library")
    script = completions.generate(shell)
    for word in ("install-completions", "release-types", "lrclib", "m4a", "nushell"):
        assert word in script
    assert "/private/library" not in script
    assert "python" not in script.lower()
    checker = {"bash": "bash", "zsh": "zsh", "fish": "fish"}.get(shell)
    if checker and shutil.which(checker):
        subprocess.run([checker, "-n"], input=script, text=True, check=True)

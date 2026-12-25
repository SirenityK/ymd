"""The `.m3u8` file written for a user playlist."""

import re
import threading

from ymd import YmdError
from ymd.media import read_audio_meta, sanitize_component

EARLIER = re.compile(r"^#YMD-FROM:(\S+)\n#YMD-(PICKED|FOUND):(\S+)$", re.M)

_write_lock = threading.Lock()  # so that parallel playlists with one name see each other's file


def playlist_path(library, name, source):
    """`<name>.m3u8`, or `<name> [<id>].m3u8` when another playlist has that name."""
    stem = sanitize_component(name)
    path = library / "Playlists" / f"{stem}.m3u8"
    if path.exists() and f"{source}\n" not in _read(path):
        path = path.with_name(f"{stem} [{source.rpartition('=')[2]}].m3u8")
    return path


def read_earlier(path):
    """Maps entry ids to what an earlier run chose: (id, or None to skip it; picked by hand)."""
    if not path.exists():
        return {}
    return {
        entry: (None if chosen == "-" else chosen, kind == "PICKED")
        for entry, kind, chosen in EARLIER.findall(_read(path))
    }


def write_playlist(library, name, source, choices, files):
    text = render_m3u(library, name, source, choices, files)
    with _write_lock:
        path = playlist_path(library, name, source)
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")
    print(f"  playlist saved to {path}")


def render_m3u(library, name, source, choices, files):
    """Extended M3U with paths relative to `<library>/Playlists/`. `files` maps video
    ids to library files."""
    lines = ["#EXTM3U", f"#PLAYLIST:{name}", f"# source: {source}"]
    for choice in choices:
        entry = choice.entry
        title = entry.title or entry.id
        file = files.get(choice.id)
        if file or choice.picked:
            kind = "PICKED" if choice.picked else "FOUND"
            lines += [f"#YMD-FROM:{entry.id}", f"#YMD-{kind}:{choice.id or '-'}"]
        if file is None:
            state = "skipped" if choice.picked and choice.id is None else "missing"
            lines.append(f"# {state}: {title} (https://music.youtube.com/watch?v={entry.id})")
            continue
        try:
            meta = read_audio_meta(file)
            seconds, label = meta.duration, f"{meta.artist} - {meta.title}"
        except YmdError:
            seconds, label = -1, title
        lines.append(f"#EXTINF:{seconds},{label}")
        lines.append(f"../{file.relative_to(library).as_posix()}")
    return "\n".join(lines) + "\n"


def _read(path):
    return path.read_text(encoding="utf-8", errors="replace")

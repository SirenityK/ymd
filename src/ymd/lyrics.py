"""Lyrics providers and LRC formatting."""

import re
import sys
from dataclasses import dataclass

import requests

from ymd import YmdError, http, innertube

UNISON_API = "https://unison.betterlyrics.org/lyrics"
LRCLIB_API = "https://lrclib.net/api"
MIN_LRCLIB_SCORE = 50.0

LRC_TIMESTAMP = re.compile(r"^\s*\[([0-9]{1,3}):([0-9]{1,2})(?:[.:]([0-9]{1,3}))?\]", re.M)
TTML_PARAGRAPH = re.compile(
    r"""<p\b[^>]*\bbegin\s*=\s*["']([^"']+)["'][^>]*>(.*?)</p>""", re.I | re.S
)
TTML_BREAK = re.compile(r"<br\s*/?>", re.I)
XML_TAG = re.compile(r"<[^>]+>")
XML_ENTITY = re.compile(r"&(#x[0-9a-fA-F]+|#[0-9]+|amp|lt|gt|quot|apos);")
NAMED_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
CJK = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")
INSTRUMENTAL_MARKERS = (
    "instrumental", "off vocal", "off-vocal", "offvocal", "karaoke", "backing track", "カラオケ",
    "伴奏", "(inst", "[inst", "inst.",
)


@dataclass
class LyricsQuery:
    video_id: str | None
    title: str
    artist: str
    album: str | None = None
    duration: int | None = None


@dataclass
class LyricsResult:
    text: str
    synced: bool
    provider: str


def is_instrumental_title(title):
    title = title.lower()
    return any(marker in title for marker in INSTRUMENTAL_MARKERS)


def lookup(query, order, verbose=False):
    """The first synced result in provider order, or else the first plain one."""
    if is_instrumental_title(query.title):
        return None
    plain = None
    for provider in order:
        result = PROVIDERS[provider](query, verbose)
        if result and result.synced:
            return result
        plain = plain or result
    return plain


def _get_json(url, params):
    """Returns (HTTP status, decoded body or None)."""
    try:
        response = http.get(url, params=params)
        return response.status_code, response.json() if response.ok else None
    except (requests.RequestException, ValueError):
        return None, None


# --- Unison ----------------------------------------------------------------


def _fetch_unison(query, verbose):
    if not query.video_id:
        return None
    status, body = _get_json(UNISON_API, {"v": query.video_id})
    if verbose and status not in (None, 200, 404):
        print(f"  unison: HTTP {status}", file=sys.stderr)
    data = body.get("data") if isinstance(body, dict) and body.get("success") else None
    raw = (data.get("lyrics") or "") if isinstance(data, dict) else ""
    if not raw.strip():
        return None
    kind = (data.get("format") or "").lower()
    if kind == "ttml":
        text = ttml_to_lrc(raw)
        return LyricsResult(text, True, "unison") if text else None
    text = normalize_lyrics(raw)
    return LyricsResult(text, kind == "lrc" or bool(LRC_TIMESTAMP.search(text)), "unison")


def ttml_to_lrc(ttml):
    lines = []
    for begin, raw in TTML_PARAGRAPH.findall(ttml):
        timestamp = _parse_ttml_time(begin)
        if timestamp is None:
            return None
        text = _decode_entities(XML_TAG.sub("", TTML_BREAK.sub(" ", raw)))
        text = " ".join(text.split())
        if text:
            lines.append((timestamp, text))
    lines.sort(key=lambda line: line[0])
    return "\n".join(
        f"[{ms // 60_000:02}:{ms % 60_000 // 1000:02}.{ms % 1000 // 10:02}] {text}"
        for ms, text in lines
    ) or None


def _parse_ttml_time(value):
    parts = value.strip().split(":")
    if len(parts) > 3:
        return None
    if len(parts) == 1:
        parts = [parts[0].rstrip("s")]
    try:
        seconds = 0.0
        for part in parts:
            seconds = seconds * 60 + float(part)
        return max(0, int(seconds * 1000 + 0.5))
    except (ValueError, OverflowError):
        return None


def _decode_entities(value):
    def decode(match):
        entity = match[1]
        if entity in NAMED_ENTITIES:
            return NAMED_ENTITIES[entity]
        code = int(entity[2:], 16) if entity[1] == "x" else int(entity[1:])
        valid = code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF
        return chr(code) if valid else match[0]

    return XML_ENTITY.sub(decode, value)


# --- LRCLIB ----------------------------------------------------------------


def _fetch_lrclib(query, verbose):
    pairs = [
        (title, artist)
        for title in title_candidates(query.title)
        for artist in artist_candidates(query.artist)
    ]
    best_score, best = 0.0, None

    def consider(items, title, artist):
        nonlocal best_score, best
        for item in items:
            score = score_lrclib_candidate(item, query, title, artist)
            result = _lrclib_result(item)
            if result and score >= 0 and (best is None or score > best_score):
                best_score, best = score, result

    for title, artist in pairs:
        consider(_lrclib_search({"track_name": title, "artist_name": artist}), title, artist)
        if best and best_score >= 80:
            return best

    # The exact endpoint is quick but can return a romanized or translated version
    # when several entries share the same title and duration; use it only when the
    # search ranking did not produce a confident match.
    if best is None or best_score < 60:
        for title, artist in pairs:
            params = {"track_name": title, "artist_name": artist}
            if query.duration is not None:
                params["duration"] = query.duration
            _, item = _get_json(f"{LRCLIB_API}/get", params)
            if (
                isinstance(item, dict)
                and score_lrclib_candidate(item, query, title, artist) >= MIN_LRCLIB_SCORE
                and (result := _lrclib_result(item))
            ):
                return result

    if best is None:
        items = _lrclib_search({"q": f"{query.artist} {query.title}"})
        consider(items, query.title, query.artist)

    if best is None and verbose:
        print(f"  lrclib: no match for {query.artist} — {query.title}", file=sys.stderr)
    return best if best_score >= MIN_LRCLIB_SCORE else None


def _lrclib_search(params):
    _, items = _get_json(f"{LRCLIB_API}/search", params)
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _lrclib_result(item):
    if item.get("instrumental"):
        return None
    for key, synced in (("syncedLyrics", True), ("plainLyrics", False)):
        if (item.get(key) or "").strip():
            return LyricsResult(normalize_lyrics(item[key]), synced, "lrclib")
    return None


def score_lrclib_candidate(item, query, title, artist):
    def match(found, wanted, exact, partial, mismatch):
        if found is None:
            return mismatch
        if _identity(found) == _identity(wanted):
            return exact
        found, wanted = found.lower(), wanted.lower()
        return partial if wanted in found or found in wanted else mismatch

    score = match(item.get("trackName"), title, 30.0, 12.0, -10.0)
    score += match(item.get("artistName"), artist, 20.0, 8.0, -5.0)

    if query.duration is not None and item.get("duration") is not None:
        difference = abs(query.duration - item["duration"])
        if difference <= 2:
            score += 50
        elif difference <= 5:
            score += 30
        elif difference <= 10:
            score += 10
        else:
            score -= difference

    synced = item.get("syncedLyrics") or ""
    if synced.strip():
        score += 20
        if timing := synced_timing(synced):
            last, line_count, synthetic = timing
            if synthetic:
                score -= 100
            if query.duration is not None and query.duration > 5:
                ratio = last / query.duration
                if last > query.duration + 15 or ratio > 1.08:
                    score -= 25
                elif ratio < 0.5:
                    score -= 30
                elif ratio < 0.7:
                    score -= 10
                else:
                    score += 15
            elif line_count < 2:
                score -= 5
    else:
        score += 5

    # Japanese and other CJK songs often have several LRCLIB entries: the
    # original lyrics, a transliteration, and a translation. Prefer the one
    # written in the same script as the requested title/album.
    if CJK.search(query.title) or CJK.search(query.album or ""):
        lyrics = item.get("syncedLyrics") or item.get("plainLyrics") or ""
        score += 20 if CJK.search(lyrics) else -20
    return score


def synced_timing(text):
    """Returns (last timestamp in seconds, line count, looks synthetic).

    A synthetic file has one line per second for most of its lines, which is a
    common sign of a broken timestamp column in community submissions."""
    times = [
        int(minutes) * 60 + int(seconds) + (float(f"0.{fraction}") if fraction else 0.0)
        for minutes, seconds, fraction in LRC_TIMESTAMP.findall(text)
    ]
    if not times:
        return None
    steps = len(times) - 1
    sequential = sum(0.95 <= after - before <= 1.05 for before, after in zip(times, times[1:]))
    synthetic = (
        len(times) >= 5
        and sequential * 5 >= steps * 4
        and abs(times[-1] - times[0] - steps) <= 2
    )
    return times[-1], len(times), synthetic


def _unique(values):
    seen = {}
    for value in values:
        if value := value.strip():
            seen.setdefault(value.lower(), value)
    return list(seen.values())


def title_candidates(title):
    values = [title]
    for separator in (" - ", " / ", " – ", " — "):
        if separator in title:
            values += title.split(separator, 1)
    left, separator, suffix = title.partition(" (")
    if separator and not is_instrumental_title(f"({suffix}"):
        values.append(left)
    return _unique(values)


def artist_candidates(artist):
    separators = (", ", " & ", " feat. ", " ft. ", " featuring ")
    return _unique([artist, *(artist.split(s, 1)[0] for s in separators)])


def _identity(value):
    return "".join(ch for ch in value.lower() if ch.isalnum())


# --- YouTube Music ---------------------------------------------------------


def _fetch_ytmusic(query, verbose):
    if not query.video_id:
        return None
    try:
        text = innertube.ytmusic_lyrics(query.video_id)
    except YmdError as error:
        if verbose:
            print(f"  youtube-music lyrics: {error}", file=sys.stderr)
        return None
    return LyricsResult(normalize_lyrics(text), False, "youtube-music") if text else None


PROVIDERS = {"unison": _fetch_unison, "lrclib": _fetch_lrclib, "ytmusic": _fetch_ytmusic}


# --- LRC output ------------------------------------------------------------


def normalize_lyrics(value):
    return value.replace("\r\n", "\n").replace("\r", "\n").strip()


def format_lrc(query, result):
    body = normalize_lyrics(result.text)
    header = ""
    for tag, value in (("ti", query.title), ("ar", query.artist), ("al", query.album)):
        if (value or "").strip() and not re.search(rf"^\[{tag}:", body, re.M):
            header += f"[{tag}:{value.strip()}]\n"
    if query.duration is not None:
        header += f"[length:{query.duration // 60:02}:{query.duration % 60:02}]\n"
    return f"{header}\n{body}\n" if header else f"{body}\n"

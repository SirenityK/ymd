use std::collections::HashSet;
use std::sync::LazyLock;

use regex::Regex;
use serde::Deserialize;
use urlencoding::encode;

use crate::cli::LyricsProvider;
use crate::innertube::MusicClient;

const UNISON_API: &str = "https://unison.betterlyrics.org/lyrics";
const LRCLIB_API: &str = "https://lrclib.net/api";

static LRC_TIMESTAMP: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?m)^\s*\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?\]").expect("LRC timestamp regex")
});
static LRC_TIMESTAMP_CAPTURE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?m)^\s*\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
        .expect("LRC timestamp capture regex")
});
static TTML_PARAGRAPH: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?is)<p\b[^>]*\bbegin\s*=\s*["']([^"']+)["'][^>]*>(.*?)</p>"#)
        .expect("TTML paragraph regex")
});
static TTML_BREAK: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)<br\s*/?>").expect("TTML break regex"));
static XML_TAG: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?s)<[^>]+>").expect("XML tag regex"));
static XML_ENTITY: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"&(#x[0-9a-fA-F]+|#\d+|amp|lt|gt|quot|apos);").expect("XML entity regex")
});

#[derive(Debug, Clone)]
pub struct LyricsQuery {
    pub video_id: Option<String>,
    pub title: String,
    pub artist: String,
    pub album: Option<String>,
    pub duration: Option<u32>,
}

#[derive(Debug, Clone)]
pub struct LyricsResult {
    pub text: String,
    pub synced: bool,
    pub provider: String,
}

const MIN_LRCLIB_SCORE: f64 = 50.0;

pub fn is_instrumental_title(title: &str) -> bool {
    let title = title.to_lowercase();
    [
        "instrumental",
        "off vocal",
        "off-vocal",
        "offvocal",
        "karaoke",
        "backing track",
        "カラオケ",
        "伴奏",
        "(inst",
        "[inst",
        "inst.",
    ]
    .iter()
    .any(|needle| title.contains(needle))
}

pub fn lookup(
    client: &reqwest::blocking::Client,
    music: &MusicClient,
    query: &LyricsQuery,
    order: &[LyricsProvider],
    verbose: bool,
) -> Option<LyricsResult> {
    if is_instrumental_title(&query.title) {
        return None;
    }
    let mut plain_fallback = None;
    for provider in order {
        let result = match provider {
            LyricsProvider::Unison => fetch_unison(client, query, verbose),
            LyricsProvider::Lrclib => fetch_lrclib(client, query, verbose),
            LyricsProvider::Ytmusic => fetch_ytmusic(music, query, verbose),
        };
        match result {
            Some(result) if result.synced => return Some(result),
            Some(result) => {
                if plain_fallback.is_none() {
                    plain_fallback = Some(result);
                }
            }
            None => {}
        }
    }
    plain_fallback
}

fn fetch_unison(
    client: &reqwest::blocking::Client,
    query: &LyricsQuery,
    verbose: bool,
) -> Option<LyricsResult> {
    let video_id = query.video_id.as_deref()?;
    let url = format!("{UNISON_API}?v={}", encode(video_id));
    let response = client.get(url).send().ok()?;
    if response.status() == reqwest::StatusCode::NOT_FOUND {
        return None;
    }
    if !response.status().is_success() {
        if verbose {
            eprintln!("  unison: HTTP {}", response.status());
        }
        return None;
    }
    let envelope: UnisonEnvelope = response.json().ok()?;
    if !envelope.success {
        return None;
    }
    let data = envelope.data?;
    if data.lyrics.trim().is_empty() {
        return None;
    }
    let format = data.format.unwrap_or_default();
    let (text, synced) = if format.eq_ignore_ascii_case("ttml") {
        let converted = ttml_to_lrc(&data.lyrics)?;
        (converted, true)
    } else {
        let text = normalize_lyrics(&data.lyrics);
        let synced = format.eq_ignore_ascii_case("lrc") || LRC_TIMESTAMP.is_match(&text);
        (text, synced)
    };
    Some(LyricsResult {
        text,
        synced,
        provider: "unison".to_string(),
    })
}

#[derive(Debug, Deserialize)]
struct UnisonEnvelope {
    #[serde(default)]
    success: bool,
    #[serde(default)]
    data: Option<UnisonData>,
}

#[derive(Debug, Deserialize)]
struct UnisonData {
    #[serde(default)]
    lyrics: String,
    #[serde(default)]
    format: Option<String>,
}

#[derive(Debug, Deserialize)]
struct LrclibItem {
    #[serde(rename = "trackName", default)]
    track_name: Option<String>,
    #[serde(rename = "artistName", default)]
    artist_name: Option<String>,
    #[serde(default)]
    duration: Option<f64>,
    #[serde(rename = "plainLyrics", default)]
    plain_lyrics: Option<String>,
    #[serde(rename = "syncedLyrics", default)]
    synced_lyrics: Option<String>,
    #[serde(default)]
    instrumental: Option<bool>,
}

impl LrclibItem {
    fn into_result(self) -> Option<LyricsResult> {
        if self.instrumental == Some(true) {
            return None;
        }
        if let Some(synced) = self.synced_lyrics.filter(|text| !text.trim().is_empty()) {
            return Some(LyricsResult {
                text: normalize_lyrics(&synced),
                synced: true,
                provider: "lrclib".to_string(),
            });
        }
        let plain = self.plain_lyrics.filter(|text| !text.trim().is_empty())?;
        Some(LyricsResult {
            text: normalize_lyrics(&plain),
            synced: false,
            provider: "lrclib".to_string(),
        })
    }
}

fn fetch_lrclib(
    client: &reqwest::blocking::Client,
    query: &LyricsQuery,
    verbose: bool,
) -> Option<LyricsResult> {
    let titles = title_candidates(&query.title);
    let artists = artist_candidates(&query.artist);

    let mut best: Option<(f64, LyricsResult)> = None;
    for title in &titles {
        for artist in &artists {
            let items = lrclib_search(client, title, Some(artist));
            for item in items {
                let score = score_lrclib_candidate(&item, query, title, artist);
                if score < 0.0 {
                    continue;
                }
                if let Some(result) = item.into_result() {
                    match &best {
                        Some((best_score, _)) if *best_score >= score => {}
                        _ => best = Some((score, result)),
                    }
                }
            }
            if best.as_ref().is_some_and(|(score, _)| *score >= 80.0) {
                return best.map(|(_, result)| result);
            }
        }
    }

    // The exact endpoint is quick but can return a romanized or translated version
    // when several entries share the same title and duration; use it only when the
    // search ranking did not produce a confident match.
    if best.as_ref().is_none_or(|(score, _)| *score < 60.0) {
        for title in &titles {
            for artist in &artists {
                if let Some(item) = lrclib_exact_item(client, title, artist, query.duration) {
                    let score = score_lrclib_candidate(&item, query, title, artist);
                    if score < MIN_LRCLIB_SCORE {
                        continue;
                    }
                    if let Some(result) = item.into_result() {
                        return Some(result);
                    }
                }
            }
        }
    }

    if best.is_none() {
        let items = lrclib_search_raw(client, &format!("{} {}", query.artist, query.title));
        for item in items {
            let score = score_lrclib_candidate(&item, query, &query.title, &query.artist);
            if score < 0.0 {
                continue;
            }
            if let Some(result) = item.into_result() {
                match &best {
                    Some((best_score, _)) if *best_score >= score => {}
                    _ => best = Some((score, result)),
                }
            }
        }
    }

    if verbose && best.is_none() {
        eprintln!("  lrclib: no match for {} — {}", query.artist, query.title);
    }
    best.filter(|(score, _)| *score >= MIN_LRCLIB_SCORE)
        .map(|(_, result)| result)
}

fn lrclib_exact_item(
    client: &reqwest::blocking::Client,
    title: &str,
    artist: &str,
    duration: Option<u32>,
) -> Option<LrclibItem> {
    let mut url = format!(
        "{LRCLIB_API}/get?track_name={}&artist_name={}",
        encode(title),
        encode(artist)
    );
    if let Some(duration) = duration {
        url.push_str(&format!("&duration={duration}"));
    }
    let response = client.get(url).send().ok()?;
    if !response.status().is_success() {
        return None;
    }
    response.json().ok()
}

fn lrclib_search(
    client: &reqwest::blocking::Client,
    title: &str,
    artist: Option<&str>,
) -> Vec<LrclibItem> {
    let mut url = format!("{LRCLIB_API}/search?track_name={}", encode(title));
    if let Some(artist) = artist {
        url.push_str(&format!("&artist_name={}", encode(artist)));
    }
    fetch_lrclib_items(client, &url)
}

fn lrclib_search_raw(client: &reqwest::blocking::Client, query: &str) -> Vec<LrclibItem> {
    fetch_lrclib_items(
        client,
        &format!("{LRCLIB_API}/search?q={}", encode(query)),
    )
}

fn fetch_lrclib_items(client: &reqwest::blocking::Client, url: &str) -> Vec<LrclibItem> {
    let Ok(response) = client.get(url).send() else {
        return Vec::new();
    };
    if !response.status().is_success() {
        return Vec::new();
    }
    response.json().unwrap_or_default()
}

fn score_lrclib_candidate(
    item: &LrclibItem,
    query: &LyricsQuery,
    title: &str,
    artist: &str,
) -> f64 {
    let mut score = 0.0;
    let title_matches = item
        .track_name
        .as_deref()
        .is_some_and(|value| loose_eq(value, title));
    let title_contains = item.track_name.as_deref().is_some_and(|value| {
        value.to_lowercase().contains(&title.to_lowercase())
            || title.to_lowercase().contains(&value.to_lowercase())
    });
    if title_matches {
        score += 30.0;
    } else if title_contains {
        score += 12.0;
    } else {
        score -= 10.0;
    }

    let artist_matches = item
        .artist_name
        .as_deref()
        .is_some_and(|value| loose_eq(value, artist));
    let artist_contains = item.artist_name.as_deref().is_some_and(|value| {
        value.to_lowercase().contains(&artist.to_lowercase())
            || artist.to_lowercase().contains(&value.to_lowercase())
    });
    if artist_matches {
        score += 20.0;
    } else if artist_contains {
        score += 8.0;
    } else {
        score -= 5.0;
    }

    if let (Some(expected), Some(found)) = (query.duration.map(f64::from), item.duration) {
        let difference = (expected - found).abs();
        if difference <= 2.0 {
            score += 50.0;
        } else if difference <= 5.0 {
            score += 30.0;
        } else if difference <= 10.0 {
            score += 10.0;
        } else {
            score -= difference;
        }
    }

    if let Some(synced) = item
        .synced_lyrics
        .as_deref()
        .filter(|text| !text.trim().is_empty())
    {
        score += 20.0;
        if let Some((last_timestamp, line_count, synthetic)) = synced_timing(synced) {
            if synthetic {
                score -= 100.0;
            }
            if let Some(duration) = query.duration.map(f64::from).filter(|value| *value > 5.0) {
                let ratio = last_timestamp / duration;
                if last_timestamp > duration + 15.0 || ratio > 1.08 {
                    score -= 25.0;
                } else if ratio < 0.5 {
                    score -= 30.0;
                } else if ratio < 0.7 {
                    score -= 10.0;
                } else {
                    score += 15.0;
                }
            } else if line_count < 2 {
                score -= 5.0;
            }
        }
    } else {
        score += 5.0;
    }

    // Japanese and other CJK songs often have several LRCLIB entries: the
    // original lyrics, a transliteration, and a translation. Prefer the one
    // written in the same script as the requested title/album.
    let query_has_cjk = contains_cjk(&query.title)
        || query.album.as_deref().is_some_and(contains_cjk);
    if query_has_cjk {
        let lyrics = item
            .synced_lyrics
            .as_deref()
            .or(item.plain_lyrics.as_deref())
            .unwrap_or_default();
        if contains_cjk(lyrics) {
            score += 20.0;
        } else {
            score -= 20.0;
        }
    }
    score
}

fn contains_cjk(value: &str) -> bool {
    value.chars().any(|ch| {
        matches!(
            ch as u32,
            0x3040..=0x30FF | 0x3400..=0x4DBF | 0x4E00..=0x9FFF | 0xF900..=0xFAFF | 0xAC00..=0xD7AF
        )
    })
}

/// Returns (last timestamp in seconds, line count, looks synthetic). A
/// synthetic file has one line per second for most of its lines, which is a
/// common sign of a broken timestamp column in community submissions.
fn synced_timing(text: &str) -> Option<(f64, usize, bool)> {
    let mut timestamps = Vec::new();
    for captures in LRC_TIMESTAMP_CAPTURE.captures_iter(text) {
        let minutes = captures.get(1)?.as_str().parse::<f64>().ok()?;
        let seconds = captures.get(2)?.as_str().parse::<f64>().ok()?;
        let fraction = captures
            .get(3)
            .map(|value| {
                let raw = value.as_str();
                let scale = 10f64.powi(raw.len() as i32);
                raw.parse::<f64>().ok().map(|value| value / scale)
            })
            .unwrap_or(Some(0.0))?;
        timestamps.push(minutes * 60.0 + seconds + fraction);
    }
    let first = *timestamps.first()?;
    let last = *timestamps.last()?;
    let sequential = timestamps
        .windows(2)
        .filter(|pair| {
            let delta = pair[1] - pair[0];
            (0.95..=1.05).contains(&delta)
        })
        .count();
    let synthetic = timestamps.len() >= 5
        && sequential * 5 >= timestamps.len().saturating_sub(1) * 4
        && (last - first - (timestamps.len() as f64 - 1.0)).abs() <= 2.0;
    Some((last, timestamps.len(), synthetic))
}

fn fetch_ytmusic(
    music: &MusicClient,
    query: &LyricsQuery,
    verbose: bool,
) -> Option<LyricsResult> {
    let video_id = query.video_id.as_deref()?;
    match music.ytmusic_lyrics(video_id) {
        Ok(Some(text)) if !text.trim().is_empty() => Some(LyricsResult {
            text: normalize_lyrics(&text),
            synced: false,
            provider: "youtube-music".to_string(),
        }),
        Ok(_) => None,
        Err(error) => {
            if verbose {
                eprintln!("  youtube-music lyrics: {error:#}");
            }
            None
        }
    }
}

fn title_candidates(title: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut values = Vec::new();
    let push = |value: &str, values: &mut Vec<String>, seen: &mut HashSet<String>| {
        let value = value.trim().to_string();
        let key = value.to_lowercase();
        if !value.is_empty() && seen.insert(key) {
            values.push(value);
        }
    };
    push(title, &mut values, &mut seen);
    for separator in [" - ", " / ", " – ", " — "] {
        if let Some((left, right)) = title.split_once(separator) {
            push(left, &mut values, &mut seen);
            push(right, &mut values, &mut seen);
        }
    }
    if let Some((left, suffix)) = title.split_once(" (") {
        if !is_instrumental_title(&format!("({suffix}")) {
            push(left, &mut values, &mut seen);
        }
    }
    values
}

fn artist_candidates(artist: &str) -> Vec<String> {
    let mut seen = HashSet::new();
    let mut values = Vec::new();
    let push = |value: &str, values: &mut Vec<String>, seen: &mut HashSet<String>| {
        let value = value.trim().to_string();
        let key = value.to_lowercase();
        if !value.is_empty() && seen.insert(key) {
            values.push(value);
        }
    };
    push(artist, &mut values, &mut seen);
    for separator in [", ", " & ", " feat. ", " ft. ", " featuring "] {
        if let Some((left, _)) = artist.split_once(separator) {
            push(left, &mut values, &mut seen);
        }
    }
    values
}

fn loose_eq(left: &str, right: &str) -> bool {
    normalize_identity(left) == normalize_identity(right)
}

fn normalize_identity(value: &str) -> String {
    value
        .to_lowercase()
        .chars()
        .filter(|ch| ch.is_alphanumeric())
        .collect()
}

fn normalize_lyrics(value: &str) -> String {
    value
        .replace("\r\n", "\n")
        .replace('\r', "\n")
        .trim()
        .to_string()
}

pub fn format_lrc(query: &LyricsQuery, result: &LyricsResult) -> String {
    let body = normalize_lyrics(&result.text);
    let mut output = String::new();
    let has_title = body.lines().any(|line| line.starts_with("[ti:"));
    if !has_title && !query.title.trim().is_empty() {
        output.push_str(&format!("[ti:{}]\n", query.title.trim()));
    }
    let has_artist = body.lines().any(|line| line.starts_with("[ar:"));
    if !has_artist && !query.artist.trim().is_empty() {
        output.push_str(&format!("[ar:{}]\n", query.artist.trim()));
    }
    let has_album = body.lines().any(|line| line.starts_with("[al:"));
    if !has_album {
        if let Some(album) = query.album.as_deref().filter(|value| !value.trim().is_empty()) {
            output.push_str(&format!("[al:{}]\n", album.trim()));
        }
    }
    if let Some(duration) = query.duration {
        output.push_str(&format!(
            "[length:{:02}:{:02}]\n",
            duration / 60,
            duration % 60
        ));
    }
    if !output.is_empty() {
        output.push('\n');
    }
    output.push_str(&body);
    if !output.ends_with('\n') {
        output.push('\n');
    }
    output
}

fn ttml_to_lrc(ttml: &str) -> Option<String> {
    let mut lines = Vec::new();
    for captures in TTML_PARAGRAPH.captures_iter(ttml) {
        let timestamp = parse_ttml_time(captures.get(1)?.as_str())?;
        let raw_text = captures.get(2)?.as_str();
        let with_breaks = TTML_BREAK.replace_all(raw_text, " ");
        let without_tags = XML_TAG.replace_all(&with_breaks, "");
        let decoded = decode_xml_entities(&without_tags);
        let text = decoded.split_whitespace().collect::<Vec<_>>().join(" ");
        if !text.is_empty() {
            lines.push((timestamp, text));
        }
    }
    if lines.is_empty() {
        return None;
    }
    lines.sort_by_key(|(timestamp, _)| *timestamp);
    let mut output = String::new();
    for (timestamp, text) in lines {
        let minutes = timestamp / 60_000;
        let seconds = (timestamp % 60_000) / 1000;
        let centis = (timestamp % 1000) / 10;
        output.push_str(&format!("[{minutes:02}:{seconds:02}.{centis:02}] {text}\n"));
    }
    Some(output.trim_end().to_string())
}

fn parse_ttml_time(value: &str) -> Option<u64> {
    let value = value.trim();
    if value.contains(':') {
        let parts = value.split(':').collect::<Vec<_>>();
        let (hours, minutes, seconds) = match parts.as_slice() {
            [hours, minutes, seconds] => (
                hours.parse::<f64>().ok()?,
                minutes.parse::<f64>().ok()?,
                seconds.parse::<f64>().ok()?,
            ),
            [minutes, seconds] => (
                0.0,
                minutes.parse::<f64>().ok()?,
                seconds.parse::<f64>().ok()?,
            ),
            _ => return None,
        };
        let total = hours * 3600.0 + minutes * 60.0 + seconds;
        Some((total * 1000.0).round() as u64)
    } else {
        let seconds = value.trim_end_matches('s').parse::<f64>().ok()?;
        Some((seconds * 1000.0).round() as u64)
    }
}

fn decode_xml_entities(value: &str) -> String {
    XML_ENTITY
        .replace_all(value, |captures: &regex::Captures<'_>| {
            let entity = &captures[1];
            match entity {
                "amp" => "&".to_string(),
                "lt" => "<".to_string(),
                "gt" => ">".to_string(),
                "quot" => "\"".to_string(),
                "apos" => "'".to_string(),
                value if value.starts_with("#x") || value.starts_with("#X") => {
                    u32::from_str_radix(&value[2..], 16)
                        .ok()
                        .and_then(char::from_u32)
                        .map(|ch| ch.to_string())
                        .unwrap_or_else(|| captures[0].to_string())
                }
                value if value.starts_with('#') => value[1..]
                    .parse::<u32>()
                    .ok()
                    .and_then(char::from_u32)
                    .map(|ch| ch.to_string())
                    .unwrap_or_else(|| captures[0].to_string()),
                _ => captures[0].to_string(),
            }
        })
        .into_owned()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn converts_ttml_lines_to_lrc() {
        let ttml = r#"<tt><body><div>
<p begin="00:00:01.500">First <span>line</span></p>
<p begin="00:00:03.000">Second &amp; line<br/>continued</p>
</div></body></tt>"#;
        let lrc = ttml_to_lrc(ttml).expect("ttml");
        assert!(lrc.contains("[00:01.50] First line"));
        assert!(lrc.contains("[00:03.00] Second & line continued"));
    }

    #[test]
    fn builds_title_candidates() {
        assert_eq!(
            title_candidates("レディメイド - Readymade"),
            vec!["レディメイド - Readymade", "レディメイド", "Readymade"]
        );
    }

    #[test]
    fn detects_instrumentals() {
        assert!(is_instrumental_title("Shoka (Instrumental)"));
        assert!(is_instrumental_title("Song (Off Vocal)"));
        assert!(!is_instrumental_title("Pretty Song"));
        assert!(!is_instrumental_title("Odo"));
    }

    #[test]
    fn detects_synthetic_timestamps() {
        let synthetic = "[00:00.00] a\n[00:01.00] b\n[00:02.00] c\n[00:03.00] d\n[00:04.00] e";
        assert!(synced_timing(synthetic).expect("timing").2);
        let real = "[00:00.00] a\n[00:06.28] b\n[00:12.40] c\n[00:18.50] d";
        assert!(!synced_timing(real).expect("timing").2);
        assert_eq!(synced_timing(real).expect("timing").1, 4);
    }
}

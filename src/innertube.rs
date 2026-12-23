use std::collections::HashSet;
use std::sync::LazyLock;
use std::time::Duration;

use anyhow::{Context, Result, bail};
use regex::Regex;
use serde_json::{Value, json};

use crate::media::{Thumbnail, best_thumbnail, strip_playlist_prefix};

const YTM_BASE: &str = "https://music.youtube.com/youtubei/v1";
const YTM_KEY: &str = "AIzaSyC9XL3ZjWddXya6X74dJoCTL-WEYFDNX30";
const USER_AGENT: &str = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36";
static HANDLE_CHANNEL_ID: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?s)browseId.{0,16}?(UC[A-Za-z0-9_-]{22})").expect("valid channel id regex")
});

#[derive(Debug, Clone)]
pub struct Discography {
    pub artist: String,
    pub releases: Vec<DiscographyRelease>,
}

#[derive(Debug, Clone)]
pub struct DiscographyRelease {
    pub title: String,
    pub release_type: Option<String>,
    pub year: Option<u32>,
    pub playlist_id: Option<String>,
    pub browse_id: Option<String>,
    pub cover_url: Option<String>,
}

#[derive(Debug, Clone)]
struct RawRelease {
    title: String,
    subtitle: String,
    browse_id: Option<String>,
    playlist_id: Option<String>,
    thumbnails: Vec<Thumbnail>,
}

pub struct MusicClient {
    client: reqwest::blocking::Client,
}

impl MusicClient {
    pub fn new() -> Result<Self> {
        let client = reqwest::blocking::Client::builder()
            .user_agent(USER_AGENT)
            .timeout(Duration::from_secs(30))
            .build()
            .context("could not build the HTTP client for YouTube Music")?;
        Ok(Self { client })
    }

    fn post(&self, endpoint: &str, body: Value) -> Result<Value> {
        let mut payload = body;
        let context = json!({
            "client": {
                "clientName": "WEB_REMIX",
                "clientVersion": format!(
                    "1.{}.01.00",
                    chrono::Utc::now().format("%Y%m%d")
                ),
            },
            "user": {},
        });
        if let Value::Object(ref mut object) = payload {
            object.insert("context".to_string(), context);
        }
        let url = format!("{YTM_BASE}/{endpoint}?alt=json&key={YTM_KEY}&prettyPrint=false");
        let response = self
            .client
            .post(url)
            .header("Origin", "https://music.youtube.com")
            .header("Content-Type", "application/json")
            .json(&payload)
            .send()
            .with_context(|| format!("YouTube Music request to {endpoint} failed"))?;
        let status = response.status();
        if !status.is_success() {
            let text = response.text().unwrap_or_default();
            bail!(
                "YouTube Music {endpoint} returned HTTP {status}: {}",
                text.chars().take(300).collect::<String>()
            );
        }
        response
            .json()
            .with_context(|| format!("YouTube Music {endpoint} returned invalid JSON"))
    }

    pub fn discography(&self, browse_id: &str) -> Result<Discography> {
        let mut response = self.post("browse", json!({ "browseId": browse_id }))?;
        let artist = extract_artist_name(&response).unwrap_or_else(|| "Unknown Artist".to_string());
        let mut seen = HashSet::new();
        let mut releases = Vec::new();
        let mut seen_continuations = HashSet::new();

        loop {
            for raw in collect_discography_items(&response) {
                let key = raw
                    .playlist_id
                    .clone()
                    .or_else(|| raw.browse_id.clone())
                    .unwrap_or_else(|| raw.title.clone());
                if !seen.insert(key) {
                    continue;
                }
                let (release_type, year) = parse_subtitle(&raw.subtitle);
                releases.push(DiscographyRelease {
                    title: raw.title,
                    release_type,
                    year,
                    playlist_id: raw.playlist_id,
                    browse_id: raw.browse_id,
                    cover_url: best_thumbnail(&raw.thumbnails),
                });
            }

            let continuation = find_continuation_token(&response).filter(|token| {
                seen_continuations.insert(token.clone())
            });
            let Some(token) = continuation else {
                break;
            };
            response = self.post("browse", json!({ "continuation": token }))?;
        }

        Ok(Discography { artist, releases })
    }

    pub fn channel_id_from_handle(&self, handle: &str) -> Result<String> {
        let handle = handle.trim_start_matches('@');
        let url = format!("https://music.youtube.com/@{handle}");
        let response = self
            .client
            .get(&url)
            .send()
            .with_context(|| format!("could not resolve artist handle @{handle}"))?;
        let status = response.status();
        if !status.is_success() {
            bail!("resolving artist handle @{handle} returned HTTP {status}");
        }
        let html = response
            .text()
            .with_context(|| format!("could not read the artist page for @{handle}"))?;
        HANDLE_CHANNEL_ID
            .captures(&html)
            .and_then(|captures| captures.get(1))
            .map(|matched| matched.as_str().to_string())
            .with_context(|| format!("could not find a channel id for @{handle}"))
    }

    pub fn ytmusic_lyrics(&self, video_id: &str) -> Result<Option<String>> {
        let next = self.post(
            "next",
            json!({
                "videoId": video_id,
                "playlistId": format!("RDAMVM{video_id}"),
                "watchEndpointMusicSupportedConfigs": {
                    "watchEndpointMusicConfig": {
                        "hasPersistentPlaylistPanel": true,
                        "musicVideoType": "MUSIC_VIDEO_TYPE_ATV"
                    }
                }
            }),
        )?;
        let Some(lyrics_id) = find_string_value(&next, "browseId", |value| value.starts_with("MPLYt"))
        else {
            return Ok(None);
        };
        let response = self.post("browse", json!({ "browseId": lyrics_id }))?;
        Ok(extract_lyrics_text(&response))
    }
}

fn collect_discography_items(response: &Value) -> Vec<RawRelease> {
    let mut items = Vec::new();
    collect_two_row_items(response, &mut items);
    items
}

fn collect_two_row_items(value: &Value, items: &mut Vec<RawRelease>) {
    match value {
        Value::Object(object) => {
            if let Some(item) = object.get("musicTwoRowItemRenderer") {
                if let Some(raw) = parse_two_row_item(item) {
                    items.push(raw);
                }
            }
            for value in object.values() {
                collect_two_row_items(value, items);
            }
        }
        Value::Array(values) => {
            for value in values {
                collect_two_row_items(value, items);
            }
        }
        _ => {}
    }
}

fn parse_two_row_item(item: &Value) -> Option<RawRelease> {
    let title = runs_text(item.get("title")?)?;
    let subtitle = item
        .get("subtitle")
        .and_then(runs_text)
        .unwrap_or_default();
    let browse_id = item
        .pointer("/navigationEndpoint/browseEndpoint/browseId")
        .and_then(Value::as_str)
        .map(str::to_string);
    let playlist_id = find_string_value(item, "playlistId", |value| {
        value.starts_with("OLAK5uy_") || value.starts_with("VLOLAK5uy_")
    });
    let thumbnails = item
        .pointer("/thumbnailRenderer/musicThumbnailRenderer/thumbnail/thumbnails")
        .and_then(parse_thumbnails)
        .unwrap_or_default();
    Some(RawRelease {
        title,
        subtitle,
        browse_id,
        playlist_id,
        thumbnails,
    })
}

fn parse_thumbnails(value: &Value) -> Option<Vec<Thumbnail>> {
    let array = value.as_array()?;
    let thumbnails = array
        .iter()
        .filter_map(|value| serde_json::from_value::<Thumbnail>(value.clone()).ok())
        .collect::<Vec<_>>();
    if thumbnails.is_empty() {
        None
    } else {
        Some(thumbnails)
    }
}

fn runs_text(value: &Value) -> Option<String> {
    if let Some(text) = value.get("simpleText").and_then(Value::as_str) {
        return Some(text.to_string());
    }
    let runs = value.get("runs")?.as_array()?;
    let text = runs
        .iter()
        .filter_map(|run| run.get("text").and_then(Value::as_str))
        .collect::<String>();
    if text.is_empty() { None } else { Some(text) }
}

fn parse_subtitle(subtitle: &str) -> (Option<String>, Option<u32>) {
    let mut parts = subtitle.split('•').map(str::trim);
    let release_type = parts.next().filter(|part| !part.is_empty()).map(str::to_string);
    let year = subtitle
        .split(|ch: char| !ch.is_ascii_digit())
        .filter(|part| part.len() == 4)
        .find_map(|part| part.parse().ok());
    (release_type, year)
}

fn find_continuation_token(value: &Value) -> Option<String> {
    find_object_with_key(value, "continuationCommand")
        .and_then(|command| command.get("token"))
        .and_then(Value::as_str)
        .filter(|token| !token.is_empty())
        .map(str::to_string)
}

fn find_string_value<F>(value: &Value, key: &str, predicate: F) -> Option<String>
where
    F: Fn(&str) -> bool + Copy,
{
    match value {
        Value::Object(object) => {
            if let Some(found) = object
                .get(key)
                .and_then(Value::as_str)
                .filter(|value| predicate(value))
            {
                return Some(found.to_string());
            }
            for value in object.values() {
                if let Some(found) = find_string_value(value, key, predicate) {
                    return Some(found);
                }
            }
            None
        }
        Value::Array(values) => {
            for value in values {
                if let Some(found) = find_string_value(value, key, predicate) {
                    return Some(found);
                }
            }
            None
        }
        _ => None,
    }
}

fn extract_artist_name(response: &Value) -> Option<String> {
    for header in ["musicHeaderRenderer", "musicImmersiveHeaderRenderer"] {
        if let Some(found) = find_object_with_key(response, header) {
            if let Some(title) = found.get("title").and_then(runs_text) {
                if !title.trim().is_empty() {
                    return Some(title.trim().to_string());
                }
            }
        }
    }
    None
}

fn find_object_with_key<'a>(value: &'a Value, key: &str) -> Option<&'a Value> {
    match value {
        Value::Object(object) => {
            if let Some(found) = object.get(key) {
                return Some(found);
            }
            for value in object.values() {
                if let Some(found) = find_object_with_key(value, key) {
                    return Some(found);
                }
            }
            None
        }
        Value::Array(values) => values
            .iter()
            .find_map(|value| find_object_with_key(value, key)),
        _ => None,
    }
}

fn extract_lyrics_text(response: &Value) -> Option<String> {
    let shelf = find_object_with_key(response, "musicDescriptionShelfRenderer")?;
    let description = shelf.get("description").and_then(runs_text)?;
    let description = description.replace("\r\n", "\n").replace('\r', "\n");
    let description = description.trim();
    if description.is_empty() {
        None
    } else {
        Some(description.to_string())
    }
}

/// Strips the descriptive prefix YouTube Music adds to playlist pages
/// ("Album - Zanmu", "Single - Odo") so it can be used as an album title.
pub fn clean_playlist_title(title: &str) -> String {
    let stripped = strip_playlist_prefix(title);
    if stripped.is_empty() {
        title.trim().to_string()
    } else {
        stripped
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_discography_subtitles() {
        assert_eq!(
            parse_subtitle("Single • 2026"),
            (Some("Single".to_string()), Some(2026))
        );
        assert_eq!(
            parse_subtitle("Album • 2022"),
            (Some("Album".to_string()), Some(2022))
        );
    }

    #[test]
    fn cleans_playlist_titles() {
        assert_eq!(clean_playlist_title("Album - Zanmu"), "Zanmu");
        assert_eq!(
            clean_playlist_title("Single - La Gata Bajo La Lluvia"),
            "La Gata Bajo La Lluvia"
        );
        assert_eq!(clean_playlist_title("My Playlist"), "My Playlist");
    }
}

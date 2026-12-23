use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::LazyLock;
use std::time::Duration;

use anyhow::{Context, Result, anyhow, bail};
use lofty::config::WriteOptions;
use lofty::file::{AudioFile, TaggedFileExt};
use lofty::picture::{MimeType, Picture, PictureType};
use lofty::tag::{Accessor, ItemKey, Tag};
use regex::Regex;
use serde::Deserialize;
use walkdir::WalkDir;

pub const LIBRARY_AUDIO_EXTENSIONS: &[&str] = &[
    "opus", "ogg", "oga", "m4a", "mp3", "flac", "mka", "wav", "aac", "aif", "aiff", "wma", "wv",
    "ape",
];

pub const STAGING_AUDIO_EXTENSIONS: &[&str] = &[
    "webm", "opus", "ogg", "oga", "m4a", "mp3", "flac", "mka", "wav", "aac", "aif", "aiff", "wma",
    "wv", "ape",
];

#[derive(Debug, Clone, Deserialize, Default)]
pub struct Thumbnail {
    #[serde(default)]
    pub url: String,
    #[serde(default)]
    pub width: Option<u32>,
    #[serde(default)]
    pub height: Option<u32>,
}

#[derive(Debug, Clone, Deserialize, Default)]
pub struct TrackInfo {
    #[serde(default)]
    pub id: String,
    #[serde(default)]
    pub title: String,
    #[serde(default)]
    pub artist: Option<String>,
    #[serde(default)]
    pub creator: Option<String>,
    #[serde(default)]
    pub album: Option<String>,
    #[serde(default)]
    pub album_artist: Option<String>,
    #[serde(default)]
    pub track_number: Option<u32>,
    #[serde(default)]
    pub disc_number: Option<u32>,
    #[serde(default)]
    pub playlist_index: Option<u32>,
    #[serde(default)]
    pub release_date: Option<String>,
    #[serde(default)]
    pub release_year: Option<u32>,
    #[serde(default)]
    pub upload_date: Option<String>,
    #[serde(default)]
    pub uploader: Option<String>,
    #[serde(default)]
    pub channel: Option<String>,
    #[serde(default)]
    pub duration: Option<f64>,
    #[serde(default)]
    pub thumbnails: Vec<Thumbnail>,
    #[serde(default)]
    pub thumbnail: Option<String>,
    #[serde(default)]
    pub acodec: Option<String>,
    #[serde(default)]
    pub filesize: Option<u64>,
    #[serde(default)]
    pub filesize_approx: Option<u64>,
}

#[derive(Debug, Clone)]
pub struct FlatEntry {
    /// 1-based index in the playlist, including unavailable entries.
    pub index: u32,
    pub id: String,
    pub title: Option<String>,
    pub channel: Option<String>,
    pub uploader: Option<String>,
    pub url: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct FlatPlaylist {
    pub title: Option<String>,
    pub entries: Vec<FlatEntry>,
    pub thumbnails: Vec<Thumbnail>,
    pub playlist_count: Option<u32>,
    pub channel: Option<String>,
    pub uploader: Option<String>,
    pub nested_playlists: bool,
}

impl FlatPlaylist {
    pub fn total_tracks(&self) -> u32 {
        self.playlist_count
            .filter(|value| *value > 0)
            .unwrap_or(self.entries.len() as u32)
    }
}

#[derive(Debug, Clone)]
pub struct Release {
    pub source_url: String,
    pub dedupe_key: String,
    pub title: Option<String>,
    pub artist: Option<String>,
    pub year: Option<u32>,
    pub release_type: Option<String>,
    pub cover_url: Option<String>,
    pub direct_video_id: Option<String>,
}

#[derive(Debug, Clone)]
pub struct AudioMeta {
    pub title: String,
    pub artist: String,
    pub album: Option<String>,
    pub duration: Option<u32>,
    pub video_id: Option<String>,
}

pub struct TagData<'a> {
    pub title: &'a str,
    pub artist: &'a str,
    pub album_artist: &'a str,
    pub album: &'a str,
    pub track_number: Option<u32>,
    pub track_total: Option<u32>,
    pub disc_number: Option<u32>,
    pub disc_total: Option<u32>,
    pub date: Option<&'a str>,
    pub genre: Option<&'a str>,
    pub comment: Option<&'a str>,
    pub lyrics: Option<&'a str>,
    pub clear_lyrics: bool,
    pub cover: Option<&'a [u8]>,
}

static YT3_THUMBNAIL_SIZE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"=w\d+-h\d+(?:-[^/?#]*)?").expect("valid yt3 thumbnail size regex")
});
static VIDEO_ID_PATTERNS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?:[?&]v=|youtu\.be/|/shorts/|/watch/)([A-Za-z0-9_-]{11})")
        .expect("valid YouTube id regex")
});
static TRAILING_VIDEO_ID: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"\[([A-Za-z0-9_-]{11})\]$").expect("valid trailing YouTube id regex")
});
static PLAYLIST_PREFIX: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)^(?:album|single|ep|playlist)\s*-\s*").expect("valid playlist prefix regex")
});

pub fn is_library_audio_file(path: &Path) -> bool {
    path.extension()
        .and_then(|ext| ext.to_str())
        .is_some_and(|ext| LIBRARY_AUDIO_EXTENSIONS.contains(&ext.to_ascii_lowercase().as_str()))
}

pub fn is_staging_audio_file(path: &Path) -> bool {
    path.extension()
        .and_then(|ext| ext.to_str())
        .is_some_and(|ext| STAGING_AUDIO_EXTENSIONS.contains(&ext.to_ascii_lowercase().as_str()))
}

pub fn sanitize_component(value: &str) -> String {
    let mut sanitized = String::with_capacity(value.len());
    for ch in value.chars() {
        match ch {
            '/' | '\\' | '\0' => sanitized.push('／'),
            value if value.is_control() => sanitized.push(' '),
            value => sanitized.push(value),
        }
    }
    let sanitized = sanitized
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .trim_matches('.')
        .trim()
        .to_string();
    if sanitized.is_empty() {
        return "Unknown".to_string();
    }
    truncate_utf8(&sanitized, 180)
}

pub fn truncate_utf8(value: &str, max_bytes: usize) -> String {
    if value.len() <= max_bytes {
        return value.to_string();
    }
    let mut end = max_bytes;
    while end > 0 && !value.is_char_boundary(end) {
        end -= 1;
    }
    value[..end].trim_end().to_string()
}

pub fn strip_playlist_prefix(title: &str) -> String {
    PLAYLIST_PREFIX.replace(title, "").trim().to_string()
}

pub fn upgrade_thumbnail_url(url: &str) -> String {
    if url.contains("yt3.googleusercontent.com") || url.contains("googleusercontent.com") {
        YT3_THUMBNAIL_SIZE
            .replace(url, "=w1200-h1200-l90-rj")
            .into_owned()
    } else {
        url.to_string()
    }
}

pub fn best_thumbnail(thumbnails: &[Thumbnail]) -> Option<String> {
    let square = thumbnails
        .iter()
        .filter(|thumbnail| {
            thumbnail.width.is_some() && thumbnail.width == thumbnail.height
        })
        .max_by_key(|thumbnail| thumbnail.width.unwrap_or(0));
    let largest = thumbnails.iter().max_by_key(|thumbnail| {
        thumbnail
            .width
            .unwrap_or(0)
            .saturating_mul(thumbnail.height.unwrap_or(0))
    });
    let chosen = square.or(largest).filter(|thumbnail| !thumbnail.url.is_empty())?;
    Some(upgrade_thumbnail_url(&chosen.url))
}

pub fn release_artist_from_info(info: &TrackInfo, fallback: &str) -> String {
    for candidate in [
        info.album_artist.as_deref(),
        info.creator.as_deref(),
        info.channel.as_deref(),
        info.uploader.as_deref(),
        info.artist.as_deref(),
    ]
    .into_iter()
    .flatten()
    {
        let candidate = candidate.trim();
        if !candidate.is_empty() {
            return candidate
                .strip_suffix(" - Topic")
                .unwrap_or(candidate)
                .trim()
                .to_string();
        }
    }
    fallback.to_string()
}

pub fn track_artist_from_info(info: &TrackInfo, fallback: &str) -> String {
    for candidate in [info.artist.as_deref(), info.creator.as_deref()]
        .into_iter()
        .flatten()
    {
        let candidate = candidate.trim();
        if !candidate.is_empty() {
            return candidate.to_string();
        }
    }
    fallback.to_string()
}

pub fn format_release_date(
    release_date: Option<&str>,
    release_year: Option<u32>,
) -> Option<String> {
    if let Some(value) = release_date {
        let value = value.trim();
        if value.len() >= 8 && value[..8].chars().all(|ch| ch.is_ascii_digit()) {
            return Some(format!(
                "{}-{}-{}",
                &value[0..4],
                &value[4..6],
                &value[6..8]
            ));
        }
        if value.len() >= 4 && value[..4].chars().all(|ch| ch.is_ascii_digit()) {
            return Some(value.split(['T', ' ']).next().unwrap_or(value).to_string());
        }
    }
    release_year.map(|year| format!("{year:04}"))
}

pub fn extract_video_id(text: &str) -> Option<String> {
    VIDEO_ID_PATTERNS
        .captures(text)
        .and_then(|captures| captures.get(1))
        .map(|matched| matched.as_str().to_string())
}

pub fn video_id_from_filename(path: &Path) -> Option<String> {
    let stem = path.file_stem()?.to_string_lossy();
    TRAILING_VIDEO_ID
        .captures(&stem)
        .and_then(|captures| captures.get(1))
        .map(|matched| matched.as_str().to_string())
}

pub fn read_existing_id(path: &Path) -> Option<String> {
    let tagged = lofty::read_from_path(path).ok()?;
    let tag = tagged.primary_tag()?;
    for key in [ItemKey::Comment, ItemKey::PodcastUrl] {
        if let Some(value) = tag.get_string(key) {
            if let Some(id) = extract_video_id(value) {
                return Some(id);
            }
        }
    }
    for item in tag.items() {
        if let Some(value) = item.value().text() {
            if let Some(id) = extract_video_id(value) {
                return Some(id);
            }
        }
    }
    video_id_from_filename(path)
}

pub fn scan_existing_ids(directory: &Path) -> HashMap<String, PathBuf> {
    let mut found = HashMap::new();
    if !directory.is_dir() {
        return found;
    }
    for entry in WalkDir::new(directory)
        .max_depth(4)
        .follow_links(false)
        .into_iter()
        .filter_map(Result::ok)
    {
        if !entry.file_type().is_file() || !is_library_audio_file(entry.path()) {
            continue;
        }
        if let Some(id) = read_existing_id(entry.path()) {
            found.entry(id).or_insert_with(|| entry.path().to_path_buf());
        }
    }
    found
}

pub fn read_audio_meta(path: &Path) -> Result<AudioMeta> {
    let tagged = lofty::read_from_path(path)
        .with_context(|| format!("could not read audio tags from {}", path.display()))?;
    let duration = Some(tagged.properties().duration().as_secs() as u32);
    let tag = tagged.primary_tag().or_else(|| tagged.first_tag());
    let title = tag
        .and_then(Accessor::title)
        .map(|value| value.into_owned())
        .unwrap_or_else(|| {
            path.file_stem()
                .map(|stem| stem.to_string_lossy().to_string())
                .unwrap_or_else(|| "Unknown".to_string())
        });
    let artist = tag
        .and_then(Accessor::artist)
        .map(|value| value.into_owned())
        .unwrap_or_else(|| "Unknown Artist".to_string());
    let album = tag
        .and_then(Accessor::album)
        .map(|value| value.into_owned());
    let video_id = tag
        .and_then(|tag| {
            [ItemKey::Comment, ItemKey::PodcastUrl]
                .into_iter()
                .find_map(|key| tag.get_string(key))
                .and_then(extract_video_id)
                .or_else(|| {
                    tag.items()
                        .filter_map(|item| item.value().text())
                        .find_map(extract_video_id)
                })
        })
        .or_else(|| video_id_from_filename(path));
    Ok(AudioMeta {
        title,
        artist,
        album,
        duration,
        video_id,
    })
}

pub fn write_tags(path: &Path, data: &TagData<'_>) -> Result<()> {
    let mut tagged = lofty::read_from_path(path)
        .with_context(|| format!("could not open {}", path.display()))?;
    let tag_type = tagged.primary_tag_type();
    if tagged.primary_tag().is_none() {
        tagged.insert_tag(Tag::new(tag_type));
    }
    {
        let tag = tagged
            .primary_tag_mut()
            .ok_or_else(|| anyhow!("{} has no writable tag", path.display()))?;
        tag.set_title(data.title.to_string());
        tag.set_artist(data.artist.to_string());
        tag.set_album(data.album.to_string());
        tag.insert_text(ItemKey::AlbumArtist, data.album_artist.to_string());
        if let Some(value) = data.genre {
            tag.set_genre(value.to_string());
        }
        if let Some(value) = data.track_number {
            tag.set_track(value);
        }
        if let Some(value) = data.track_total {
            tag.set_track_total(value);
        }
        if let Some(value) = data.disc_number {
            tag.set_disk(value);
        }
        if let Some(value) = data.disc_total {
            tag.set_disk_total(value);
        }
        if let Some(value) = data.date {
            tag.insert_text(ItemKey::RecordingDate, value.to_string());
        }
        if let Some(value) = data.comment {
            tag.insert_text(ItemKey::Comment, value.to_string());
        }
        if let Some(value) = data.lyrics {
            if !tag.insert_text(ItemKey::Lyrics, value.to_string()) {
                tag.insert_text(ItemKey::UnsyncLyrics, value.to_string());
            }
        } else if data.clear_lyrics {
            tag.take(ItemKey::Lyrics).count();
            tag.take(ItemKey::UnsyncLyrics).count();
        }
        if let Some(bytes) = data.cover {
            if let Some(mime) = image_mime_type(bytes) {
                tag.remove_picture_type(PictureType::CoverFront);
                tag.push_picture(
                    Picture::unchecked(bytes.to_vec())
                        .pic_type(PictureType::CoverFront)
                        .mime_type(mime)
                        .build(),
                );
            }
        }
    }
    tagged
        .save_to_path(path, WriteOptions::default())
        .with_context(|| format!("could not write tags to {}", path.display()))?;
    Ok(())
}

pub fn write_lyrics_tag(path: &Path, lyrics: &str) -> Result<()> {
    let mut tagged = lofty::read_from_path(path)
        .with_context(|| format!("could not open {}", path.display()))?;
    let tag_type = tagged.primary_tag_type();
    if tagged.primary_tag().is_none() {
        tagged.insert_tag(Tag::new(tag_type));
    }
    {
        let tag = tagged
            .primary_tag_mut()
            .ok_or_else(|| anyhow!("{} has no writable tag", path.display()))?;
        if !tag.insert_text(ItemKey::Lyrics, lyrics.to_string()) {
            tag.insert_text(ItemKey::UnsyncLyrics, lyrics.to_string());
        }
    }
    tagged
        .save_to_path(path, WriteOptions::default())
        .with_context(|| format!("could not write lyrics to {}", path.display()))?;
    Ok(())
}

pub fn remove_lyrics_tag(path: &Path) -> Result<()> {
    let mut tagged = lofty::read_from_path(path)
        .with_context(|| format!("could not open {}", path.display()))?;
    if tagged.primary_tag().is_none() {
        return Ok(());
    }
    {
        let tag = tagged
            .primary_tag_mut()
            .ok_or_else(|| anyhow!("{} has no writable tag", path.display()))?;
        tag.take(ItemKey::Lyrics).count();
        tag.take(ItemKey::UnsyncLyrics).count();
    }
    tagged
        .save_to_path(path, WriteOptions::default())
        .with_context(|| format!("could not remove lyrics from {}", path.display()))?;
    Ok(())
}

fn image_mime_type(bytes: &[u8]) -> Option<MimeType> {
    if bytes.starts_with(&[0xFF, 0xD8, 0xFF]) {
        Some(MimeType::Jpeg)
    } else if bytes.starts_with(&[0x89, b'P', b'N', b'G']) {
        Some(MimeType::Png)
    } else if bytes.len() > 12 && &bytes[0..4] == b"RIFF" && &bytes[8..12] == b"WEBP" {
        Some(MimeType::Unknown("image/webp".to_string()))
    } else {
        None
    }
}

pub fn ffmpeg_available() -> bool {
    Command::new("ffmpeg")
        .arg("-version")
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .is_ok()
}

/// Converts a downloaded YouTube webm/opus stream into an Ogg Opus file. Other
/// supported containers are kept as-is, while unknown audio is remuxed into Matroska.
pub fn prepare_audio_file(path: &Path, acodec: Option<&str>) -> Result<PathBuf> {
    let extension = path
        .extension()
        .and_then(|ext| ext.to_str())
        .unwrap_or_default()
        .to_ascii_lowercase();
    if LIBRARY_AUDIO_EXTENSIONS.contains(&extension.as_str()) && extension != "webm" {
        return Ok(path.to_path_buf());
    }

    let opus = acodec.is_some_and(|codec| codec.eq_ignore_ascii_case("opus"));
    if extension == "webm" || opus {
        let output = path.with_extension("opus");
        if run_ffmpeg_remux(path, &output).is_ok() {
            let _ = std::fs::remove_file(path);
            return Ok(output);
        }
    }

    let output = path.with_extension("mka");
    run_ffmpeg_remux(path, &output)
        .with_context(|| format!("could not remux {} into a supported container", path.display()))?;
    let _ = std::fs::remove_file(path);
    Ok(output)
}

fn run_ffmpeg_remux(input: &Path, output: &Path) -> Result<()> {
    let result = Command::new("ffmpeg")
        .args(["-v", "error", "-y", "-i"])
        .arg(input)
        .args(["-vn", "-c:a", "copy"])
        .arg(output)
        .output()
        .context("could not run ffmpeg")?;
    if !result.status.success() || !result.stderr.is_empty() {
        let _ = std::fs::remove_file(output);
        let detail = String::from_utf8_lossy(&result.stderr);
        let detail = detail.trim();
        if detail.is_empty() {
            bail!("ffmpeg could not remux {}", input.display());
        }
        bail!("ffmpeg could not remux {}: {detail}", input.display());
    }
    Ok(())
}

pub fn download_cover(
    client: &reqwest::blocking::Client,
    url: &str,
    destination: &Path,
    force: bool,
) -> Result<bool> {
    if destination.is_file() && !force {
        return Ok(false);
    }
    let response = client
        .get(url)
        .timeout(Duration::from_secs(30))
        .send()
        .with_context(|| format!("could not download cover {url}"))?;
    if !response.status().is_success() {
        bail!("cover request returned HTTP {}", response.status());
    }
    let bytes = response
        .bytes()
        .with_context(|| format!("could not read cover {url}"))?;
    if bytes.is_empty() {
        bail!("cover {url} was empty");
    }

    if bytes.starts_with(&[0xFF, 0xD8, 0xFF]) {
        write_atomic(destination, &bytes)?;
        return Ok(true);
    }

    if !ffmpeg_available() {
        bail!("ffmpeg is required to convert cover {url} to JPEG");
    }
    let source_extension = if bytes.starts_with(&[0x89, b'P', b'N', b'G']) {
        "png"
    } else if bytes.len() > 12 && &bytes[0..4] == b"RIFF" && &bytes[8..12] == b"WEBP" {
        "webp"
    } else {
        bail!("cover {url} is not a supported image");
    };
    let temp = destination.with_extension(format!("cover.{source_extension}"));
    std::fs::write(&temp, &bytes)
        .with_context(|| format!("could not write temporary cover {}", temp.display()))?;
    let status = Command::new("ffmpeg")
        .args(["-v", "error", "-y", "-i"])
        .arg(&temp)
        .args(["-q:v", "2"])
        .arg(destination)
        .status()
        .context("could not run ffmpeg to convert the cover")?;
    let _ = std::fs::remove_file(&temp);
    if !status.success() {
        bail!("ffmpeg could not convert cover {url} to JPEG");
    }
    Ok(true)
}

fn write_atomic(destination: &Path, bytes: &[u8]) -> Result<()> {
    if let Some(parent) = destination.parent() {
        std::fs::create_dir_all(parent)?;
    }
    let temp = destination.with_extension("tmp-cover");
    std::fs::write(&temp, bytes)
        .with_context(|| format!("could not write {}", temp.display()))?;
    std::fs::rename(&temp, destination)
        .with_context(|| format!("could not move cover into {}", destination.display()))?;
    Ok(())
}

pub fn move_file(source: &Path, destination: &Path) -> Result<()> {
    if let Some(parent) = destination.parent() {
        std::fs::create_dir_all(parent)?;
    }
    match std::fs::rename(source, destination) {
        Ok(()) => Ok(()),
        Err(_) => {
            std::fs::copy(source, destination)
                .with_context(|| format!("could not copy {}", source.display()))?;
            let _ = std::fs::remove_file(source);
            Ok(())
        }
    }
}

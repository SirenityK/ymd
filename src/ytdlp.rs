use std::io::{IsTerminal, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use anyhow::{Context, Result, bail};
use serde_json::Value;

use crate::cli::AudioFormat;
use crate::media::{
    FlatEntry, FlatPlaylist, STAGING_AUDIO_EXTENSIONS, Thumbnail, TrackInfo,
    is_staging_audio_file,
};

#[derive(Debug, Clone)]
pub struct YtDlp {
    program: String,
    prefix: Vec<String>,
}

#[derive(Debug)]
pub struct DownloadedTrack {
    pub info: TrackInfo,
    pub path: PathBuf,
}

#[derive(Debug, Default)]
pub struct DownloadOutput {
    pub stderr: String,
}

pub fn scan_staged_tracks(directory: &Path) -> Result<Vec<DownloadedTrack>> {
    let mut tracks = Vec::new();
    collect_downloaded_tracks(directory, &mut tracks)?;
    Ok(tracks)
}

pub fn staged_track_is_complete(track: &DownloadedTrack) -> bool {
    let Ok(metadata) = std::fs::metadata(&track.path) else {
        return false;
    };
    let size = metadata.len();
    if size == 0 {
        return false;
    }
    if let Some(expected) = track.info.filesize.filter(|value| *value > 0) {
        return size == expected;
    }
    if let Some(approx) = track.info.filesize_approx.filter(|value| *value > 0) {
        let tolerance = (approx / 50).max(65_536);
        return size.saturating_add(tolerance) >= approx;
    }
    true
}

impl YtDlp {
    pub fn detect() -> Result<Self> {
        if let Ok(value) = std::env::var("YMD_YTDLP") {
            if !value.trim().is_empty() {
                return Ok(Self {
                    program: value,
                    prefix: Vec::new(),
                });
            }
        }
        if command_works("yt-dlp", &[]) {
            return Ok(Self {
                program: "yt-dlp".to_string(),
                prefix: Vec::new(),
            });
        }
        if command_works("uvx", &["yt-dlp"]) {
            return Ok(Self {
                program: "uvx".to_string(),
                prefix: vec!["yt-dlp".to_string()],
            });
        }
        bail!(
            "yt-dlp was not found. Install it (for example with `uv tool install yt-dlp`) or set YMD_YTDLP."
        );
    }

    fn command(&self) -> Command {
        let mut command = Command::new(&self.program);
        command.args(&self.prefix);
        command
    }

    fn with_common_args<'a>(
        &self,
        command: &'a mut Command,
        cookies: Option<&Path>,
    ) -> &'a mut Command {
        command.arg("--no-warnings");
        if let Some(path) = cookies {
            command.arg("--cookies").arg(path);
        }
        command
    }

    fn cookie_variants<'a>(&self, cookies: Option<&'a Path>) -> Vec<Option<&'a Path>> {
        match cookies {
            Some(path) => vec![Some(path), None],
            None => vec![None],
        }
    }

    pub fn resolve_flat(
        &self,
        url: &str,
        cookies: Option<&Path>,
        verbose: bool,
    ) -> Result<FlatPlaylist> {
        let variants = self.cookie_variants(cookies);
        let mut last_stderr = Vec::new();
        for (variant_index, cookies) in variants.iter().enumerate() {
            if variant_index > 0 && verbose {
                eprintln!("yt-dlp: retrying without cookies");
            }
            for attempt in 0..2 {
                let mut command = self.command();
                self.with_common_args(&mut command, *cookies);
                command.args(["--flat-playlist", "-J", url]);
                let output = command
                    .output()
                    .with_context(|| format!("could not run yt-dlp for {url}"))?;
                if output.status.success() {
                    if verbose && !output.stderr.is_empty() {
                        eprintln!("{}", String::from_utf8_lossy(&output.stderr).trim_end());
                    }
                    let value: Value = serde_json::from_slice(&output.stdout)
                        .with_context(|| format!("yt-dlp returned invalid JSON for {url}"))?;
                    return parse_flat_playlist(&value)
                        .with_context(|| format!("yt-dlp returned no usable entries for {url}"));
                }
                last_stderr = output.stderr;
                if attempt == 0 {
                    std::thread::sleep(std::time::Duration::from_secs(2));
                }
            }
        }
        bail!(
            "yt-dlp could not resolve {url}: {}",
            stderr_tail(&last_stderr, 800)
        )
    }

    pub fn resolve_video(
        &self,
        url: &str,
        cookies: Option<&Path>,
        verbose: bool,
    ) -> Result<TrackInfo> {
        let variants = self.cookie_variants(cookies);
        let mut last_stderr = Vec::new();
        for (variant_index, cookies) in variants.iter().enumerate() {
            if variant_index > 0 && verbose {
                eprintln!("yt-dlp: retrying without cookies");
            }
            for attempt in 0..2 {
                let mut command = self.command();
                self.with_common_args(&mut command, *cookies);
                command.args(["-J", "--no-playlist", url]);
                let output = command
                    .output()
                    .with_context(|| format!("could not run yt-dlp for {url}"))?;
                if output.status.success() {
                    if verbose && !output.stderr.is_empty() {
                        eprintln!("{}", String::from_utf8_lossy(&output.stderr).trim_end());
                    }
                    let value: Value = serde_json::from_slice(&output.stdout)
                        .with_context(|| format!("yt-dlp returned invalid JSON for {url}"))?;
                    let info: TrackInfo = serde_json::from_value(value).with_context(|| {
                        format!("yt-dlp returned an unexpected video object for {url}")
                    })?;
                    if info.id.is_empty() {
                        bail!("yt-dlp returned no video id for {url}");
                    }
                    return Ok(info);
                }
                last_stderr = output.stderr;
                if attempt == 0 {
                    std::thread::sleep(std::time::Duration::from_secs(2));
                }
            }
        }
        bail!(
            "yt-dlp could not resolve {url}: {}",
            stderr_tail(&last_stderr, 800)
        )
    }

    #[allow(clippy::too_many_arguments)]
    pub fn download(
        &self,
        url: &str,
        playlist_items: Option<&[u32]>,
        staging: &Path,
        cookies: Option<&Path>,
        format: AudioFormat,
        verbose: bool,
        no_playlist: bool,
    ) -> Result<DownloadOutput> {
        self.download_urls(
            &[url],
            playlist_items,
            staging,
            cookies,
            format,
            verbose,
            no_playlist,
        )
    }

    pub fn download_many(
        &self,
        urls: &[String],
        staging: &Path,
        cookies: Option<&Path>,
        format: AudioFormat,
        verbose: bool,
    ) -> Result<DownloadOutput> {
        let refs = urls.iter().map(String::as_str).collect::<Vec<_>>();
        self.download_urls(&refs, None, staging, cookies, format, verbose, true)
    }

    #[allow(clippy::too_many_arguments)]
    fn download_urls(
        &self,
        urls: &[&str],
        playlist_items: Option<&[u32]>,
        staging: &Path,
        cookies: Option<&Path>,
        format: AudioFormat,
        verbose: bool,
        no_playlist: bool,
    ) -> Result<DownloadOutput> {
        let variants = self.cookie_variants(cookies);
        let mut last_stderr = String::new();
        let label = if urls.len() == 1 {
            urls[0].to_string()
        } else {
            format!("{} URLs", urls.len())
        };
        for (variant_index, cookies) in variants.iter().enumerate() {
            if variant_index > 0 && verbose {
                eprintln!("yt-dlp: retrying without cookies");
            }
            let mut command = self.command();
            self.with_common_args(&mut command, *cookies);
            command.args(["--ignore-errors", "--write-info-json"]);
            command.args(["--no-write-playlist-metafiles"]);
            command.args(["-f", format_selector(format)]);
            command.arg("-o").arg(staging.join("%(id)s.%(ext)s"));
            if let Some(items) = playlist_items {
                if !items.is_empty() {
                    let value = items
                        .iter()
                        .map(u32::to_string)
                        .collect::<Vec<_>>()
                        .join(",");
                    command.args(["--playlist-items", &value]);
                }
            }
            if no_playlist {
                command.arg("--no-playlist");
            }
            if !std::io::stdout().is_terminal() {
                command.arg("--newline");
            }
            command.args(urls);
            command.stdout(Stdio::inherit()).stderr(Stdio::piped());

            let mut child = command
                .spawn()
                .with_context(|| format!("could not run yt-dlp for {label}"))?;
            let mut stderr_bytes = Vec::new();
            if let Some(mut pipe) = child.stderr.take() {
                let mut buffer = [0u8; 8192];
                loop {
                    match pipe.read(&mut buffer) {
                        Ok(0) => break,
                        Ok(count) => {
                            stderr_bytes.extend_from_slice(&buffer[..count]);
                            if verbose {
                                let _ = std::io::stderr().write_all(&buffer[..count]);
                            }
                        }
                        Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {
                            continue;
                        }
                        Err(_) => break,
                    }
                }
            }
            child
                .wait()
                .with_context(|| format!("could not run yt-dlp for {label}"))?;
            let stderr = String::from_utf8_lossy(&stderr_bytes).to_string();
            let rate_limited = stderr.to_ascii_lowercase().contains("rate-limited")
                || stderr.to_ascii_lowercase().contains("rate limit");

            last_stderr = stderr;
            if variant_index + 1 == variants.len() || !rate_limited {
                return Ok(DownloadOutput {
                    stderr: last_stderr,
                });
            }
        }
        Ok(DownloadOutput {
            stderr: last_stderr,
        })
    }
}

fn command_works(program: &str, args: &[&str]) -> bool {
    Command::new(program)
        .args(args)
        .arg("--version")
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .is_ok_and(|status| status.success())
}

fn format_selector(format: AudioFormat) -> &'static str {
    match format {
        AudioFormat::Opus => {
            "bestaudio[ext=webm][acodec=opus]/bestaudio[acodec=opus]/bestaudio"
        }
        AudioFormat::M4a => "bestaudio[ext=m4a][acodec=mp4a]/bestaudio[acodec=mp4a]/bestaudio",
    }
}

fn collect_downloaded_tracks(directory: &Path, tracks: &mut Vec<DownloadedTrack>) -> Result<()> {
    if !directory.is_dir() {
        return Ok(());
    }
    let mut entries = std::fs::read_dir(directory)
        .with_context(|| format!("could not read staging directory {}", directory.display()))?
        .collect::<std::io::Result<Vec<_>>>()?;
    entries.sort_by_key(|entry| entry.file_name());
    for entry in entries {
        let path = entry.path();
        if !path.is_file() {
            continue;
        }
        let Some(name) = path.file_name().and_then(|name| name.to_str()) else {
            continue;
        };
        let Some(id) = name.strip_suffix(".info.json") else {
            continue;
        };
        let audio = STAGING_AUDIO_EXTENSIONS
            .iter()
            .map(|extension| directory.join(format!("{id}.{extension}")))
            .find(|candidate| candidate.is_file());
        let Some(audio) = audio else {
            continue;
        };
        if !is_staging_audio_file(&audio) {
            continue;
        }
        let text = std::fs::read(&path)
            .with_context(|| format!("could not read {}", path.display()))?;
        let info: TrackInfo = serde_json::from_slice(&text)
            .with_context(|| format!("could not parse {}", path.display()))?;
        if info.id.is_empty() {
            continue;
        }
        tracks.push(DownloadedTrack {
            info,
            path: audio.to_path_buf(),
        });
    }
    tracks.sort_by_key(|track| track.info.playlist_index.unwrap_or(u32::MAX));
    Ok(())
}

fn parse_flat_playlist(value: &Value) -> Result<FlatPlaylist> {
    let title = value
        .get("title")
        .and_then(Value::as_str)
        .map(str::to_string);
    let thumbnails = value
        .get("thumbnails")
        .and_then(|value| serde_json::from_value::<Vec<Thumbnail>>(value.clone()).ok())
        .unwrap_or_default();
    let playlist_count = value
        .get("playlist_count")
        .and_then(Value::as_u64)
        .map(|value| value as u32);
    let channel = value
        .get("channel")
        .and_then(Value::as_str)
        .map(str::to_string);
    let uploader = value
        .get("uploader")
        .and_then(Value::as_str)
        .map(str::to_string);

    let mut entries = Vec::new();
    let mut nested_playlists = false;
    if let Some(raw_entries) = value.get("entries").and_then(Value::as_array) {
        for (position, entry) in raw_entries.iter().enumerate() {
            if entry.is_null() {
                continue;
            }
            if let Some(children) = entry.get("entries").and_then(Value::as_array) {
                nested_playlists = true;
                let parent_channel = entry
                    .get("channel")
                    .and_then(Value::as_str)
                    .or(channel.as_deref());
                let parent_uploader = entry
                    .get("uploader")
                    .and_then(Value::as_str)
                    .or(uploader.as_deref());
                for child in children {
                    if child.is_null() {
                        continue;
                    }
                    let Some(id) = child.get("id").and_then(Value::as_str) else {
                        continue;
                    };
                    if id.is_empty() {
                        continue;
                    }
                    let child_title = child
                        .get("title")
                        .and_then(Value::as_str)
                        .filter(|title| !is_unavailable_title(title))
                        .map(str::to_string);
                    entries.push(FlatEntry {
                        index: entries.len() as u32 + 1,
                        id: id.to_string(),
                        title: child_title,
                        channel: child
                            .get("channel")
                            .and_then(Value::as_str)
                            .map(str::to_string)
                            .or_else(|| parent_channel.map(str::to_string)),
                        uploader: child
                            .get("uploader")
                            .and_then(Value::as_str)
                            .map(str::to_string)
                            .or_else(|| parent_uploader.map(str::to_string)),
                        url: child
                            .get("url")
                            .and_then(Value::as_str)
                            .filter(|url| !url.is_empty())
                            .map(str::to_string),
                    });
                }
                continue;
            }
            let Some(id) = entry.get("id").and_then(Value::as_str) else {
                continue;
            };
            if id.is_empty() {
                continue;
            }
            let title = entry
                .get("title")
                .and_then(Value::as_str)
                .filter(|title| !is_unavailable_title(title))
                .map(str::to_string);
            entries.push(FlatEntry {
                index: position as u32 + 1,
                id: id.to_string(),
                title,
                channel: entry
                    .get("channel")
                    .and_then(Value::as_str)
                    .map(str::to_string),
                uploader: entry
                    .get("uploader")
                    .and_then(Value::as_str)
                    .map(str::to_string),
                url: entry
                    .get("url")
                    .and_then(Value::as_str)
                    .filter(|url| !url.is_empty())
                    .map(str::to_string),
            });
        }
    }

    if entries.is_empty() {
        if let Some(id) = value.get("id").and_then(Value::as_str) {
            if !id.is_empty() {
                entries.push(FlatEntry {
                    index: 1,
                    id: id.to_string(),
                    title: value
                        .get("title")
                        .and_then(Value::as_str)
                        .map(str::to_string),
                    channel: channel.clone(),
                    uploader: uploader.clone(),
                    url: None,
                });
            }
        }
    }

    if entries.is_empty() {
        bail!("no playable entries were returned");
    }

    let playlist_count = if nested_playlists {
        Some(entries.len() as u32)
    } else {
        playlist_count
    };

    Ok(FlatPlaylist {
        title,
        entries,
        thumbnails,
        playlist_count,
        channel,
        uploader,
        nested_playlists,
    })
}

fn is_unavailable_title(title: &str) -> bool {
    let title = title.trim();
    title.is_empty()
        || title.eq_ignore_ascii_case("[deleted video]")
        || title.eq_ignore_ascii_case("[private video]")
        || title.eq_ignore_ascii_case("deleted video")
        || title.eq_ignore_ascii_case("private video")
}

fn stderr_tail(stderr: &[u8], limit: usize) -> String {
    let text = String::from_utf8_lossy(stderr);
    let text = text.trim();
    if text.len() <= limit {
        text.to_string()
    } else {
        let mut start = text.len() - limit;
        while start < text.len() && !text.is_char_boundary(start) {
            start += 1;
        }
        format!("…{}", &text[start..])
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn flattens_nested_playlists() {
        let value = json!({
            "title": "Olivia Rodrigo",
            "channel": "Olivia Rodrigo",
            "playlist_count": 3,
            "entries": [
                {
                    "_type": "playlist",
                    "id": "UC1",
                    "title": "Videos",
                    "channel": "Olivia Rodrigo",
                    "entries": [
                        {"id": "vid1", "title": "One", "url": "https://www.youtube.com/watch?v=vid1"},
                        {"id": "vid2", "title": "Two", "url": "https://www.youtube.com/watch?v=vid2"}
                    ]
                },
                {"_type": "playlist", "id": "UC1", "title": "Live", "entries": []},
                {
                    "_type": "playlist",
                    "id": "UC1",
                    "title": "Shorts",
                    "channel": "Olivia Rodrigo",
                    "entries": [
                        {"id": "sh1", "title": "Short", "url": "https://www.youtube.com/shorts/sh1"}
                    ]
                }
            ]
        });
        let flat = parse_flat_playlist(&value).unwrap();
        assert!(flat.nested_playlists);
        assert_eq!(flat.playlist_count, Some(3));
        let ids = flat
            .entries
            .iter()
            .map(|entry| entry.id.as_str())
            .collect::<Vec<_>>();
        assert_eq!(ids, ["vid1", "vid2", "sh1"]);
        assert_eq!(flat.entries[0].index, 1);
        assert_eq!(flat.entries[2].index, 3);
        assert_eq!(
            flat.entries[2].url.as_deref(),
            Some("https://www.youtube.com/shorts/sh1")
        );
    }

    #[test]
    fn parses_regular_flat_playlist() {
        let value = json!({
            "title": "Some Playlist",
            "playlist_count": 2,
            "entries": [
                {"id": "vid1", "title": "One", "url": "https://www.youtube.com/watch?v=vid1"},
                {"id": "vid2", "title": "Two", "url": "https://www.youtube.com/watch?v=vid2"}
            ]
        });
        let flat = parse_flat_playlist(&value).unwrap();
        assert!(!flat.nested_playlists);
        assert_eq!(flat.playlist_count, Some(2));
        assert_eq!(flat.entries.len(), 2);
        assert_eq!(flat.entries[1].index, 2);
    }
}


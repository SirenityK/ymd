use std::collections::{HashMap, HashSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::Mutex;

use anyhow::{Context, Result, anyhow, bail};
use inquire::MultiSelect;
use reqwest::blocking::Client;

use crate::cli::DownloadArgs;
use crate::innertube::{MusicClient, clean_playlist_title};
use crate::lyrics::{self, LyricsQuery};
use crate::media::{
    FlatPlaylist, Release, TagData, TrackInfo, best_thumbnail, download_cover,
    format_release_date, move_file, prepare_audio_file, release_artist_from_info,
    sanitize_component, scan_existing_ids, track_artist_from_info, write_tags,
};
use crate::ytdlp::{DownloadedTrack, YtDlp};

#[derive(Debug, Default, Clone)]
pub struct Summary {
    pub releases: u32,
    pub downloaded: u32,
    pub skipped: u32,
    pub failed: u32,
    pub lyrics: u32,
    pub without_lyrics: u32,
}

impl Summary {
    fn add(&mut self, other: &Summary) {
        self.releases += other.releases;
        self.downloaded += other.downloaded;
        self.skipped += other.skipped;
        self.failed += other.failed;
        self.lyrics += other.lyrics;
        self.without_lyrics += other.without_lyrics;
    }
}

pub struct Downloader<'a> {
    args: &'a DownloadArgs,
    ytdlp: YtDlp,
    http: Client,
    music: MusicClient,
}

impl<'a> Downloader<'a> {
    pub fn new(args: &'a DownloadArgs) -> Result<Self> {
        let ytdlp = YtDlp::detect()?;
        let http = Client::builder()
            .user_agent("ymd/0.1.0 (YouTube Music library organizer)")
            .timeout(std::time::Duration::from_secs(30))
            .build()
            .context("could not build the HTTP client")?;
        let music = MusicClient::new()?;
        Ok(Self {
            args,
            ytdlp,
            http,
            music,
        })
    }

    fn staging_dir(&self, release: &Release) -> PathBuf {
        self.args
            .library
            .join(format!(".ymd-resume-{:016x}", fnv1a64(release.dedupe_key.as_bytes())))
    }

    pub fn run(&self) -> Result<Summary> {
        let urls = collect_urls(self.args)?;
        if urls.is_empty() {
            bail!("no URLs were provided (pass URLs or use --from-file)");
        }
        std::fs::create_dir_all(&self.args.library).with_context(|| {
            format!(
                "could not create music library root {}",
                self.args.library.display()
            )
        })?;

        let mut releases = Vec::new();
        let mut seen = HashSet::new();
        for url in &urls {
            let found = self.classify_input(url)?;
            for release in found {
                if seen.insert(release.dedupe_key.clone()) {
                    releases.push(release);
                }
            }
        }
        if releases.is_empty() {
            bail!("the supplied URLs produced no downloadable releases");
        }

        if self.args.interactive {
            releases = pick_releases(releases)?;
            if releases.is_empty() {
                println!("Nothing selected.");
                return Ok(Summary::default());
            }
        }

        println!(
            "Resolved {} unique release(s) from {} input URL(s).",
            releases.len(),
            urls.len()
        );

        if self.args.jobs <= 1 || releases.len() == 1 {
            let mut summary = Summary::default();
            for (position, release) in releases.iter().enumerate() {
                match self.process_release(release, position + 1, releases.len()) {
                    Ok(stats) => summary.add(&stats),
                    Err(error) => {
                        eprintln!(
                            "[{}/{}] failed: {}\n  {error:#}",
                            position + 1,
                            releases.len(),
                            release_label(release)
                        );
                        summary.failed += 1;
                    }
                }
            }
            summary.releases = releases.len() as u32;
            print_summary(&summary);
            if summary.failed > 0 {
                bail!("completed with {} failed item(s)", summary.failed);
            }
            return Ok(summary);
        }

        let queue = Mutex::new(
            releases
                .iter()
                .enumerate()
                .map(|(position, release)| (position, release))
                .collect::<VecDeque<_>>(),
        );
        let results = Mutex::new(Vec::<Summary>::new());
        let workers = usize::from(self.args.jobs).min(releases.len());
        std::thread::scope(|scope| {
            for _ in 0..workers {
                scope.spawn(|| loop {
                    let job = queue.lock().expect("queue mutex").pop_front();
                    let Some((position, release)) = job else {
                        break;
                    };
                    let stats = match self.process_release(release, position + 1, releases.len()) {
                        Ok(stats) => stats,
                        Err(error) => {
                            eprintln!(
                                "[{}/{}] failed: {}\n  {error:#}",
                                position + 1,
                                releases.len(),
                                release_label(release)
                            );
                            Summary {
                                failed: 1,
                                ..Summary::default()
                            }
                        }
                    };
                    results.lock().expect("results mutex").push(stats);
                });
            }
        });

        let mut summary = Summary::default();
        for stats in results.into_inner().expect("results mutex") {
            summary.add(&stats);
        }
        summary.releases = releases.len() as u32;
        print_summary(&summary);
        if summary.failed > 0 {
            bail!("completed with {} failed item(s)", summary.failed);
        }
        Ok(summary)
    }

    fn classify_input(&self, url: &str) -> Result<Vec<Release>> {
        if let Some(browse_id) = path_after(url, "/browse/MPAD") {
            let discography = self.music.discography(&format!("MPAD{browse_id}"))?;
            return Ok(self.discography_releases(discography));
        }
        if let Some(channel_id) = path_after(url, "/channel/UC")
            .map(|id| format!("UC{id}"))
            .or_else(|| path_after(url, "/browse/UC").map(|id| format!("UC{id}")))
        {
            return self.artist_releases(&channel_id);
        }
        if let Some(handle) = youtube_handle(url) {
            let channel_id = self.music.channel_id_from_handle(&handle)?;
            return self.artist_releases(&channel_id);
        }

        if let Some(playlist_id) = query_parameter(url, "list") {
            return Ok(vec![Release {
                source_url: format!(
                    "https://music.youtube.com/playlist?list={playlist_id}"
                ),
                dedupe_key: format!("playlist:{playlist_id}"),
                title: None,
                artist: None,
                year: None,
                release_type: None,
                cover_url: None,
                direct_video_id: None,
            }]);
        }

        if let Some(video_id) = crate::media::extract_video_id(url) {
            return Ok(vec![Release {
                source_url: url.to_string(),
                dedupe_key: format!("video:{video_id}"),
                title: None,
                artist: None,
                year: None,
                release_type: None,
                cover_url: None,
                direct_video_id: Some(video_id),
            }]);
        }

        if let Some(browse_id) = path_after(url, "/browse/") {
            return Ok(vec![Release {
                source_url: url.to_string(),
                dedupe_key: format!("browse:{browse_id}"),
                title: None,
                artist: None,
                year: None,
                release_type: None,
                cover_url: None,
                direct_video_id: None,
            }]);
        }

        if url.starts_with("http://") || url.starts_with("https://") {
            return Ok(vec![Release {
                source_url: url.to_string(),
                dedupe_key: format!("url:{url}"),
                title: None,
                artist: None,
                year: None,
                release_type: None,
                cover_url: None,
                direct_video_id: None,
            }]);
        }

        bail!("unsupported URL: {url}")
    }

    fn artist_releases(&self, channel_id: &str) -> Result<Vec<Release>> {
        // Artists with few releases get no "More" link to this page, but it exists anyway.
        let discography = self.music.discography(&format!("MPAD{channel_id}"))?;
        Ok(self.discography_releases(discography))
    }

    fn discography_releases(
        &self,
        discography: crate::innertube::Discography,
    ) -> Vec<Release> {
        let artist = Some(discography.artist);
        let mut releases = Vec::new();
        for item in discography.releases {
            if !self.release_type_allowed(item.release_type.as_deref()) {
                continue;
            }
            let (source_url, key) = if let Some(playlist_id) = &item.playlist_id {
                (
                    format!("https://music.youtube.com/playlist?list={playlist_id}"),
                    format!("playlist:{playlist_id}"),
                )
            } else if let Some(browse_id) = &item.browse_id {
                (
                    format!("https://music.youtube.com/browse/{browse_id}"),
                    format!("browse:{browse_id}"),
                )
            } else {
                continue;
            };
            releases.push(Release {
                source_url,
                dedupe_key: key,
                title: Some(item.title),
                artist: artist.clone(),
                year: item.year,
                release_type: item.release_type,
                cover_url: item.cover_url,
                direct_video_id: None,
            });
        }
        releases
    }

    fn release_type_allowed(&self, release_type: Option<&str>) -> bool {
        if self.args.release_types.is_empty() {
            return true;
        }
        let value = release_type.unwrap_or("other");
        self.args
            .release_types
            .iter()
            .any(|filter| filter.matches(value))
    }

    fn process_release(
        &self,
        release: &Release,
        position: usize,
        total: usize,
    ) -> Result<Summary> {
        if release.direct_video_id.is_some() {
            return self.process_direct_video(release, position, total);
        }
        let flat = self
            .ytdlp
            .resolve_flat(&release.source_url, self.args.cookies.as_deref(), self.args.verbose)
            .with_context(|| format!("could not resolve {}", release.source_url))?;
        let album = self
            .args
            .album
            .clone()
            .or_else(|| release.title.clone())
            .unwrap_or_else(|| {
                clean_playlist_title(flat.title.as_deref().unwrap_or("Unknown Album"))
            });
        let artist = self
            .args
            .artist
            .clone()
            .or_else(|| release.artist.clone())
            .or_else(|| infer_flat_artist(&flat))
            .unwrap_or_else(|| "Unknown Artist".to_string());
        let cover_url = release
            .cover_url
            .clone()
            .or_else(|| best_thumbnail(&flat.thumbnails));
        self.process_playlist(release, &flat, &artist, &album, cover_url, position, total)
    }

    #[allow(clippy::too_many_arguments)]
    fn process_playlist(
        &self,
        release: &Release,
        flat: &FlatPlaylist,
        artist: &str,
        album: &str,
        cover_url: Option<String>,
        position: usize,
        total: usize,
    ) -> Result<Summary> {
        let release_dir = self
            .args
            .library
            .join(sanitize_component(artist))
            .join(sanitize_component(album));
        let total_tracks = flat.total_tracks();
        println!(
            "[{position}/{total}] {artist} — {album} ({} track(s))",
            flat.entries.len()
        );

        if self.args.dry_run {
            let existing = scan_existing_ids(&release_dir);
            for entry in &flat.entries {
                let state = if existing.contains_key(&entry.id) && !self.args.force {
                    "existing"
                } else {
                    "download"
                };
                println!(
                    "  [{state}] {:02}. {} ({})",
                    entry.index,
                    entry.title.as_deref().unwrap_or(&entry.id),
                    entry.id
                );
            }
            return Ok(Summary {
                releases: 1,
                skipped: if self.args.force {
                    0
                } else {
                    flat.entries
                        .iter()
                        .filter(|entry| existing.contains_key(&entry.id))
                        .count() as u32
                },
                ..Summary::default()
            });
        }

        std::fs::create_dir_all(&release_dir)
            .with_context(|| format!("could not create {}", release_dir.display()))?;
        let cover_path = release_dir.join("cover.jpg");
        if !cover_path.is_file() && cover_url.is_some() {
            if let Some(url) = cover_url.as_deref() {
                match download_cover(&self.http, url, &cover_path, self.args.force) {
                    Ok(true) => println!("  cover.jpg saved"),
                    Ok(false) => {}
                    Err(error) => {
                        if self.args.verbose {
                            eprintln!("  cover warning: {error:#}");
                        }
                    }
                }
            }
        }

        let existing = scan_existing_ids(&release_dir);
        let mut missing = Vec::new();
        let mut skipped = 0u32;
        for entry in &flat.entries {
            if !self.args.force && existing.contains_key(&entry.id) {
                skipped += 1;
            } else {
                missing.push(entry.clone());
            }
        }

        if missing.is_empty() {
            println!("  up to date ({} existing track(s))", skipped);
            return Ok(Summary {
                releases: 1,
                skipped,
                ..Summary::default()
            });
        }

        let missing_ids = missing
            .iter()
            .map(|entry| entry.id.clone())
            .collect::<HashSet<_>>();
        let staging = self.staging_dir(release);
        if self.args.force {
            let _ = std::fs::remove_dir_all(&staging);
        }
        std::fs::create_dir_all(&staging)
            .with_context(|| format!("could not create staging directory {}", staging.display()))?;

        let mut staged_ids = HashSet::new();
        for track in crate::ytdlp::scan_staged_tracks(&staging)? {
            if !crate::ytdlp::staged_track_is_complete(&track) {
                remove_staged_track(&staging, &track);
            } else if missing_ids.contains(&track.info.id) {
                staged_ids.insert(track.info.id);
            }
        }

        let needed = missing
            .iter()
            .filter(|entry| !staged_ids.contains(&entry.id))
            .collect::<Vec<_>>();
        let mut stderr = String::new();
        if !needed.is_empty() {
            if flat.nested_playlists {
                let urls = needed
                    .iter()
                    .map(|entry| {
                        entry.url.clone().unwrap_or_else(|| {
                            format!("https://www.youtube.com/watch?v={}", entry.id)
                        })
                    })
                    .collect::<Vec<_>>();
                let output = self.ytdlp.download_many(
                    &urls,
                    &staging,
                    self.args.cookies.as_deref(),
                    self.args.format,
                    self.args.verbose,
                )?;
                stderr = output.stderr;
            } else {
                let indices = needed.iter().map(|entry| entry.index).collect::<Vec<_>>();
                let playlist_items =
                    if indices.len() == flat.entries.len() && staged_ids.is_empty() {
                        None
                    } else {
                        Some(indices.as_slice())
                    };
                let output = self.ytdlp.download(
                    &release.source_url,
                    playlist_items,
                    &staging,
                    self.args.cookies.as_deref(),
                    self.args.format,
                    self.args.verbose,
                    false,
                )?;
                stderr = output.stderr;
            }
        }

        let mut tracks = Vec::new();
        for track in crate::ytdlp::scan_staged_tracks(&staging)? {
            if !crate::ytdlp::staged_track_is_complete(&track) {
                remove_staged_track(&staging, &track);
            } else if missing_ids.contains(&track.info.id) {
                tracks.push(track);
            }
        }
        if tracks.is_empty() {
            bail!(
                "yt-dlp downloaded no usable audio for {} — {}",
                release_label(release),
                stderr_hint(&stderr)
            );
        }

        if !cover_path.is_file() {
            let fallback = tracks.iter().find_map(|track| {
                best_thumbnail(&track.info.thumbnails).or_else(|| {
                    track
                        .info
                        .thumbnail
                        .clone()
                        .map(|url| crate::media::upgrade_thumbnail_url(&url))
                })
            });
            if let Some(url) = fallback {
                match download_cover(&self.http, &url, &cover_path, false) {
                    Ok(true) => println!("  cover.jpg saved from the track artwork"),
                    Ok(false) => {}
                    Err(error) => {
                        if self.args.verbose {
                            eprintln!("  cover warning: {error:#}");
                        }
                    }
                }
            }
        }
        let cover_bytes = std::fs::read(&cover_path).ok();
        let multi_disc = tracks
            .iter()
            .any(|track| track.info.disc_number.unwrap_or(1) > 1);
        let entries_by_id = flat
            .entries
            .iter()
            .map(|entry| (entry.id.as_str(), entry))
            .collect::<HashMap<_, _>>();
        let release_meta = ReleaseMeta {
            artist: artist.to_string(),
            album: album.to_string(),
            year: release.year,
            cover_path: cover_path.clone(),
        };

        let mut stats = Summary {
            releases: 1,
            skipped,
            ..Summary::default()
        };
        for downloaded in &tracks {
            let entry = entries_by_id.get(downloaded.info.id.as_str()).copied();
            let index = entry
                .map(|entry| entry.index)
                .or(downloaded.info.playlist_index)
                .or(downloaded.info.track_number)
                .unwrap_or(1);
            match self.finalize_track(
                &release_meta,
                &downloaded.info,
                &downloaded.path,
                index,
                total_tracks,
                multi_disc,
                &release_dir,
                cover_bytes.as_deref(),
                &existing,
            ) {
                Ok(outcome) => {
                    stats.downloaded += 1;
                    let _ = std::fs::remove_file(
                        staging.join(format!("{}.info.json", downloaded.info.id)),
                    );
                    if outcome.has_lyrics {
                        stats.lyrics += 1;
                    } else {
                        stats.without_lyrics += 1;
                    }
                    println!(
                        "  ✓ {:02}. {} [{}]",
                        index,
                        downloaded.info.title,
                        if outcome.has_lyrics {
                            outcome.lyrics_provider.as_deref().unwrap_or("lyrics")
                        } else {
                            "no lyrics"
                        }
                    );
                }
                Err(error) => {
                    stats.failed += 1;
                    eprintln!(
                        "  ✗ {:02}. {}: {error:#}",
                        index, downloaded.info.title
                    );
                }
            }
        }

        let processed = tracks.len() as u32;
        if processed < missing.len() as u32 {
            let failed = missing.len() as u32 - processed;
            stats.failed += failed;
            eprintln!(
                "  warning: {} requested track(s) were not downloaded{}",
                failed,
                stderr_hint(&stderr)
            );
        }
        if stats.downloaded == missing.len() as u32 && stats.failed == 0 {
            let _ = std::fs::remove_dir_all(&staging);
        }
        println!(
            "  downloaded {}, skipped {}, lyrics {}, missing lyrics {}, failed {}",
            stats.downloaded, stats.skipped, stats.lyrics, stats.without_lyrics, stats.failed
        );
        Ok(stats)
    }

    fn process_direct_video(
        &self,
        release: &Release,
        position: usize,
        total: usize,
    ) -> Result<Summary> {
        let info = self.ytdlp.resolve_video(
            &release.source_url,
            self.args.cookies.as_deref(),
            self.args.verbose,
        )?;
        let album = self
            .args
            .album
            .clone()
            .or_else(|| info.album.clone().filter(|value| !value.trim().is_empty()))
            .unwrap_or_else(|| info.title.clone());
        let artist = self
            .args
            .artist
            .clone()
            .unwrap_or_else(|| release_artist_from_info(&info, "Unknown Artist"));
        let release_dir = self
            .args
            .library
            .join(sanitize_component(&artist))
            .join(sanitize_component(&album));
        println!(
            "[{position}/{total}] {artist} — {album} (1 track)"
        );

        if self.args.dry_run {
            let existing = scan_existing_ids(&release_dir);
            let state = if existing.contains_key(&info.id) && !self.args.force {
                "existing"
            } else {
                "download"
            };
            println!("  [{state}] 01. {} ({})", info.title, info.id);
            return Ok(Summary {
                releases: 1,
                skipped: u32::from(state == "existing"),
                ..Summary::default()
            });
        }

        std::fs::create_dir_all(&release_dir)?;
        let existing = scan_existing_ids(&release_dir);
        if !self.args.force && existing.contains_key(&info.id) {
            println!("  up to date (1 existing track)");
            return Ok(Summary {
                releases: 1,
                skipped: 1,
                ..Summary::default()
            });
        }

        let cover_path = release_dir.join("cover.jpg");
        let cover_url = best_thumbnail(&info.thumbnails).or_else(|| {
            info.thumbnail
                .clone()
                .map(|url| crate::media::upgrade_thumbnail_url(&url))
        });
        if !cover_path.is_file() {
            if let Some(url) = cover_url.as_deref() {
                if let Err(error) = download_cover(&self.http, url, &cover_path, false) {
                    if self.args.verbose {
                        eprintln!("  cover warning: {error:#}");
                    }
                }
            }
        }

        let staging = self.staging_dir(release);
        if self.args.force {
            let _ = std::fs::remove_dir_all(&staging);
        }
        std::fs::create_dir_all(&staging)
            .with_context(|| format!("could not create staging directory {}", staging.display()))?;
        for track in crate::ytdlp::scan_staged_tracks(&staging)? {
            if track.info.id == info.id && !crate::ytdlp::staged_track_is_complete(&track) {
                remove_staged_track(&staging, &track);
            }
        }
        let mut downloaded = crate::ytdlp::scan_staged_tracks(&staging)?
            .into_iter()
            .find(|track| {
                track.info.id == info.id && crate::ytdlp::staged_track_is_complete(track)
            });
        let mut stderr = String::new();
        if downloaded.is_none() {
            let output = self.ytdlp.download(
                &release.source_url,
                None,
                &staging,
                self.args.cookies.as_deref(),
                self.args.format,
                self.args.verbose,
                true,
            )?;
            stderr = output.stderr;
            let mut staged = crate::ytdlp::scan_staged_tracks(&staging)?;
            if let Some(position) = staged.iter().position(|track| {
                track.info.id == info.id && crate::ytdlp::staged_track_is_complete(track)
            }) {
                downloaded = Some(staged.swap_remove(position));
            } else {
                for track in &staged {
                    if track.info.id == info.id {
                        remove_staged_track(&staging, track);
                    }
                }
            }
        }
        let downloaded = downloaded.ok_or_else(|| {
            anyhow!(
                "yt-dlp downloaded no audio for {}{}",
                release.source_url,
                stderr_hint(&stderr)
            )
        })?;

        let cover_bytes = std::fs::read(&cover_path).ok();
        let release_meta = ReleaseMeta {
            artist,
            album,
            year: info.release_year,
            cover_path,
        };
        let outcome = self.finalize_track(
            &release_meta,
            &downloaded.info,
            &downloaded.path,
            downloaded.info.playlist_index.unwrap_or(1),
            1,
            false,
            &release_dir,
            cover_bytes.as_deref(),
            &existing,
        )?;
        let _ = std::fs::remove_dir_all(&staging);
        let stats = Summary {
            releases: 1,
            downloaded: 1,
            lyrics: u32::from(outcome.has_lyrics),
            without_lyrics: u32::from(!outcome.has_lyrics),
            ..Summary::default()
        };
        println!(
            "  ✓ 01. {} [{}]",
            downloaded.info.title,
            outcome.lyrics_provider.as_deref().unwrap_or("no lyrics")
        );
        Ok(stats)
    }

    #[allow(clippy::too_many_arguments)]
    fn finalize_track(
        &self,
        release: &ReleaseMeta,
        info: &TrackInfo,
        downloaded_path: &Path,
        track_number: u32,
        track_total: u32,
        multi_disc: bool,
        release_dir: &Path,
        cover_bytes: Option<&[u8]>,
        existing: &HashMap<String, PathBuf>,
    ) -> Result<TrackOutcome> {
        let prepared = prepare_audio_file(downloaded_path, info.acodec.as_deref())?;
        let title = if info.title.trim().is_empty() {
            info.id.clone()
        } else {
            info.title.trim().to_string()
        };
        let track_artist = track_artist_from_info(info, &release.artist);
        let disc = info.disc_number.unwrap_or(1);
        let target_dir = if multi_disc {
            release_dir.join(format!("Disc {disc}"))
        } else {
            release_dir.to_path_buf()
        };
        std::fs::create_dir_all(&target_dir)?;
        let number = if track_number == 0 { 1 } else { track_number };
        let mut stem = format!("{:02} - {}", number, sanitize_component(&title));
        let extension = prepared
            .extension()
            .and_then(|value| value.to_str())
            .unwrap_or("opus");
        let mut destination = target_dir.join(format!("{stem}.{extension}"));
        if destination.is_file() {
            let existing_id = crate::media::read_existing_id(&destination);
            if existing_id.as_deref().is_some_and(|id| id != info.id) {
                stem.push_str(&format!(" [{}]", info.id));
                destination = target_dir.join(format!("{stem}.{extension}"));
            }
        }

        let lyrics = if self.args.no_lyrics {
            None
        } else {
            let query = LyricsQuery {
                video_id: Some(info.id.clone()),
                title: title.clone(),
                artist: track_artist.clone(),
                album: Some(release.album.clone()),
                duration: info.duration.map(|value| value.round() as u32),
            };
            lyrics::lookup(
                &self.http,
                &self.music,
                &query,
                &self.args.lyrics_order,
                self.args.verbose,
            )
            .map(|result| (lyrics::format_lrc(&query, &result), result.provider))
        };

        move_file(&prepared, &destination)?;
        if let Some(old) = existing.get(&info.id) {
            if old != &destination {
                let _ = std::fs::remove_file(old);
                let _ = std::fs::remove_file(old.with_extension("lrc"));
            }
        }

        let clear_lyrics = lyrics::is_instrumental_title(&title);
        let lyrics_text = lyrics.as_ref().map(|(text, _)| text.as_str());
        let comment = format!("https://music.youtube.com/watch?v={}", info.id);
        let date = format_release_date(
            info.release_date.as_deref().or(info.upload_date.as_deref()),
            info.release_year.or(release.year),
        );
        let tag_data = TagData {
            title: &title,
            artist: &track_artist,
            album_artist: &release.artist,
            album: &release.album,
            track_number: Some(number),
            track_total: (track_total > 0).then_some(track_total),
            disc_number: Some(disc),
            disc_total: (!multi_disc).then_some(1),
            date: date.as_deref(),
            genre: None,
            comment: Some(&comment),
            lyrics: lyrics_text,
            clear_lyrics,
            cover: cover_bytes,
        };
        write_tags(&destination, &tag_data)?;

        if let Some((text, _)) = &lyrics {
            let sidecar = destination.with_extension("lrc");
            std::fs::write(&sidecar, text)
                .with_context(|| format!("could not write {}", sidecar.display()))?;
        } else {
            if clear_lyrics {
                let _ = std::fs::remove_file(destination.with_extension("lrc"));
            }
            if let Some(old) = existing.get(&info.id) {
                if old != &destination {
                    let _ = std::fs::remove_file(old.with_extension("lrc"));
                }
            }
        }

        Ok(TrackOutcome {
            has_lyrics: lyrics.is_some(),
            lyrics_provider: lyrics.map(|(_, provider)| provider),
        })
    }
}

struct ReleaseMeta {
    artist: String,
    album: String,
    year: Option<u32>,
    #[allow(dead_code)]
    cover_path: PathBuf,
}

struct TrackOutcome {
    has_lyrics: bool,
    lyrics_provider: Option<String>,
}

fn remove_staged_track(staging: &Path, track: &DownloadedTrack) {
    let _ = std::fs::remove_file(&track.path);
    let _ = std::fs::remove_file(staging.join(format!("{}.info.json", track.info.id)));
}

fn fnv1a64(bytes: &[u8]) -> u64 {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for byte in bytes {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    hash
}

fn collect_urls(args: &DownloadArgs) -> Result<Vec<String>> {
    let mut urls = args
        .urls
        .iter()
        .map(|url| url.trim().to_string())
        .filter(|url| !url.is_empty())
        .collect::<Vec<_>>();
    if let Some(file) = &args.from_file {
        let contents = std::fs::read_to_string(file)
            .with_context(|| format!("could not read {}", file.display()))?;
        for line in contents.lines() {
            let line = line.trim();
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            urls.push(line.to_string());
        }
    }
    Ok(urls)
}

fn pick_releases(releases: Vec<Release>) -> Result<Vec<Release>> {
    let labels = releases
        .iter()
        .map(|release| {
            format!(
                "{:<7} {:<4}  {}",
                release.release_type.as_deref().unwrap_or("-"),
                release.year.map(|year| year.to_string()).unwrap_or_default(),
                release_label(release)
            )
        })
        .collect();
    let picked = MultiSelect::new("Download which?", labels)
        .with_page_size(15)
        .with_help_message(
            "↑↓ move, space toggle, type to search, → all shown, ← none, enter download, esc cancel",
        )
        .raw_prompt_skippable()
        .context("interactive selection failed (-i needs a terminal)")?
        .unwrap_or_default()
        .into_iter()
        .map(|option| option.index)
        .collect::<HashSet<_>>();
    Ok(releases
        .into_iter()
        .enumerate()
        .filter(|(index, _)| picked.contains(index))
        .map(|(_, release)| release)
        .collect())
}

fn infer_flat_artist(flat: &FlatPlaylist) -> Option<String> {
    let mut counts = HashMap::<String, usize>::new();
    for entry in &flat.entries {
        for candidate in [entry.channel.as_deref(), entry.uploader.as_deref()]
            .into_iter()
            .flatten()
        {
            let candidate = candidate.trim();
            if candidate.is_empty() {
                continue;
            }
            let candidate = candidate
                .strip_suffix(" - Topic")
                .unwrap_or(candidate)
                .trim();
            *counts.entry(candidate.to_string()).or_default() += 1;
        }
    }
    counts
        .into_iter()
        .max_by_key(|(_, count)| *count)
        .map(|(name, _)| name)
        .or_else(|| flat.channel.clone())
        .or_else(|| flat.uploader.clone())
}

fn print_summary(summary: &Summary) {
    println!();
    println!(
        "Done: {} release(s), {} downloaded, {} skipped, {} lyrics, {} without lyrics, {} failed.",
        summary.releases,
        summary.downloaded,
        summary.skipped,
        summary.lyrics,
        summary.without_lyrics,
        summary.failed
    );
}

fn release_label(release: &Release) -> String {
    release
        .title
        .clone()
        .or_else(|| release.artist.clone())
        .unwrap_or_else(|| release.source_url.clone())
}

fn stderr_hint(stderr: &str) -> String {
    let stderr = stderr.trim();
    if stderr.is_empty() {
        String::new()
    } else {
        let tail = stderr
            .lines()
            .rev()
            .take(3)
            .collect::<Vec<_>>()
            .into_iter()
            .rev()
            .collect::<Vec<_>>()
            .join("\n");
        format!(":\n  {tail}")
    }
}

fn query_parameter(url: &str, key: &str) -> Option<String> {
    let query = url.split_once('?')?.1;
    for pair in query.split('&') {
        let (name, value) = pair.split_once('=').unwrap_or((pair, ""));
        if name == key && !value.is_empty() {
            return Some(value.to_string());
        }
    }
    None
}

fn path_after(url: &str, marker: &str) -> Option<String> {
    let start = url.find(marker)? + marker.len();
    let rest = &url[start..];
    let end = rest
        .find(|ch: char| matches!(ch, '?' | '/' | '#' | '&'))
        .unwrap_or(rest.len());
    let value = &rest[..end];
    (!value.is_empty()).then(|| value.to_string())
}

fn youtube_handle(url: &str) -> Option<String> {
    let after_scheme = url.split_once("://")?.1;
    let (host, rest) = after_scheme.split_once('/')?;
    if host != "youtube.com" && !host.ends_with(".youtube.com") {
        return None;
    }
    let path = rest.split(['?', '#']).next()?.trim_end_matches('/');
    let handle = path.strip_prefix('@')?;
    if handle.is_empty() || handle.contains('/') {
        return None;
    }
    Some(handle.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cli::ReleaseType;

    #[test]
    fn extracts_query_parameters() {
        let url = "https://music.youtube.com/playlist?list=OLAK5uy_abc&si=xyz";
        assert_eq!(query_parameter(url, "list").as_deref(), Some("OLAK5uy_abc"));
        assert_eq!(query_parameter(url, "si").as_deref(), Some("xyz"));
    }

    #[test]
    fn extracts_browse_ids() {
        let url = "https://music.youtube.com/browse/MPADUC5DHwv9N4OQ9AWtKr8YSefw?si=x";
        assert_eq!(
            path_after(url, "/browse/MPAD").as_deref(),
            Some("UC5DHwv9N4OQ9AWtKr8YSefw")
        );
    }

    #[test]
    fn release_types_match() {
        assert!(ReleaseType::Single.matches("Single"));
        assert!(ReleaseType::Album.matches("Album"));
        assert!(ReleaseType::Other.matches("Live"));
        assert!(!ReleaseType::Single.matches("Album"));
    }

    #[test]
    fn extracts_youtube_handles() {
        assert_eq!(
            youtube_handle("https://music.youtube.com/@OliviaRodrigo").as_deref(),
            Some("OliviaRodrigo")
        );
        assert_eq!(
            youtube_handle("https://music.youtube.com/@OliviaRodrigo?si=abc").as_deref(),
            Some("OliviaRodrigo")
        );
        assert_eq!(
            youtube_handle("https://www.youtube.com/@OliviaRodrigo/").as_deref(),
            Some("OliviaRodrigo")
        );
        assert_eq!(
            youtube_handle("https://www.youtube.com/@OliviaRodrigo/videos"),
            None
        );
        assert_eq!(
            youtube_handle("https://music.youtube.com/playlist?list=OLAK5uy_abc"),
            None
        );
        assert_eq!(youtube_handle("https://example.com/@OliviaRodrigo"), None);
    }

    #[test]
    fn staging_hash_is_stable() {
        assert_eq!(fnv1a64(b""), 0xcbf2_9ce4_8422_2325);
        assert_eq!(fnv1a64(b"a"), 0xaf63_dc4c_8601_ec8c);
    }
}

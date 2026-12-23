use std::path::PathBuf;

use anyhow::{Context, Result, bail};
use reqwest::blocking::Client;
use walkdir::WalkDir;

use crate::cli::LyricsArgs;
use crate::innertube::MusicClient;
use crate::lyrics::{self, LyricsQuery};
use crate::media::{is_library_audio_file, read_audio_meta, write_lyrics_tag};

pub fn run(args: &LyricsArgs) -> Result<()> {
    let files = collect_audio_files(&args.paths)?;
    if files.is_empty() {
        bail!("no supported audio files were found");
    }
    let http = Client::builder()
        .user_agent("ymd/0.1.0 (YouTube Music library organizer)")
        .timeout(std::time::Duration::from_secs(30))
        .build()
        .context("could not build the HTTP client")?;
    let music = MusicClient::new()?;

    let mut found = 0u32;
    let mut missing = 0u32;
    let mut skipped = 0u32;
    let mut failed = 0u32;
    println!("Looking up lyrics for {} file(s).", files.len());

    for file in &files {
        let sidecar = file.with_extension("lrc");
        let meta = match read_audio_meta(file) {
            Ok(meta) => meta,
            Err(error) => {
                failed += 1;
                eprintln!("  {}: {error:#}", file.display());
                continue;
            }
        };
        if lyrics::is_instrumental_title(&meta.title) {
            if !args.dry_run {
                if sidecar.is_file() {
                    let _ = std::fs::remove_file(&sidecar);
                }
                if !args.no_embed {
                    if let Err(error) = crate::media::remove_lyrics_tag(file) {
                        failed += 1;
                        eprintln!("  {}: {error:#}", file.display());
                        continue;
                    }
                }
            }
            skipped += 1;
            println!("  - {} — {} (instrumental)", meta.artist, meta.title);
            continue;
        }
        if sidecar.is_file() && !args.force {
            skipped += 1;
            if args.verbose {
                println!("  skip {} (existing .lrc)", file.display());
            }
            continue;
        }
        let query = LyricsQuery {
            video_id: meta.video_id.clone(),
            title: meta.title.clone(),
            artist: meta.artist.clone(),
            album: meta.album.clone(),
            duration: meta.duration,
        };
        if args.dry_run {
            println!(
                "  {} — {} — {}{}",
                meta.artist,
                meta.title,
                file.display(),
                meta.video_id
                    .as_deref()
                    .map(|id| format!(" (video {id})"))
                    .unwrap_or_default()
            );
            continue;
        }
        let Some(result) = lyrics::lookup(
            &http,
            &music,
            &query,
            &args.lyrics_order,
            args.verbose,
        ) else {
            missing += 1;
            println!("  ✗ {} — {}", meta.artist, meta.title);
            continue;
        };
        let text = lyrics::format_lrc(&query, &result);
        if !args.no_sidecar {
            std::fs::write(&sidecar, &text)
                .with_context(|| format!("could not write {}", sidecar.display()))?;
        }
        if !args.no_embed {
            if let Err(error) = write_lyrics_tag(file, &text) {
                failed += 1;
                eprintln!("  {}: {error:#}", file.display());
                continue;
            }
        }
        found += 1;
        println!(
            "  ✓ {} — {} [{}]",
            meta.artist, meta.title, result.provider
        );
    }

    println!();
    println!(
        "Done: {found} found, {missing} not found, {skipped} skipped, {failed} failed."
    );
    if failed > 0 {
        bail!("completed with {failed} failure(s)");
    }
    Ok(())
}

fn collect_audio_files(paths: &[PathBuf]) -> Result<Vec<PathBuf>> {
    let mut files = Vec::new();
    for path in paths {
        if path.is_file() {
            if is_library_audio_file(path) {
                files.push(path.clone());
            } else {
                bail!("not a supported audio file: {}", path.display());
            }
        } else if path.is_dir() {
            for entry in WalkDir::new(path)
                .follow_links(false)
                .into_iter()
                .filter_map(Result::ok)
            {
                if entry.file_type().is_file() && is_library_audio_file(entry.path()) {
                    files.push(entry.path().to_path_buf());
                }
            }
        } else {
            bail!("path does not exist: {}", path.display());
        }
    }
    files.sort();
    files.dedup();
    Ok(files)
}

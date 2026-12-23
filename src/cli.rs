use std::path::PathBuf;

use clap::{Args, Parser, Subcommand, ValueEnum, ValueHint};

#[derive(Parser, Debug)]
#[command(
    name = "ymd",
    version,
    about = "Download YouTube Music songs into a music library with metadata, artwork and lyrics",
    after_help = "Examples:\n  ymd download https://music.youtube.com/playlist?list=OLAK5uy_... -o ~/Music\n  ymd download --from-file albums.txt -o /srv/plex/audio --cookies cookies.txt\n  ymd lyrics ~/Music/Ado --lyrics-order unison,lrclib\n  ymd completions zsh > _ymd"
)]
pub struct Cli {
    #[command(subcommand)]
    pub command: Command,
}

#[derive(Subcommand, Debug)]
pub enum Command {
    /// Download songs, albums, playlists or an artist's discography
    Download(DownloadArgs),
    /// Add or refresh lyrics for audio files already in the library
    Lyrics(LyricsArgs),
    /// Print a shell completion script
    Completions(CompletionsArgs),
    /// Install a completion script in the standard user directory for a shell
    InstallCompletions(InstallCompletionsArgs),
}

#[derive(Args, Debug)]
pub struct DownloadArgs {
    /// YouTube Music URLs (songs, albums, playlists, artist discographies)
    #[arg(value_name = "URL", value_hint = ValueHint::Url)]
    pub urls: Vec<String>,

    /// Read URLs from a file (one per line; blank lines and # comments ignored)
    #[arg(short = 'f', long, value_name = "FILE", value_hint = ValueHint::FilePath)]
    pub from_file: Option<PathBuf>,

    /// Music library root; files are placed in <LIBRARY>/<Artist>/<Release>/
    #[arg(
        short = 'o',
        long,
        value_name = "DIR",
        default_value = ".",
        env = "YMD_LIBRARY",
        value_hint = ValueHint::DirPath
    )]
    pub library: PathBuf,

    /// Override the release artist (and artist folder)
    #[arg(long, value_name = "NAME")]
    pub artist: Option<String>,

    /// Override the release title (and album folder)
    #[arg(long, value_name = "NAME")]
    pub album: Option<String>,

    /// Netscape cookies file passed to yt-dlp
    #[arg(long, env = "YMD_COOKIES", value_name = "FILE", value_hint = ValueHint::FilePath)]
    pub cookies: Option<PathBuf>,

    /// Preferred audio format (Opus is remuxed losslessly from YouTube's Opus stream)
    #[arg(long, value_enum, default_value = "opus")]
    pub format: AudioFormat,

    /// Only expand releases of these types from artist discography pages
    #[arg(long, value_enum, value_delimiter = ',', value_name = "TYPE")]
    pub release_types: Vec<ReleaseType>,

    /// Choose which releases to download from a searchable checkbox list
    #[arg(short, long)]
    pub interactive: bool,

    /// Lyrics provider priority order
    #[arg(
        long,
        value_enum,
        value_delimiter = ',',
        default_value = "unison,lrclib,ytmusic",
        value_name = "PROVIDERS"
    )]
    pub lyrics_order: Vec<LyricsProvider>,

    /// Do not fetch lyrics
    #[arg(long)]
    pub no_lyrics: bool,

    /// Redownload and retag existing tracks
    #[arg(long)]
    pub force: bool,

    /// Show what would be downloaded without changing anything
    #[arg(long)]
    pub dry_run: bool,

    /// Number of releases to process concurrently
    #[arg(short = 'j', long, default_value_t = 1, value_parser = clap::value_parser!(u16).range(1..=16))]
    pub jobs: u16,

    /// Show yt-dlp and provider output
    #[arg(short, long)]
    pub verbose: bool,
}

#[derive(Args, Debug)]
pub struct LyricsArgs {
    /// Audio files or directories to walk recursively
    #[arg(required = true, value_name = "PATH", value_hint = ValueHint::AnyPath)]
    pub paths: Vec<PathBuf>,

    /// Lyrics provider priority order
    #[arg(
        long,
        value_enum,
        value_delimiter = ',',
        default_value = "unison,lrclib,ytmusic",
        value_name = "PROVIDERS"
    )]
    pub lyrics_order: Vec<LyricsProvider>,

    /// Refetch lyrics even when a .lrc sidecar already exists
    #[arg(long)]
    pub force: bool,

    /// Do not embed lyrics into the audio tags
    #[arg(long)]
    pub no_embed: bool,

    /// Do not write .lrc sidecar files
    #[arg(long)]
    pub no_sidecar: bool,

    /// Show what would be fetched without changing anything
    #[arg(long)]
    pub dry_run: bool,

    /// Show provider output
    #[arg(short, long)]
    pub verbose: bool,
}

#[derive(Args, Debug)]
pub struct CompletionsArgs {
    /// Shell to generate completions for
    #[arg(value_enum)]
    pub shell: CompletionShell,

    /// Write the script to a file instead of stdout
    #[arg(short, long, value_name = "FILE", value_hint = ValueHint::FilePath)]
    pub output: Option<PathBuf>,
}

#[derive(Args, Debug)]
pub struct InstallCompletionsArgs {
    /// Shell to install for (defaults to $SHELL)
    #[arg(long, value_enum)]
    pub shell: Option<CompletionShell>,

    /// Destination directory (defaults to the standard user completion directory)
    #[arg(long, value_name = "DIR", value_hint = ValueHint::DirPath)]
    pub dir: Option<PathBuf>,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, ValueEnum)]
pub enum AudioFormat {
    /// Ogg Opus, remuxed losslessly from YouTube's Opus stream
    Opus,
    /// AAC/M4A, selected when YouTube offers an AAC stream
    M4a,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, ValueEnum)]
pub enum LyricsProvider {
    /// Unison community lyrics, keyed by the exact YouTube video id
    Unison,
    /// LRCLIB synced or plain lyrics
    Lrclib,
    /// YouTube Music's supplied lyrics (unsynced)
    Ytmusic,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, ValueEnum)]
pub enum ReleaseType {
    Single,
    Album,
    Ep,
    Other,
}

impl ReleaseType {
    pub fn matches(self, value: &str) -> bool {
        match self {
            Self::Single => value.eq_ignore_ascii_case("single"),
            Self::Album => value.eq_ignore_ascii_case("album"),
            Self::Ep => value.eq_ignore_ascii_case("ep"),
            Self::Other => {
                !value.eq_ignore_ascii_case("single")
                    && !value.eq_ignore_ascii_case("album")
                    && !value.eq_ignore_ascii_case("ep")
            }
        }
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq, ValueEnum)]
pub enum CompletionShell {
    Bash,
    Zsh,
    Fish,
    Elvish,
    Powershell,
    Nushell,
}

impl CompletionShell {
    pub fn detect() -> Option<Self> {
        let shell = std::env::var_os("SHELL")?;
        let name = std::path::Path::new(&shell)
            .file_name()?
            .to_string_lossy()
            .to_ascii_lowercase();
        match name.strip_suffix(".exe").unwrap_or(&name) {
            "bash" => Some(Self::Bash),
            "zsh" => Some(Self::Zsh),
            "fish" => Some(Self::Fish),
            "elvish" => Some(Self::Elvish),
            "pwsh" | "powershell" => Some(Self::Powershell),
            "nu" | "nushell" => Some(Self::Nushell),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Bash => "bash",
            Self::Zsh => "zsh",
            Self::Fish => "fish",
            Self::Elvish => "elvish",
            Self::Powershell => "powershell",
            Self::Nushell => "nushell",
        }
    }
}

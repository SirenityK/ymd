mod cli;
mod completions;
mod download;
mod innertube;
mod lyrics;
mod lyrics_cmd;
mod media;
mod ytdlp;

use clap::Parser;

use crate::cli::{Cli, Command};

fn main() {
    let cli = Cli::parse();
    let result = match &cli.command {
        Command::Download(args) => download::Downloader::new(args)
            .and_then(|downloader| downloader.run().map(|_| ())),
        Command::Lyrics(args) => lyrics_cmd::run(args),
        Command::Completions(args) => completions::completions(args),
        Command::InstallCompletions(args) => completions::install_completions(args),
    };
    if let Err(error) = result {
        eprintln!("error: {error:#}");
        std::process::exit(1);
    }
}

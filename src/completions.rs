use std::fs::File;
use std::io::{BufWriter, Write};
use std::path::PathBuf;

use anyhow::{Context, Result};
use clap::CommandFactory;
use clap_complete::Shell;
use clap_complete_nushell::Nushell;

use crate::cli::{
    Cli, CompletionShell, CompletionsArgs, InstallCompletionsArgs,
};

pub fn completions(args: &CompletionsArgs) -> Result<()> {
    let mut command = Cli::command();
    if let Some(path) = &args.output {
        let file = File::create(path)
            .with_context(|| format!("could not create {}", path.display()))?;
        let mut writer = BufWriter::new(file);
        generate(args.shell, &mut command, &mut writer);
        writer.flush()?;
    } else {
        let stdout = std::io::stdout();
        let mut writer = stdout.lock();
        generate(args.shell, &mut command, &mut writer);
    }
    Ok(())
}

fn generate(shell: CompletionShell, command: &mut clap::Command, writer: &mut impl Write) {
    match shell {
        CompletionShell::Bash => clap_complete::generate(Shell::Bash, command, "ymd", writer),
        CompletionShell::Zsh => clap_complete::generate(Shell::Zsh, command, "ymd", writer),
        CompletionShell::Fish => clap_complete::generate(Shell::Fish, command, "ymd", writer),
        CompletionShell::Elvish => clap_complete::generate(Shell::Elvish, command, "ymd", writer),
        CompletionShell::Powershell => {
            clap_complete::generate(Shell::PowerShell, command, "ymd", writer)
        }
        CompletionShell::Nushell => clap_complete::generate(Nushell, command, "ymd", writer),
    }
}

pub fn install_completions(args: &InstallCompletionsArgs) -> Result<()> {
    let shell = args
        .shell
        .or_else(CompletionShell::detect)
        .ok_or_else(|| anyhow::anyhow!("could not detect the shell; pass --shell"))?;
    let (directory, filename) = if let Some(directory) = &args.dir {
        (directory.clone(), filename_for(shell))
    } else {
        default_destination(shell)?
    };
    std::fs::create_dir_all(&directory)
        .with_context(|| format!("could not create {}", directory.display()))?;
    let path = directory.join(filename);
    let mut command = Cli::command();
    let file = File::create(&path)
        .with_context(|| format!("could not create {}", path.display()))?;
    let mut writer = BufWriter::new(file);
    generate(shell, &mut command, &mut writer);
    writer.flush()?;
    println!("Installed {} completions in {}", shell.as_str(), path.display());
    match shell {
        CompletionShell::Zsh => {
            println!(
                "If {} is not in your zsh fpath, add it before compinit:",
                directory.display()
            );
            println!("  fpath=({} $fpath)", directory.display());
        }
        CompletionShell::Bash | CompletionShell::Fish => {
            println!("Start a new shell (or source the file) to use it.");
        }
        CompletionShell::Elvish | CompletionShell::Powershell | CompletionShell::Nushell => {
            println!("Source the generated file in your shell configuration.");
        }
    }
    Ok(())
}

fn filename_for(shell: CompletionShell) -> &'static str {
    match shell {
        CompletionShell::Bash => "ymd",
        CompletionShell::Zsh => "_ymd",
        CompletionShell::Fish => "ymd.fish",
        CompletionShell::Elvish => "ymd.elv",
        CompletionShell::Powershell => "ymd.ps1",
        CompletionShell::Nushell => "ymd.nu",
    }
}

fn default_destination(shell: CompletionShell) -> Result<(PathBuf, &'static str)> {
    let data = xdg_dir("XDG_DATA_HOME", ".local/share")?;
    let config = xdg_dir("XDG_CONFIG_HOME", ".config")?;
    let directory = match shell {
        CompletionShell::Zsh => data.join("zsh/site-functions"),
        CompletionShell::Bash => data.join("bash-completion/completions"),
        CompletionShell::Fish => config.join("fish/completions"),
        CompletionShell::Elvish => config.join("elvish/lib"),
        CompletionShell::Powershell => config.join("powershell/Completions"),
        CompletionShell::Nushell => config.join("nushell/completions"),
    };
    Ok((directory, filename_for(shell)))
}

fn xdg_dir(variable: &str, fallback: &str) -> Result<PathBuf> {
    if let Some(value) = std::env::var_os(variable).filter(|value| !value.is_empty()) {
        return Ok(PathBuf::from(value));
    }
    let home = std::env::var_os("HOME")
        .ok_or_else(|| anyhow::anyhow!("neither {variable} nor HOME is set"))?;
    Ok(PathBuf::from(home).join(fallback))
}

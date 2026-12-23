"""Static completion scripts: pressing Tab never starts Python.

shtab covers bash, zsh, fish and PowerShell. Elvish and nushell, which it does
not support, are generated here from the same argparse definition."""

import argparse
import os
from pathlib import Path

import shtab

from ymd import YmdError
from ymd.cli import SHELLS, build_parser

FILENAMES = {
    "bash": "ymd", "zsh": "_ymd", "fish": "ymd.fish", "elvish": "ymd.elv",
    "powershell": "ymd.ps1", "nushell": "ymd.nu",
}
PATH_METAVARS = {"FILE": shtab.FILE, "PATH": shtab.FILE, "DIR": shtab.DIRECTORY}


def generate(shell):
    parser = build_parser()
    if shell == "elvish":
        return _elvish(parser)
    if shell == "nushell":
        return _nushell(parser)
    for command in (parser, *_subcommands(parser).values()):
        for action in command._actions:
            if action.metavar in PATH_METAVARS:
                action.complete = PATH_METAVARS[action.metavar]
    return shtab.complete(parser, shell)


def write(args):
    script = generate(args.shell)
    if args.output:
        args.output.write_text(script, encoding="utf-8")
    else:
        print(script, end="" if script.endswith("\n") else "\n")


def install(args):
    shell = args.shell or detect_shell()
    if shell is None:
        raise YmdError("could not detect the shell; pass --shell")
    directory = args.dir or default_directory(shell)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / FILENAMES[shell]
    path.write_text(generate(shell), encoding="utf-8")
    print(f"Installed {shell} completions in {path}")
    if shell == "zsh":
        print(f"If {directory} is not in your zsh fpath, add it before compinit:")
        print(f"  fpath=({directory} $fpath)")
    elif shell in ("bash", "fish"):
        print("Start a new shell (or source the file) to use it.")
    else:
        print("Source the generated file in your shell configuration.")


def detect_shell():
    name = Path(os.environ.get("SHELL", "")).name.lower().removesuffix(".exe")
    name = {"pwsh": "powershell", "nu": "nushell"}.get(name, name)
    return name if name in SHELLS else None


def default_directory(shell):
    data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return {
        "zsh": data / "zsh/site-functions",
        "bash": data / "bash-completion/completions",
        "fish": config / "fish/completions",
        "elvish": config / "elvish/lib",
        "powershell": config / "powershell/Completions",
        "nushell": config / "nushell/completions",
    }[shell]


def _subparsers_action(parser):
    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))


def _subcommands(parser):
    return _subparsers_action(parser).choices


def _options(parser):
    return [action for action in parser._actions if action.option_strings]


def _positionals(parser):
    return [
        action for action in parser._actions
        if not action.option_strings and not isinstance(action, argparse._SubParsersAction)
    ]


# --- elvish ----------------------------------------------------------------


def _elvish(parser):
    def quote(text):
        return "'" + text.replace("'", "''") + "'"

    def block(indent, lines):
        return "\n".join(" " * indent + line for line in lines)

    commands = _subcommands(parser)
    names = [f"cand {name} {quote(sub.description)}" for name, sub in commands.items()]
    flags, values = [], []
    for name, sub in (("", parser), *commands.items()):
        lines = [
            f"cand {option} {quote(action.help)}"
            for action in _options(sub) for option in action.option_strings
        ]
        flags.append(f"        &{quote(name)}= {{\n{block(12, lines)}\n        }}")
        for action in _options(sub):
            if action.nargs == 0:
                continue
            if action.choices:
                body = f"put {' '.join(action.choices)}"
            elif action.metavar in PATH_METAVARS:
                body = "edit:complete-filename $words[-1]"
            else:
                body = "nop"
            values += [
                f"        &{quote(f'{name};{option}')}= {{ {body} }}"
                for option in action.option_strings
            ]
        for action in _positionals(sub):
            if action.choices:
                body = f"put {' '.join(action.choices)}"
            elif action.metavar in PATH_METAVARS:
                body = "edit:complete-filename $words[-1]"
            else:
                body = "nop"
            values.append(f"        &{quote(f'{name};')}= {{ {body} }}")
    return f"""\
use str

set edit:completion:arg-completer[ymd] = {{|@words|
    fn cand {{|text desc|
        edit:complex-candidate $text &display=$text'  '$desc
    }}
    var flags = [
{chr(10).join(flags)}
    ]
    var values = [
{chr(10).join(values)}
    ]
    var command = ''
    if (> (count $words) 2) {{
        set command = $words[1]
    }}
    var after-option = $command';'$words[-2]
    if (and (str:has-prefix $words[-2] '-') (has-key $values $after-option)) {{
        $values[$after-option]
    }} elif (str:has-prefix $words[-1] '-') {{
        if (has-key $flags $command) {{
            $flags[$command]
        }}
    }} elif (eq $command '') {{
{block(8, names)}
    }} elif (has-key $values $command';') {{
        $values[$command';']
    }}
}}
"""


# --- nushell ---------------------------------------------------------------


def _nushell(parser):
    types = {"FILE": "path", "PATH": "path", "DIR": "directory"}
    out = ["module completions {"]

    def extern(name, sub):
        signature = []

        def value_type(action):
            if not action.choices:
                return types.get(action.metavar, "string")
            completer = f"nu-complete {name} {action.dest}"
            choices = " ".join(f'"{choice}"' for choice in action.choices)
            out.append(f'\n  def "{completer}" [] {{\n    [ {choices} ]\n  }}')
            return f'string@"{completer}"'

        for action in _options(sub):
            short = next((o for o in action.option_strings if not o.startswith("--")), None)
            flag = next(o for o in action.option_strings if o.startswith("--"))
            flag += f"({short})" if short else ""
            flag += f": {value_type(action)}" if action.nargs != 0 else ""
            signature.append((flag, action.help))
        for action in _positionals(sub):
            rest = "..." if action.nargs in ("*", "+") else ""
            signature.append((f"{rest}{action.dest}: {value_type(action)}", action.help))
        out.append(f'\n  # {sub.description}\n  export extern "{name}" [')
        out.extend(f"    {item:<25} # {text}" for item, text in signature)
        out.append("  ]")

    extern("ymd", parser)
    for name, sub in _subcommands(parser).items():
        extern(f"ymd {name}", sub)
    out.append("}\n\nexport use completions *\n")
    return "\n".join(out)

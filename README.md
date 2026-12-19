# gitignore-tui

An interactive terminal workbench for inspecting, toggling, and editing `.gitignore` rules across an entire repository.

## Features

- File tree with live color coding — red = excluded, green = included
- Inspect exactly which rule (and which file/line) is causing a path to be ignored
- Toggle ignore status with `Space` — adds/removes rules automatically
- Conflict detection: highlights files that are both ignored and tracked in Git
- Built-in editor that auto-syncs to the `.gitignore` containing the matched rule
- Supports global excludes, `.git/info/exclude`, and hierarchical `.gitignore` files
- Undo stack for all rule changes
- Filter views: all / excluded only / included only / tracked+ignored conflicts
- Filename search, dotfile toggle, `git rm --cached` untrack action

## Requirements

Python 3.10+ and [uv](https://docs.astral.sh/uv/):

```
uv sync
uv run pytest
```

## Usage

```
uv run gitignore-tui [path]
```

`path` defaults to the current directory.

### Key Bindings

| Key | Action |
|-----|--------|
| `Space` | Toggle ignore on selected file/folder |
| `a` | Add pattern (opens preset + custom rule dialog) |
| `z` | Undo last change |
| `u` | Untrack from Git index (`git rm --cached`) |
| `e` | Toggle editor pane |
| `g` | Cycle through ignore files in editor |
| `f` | Cycle filter mode |
| `/` | Search filenames |
| `h` | Toggle dotfiles visibility |
| `r` | Rescan repository |
| `F2` | Switch focus between tree and editor |
| `Ctrl+S` | Save editor |
| `q` | Quit |

## Build Standalone Executable

Requires [PyInstaller](https://pyinstaller.org):

```
pip install pyinstaller
python -m PyInstaller --onefile --name gitignore-tui --console gitignore_tui.py
```

Output: `dist/gitignore-tui.exe` (Windows) or `dist/gitignore-tui` (Linux/macOS).

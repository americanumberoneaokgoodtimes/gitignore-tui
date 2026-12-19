#!/usr/bin/env python3
"""Interactive TUI workbench for inspecting, toggling, and editing .gitignore rules."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pathspec.patterns.gitignore.spec import GitIgnoreSpecPattern
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    OptionList,
    Select,
    Static,
    TextArea,
    Tree,
)
from textual.widgets.option_list import Option
from textual.widgets.tree import TreeNode

RuleSource = Literal["global", "info_exclude", "gitignore"]
FilterMode = Literal["all", "excluded", "included", "conflicts"]

FILTER_CYCLE: tuple[FilterMode, ...] = ("all", "excluded", "included", "conflicts")
FILTER_LABELS: dict[FilterMode, str] = {
    "all": "All",
    "excluded": "Excluded Only",
    "included": "Included Only",
    "conflicts": "Tracked & Ignored",
}
MAX_FILTER_SCAN = 5000


@dataclass(frozen=True)
class IgnoreRule:
    gitignore_path: Path
    base_dir: Path
    line_no: int
    raw_line: str
    pattern: GitIgnoreSpecPattern
    source: RuleSource


@dataclass(frozen=True)
class IgnoreStatus:
    ignored: bool
    matched_rule: IgnoreRule | None = None
    ignored_ancestor: Path | None = None
    tracked: bool = False

    @property
    def is_conflict(self) -> bool:
        return self.ignored and self.tracked


@dataclass(frozen=True)
class UndoEntry:
    path: Path
    existed: bool
    previous_content: str
    description: str


class GitIgnoreEngine:
    """Scans global, repo-exclude, and hierarchical .gitignore files and manages edits."""

    def __init__(self, display_root: Path) -> None:
        self.display_root = display_root.resolve()
        self.repo_root = self._detect_repo_root(self.display_root)
        self.is_git_repo = (self.repo_root / ".git").exists()
        self.global_ignore_path: Path | None = self._detect_global_ignore()
        self.info_exclude_path: Path | None = (
            self.repo_root / ".git" / "info" / "exclude"
            if (self.repo_root / ".git" / "info").is_dir()
            else None
        )

        self.global_rules: list[IgnoreRule] = []
        self.info_exclude_rules: list[IgnoreRule] = []
        self.rules_by_dir: dict[Path, list[IgnoreRule]] = {}
        self.tracked_files: set[Path] = set()
        self.tracked_dirs: set[Path] = set()
        self.undo_stack: list[UndoEntry] = []

        self.reload()

    @staticmethod
    def _run_git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[bytes] | None:
        try:
            return subprocess.run(
                ["git", *args],
                cwd=cwd,
                capture_output=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None

    def _detect_repo_root(self, start: Path) -> Path:
        proc = self._run_git(["rev-parse", "--show-toplevel"], start)
        if proc and proc.returncode == 0:
            raw = proc.stdout.decode("utf-8", errors="replace").strip()
            if raw:
                return Path(raw).resolve()
        # Fallback: walk upwards for a .git folder/file
        for candidate in (start, *start.parents):
            if (candidate / ".git").exists():
                return candidate
        return start

    def _detect_global_ignore(self) -> Path | None:
        proc = self._run_git(["config", "--get", "core.excludesFile"], self.repo_root)
        if proc and proc.returncode == 0:
            raw = proc.stdout.decode("utf-8", errors="replace").strip()
            if raw:
                path = Path(raw).expanduser()
                if not path.is_absolute():
                    path = (self.repo_root / path).resolve()
                if path.is_file():
                    return path

        xdg = os.environ.get("XDG_CONFIG_HOME")
        candidates = [
            Path(xdg) / "git" / "ignore" if xdg else Path.home() / ".config" / "git" / "ignore",
            Path.home() / ".gitignore_global",
        ]
        for path in candidates:
            if path.is_file():
                return path
        return None

    def reload(self) -> None:
        """Reload global excludes, .git/info/exclude, hierarchical .gitignore files, and Git index."""
        self.rules_by_dir.clear()
        self.global_rules = (
            self._parse_file(self.global_ignore_path, self.repo_root, "global")
            if self.global_ignore_path and self.global_ignore_path.is_file()
            else []
        )
        self.info_exclude_rules = (
            self._parse_file(self.info_exclude_path, self.repo_root, "info_exclude")
            if self.info_exclude_path and self.info_exclude_path.is_file()
            else []
        )

        # Load ancestor .gitignore files between repo_root and display_root
        if self.display_root != self.repo_root:
            try:
                rel_parts = self.display_root.relative_to(self.repo_root).parts
                curr = self.repo_root
                for part in rel_parts:
                    gi = curr / ".gitignore"
                    if gi.is_file():
                        self.rules_by_dir[curr] = self._parse_file(gi, curr, "gitignore")
                    curr = curr / part
            except ValueError:
                pass

        # Walk display_root for nested .gitignore files
        for dirpath, dirnames, _ in os.walk(self.display_root, topdown=True):
            current_dir = Path(dirpath)
            gi = current_dir / ".gitignore"
            if gi.is_file():
                self.rules_by_dir[current_dir] = self._parse_file(gi, current_dir, "gitignore")

            pruned: list[str] = []
            for name in dirnames:
                if name == ".git":
                    continue
                if not self._evaluate_direct(current_dir / name, is_dir=True).ignored:
                    pruned.append(name)
            dirnames[:] = pruned

        self._load_tracked_files()

    def _load_tracked_files(self) -> None:
        self.tracked_files.clear()
        self.tracked_dirs.clear()
        if not self.is_git_repo:
            return
        proc = self._run_git(["ls-files", "-z"], self.repo_root)
        if not proc or proc.returncode != 0:
            return
        for raw_entry in proc.stdout.split(b"\x00"):
            if not raw_entry:
                continue
            rel = raw_entry.decode("utf-8", errors="surrogateescape")
            full = self.repo_root / rel
            self.tracked_files.add(full)
            parent = full.parent
            while True:
                if parent in self.tracked_dirs:
                    break
                self.tracked_dirs.add(parent)
                if parent == self.repo_root or parent == parent.parent:
                    break
                parent = parent.parent

    @staticmethod
    def _parse_file(
        gitignore_path: Path, base_dir: Path, source: RuleSource
    ) -> list[IgnoreRule]:
        rules: list[IgnoreRule] = []
        try:
            lines = gitignore_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return rules

        for idx, raw_line in enumerate(lines, start=1):
            pattern = GitIgnoreSpecPattern(raw_line)
            if pattern.include is None:
                continue
            rules.append(
                IgnoreRule(
                    gitignore_path=gitignore_path,
                    base_dir=base_dir,
                    line_no=idx,
                    raw_line=raw_line,
                    pattern=pattern,
                    source=source,
                )
            )
        return rules

    def is_tracked(self, path: Path, is_dir: bool) -> bool:
        if not self.is_git_repo:
            return False
        return path in self.tracked_dirs if is_dir else path in self.tracked_files

    def evaluate(self, target: Path, is_dir: bool | None = None) -> IgnoreStatus:
        """Evaluate ignore status in Git precedence order, including ancestor short-circuiting."""
        if target == self.repo_root:
            return IgnoreStatus(ignored=False, tracked=self.is_tracked(target, True))

        if is_dir is None:
            is_dir = target.is_dir()

        tracked = self.is_tracked(target, is_dir)

        try:
            rel_parts = target.relative_to(self.repo_root).parts
        except ValueError:
            return IgnoreStatus(ignored=False, tracked=tracked)

        for i in range(1, len(rel_parts)):
            ancestor = self.repo_root.joinpath(*rel_parts[:i])
            anc_status = self._evaluate_direct(ancestor, is_dir=True)
            if anc_status.ignored:
                return IgnoreStatus(
                    ignored=True,
                    matched_rule=anc_status.matched_rule,
                    ignored_ancestor=ancestor,
                    tracked=tracked,
                )

        direct = self._evaluate_direct(target, is_dir=is_dir)
        return IgnoreStatus(
            ignored=direct.ignored,
            matched_rule=direct.matched_rule,
            ignored_ancestor=None,
            tracked=tracked,
        )

    def _evaluate_direct(self, target: Path, is_dir: bool) -> IgnoreStatus:
        """Apply rules from lowest to highest precedence: global -> info/exclude -> .gitignore chain."""
        ignored = False
        matched: IgnoreRule | None = None

        try:
            repo_rel_posix = target.relative_to(self.repo_root).as_posix()
        except ValueError:
            return IgnoreStatus(ignored=False)

        # 1. Global excludes & 2. .git/info/exclude (relative to repo root)
        for rule_group in (self.global_rules, self.info_exclude_rules):
            for rule in rule_group:
                if self._rule_matches(rule, repo_rel_posix, is_dir):
                    ignored = bool(rule.pattern.include)
                    matched = rule

        # 3. Hierarchical .gitignore files from repo_root down to target's parent
        rel_parts = target.relative_to(self.repo_root).parts
        dir_chain = [self.repo_root]
        for part in rel_parts[:-1]:
            dir_chain.append(dir_chain[-1] / part)

        for base_dir in dir_chain:
            rules = self.rules_by_dir.get(base_dir)
            if not rules:
                continue
            rel_posix = target.relative_to(base_dir).as_posix()
            for rule in rules:
                if self._rule_matches(rule, rel_posix, is_dir):
                    ignored = bool(rule.pattern.include)
                    matched = rule

        return IgnoreStatus(ignored=ignored, matched_rule=matched)

    @staticmethod
    def _rule_matches(rule: IgnoreRule, rel_posix: str, is_dir: bool) -> bool:
        if rule.pattern.match_file(rel_posix):
            return True
        if is_dir and rule.pattern.match_file(rel_posix + "/"):
            return True
        return False

    def all_ignore_files(self) -> list[tuple[Path, str, bool]]:
        """Return (path, display_label, read_only) for all navigable ignore files."""
        files: list[tuple[Path, str, bool]] = []
        seen: set[Path] = set()

        root_gi = self.display_root / ".gitignore"
        files.append((root_gi, self.fmt_path(root_gi), False))
        seen.add(root_gi)

        for base_dir in sorted(self.rules_by_dir.keys()):
            gi = base_dir / ".gitignore"
            if gi not in seen:
                files.append((gi, self.fmt_path(gi), False))
                seen.add(gi)

        if self.info_exclude_path is not None and self.info_exclude_path not in seen:
            files.append((self.info_exclude_path, ".git/info/exclude", False))
            seen.add(self.info_exclude_path)

        if self.global_ignore_path is not None and self.global_ignore_path not in seen:
            files.append((self.global_ignore_path, f"Global ({self.global_ignore_path.name})", True))

        return files

    def fmt_path(self, path: Path) -> str:
        if path == self.global_ignore_path:
            return f"[global] {path}"
        if path == self.info_exclude_path:
            return ".git/info/exclude"
        try:
            return path.relative_to(self.display_root).as_posix()
        except ValueError:
            try:
                return path.relative_to(self.repo_root).as_posix()
            except ValueError:
                return str(path)

    def _snapshot(self, path: Path, description: str) -> None:
        existed = path.exists()
        content = path.read_text(encoding="utf-8", errors="replace") if existed else ""
        self.undo_stack.append(UndoEntry(path, existed, content, description))
        if len(self.undo_stack) > 50:
            self.undo_stack.pop(0)

    def undo(self) -> tuple[bool, str, Path | None]:
        if not self.undo_stack:
            return False, "Nothing to undo.", None
        entry = self.undo_stack.pop()
        if entry.existed:
            entry.path.write_text(entry.previous_content, encoding="utf-8", newline="\n")
        elif entry.path.exists():
            entry.path.unlink()
        self.reload()
        return True, f"Undid: {entry.description}", entry.path

    @staticmethod
    def _is_exact_rule(raw_line: str, rel_posix: str, is_dir: bool, negated: bool) -> bool:
        line = raw_line.strip()
        if negated:
            if not line.startswith("!"):
                return False
            line = line[1:]
        elif line.startswith("!"):
            return False

        candidates = {f"/{rel_posix}", rel_posix}
        if is_dir:
            candidates.update({f"/{rel_posix}/", f"{rel_posix}/"})
        return line in candidates

    @staticmethod
    def _remove_line(path: Path, line_no: int) -> None:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        if 1 <= line_no <= len(lines):
            del lines[line_no - 1]
            path.write_text("".join(lines), encoding="utf-8", newline="\n")

    @staticmethod
    def _append_line(path: Path, entry: str) -> None:
        existing = ""
        if path.exists():
            existing = path.read_text(encoding="utf-8", errors="replace")
        prefix = "\n" if existing and not existing.endswith("\n") else ""
        path.write_text(f"{existing}{prefix}{entry}\n", encoding="utf-8", newline="\n")

    def add_pattern(self, target_gitignore: Path, pattern: str) -> tuple[bool, str]:
        cleaned = pattern.strip()
        if not cleaned:
            return False, "Pattern cannot be empty."
        desc = f"Add '{cleaned}' to {self.fmt_path(target_gitignore)}"
        self._snapshot(target_gitignore, desc)
        self._append_line(target_gitignore, cleaned)
        self.reload()
        return True, f"Added '{cleaned}' to {self.fmt_path(target_gitignore)}"

    def toggle(self, target: Path, is_dir: bool) -> tuple[bool, str, Path | None]:
        """Toggle target between Included and Excluded. Returns (changed, msg, modified_file)."""
        if target == self.display_root or target == self.repo_root:
            return False, "Cannot ignore the root directory itself.", None

        status = self.evaluate(target, is_dir=is_dir)
        suffix = "/" if is_dir else ""
        root_gi = self.display_root / ".gitignore"

        if status.ignored:
            if status.ignored_ancestor is not None:
                anc = self.fmt_path(status.ignored_ancestor) + "/"
                return (
                    False,
                    f"Parent '{anc}' is ignored — un-ignore the parent directory first.",
                    None,
                )

            rule = status.matched_rule
            assert rule is not None

            # Never mutate global excludes; override locally in display_root/.gitignore
            if rule.source in ("global", "info_exclude"):
                rel = target.relative_to(self.display_root).as_posix()
                neg_entry = f"!/{rel}{suffix}"
                desc = f"Override {rule.source} with '{neg_entry}'"
                self._snapshot(root_gi, desc)
                self._append_line(root_gi, neg_entry)
                self.reload()
                return True, f"Added '{neg_entry}' to {self.fmt_path(root_gi)}", root_gi

            gi_path = rule.gitignore_path
            rel_from_gi = target.relative_to(rule.base_dir).as_posix()

            if self._is_exact_rule(rule.raw_line, rel_from_gi, is_dir, negated=False):
                desc = f"Remove '{rule.raw_line.strip()}' from {self.fmt_path(gi_path)}"
                self._snapshot(gi_path, desc)
                self._remove_line(gi_path, rule.line_no)
                self.reload()
                if not self.evaluate(target, is_dir=is_dir).ignored:
                    return True, f"Removed '{rule.raw_line.strip()}' from {self.fmt_path(gi_path)}", gi_path
                # Still ignored by an earlier wildcard -> append negation in same file
                neg_entry = f"!/{rel_from_gi}{suffix}"
                self._append_line(gi_path, neg_entry)
                self.reload()
                return True, f"Added '{neg_entry}' to {self.fmt_path(gi_path)}", gi_path

            neg_entry = f"!/{rel_from_gi}{suffix}"
            desc = f"Add '{neg_entry}' to {self.fmt_path(gi_path)}"
            self._snapshot(gi_path, desc)
            self._append_line(gi_path, neg_entry)
            self.reload()
            return True, f"Added '{neg_entry}' to {self.fmt_path(gi_path)}", gi_path

        # Currently INCLUDED -> make IGNORED
        rule = status.matched_rule
        if rule is not None and rule.source == "gitignore":
            gi_path = rule.gitignore_path
            rel_from_gi = target.relative_to(rule.base_dir).as_posix()
            if self._is_exact_rule(rule.raw_line, rel_from_gi, is_dir, negated=True):
                desc = f"Remove '{rule.raw_line.strip()}' from {self.fmt_path(gi_path)}"
                self._snapshot(gi_path, desc)
                self._remove_line(gi_path, rule.line_no)
                self.reload()
                if self.evaluate(target, is_dir=is_dir).ignored:
                    return True, f"Removed '{rule.raw_line.strip()}' from {self.fmt_path(gi_path)}", gi_path

        rel_from_root = target.relative_to(self.display_root).as_posix()
        entry = f"/{rel_from_root}{suffix}"
        desc = f"Add '{entry}' to {self.fmt_path(root_gi)}"
        self._snapshot(root_gi, desc)
        self._append_line(root_gi, entry)
        self.reload()
        return True, f"Added '{entry}' to {self.fmt_path(root_gi)}", root_gi

    def untrack_path(self, target: Path, is_dir: bool) -> tuple[bool, str]:
        """Run `git rm --cached` on a tracked path so .gitignore takes effect."""
        if not self.is_git_repo:
            return False, "Not inside a Git repository."
        try:
            rel = target.relative_to(self.repo_root).as_posix()
        except ValueError:
            return False, "Path is outside the Git repository."

        cmd = ["rm", "-r", "--cached", "--", rel] if is_dir else ["rm", "--cached", "--", rel]
        proc = self._run_git(cmd, self.repo_root)
        if not proc:
            return False, "Failed to invoke git."
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            return False, err or "git rm --cached failed."

        self._load_tracked_files()
        return True, f"Untracked '{rel}' from Git index (kept on disk)."


class ConfirmModal(ModalScreen[bool]):
    """Simple confirmation dialog for potentially impactful actions."""

    CSS = """
    ConfirmModal {
        align: center middle;
    }
    #confirm-box {
        width: 64;
        height: auto;
        border: thick $warning;
        background: $surface;
        padding: 1 2;
    }
    #confirm-title {
        text-style: bold;
        margin-bottom: 1;
    }
    #confirm-body {
        margin-bottom: 1;
    }
    #confirm-buttons {
        height: 3;
        align: right middle;
    }
    #confirm-buttons Button {
        margin-left: 1;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, title: str, body: str, confirm_label: str = "Confirm") -> None:
        super().__init__()
        self._title = title
        self._body = body
        self._confirm_label = confirm_label

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box"):
            yield Label(self._title, id="confirm-title")
            yield Static(self._body, id="confirm-body")
            with Horizontal(id="confirm-buttons"):
                yield Button("Cancel", id="cancel")
                yield Button(self._confirm_label, variant="warning", id="ok")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "ok")

    def action_cancel(self) -> None:
        self.dismiss(False)


class PatternModal(ModalScreen[tuple[str, Path] | None]):
    """Modal for adding smart wildcard, basename, or custom rules to a chosen .gitignore."""

    CSS = """
    PatternModal {
        align: center middle;
    }
    #pattern-box {
        width: 72;
        height: auto;
        max-height: 28;
        border: thick $primary;
        background: $surface;
        padding: 1 2;
    }
    #pattern-title {
        text-style: bold;
        margin-bottom: 1;
    }
    #pattern-options {
        height: 8;
        margin-bottom: 1;
    }
    #custom-pattern {
        margin-bottom: 1;
    }
    #gi-select {
        margin-bottom: 1;
    }
    #pattern-buttons {
        height: 3;
        align: right middle;
    }
    #pattern-buttons Button {
        margin-left: 1;
    }
    """

    BINDINGS = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, engine: GitIgnoreEngine, target: Path, is_dir: bool) -> None:
        super().__init__()
        self.engine = engine
        self.target = target
        self.is_dir = is_dir
        self.status = engine.evaluate(target, is_dir=is_dir)

        root_gi = engine.display_root / ".gitignore"
        nearest_gi = (target if is_dir else target.parent) / ".gitignore"
        self.gi_choices: list[tuple[str, Path]] = [(f"Root: {engine.fmt_path(root_gi)}", root_gi)]
        if nearest_gi != root_gi:
            self.gi_choices.append((f"Local: {engine.fmt_path(nearest_gi)}", nearest_gi))
        if engine.info_exclude_path is not None:
            self.gi_choices.append(("Private: .git/info/exclude", engine.info_exclude_path))

        self.presets = self._build_presets()

    def _build_presets(self) -> list[tuple[str, str]]:
        rel = self.target.relative_to(self.engine.display_root).as_posix()
        name = self.target.name
        suffix = "/" if self.is_dir else ""
        presets: list[tuple[str, str]] = []

        if self.status.ignored:
            presets.append((f"!/{rel}{suffix}", f"Un-ignore exact path (!/{rel}{suffix})"))
        presets.append((f"/{rel}{suffix}", f"Ignore exact path (/{rel}{suffix})"))
        presets.append((f"{name}{suffix}", f"Ignore '{name}{suffix}' anywhere in tree"))
        if not self.is_dir and self.target.suffix:
            ext = f"*{self.target.suffix}"
            presets.append((ext, f"Ignore all '{self.target.suffix}' files ({ext})"))
            if self.status.ignored:
                presets.append((f"!{ext}", f"Un-ignore all '{self.target.suffix}' files (!{ext})"))
        return presets

    def compose(self) -> ComposeResult:
        rel = self.engine.fmt_path(self.target) + ("/" if self.is_dir else "")
        with Vertical(id="pattern-box"):
            yield Label(f"Add .gitignore Rule for: {rel}", id="pattern-title")
            yield Label("Preset patterns (Enter to apply, or edit below):")
            yield OptionList(
                *[Option(desc, id=pat) for pat, desc in self.presets],
                id="pattern-options",
            )
            yield Label("Custom pattern:")
            yield Input(value=self.presets[0][0], placeholder="e.g. *.log or /build/", id="custom-pattern")
            yield Label("Target ignore file:")
            yield Select(self.gi_choices, value=self.gi_choices[0][1], allow_blank=False, id="gi-select")
            with Horizontal(id="pattern-buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Add Rule", variant="primary", id="apply")

    def on_mount(self) -> None:
        self.query_one("#pattern-options", OptionList).focus()

    def _selected_gi(self) -> Path:
        sel = self.query_one("#gi-select", Select)
        val = sel.value
        return val if isinstance(val, Path) else self.gi_choices[0][1]

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option.id:
            self.query_one("#custom-pattern", Input).value = event.option.id

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        if event.option.id:
            self.dismiss((event.option.id, self._selected_gi()))

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.value.strip():
            self.dismiss((event.value.strip(), self._selected_gi()))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "apply":
            val = self.query_one("#custom-pattern", Input).value.strip()
            self.dismiss((val, self._selected_gi()) if val else None)
        else:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class GitIgnoreTree(Tree[Path]):
    """File tree widget with arrow-key navigation and Spacebar ignore toggling."""

    class ToggleIgnore(Message):
        def __init__(self, node: TreeNode[Path]) -> None:
            super().__init__()
            self.node = node

    BINDINGS = [
        Binding("up", "cursor_up", "Up", show=False),
        Binding("down", "cursor_down", "Down", show=False),
        Binding("left", "collapse_or_parent", "Collapse", show=False),
        Binding("right", "expand_or_child", "Expand", show=False),
        Binding("enter", "toggle_node", "Expand/Collapse", show=False),
        Binding("space", "toggle_ignore", "Toggle Ignore", show=True),
    ]

    def action_collapse_or_parent(self) -> None:
        node = self.cursor_node
        if node is None:
            return
        if node.allow_expand and node.is_expanded:
            node.collapse()
        elif node.parent is not None:
            self.select_node(node.parent)

    def action_expand_or_child(self) -> None:
        node = self.cursor_node
        if node is None:
            return
        if node.allow_expand:
            if not node.is_expanded:
                node.expand()
            elif node.children:
                self.select_node(node.children[0])

    def action_toggle_node(self) -> None:
        node = self.cursor_node
        if node is not None and node.allow_expand:
            node.toggle()

    def action_toggle_ignore(self) -> None:
        node = self.cursor_node
        if node is not None and node.data is not None:
            self.post_message(self.ToggleIgnore(node))


class GitIgnoreTUI(App[None]):
    """Comprehensive TUI for inspecting, toggling, and editing .gitignore files."""

    CSS = """
    Screen {
        layout: vertical;
    }
    #workspace {
        height: 1fr;
    }
    #tree-pane {
        width: 1fr;
        height: 1fr;
    }
    #search-bar {
        display: none;
        dock: top;
        margin: 0 1;
    }
    #search-bar.visible {
        display: block;
    }
    #tree {
        height: 1fr;
        padding: 0 1;
    }
    #editor-pane {
        width: 45%;
        height: 1fr;
        border-left: solid $primary;
    }
    #editor-pane.hidden {
        display: none;
    }
    #editor-header {
        height: 1;
        padding: 0 1;
        background: $boost;
        text-style: bold;
    }
    #editor {
        height: 1fr;
    }
    #editor-hint {
        height: 1;
        padding: 0 1;
        background: $surface;
        color: $text-muted;
    }
    #inspector {
        height: 5;
        border-top: solid $primary;
        padding: 0 1;
        background: $surface;
    }
    """

    BINDINGS = [
        Binding("a", "add_pattern", "Add Pattern"),
        Binding("z", "undo_toggle", "Undo"),
        Binding("u", "untrack_selected", "Untrack"),
        Binding("e", "toggle_editor", "Editor"),
        Binding("g", "cycle_ignore_file", "Next .gitignore"),
        Binding("f", "cycle_filter", "Filter"),
        Binding("/", "open_search", "Search"),
        Binding("h", "toggle_hidden", "Dotfiles"),
        Binding("r", "rescan", "Rescan"),
        Binding("f2", "switch_pane", "Switch Pane", priority=True),
        Binding("ctrl+s", "save_editor", "Save", priority=True),
        Binding("escape", "escape_focus", "Tree", show=False, priority=True),
        Binding("q", "request_quit", "Quit"),
    ]

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root.resolve()
        self.engine = GitIgnoreEngine(self.root)
        self.show_hidden = True
        self.filter_mode: FilterMode = "all"
        self.search_query = ""
        self.loaded_dirs: set[Path] = set()

        self.editor_visible = True
        self.active_ignore_path: Path = self.root / ".gitignore"
        self.editor_read_only = False
        self.editor_dirty = False
        self._loading_editor = False
        self._current_path: Path | None = self.root

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="workspace"):
            with Vertical(id="tree-pane"):
                yield Input(placeholder="Filter filenames... (Enter to apply, Esc to clear)", id="search-bar")
                yield GitIgnoreTree(
                    self._make_label(self.root, is_dir=True),
                    data=self.root,
                    id="tree",
                )
            with Vertical(id="editor-pane"):
                yield Static("", id="editor-header")
                yield TextArea("", show_line_numbers=True, id="editor")
                yield Static("Ctrl+S Save | F2 Switch Pane | g Cycle File | Esc Tree", id="editor-hint")
        yield Static("", id="inspector")
        yield Footer()

    def on_mount(self) -> None:
        self.title = "gitignore TUI"
        self._refresh_subtitle()
        tree = self.query_one("#tree", GitIgnoreTree)
        self._populate_dir_node(tree.root)
        tree.root.expand()
        tree.focus()
        self._load_editor_file(self.active_ignore_path)
        self._update_inspector(self.root)

    def _in_text_input(self) -> bool:
        return isinstance(self.focused, (TextArea, Input))

    def _refresh_subtitle(self) -> None:
        parts = [str(self.root)]
        if self.filter_mode != "all":
            parts.append(f"Filter: {FILTER_LABELS[self.filter_mode]}")
        if self.search_query:
            parts.append(f'Search: "{self.search_query}"')
        self.sub_title = "  |  ".join(parts)

    def _make_label(self, path: Path, is_dir: bool) -> Text:
        status = self.engine.evaluate(path, is_dir=is_dir)
        name = path.name + ("/" if is_dir else "")
        if status.ignored:
            style = "bold red" if is_dir else "red"
        else:
            style = "bold green" if is_dir else "green"

        label = Text(name, style=style)
        if status.is_conflict:
            label.append("  [tracked!]", style="bold yellow")
        if is_dir and path in self.engine.rules_by_dir:
            label.append("  (.gitignore)", style="dim cyan")
        return label

    def _iter_entries(self, directory: Path) -> list[tuple[Path, bool]]:
        entries: list[tuple[Path, bool]] = []
        try:
            with os.scandir(directory) as it:
                for entry in it:
                    if entry.name == ".git":
                        continue
                    if (
                        not self.show_hidden
                        and entry.name.startswith(".")
                        and entry.name != ".gitignore"
                    ):
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    entries.append((Path(entry.path), is_dir))
        except PermissionError:
            pass

        entries.sort(key=lambda item: (not item[1], item[0].name.lower()))
        return entries

    def _matches_filter(self, path: Path, is_dir: bool) -> bool:
        if self.search_query and self.search_query.lower() not in path.name.lower():
            return False
        if self.filter_mode == "all":
            return True
        status = self.engine.evaluate(path, is_dir=is_dir)
        if self.filter_mode == "excluded":
            return status.ignored
        if self.filter_mode == "included":
            return not status.ignored
        if self.filter_mode == "conflicts":
            return status.is_conflict
        return True

    def _populate_dir_node(self, node: TreeNode[Path]) -> None:
        if node.data is None or node.data in self.loaded_dirs:
            return
        self.loaded_dirs.add(node.data)
        for path, is_dir in self._iter_entries(node.data):
            label = self._make_label(path, is_dir=is_dir)
            if is_dir:
                node.add(label, data=path, expand=False)
            else:
                node.add_leaf(label, data=path)

    def _populate_filtered_tree(self, root_node: TreeNode[Path]) -> tuple[int, bool]:
        """Build an auto-expanded tree containing only paths matching filter_mode / search_query."""
        matches: list[tuple[Path, bool]] = []
        scanned = 0
        capped = False

        for dirpath, dirnames, filenames in os.walk(self.root, topdown=True):
            current = Path(dirpath)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d != ".git" and (self.show_hidden or not d.startswith("."))
            )
            filenames = sorted(
                f
                for f in filenames
                if self.show_hidden or not f.startswith(".") or f == ".gitignore"
            )

            next_dirs: list[str] = []
            for d in dirnames:
                scanned += 1
                if scanned > MAX_FILTER_SCAN:
                    capped = True
                    break
                p = current / d
                status = self.engine.evaluate(p, is_dir=True)
                if self._matches_filter(p, is_dir=True):
                    matches.append((p, True))
                # Don't descend into ignored dirs unless looking for conflicts or searching by name
                if not status.ignored or self.filter_mode == "conflicts" or bool(self.search_query):
                    if not (status.ignored and not status.tracked and self.filter_mode == "conflicts"):
                        next_dirs.append(d)
            dirnames[:] = next_dirs
            if capped:
                break

            for f in filenames:
                scanned += 1
                if scanned > MAX_FILTER_SCAN:
                    capped = True
                    break
                p = current / f
                if self._matches_filter(p, is_dir=False):
                    matches.append((p, False))
            if capped:
                break

        node_map: dict[Path, TreeNode[Path]] = {self.root: root_node}

        def ensure_dir(path: Path) -> TreeNode[Path]:
            if path in node_map:
                return node_map[path]
            parent_node = ensure_dir(path.parent)
            child = parent_node.add(self._make_label(path, is_dir=True), data=path, expand=True)
            node_map[path] = child
            self.loaded_dirs.add(path)
            return child

        for path, is_dir in matches:
            if is_dir:
                ensure_dir(path)
            else:
                parent_node = ensure_dir(path.parent)
                parent_node.add_leaf(self._make_label(path, is_dir=False), data=path)

        return len(matches), capped

    def _collect_expanded_dirs(self, node: TreeNode[Path], out: set[Path]) -> None:
        if node.data is not None and node.allow_expand and node.is_expanded:
            out.add(node.data)
        for child in node.children:
            self._collect_expanded_dirs(child, out)

    def _restore_expanded_dirs(self, node: TreeNode[Path], expanded: set[Path]) -> None:
        if node.data in expanded and node.allow_expand:
            self._populate_dir_node(node)
            node.expand()
            for child in node.children:
                self._restore_expanded_dirs(child, expanded)

    def _refresh_tree_labels(self, node: TreeNode[Path]) -> None:
        if node.data is not None:
            node.set_label(self._make_label(node.data, is_dir=node.allow_expand))
        for child in node.children:
            self._refresh_tree_labels(child)

    def _rebuild_tree(self, preserve_expanded: bool = True) -> None:
        tree = self.query_one("#tree", GitIgnoreTree)
        expanded: set[Path] = set()
        if preserve_expanded and self.filter_mode == "all" and not self.search_query:
            self._collect_expanded_dirs(tree.root, expanded)

        self.loaded_dirs.clear()
        tree.root.remove_children()
        tree.root.set_label(self._make_label(self.root, is_dir=True))

        if self.filter_mode == "all" and not self.search_query:
            self._populate_dir_node(tree.root)
            tree.root.expand()
            if expanded:
                self._restore_expanded_dirs(tree.root, expanded)
        else:
            count, capped = self._populate_filtered_tree(tree.root)
            tree.root.expand()
            suffix = " (scan cap reached)" if capped else ""
            self.notify(f"{count} matching item(s){suffix}", timeout=2)

        self._refresh_subtitle()

    def _ensure_root_gitignore_visible(self) -> None:
        root_gi = self.root / ".gitignore"
        if not root_gi.exists() or self.filter_mode != "all" or self.search_query:
            return
        tree = self.query_one("#tree", GitIgnoreTree)
        if any(child.data == root_gi for child in tree.root.children):
            return
        tree.root.add_leaf(self._make_label(root_gi, is_dir=False), data=root_gi)

    # --- Editor Side Pane ---

    def _update_editor_header(self) -> None:
        header = self.query_one("#editor-header", Static)
        label = self.engine.fmt_path(self.active_ignore_path)
        flags: list[str] = []
        if not self.active_ignore_path.exists():
            flags.append("new")
        if self.editor_read_only:
            flags.append("read-only")
        if self.editor_dirty:
            flags.append("modified*")
        suffix = f"  [{', '.join(flags)}]" if flags else ""
        header.update(f"File: {label}{suffix}")

    def _load_editor_file(self, path: Path, jump_line: int | None = None) -> None:
        self.active_ignore_path = path
        self.editor_read_only = path == self.engine.global_ignore_path
        content = (
            path.read_text(encoding="utf-8", errors="replace")
            if path.is_file()
            else ""
        )
        editor = self.query_one("#editor", TextArea)
        self._loading_editor = True
        try:
            editor.read_only = self.editor_read_only
            editor.load_text(content)
            self.editor_dirty = False
            if jump_line is not None and jump_line >= 1:
                try:
                    editor.move_cursor((jump_line - 1, 0))
                    editor.scroll_cursor_visible()
                except Exception:
                    pass
        finally:
            self._loading_editor = False
        self._update_editor_header()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if self._loading_editor:
            return
        if not self.editor_dirty:
            self.editor_dirty = True
            self._update_editor_header()

    # --- Inspector ---

    def _update_inspector(self, path: Path | None) -> None:
        self._current_path = path
        inspector = self.query_one("#inspector", Static)
        if path is None:
            inspector.update("")
            return

        is_dir = path.is_dir()
        status = self.engine.evaluate(path, is_dir=is_dir)
        rel = "." if path == self.root else self.engine.fmt_path(path)
        if is_dir and rel != ".":
            rel += "/"

        text = Text()
        text.append("Path: ", style="bold")
        text.append(rel)
        text.append("   Status: ", style="bold")
        if status.is_conflict:
            text.append("EXCLUDED BUT TRACKED IN GIT (press 'u' to untrack)", style="bold yellow")
        elif status.ignored:
            text.append("EXCLUDED (Ignored)", style="bold red")
        else:
            text.append("INCLUDED (Eligible for commit)", style="bold green")

        text.append("\nRule: ", style="bold")
        if status.ignored_ancestor is not None and status.matched_rule is not None:
            anc = self.engine.fmt_path(status.ignored_ancestor) + "/"
            src = self.engine.fmt_path(status.matched_rule.gitignore_path)
            text.append(
                f"Inherited from ignored parent '{anc}' "
                f"({src}:{status.matched_rule.line_no} -> {status.matched_rule.raw_line.strip()})",
                style="yellow",
            )
        elif status.matched_rule is not None:
            src = self.engine.fmt_path(status.matched_rule.gitignore_path)
            text.append(
                f"{src}:{status.matched_rule.line_no} -> {status.matched_rule.raw_line.strip()}",
                style="cyan",
            )
        else:
            text.append("No matching rule (included by default)", style="dim")

        gi_count = len(self.engine.rules_by_dir)
        extras: list[str] = [f"{gi_count} .gitignore file(s)"]
        if self.engine.info_exclude_rules:
            extras.append(".git/info/exclude active")
        if self.engine.global_rules:
            extras.append("global ignore active")
        if self.engine.undo_stack:
            extras.append(f"undo: {len(self.engine.undo_stack)}")
        text.append("\nInfo: ", style="bold")
        text.append(" | ".join(extras), style="dim")

        inspector.update(text)

        # Auto-sync editor view to the matched rule when editor is clean & not focused
        if (
            self.editor_visible
            and not self.editor_dirty
            and self.focused is not self.query_one("#editor", TextArea)
            and status.matched_rule is not None
        ):
            rule = status.matched_rule
            if rule.gitignore_path != self.active_ignore_path:
                self._load_editor_file(rule.gitignore_path, jump_line=rule.line_no)
            else:
                editor = self.query_one("#editor", TextArea)
                try:
                    editor.move_cursor((rule.line_no - 1, 0))
                    editor.scroll_cursor_visible()
                except Exception:
                    pass

    # --- Tree & Search Events ---

    def on_tree_node_expanded(self, event: Tree.NodeExpanded[Path]) -> None:
        if self.filter_mode == "all" and not self.search_query:
            self._populate_dir_node(event.node)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted[Path]) -> None:
        self._update_inspector(event.node.data)

    def on_git_ignore_tree_toggle_ignore(self, event: GitIgnoreTree.ToggleIgnore) -> None:
        node = event.node
        if node.data is None:
            return
        if self.editor_dirty:
            self.notify("Save (Ctrl+S) or discard editor changes before toggling.", severity="warning")
            return

        changed, message, modified_path = self.engine.toggle(node.data, is_dir=node.allow_expand)
        if changed:
            self._ensure_root_gitignore_visible()
            tree = self.query_one("#tree", GitIgnoreTree)
            if self.filter_mode == "all" and not self.search_query:
                self._refresh_tree_labels(tree.root)
            else:
                self._rebuild_tree(preserve_expanded=False)
            if modified_path is not None:
                self._load_editor_file(modified_path)
            self._update_inspector(node.data)
            self.notify(message, severity="information")
        else:
            self.notify(message, severity="warning")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search-bar":
            self.search_query = event.value.strip()
            self._rebuild_tree(preserve_expanded=False)
            self.query_one("#tree", GitIgnoreTree).focus()

    # --- Actions ---

    def action_add_pattern(self) -> None:
        if self._in_text_input():
            return
        if self.editor_dirty:
            self.notify("Save (Ctrl+S) editor changes first.", severity="warning")
            return
        tree = self.query_one("#tree", GitIgnoreTree)
        node = tree.cursor_node
        if node is None or node.data is None or node.data == self.root:
            self.notify("Select a file or subfolder to create a rule.", severity="warning")
            return

        def handle_result(result: tuple[str, Path] | None) -> None:
            if result is None:
                return
            pattern, target_gi = result
            ok, msg = self.engine.add_pattern(target_gi, pattern)
            if ok:
                self._ensure_root_gitignore_visible()
                if self.filter_mode == "all" and not self.search_query:
                    self._refresh_tree_labels(tree.root)
                else:
                    self._rebuild_tree(preserve_expanded=False)
                self._load_editor_file(target_gi)
                self._update_inspector(node.data)
                self.notify(msg, severity="information")
            else:
                self.notify(msg, severity="warning")

        self.push_screen(PatternModal(self.engine, node.data, node.allow_expand), handle_result)

    def action_undo_toggle(self) -> None:
        if self._in_text_input():
            return
        if self.editor_dirty:
            self.notify("Save or reload editor before undoing tree toggles.", severity="warning")
            return
        ok, msg, restored_path = self.engine.undo()
        if ok:
            self._rebuild_tree(preserve_expanded=True)
            if restored_path is not None:
                self._load_editor_file(restored_path)
            self._update_inspector(self._current_path)
            self.notify(msg, severity="information")
        else:
            self.notify(msg, severity="warning")

    def action_untrack_selected(self) -> None:
        if self._in_text_input():
            return
        tree = self.query_one("#tree", GitIgnoreTree)
        node = tree.cursor_node
        if node is None or node.data is None or node.data == self.root:
            return
        status = self.engine.evaluate(node.data, is_dir=node.allow_expand)
        if not status.tracked:
            self.notify("Selected path is not tracked in Git.", severity="warning")
            return

        rel = self.engine.fmt_path(node.data) + ("/" if node.allow_expand else "")
        modal = ConfirmModal(
            "Untrack from Git Index?",
            f"Run `git rm --cached` on '{rel}'?\n\nThe file stays on your disk, "
            "but Git will stop tracking it so .gitignore takes effect.",
            confirm_label="Untrack",
        )

        def on_confirm(confirmed: bool) -> None:
            if not confirmed or node.data is None:
                return
            ok, msg = self.engine.untrack_path(node.data, is_dir=node.allow_expand)
            if ok:
                self._refresh_tree_labels(tree.root)
                self._update_inspector(node.data)
                self.notify(msg, severity="information")
            else:
                self.notify(msg, severity="error")

        self.push_screen(modal, on_confirm)

    def action_toggle_editor(self) -> None:
        if self._in_text_input():
            return
        pane = self.query_one("#editor-pane")
        self.editor_visible = not self.editor_visible
        pane.set_class(not self.editor_visible, "hidden")
        if self.editor_visible:
            self._load_editor_file(self.active_ignore_path)

    def action_switch_pane(self) -> None:
        if not self.editor_visible:
            pane = self.query_one("#editor-pane")
            self.editor_visible = True
            pane.remove_class("hidden")
            self._load_editor_file(self.active_ignore_path)
        editor = self.query_one("#editor", TextArea)
        tree = self.query_one("#tree", GitIgnoreTree)
        if self.focused is editor:
            tree.focus()
        else:
            editor.focus()

    def action_save_editor(self) -> None:
        if self.editor_read_only:
            self.notify("Global ignore file is read-only here.", severity="warning")
            return
        editor = self.query_one("#editor", TextArea)
        text = editor.text
        if text and not text.endswith("\n"):
            text += "\n"
        self.engine._snapshot(
            self.active_ignore_path, f"Manual edit to {self.engine.fmt_path(self.active_ignore_path)}"
        )
        self.active_ignore_path.write_text(text, encoding="utf-8", newline="\n")
        self.editor_dirty = False
        self.engine.reload()
        self._ensure_root_gitignore_visible()
        self._rebuild_tree(preserve_expanded=True)
        self._update_editor_header()
        self._update_inspector(self._current_path)
        self.notify(f"Saved {self.engine.fmt_path(self.active_ignore_path)}", severity="information")

    def action_cycle_ignore_file(self) -> None:
        if self._in_text_input():
            return
        if self.editor_dirty:
            self.notify("Save (Ctrl+S) before switching ignore files.", severity="warning")
            return
        files: list[tuple[Path, str, bool]] = list(self.engine.all_ignore_files())

        # Append the currently selected tree file if it's a regular file not already listed
        selected = self._current_path
        if selected is not None and selected.is_file():
            existing_paths = {p for p, _, _ in files}
            if selected not in existing_paths:
                files.append((selected, f"Selected: {self.engine.fmt_path(selected)}", False))

        if not files:
            return
        paths = [p for p, _, _ in files]
        try:
            next_idx = (paths.index(self.active_ignore_path) + 1) % len(paths)
        except ValueError:
            next_idx = 0
        if not self.editor_visible:
            self.editor_visible = True
            self.query_one("#editor-pane").remove_class("hidden")
        self._load_editor_file(paths[next_idx])
        self.notify(f"Viewing: {files[next_idx][1]}", timeout=2)

    def action_cycle_filter(self) -> None:
        if self._in_text_input():
            return
        idx = (FILTER_CYCLE.index(self.filter_mode) + 1) % len(FILTER_CYCLE)
        self.filter_mode = FILTER_CYCLE[idx]
        self._rebuild_tree(preserve_expanded=True)

    def action_open_search(self) -> None:
        if self._in_text_input():
            return
        bar = self.query_one("#search-bar", Input)
        bar.add_class("visible")
        bar.focus()

    def action_escape_focus(self) -> None:
        bar = self.query_one("#search-bar", Input)
        tree = self.query_one("#tree", GitIgnoreTree)
        if self.focused is bar or self.search_query:
            bar.value = ""
            bar.remove_class("visible")
            if self.search_query:
                self.search_query = ""
                self._rebuild_tree(preserve_expanded=True)
            tree.focus()
            return
        if self.focused is not tree:
            tree.focus()

    def action_toggle_hidden(self) -> None:
        if self._in_text_input():
            return
        self.show_hidden = not self.show_hidden
        self._rebuild_tree(preserve_expanded=True)
        self.notify(f"Dotfiles {'shown' if self.show_hidden else 'hidden'}")

    def action_rescan(self) -> None:
        if self._in_text_input():
            return
        self.engine.reload()
        self._rebuild_tree(preserve_expanded=True)
        if not self.editor_dirty:
            self._load_editor_file(self.active_ignore_path)
        self._update_inspector(self._current_path)
        self.notify("Rescanned repository and ignore rules.", timeout=2)

    def action_request_quit(self) -> None:
        if self._in_text_input():
            return
        if not self.editor_dirty:
            self.exit()
            return

        modal = ConfirmModal(
            "Unsaved Editor Changes",
            f"You have unsaved edits in '{self.engine.fmt_path(self.active_ignore_path)}'.\n"
            "Quit without saving?",
            confirm_label="Quit Anyway",
        )
        self.push_screen(modal, lambda ok: self.exit() if ok else None)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Interactive TUI workbench for managing .gitignore files."
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=".",
        help="Target directory to inspect (defaults to Current Working Directory).",
    )
    args = parser.parse_args()

    target = Path(args.path).resolve()
    if not target.is_dir():
        print(f"Error: '{args.path}' is not a valid directory.", file=sys.stderr)
        sys.exit(1)

    GitIgnoreTUI(target).run()


if __name__ == "__main__":
    main()
"""Regression tests. Real `git check-ignore` is the reference for ignore semantics."""

import asyncio
import subprocess
from pathlib import Path

import pytest
from textual.widgets import Input, Select, TextArea

from gitignore_tui import GitIgnoreEngine, GitIgnoreTUI, PatternModal


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return home


def git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)


def make_repo(tmp_path, files=(), ignores=None):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for name in files:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n")
    for name, content in (ignores or {}).items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode() if isinstance(content, str) else content)
    return repo


def git_ignored(repo, path):
    return git(repo, "check-ignore", "-q", "--no-index", "--", path.relative_to(repo).as_posix()).returncode == 0


TREE = [
    "foo", "f.txt", "a/b/c/d.txt", "a/b/e.py", "a/f.log", "x/a/b/y.txt",
    "d/e/g.py", "d/e/h.txt", "build/out.o", "src/build/z", "src/foo/bar",
]

PATTERNS = [
    "foo", "foo/", "/foo", "a/*", "a/**", "a/**/", "**/b", "a/**/d.txt", "b/", "*/", "**/",
    "/*\n!/a/", "a/*\n!a/b/", "*\n!*/\n!*.py", "/*\n!/d/\n/d/*\n!/d/e/", "*.log", "build/",
    "**/build", "d/e", "e/*.py", "*/b/*", "a?b", "[ab]/", "src/**/bar", "**/foo/**", "a/b/**\n!a/b/e.py", "**/*", "/**/*",
]


@pytest.mark.parametrize("patterns", PATTERNS)
@pytest.mark.parametrize("location", [".gitignore", "d/.gitignore"])
def test_matches_git(tmp_path, patterns, location):
    repo = make_repo(tmp_path, TREE, {location: patterns + "\n"})
    engine = GitIgnoreEngine(repo)
    wrong = []
    for path in sorted(repo.rglob("*")):
        if ".git" in path.relative_to(repo).parts:
            continue
        expected = git_ignored(repo, path)
        if engine.evaluate(path).ignored != expected:
            wrong.append((path.relative_to(repo).as_posix(), expected))
    assert not wrong


def test_bom_in_gitignore(tmp_path):
    repo = make_repo(tmp_path, ["f.txt"], {".gitignore": b"\xef\xbb\xbff.txt\n"})
    assert GitIgnoreEngine(repo).evaluate(repo / "f.txt").ignored


def test_unconfigured_gitignore_global_is_not_applied(tmp_path, isolated_home):
    (isolated_home / ".gitignore_global").write_text("f.txt\n")
    repo = make_repo(tmp_path, ["f.txt"])
    assert not GitIgnoreEngine(repo).evaluate(repo / "f.txt").ignored


def test_info_exclude_in_linked_worktree(tmp_path):
    repo = make_repo(tmp_path, ["f.txt"])
    git(repo, "add", "f.txt")
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "i")
    git(repo, "worktree", "add", "-q", str(tmp_path / "wt"))
    (repo / ".git/info/exclude").write_text("secret\n")
    (tmp_path / "wt/secret").write_text("x")
    assert GitIgnoreEngine(tmp_path / "wt").evaluate(tmp_path / "wt/secret").ignored


@pytest.mark.parametrize("name", ["a[1].txt", "star*.txt", "q?.txt", "#hash", "!bang", "trail ", "back\\slash"])
def test_toggle_special_names(tmp_path, name):
    repo = make_repo(tmp_path, [name, "a1.txt", "starX.txt", "qq.txt"])
    engine = GitIgnoreEngine(repo)
    assert engine.toggle(repo / name, False)[0]
    assert git_ignored(repo, repo / name)
    for other in ("a1.txt", "starX.txt", "qq.txt"):
        assert not git_ignored(repo, repo / other)
    assert engine.toggle(repo / name, False)[0]
    assert not git_ignored(repo, repo / name)


@pytest.mark.parametrize(
    "ignores",
    [
        {"sub/.gitignore": "!*.log\n"},
        {".gitignore": "*.log\n", "sub/.gitignore": "!*.log\n"},
        {"sub/.gitignore": "*.log\n"},
    ],
)
def test_toggle_always_flips_git_status(tmp_path, ignores):
    repo = make_repo(tmp_path, ["sub/x.log"], ignores)
    engine = GitIgnoreEngine(repo)
    target = repo / "sub/x.log"
    before = git_ignored(repo, target)
    assert engine.toggle(target, False)[0]
    assert git_ignored(repo, target) is not before


def test_edits_preserve_other_bytes_and_undo_restores(tmp_path):
    original = b"# caf\xe9\r\nfoo\r\n"
    repo = make_repo(tmp_path, ["f.txt"], {".gitignore": original})
    engine = GitIgnoreEngine(repo)
    engine.toggle(repo / "f.txt", False)
    assert (repo / ".gitignore").read_bytes() == original + b"/f.txt\r\n"
    engine.undo()
    assert (repo / ".gitignore").read_bytes() == original


def test_untrack_treats_name_literally(tmp_path):
    repo = make_repo(tmp_path, ["a[1].txt", "a1.txt"])
    git(repo, "add", "-A")
    engine = GitIgnoreEngine(repo)
    assert engine.untrack_path(repo / "a[1].txt", False)[0]
    assert git(repo, "ls-files").stdout.split() == ["a1.txt"]


def run_app(repo, scenario):
    async def main():
        app = GitIgnoreTUI(repo)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            await scenario(app, pilot)

    asyncio.run(main())


async def select(app, pilot, path):
    tree = app.query_one("#tree")
    for _ in range(40):
        if tree.cursor_node and tree.cursor_node.data == path:
            return
        node = tree.cursor_node
        if node and node.allow_expand and not node.is_expanded and node.data in path.parents:
            node.expand()
        else:
            await pilot.press("down")
        await pilot.pause()
    raise AssertionError(f"{path} not found")


@pytest.mark.parametrize("key", ["escape", "a", "f2", "ctrl+s", "r", "e", "g"])
def test_keys_inside_modal_do_not_crash(tmp_path, key):
    repo = make_repo(tmp_path, ["f.txt"])

    async def scenario(app, pilot):
        await select(app, pilot, repo / "f.txt")
        await pilot.press("a")
        await pilot.press(key)
        await pilot.pause()
        assert isinstance(app.screen, PatternModal) is (key != "escape")

    run_app(repo, scenario)


def test_markup_characters_in_filename(tmp_path):
    repo = make_repo(tmp_path, [])
    (repo / "[").mkdir()
    (repo / "[" / "]").write_text("x")
    git(repo, "add", "-A")
    target = repo / "[" / "]"

    async def scenario(app, pilot):
        await select(app, pilot, target)
        await pilot.press("u")
        await pilot.pause()
        await pilot.press("escape")
        await pilot.press("a")
        await pilot.pause()

    run_app(repo, scenario)


def test_preset_is_relative_to_chosen_ignore_file(tmp_path):
    repo = make_repo(tmp_path, ["sub/f.txt"])

    async def scenario(app, pilot):
        await select(app, pilot, repo / "sub/f.txt")
        await pilot.press("a")
        await pilot.pause()
        app.screen.query_one("#gi-select", Select).value = repo / "sub/.gitignore"
        await pilot.pause()
        app.screen.query_one("#custom-pattern", Input).focus()
        await pilot.press("enter")
        await pilot.pause()
        assert git_ignored(repo, repo / "sub/f.txt")

    run_app(repo, scenario)


def test_binary_file_is_read_only_in_editor(tmp_path):
    repo = make_repo(tmp_path, [])
    (repo / "blob").write_bytes(b"\xff\xfe\x00\x01")

    async def scenario(app, pilot):
        app._load_editor_file(repo / "blob")
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert app.query_one("#editor", TextArea).read_only
        assert (repo / "blob").read_bytes() == b"\xff\xfe\x00\x01"

    run_app(repo, scenario)


def test_ctrl_q_does_not_discard_unsaved_edits(tmp_path):
    repo = make_repo(tmp_path, ["f.txt"])

    async def scenario(app, pilot):
        app.query_one("#editor", TextArea).focus()
        await pilot.press("z")
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert app.is_running and len(app.screen_stack) == 2

    run_app(repo, scenario)


@pytest.mark.parametrize("ignores", [{}, {".gitignore": "*.log\n"}])
def test_space_works_right_after_startup(tmp_path, ignores):
    repo = make_repo(tmp_path, ["f.txt"], ignores)

    async def scenario(app, pilot):
        assert not app.editor_dirty
        await select(app, pilot, repo / "f.txt")
        await pilot.press("space")
        await pilot.pause()
        assert git_ignored(repo, repo / "f.txt")
        assert not app.editor_dirty

    run_app(repo, scenario)


def test_unwritable_ignore_file_reports_instead_of_crashing(tmp_path):
    repo = make_repo(tmp_path, ["f.txt"])
    (repo / ".gitignore").mkdir()

    async def scenario(app, pilot):
        await select(app, pilot, repo / "f.txt")
        await pilot.press("space")
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert app.is_running

    run_app(repo, scenario)

import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "check_docs", Path(__file__).parents[1] / "scripts/check-docs.py"
)
docs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(docs)


def test_relative_links_use_the_guide_directory_and_tracked_paths(tmp_path):
    guide = tmp_path / "docs/guide.md"
    guide.parent.mkdir()
    guide.write_text(
        "[root](../README.md#top) [folder](../scripts/) [here](#title)\n"
        "[site](https://example.org) [local](<some%20page.md>)\n"
        "```sh\n[example](missing.md)\n```\n"
        "![untracked](private.png)\n",
        encoding="utf-8",
    )
    (guide.parent / "private.png").touch()
    public = {"docs/guide.md", "README.md", "docs/some page.md", "scripts/tool.py"}
    assert docs.check_links(tmp_path, "docs/guide.md", public) == [
        "docs/guide.md:6: relative link has no tracked target"
    ]


def test_coverage_detects_new_unindexed_files_and_empty_index(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(docs, "__file__", str(tmp_path / "scripts/check-docs.py"))
    files = [".env.example", "web/src/assets/zarya.ico", "deploy/new.service"]
    monkeypatch.setattr(
        docs.subprocess, "check_output", lambda *a, **kw: "\0".join(files).encode()
    )
    assert docs.main() == 1
    assert capsys.readouterr().out.startswith("deploy/new.service:")
    files.pop()
    assert docs.main() == 0
    files.clear()
    assert docs.main() == 1


def test_root_directory_and_inline_code_are_not_broken_links(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/a.md").write_text(
        "[root](../) `[example](missing.md)` ``[more](missing.md)``\n"
        "`sample` [real](missing.md)\n",
        encoding="utf-8",
    )
    assert docs.check_links(tmp_path, "docs/a.md", {"docs/a.md", "README.md"}) == [
        "docs/a.md:2: relative link has no tracked target"
    ]

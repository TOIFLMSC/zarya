"""Check relative file links in public guides and coverage of tracked files by CodeGraph."""

import posixpath
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit

from zarya.codegraph import source_paths

LINK = re.compile(r"\]\(\s*(?:<([^>]+)>|([^\s)]+))")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
INLINE_CODE = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
OUTSIDE_GRAPH = {
    ".env.example",
    "src/zarya/prompts.example.json",
    "web/src/assets/zarya-avatar-v1.png",
    "web/src/assets/zarya.ico",
}


def check_links(root: Path, path: str, public: set[str]) -> list[str]:
    errors = []
    fence = ""
    for line_no, line in enumerate((root / path).read_text(encoding="utf-8").splitlines(), 1):
        marker = FENCE.match(line)
        if marker and not fence:
            fence = marker[1]
            continue
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        for match in LINK.finditer(INLINE_CODE.sub("", line)):
            destination = match[1] or match[2]
            link = urlsplit(destination)
            if link.scheme or link.netloc or not link.path:
                continue
            target = posixpath.normpath(posixpath.join(posixpath.dirname(path), unquote(link.path)))
            if target == ".":
                continue
            if target not in public and not any(p.startswith(target + "/") for p in public):
                errors.append(f"{path}:{line_no}: relative link has no tracked target")
    return errors


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    output = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode("utf-8")
    public = set(output.split("\0")) - {""}
    if not public:
        print("Git index is empty")
        return 1
    guides = sorted(
        path
        for path in public
        if path == "README.md"
        or (path.startswith("docs/") and path.endswith(".md"))
        or (path.startswith("templates/") and path.endswith("/README.md"))
    )
    indexed = source_paths(root)
    errors = [
        error for path in guides if path in indexed for error in check_links(root, path, public)
    ]
    errors.extend(
        f"{path}: tracked file is missing from the CodeGraph policy"
        for path in sorted(public - OUTSIDE_GRAPH - indexed)
    )
    for error in errors:
        print(error)
    if errors:
        return 1
    print(f"Checked relative file links in {len(guides)} guides and CodeGraph policy coverage.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

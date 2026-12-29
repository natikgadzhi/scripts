#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# ///
"""
blog-to-obsidian: Copy respawn.io content into the Personal Obsidian vault.

The blog repo is the source of truth. The copy goes one way, and each run
overwrites the notes in the vault. Every note opens with a callout that links
to the blog overview note and to the live page.

    blog-to-obsidian.py [--dry-run]

A note that someone edited in the vault, or a note whose source is gone, moves
to the vault's .trash folder first. BLOG_CONTENT_DIR and BLOG_VAULT_DIR
override the default paths.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

CONTENT = Path(os.environ.get("BLOG_CONTENT_DIR", Path.home() / "src/natikgadzhi/respawn-io/src/content"))
VAULT = Path(os.environ.get("BLOG_VAULT_DIR", Path.home() / "Obsidian/Personal"))
SUBDIR = "Synced/respawn-io"
OVERVIEW = "respawn.io blog"
SITE = "https://respawn.io"
# What the last run wrote: a hash of each whole file, and one of its text without properties.
STATE = VAULT / ".obsidian" / "blog-to-obsidian.json"

FRONTMATTER = re.compile(r"\A---\n(.*?)\n---[ \t]*(?:\n|\Z)", re.S)
FENCE = re.compile(r"(^[ \t]*(?:```|~~~).*?^[ \t]*(?:```|~~~)[ \t]*$)", re.S | re.M)


def note_path(source: Path) -> Path:
    """Vault path, relative to SUBDIR, for a content file."""
    collection, stem = source.parts[0], source.stem
    # A bare date would capture [[2025-01-10]] links that mean the daily note.
    return Path(collection) / (f"Blog {stem}.md" if collection == "daily" else f"{stem}.md")


def live_url(source: Path) -> str:
    collection, stem = source.parts[0], source.stem
    return f"{SITE}/{stem}" if collection == "pages" else f"{SITE}/{collection}/{stem}"


def callout(source: Path, frontmatter: str) -> str:
    draft = re.search(r"^draft:\s*true\s*$", frontmatter, re.M)
    status = "Draft, not published yet." if draft else f"[Read it on respawn.io]({live_url(source)})."
    return (
        f"> [!info] From the blog: [[{OVERVIEW}]]\n"
        f"> {status} Edit `src/content/{source}` in the blog repo. The next sync overwrites edits made here.\n"
    )


def aside_to_callout(match: re.Match[str]) -> str:
    lines = [line.strip() for line in match.group(1).strip().splitlines()]
    return "\n\n" + "\n".join(["> [!note]", *(f"> {line}".rstrip() for line in lines)]) + "\n\n"


def mdx_to_markdown(text: str) -> str:
    """Turn the MDX this blog uses into Markdown that Obsidian renders."""
    images = dict(re.findall(r"""^import (\w+) from ["']\./([^"']+)["'];?[ \t]*$""", text, re.M))

    def image(match: re.Match[str]) -> str:
        alt = re.search(r'alt="([^"]*)"', match.group(0))
        path = images.get(match.group(1))
        return f"![{alt.group(1) if alt else ''}]({path.replace(' ', '%20')})" if path else match.group(0)

    text = re.sub(r"^import .*\n", "", text, flags=re.M)
    text = re.sub(r"\{/\*.*?\*/\}", "", text, flags=re.S)
    text = re.sub(r"<img\s+src=\{(\w+)\.src\}[^>]*/>", image, text)
    text = re.sub(r"<style\b.*?</style>", "", text, flags=re.S)
    text = re.sub(
        r"<a\s+href=\{(\w+)\.src\}[^>]*>(.*?)</a>",
        lambda m: f"[{m.group(2)}]({images[m.group(1)].replace(' ', '%20')})" if m.group(1) in images else m.group(0),
        text,
    )
    text = re.sub(r"[ \t]*<Aside[^>]*>(.*?)</Aside>[ \t]*", aside_to_callout, text, flags=re.S)
    text = re.sub(r"^[ \t]*</?WithAside[^>]*>[ \t]*\n?", "", text, flags=re.M)
    # Layout wrappers: keep the content, and drop the indent that Markdown would read as code.
    text = re.sub(
        r"^<div\b.*?^</div>[ \t]*$",
        lambda m: "\n".join(line.strip() for line in re.sub(r"</?(?:div|figure|p)\b[^>]*>", "\n", m.group(0)).splitlines()),
        text,
        flags=re.S | re.M,
    )
    return re.sub(r"\n{3,}", "\n\n", text)


def render(source: Path, raw: str) -> str:
    match = FRONTMATTER.match(raw)
    frontmatter, body = (match.group(1), raw[match.end():]) if match else ("", raw)
    # Odd parts are fenced code, which stays as written.
    parts = FENCE.split(body)
    # Site-relative links mean nothing in the vault. Point them at the live site.
    parts[::2] = [re.sub(r"\]\(/(?!/)", f"]({SITE}/", part) for part in parts[::2]]
    if source.suffix == ".mdx":
        imports = "".join(re.findall(r"^import .*\n", parts[0], re.M))
        parts = [p if i % 2 else mdx_to_markdown(p if i == 0 else imports + p) for i, p in enumerate(parts)]
    body = "".join(parts)
    properties = f"---\n{frontmatter}\n---\n" if frontmatter else ""
    return f"{properties}{callout(source, frontmatter)}\n{body.lstrip()}"


def collect() -> dict[str, bytes]:
    """Everything the vault folder should hold: relative path to content."""
    wanted: dict[str, bytes] = {}
    for collection in ("posts", "daily", "pages"):
        for path in sorted((CONTENT / collection).rglob("*")):
            source = path.relative_to(CONTENT)
            if not path.is_file() or path.name.startswith("."):
                continue
            if "_assets" in source.parts or path.suffix not in (".md", ".mdx"):
                wanted[str(source)] = path.read_bytes()
            else:
                target = str(note_path(source))
                if target in wanted:
                    sys.exit(f"Two sources map to {target}. Rename one of them.")
                wanted[target] = render(source, path.read_text(encoding="utf-8")).encode()
    return wanted


def digests(data: bytes) -> dict[str, str]:
    """Obsidian plugins rewrite properties on their own, so the text gets its own hash."""
    try:
        text = FRONTMATTER.sub("", data.decode("utf-8")).strip().encode()
    except UnicodeDecodeError:
        text = data
    return {"file": hashlib.sha256(data).hexdigest(), "text": hashlib.sha256(text).hexdigest()}


def trash(path: Path) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H%M%S")
    target = VAULT / ".trash" / f"{path.stem} (blog sync {stamp}){path.suffix}"
    target.parent.mkdir(exist_ok=True)
    shutil.move(path, target)


def main() -> None:
    parser = argparse.ArgumentParser(description="Copy respawn.io content into the Personal Obsidian vault.")
    parser.add_argument("--dry-run", action="store_true", help="show what would change, and write nothing")
    dry = parser.parse_args().dry_run

    if not (CONTENT / "posts").is_dir():
        sys.exit(f"No blog content at {CONTENT}")
    if not (VAULT / ".obsidian").is_dir():
        sys.exit(f"No Obsidian vault at {VAULT}")

    root = VAULT / SUBDIR
    wanted = collect()
    written: dict[str, dict[str, str]] = json.loads(STATE.read_text()) if STATE.exists() else {}
    counts = {"added": 0, "updated": 0, "removed": 0, "unchanged": 0}

    for name, data in wanted.items():
        path = root / name
        current = digests(path.read_bytes()) if path.exists() else None
        new, last = digests(data), written.get(name)
        if current and current["text"] == new["text"] and (current == new or last == new):
            counts["unchanged"] += 1
            continue
        counts["updated" if current else "added"] += 1
        edited = current is not None and current["text"] not in (new["text"], last and last["text"])
        if edited:
            print(f"edited in the vault, old copy goes to .trash: {name}")
        if not dry:
            if edited:
                trash(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    # Only remove what an earlier run wrote. Other files in the folder are not ours.
    for name in sorted(written.keys() - wanted.keys()):
        if (root / name).exists():
            counts["removed"] += 1
            print(f"gone from the blog, goes to .trash: {name}")
            if not dry:
                trash(root / name)

    if not dry:
        STATE.write_text(json.dumps({name: digests(data) for name, data in wanted.items()}, indent=1))
    print(("dry run: " if dry else "") + ", ".join(f"{n} {k}" for k, n in counts.items()))


if __name__ == "__main__":
    main()

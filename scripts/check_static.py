#!/usr/bin/env python3
"""Validate the demo-only GitHub Pages artifact without a web server."""
import argparse
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from build_static import ASSET_SUFFIXES, asset_version


ROOT = "https://example.github.io/Rewind/"
PUBLIC = {
    "index.html", "marketplace.js", "retail-fixture.js", "dropdowns.js",
    "classic/index.html", "classic/marketplace.js", "classic/retail-fixture.js", "classic/dropdowns.js",
    *("playground/" + name for name in (
        "mark.svg", "receipt.svg", "robot.svg", "wallet.svg", "styles.css",
        "rewind-engine.js", "check.js", "scenarios.js", "offline.js", "app.js",
        "worker.js", "refund.js", "rules.js",
    )),
}


def resolve(dest, page, link):
    url = urljoin(ROOT + page, link)
    if not url.startswith(ROOT):
        raise ValueError(f"{page} links outside /Rewind/: {link}")
    parts = urlsplit(url[len(ROOT):])
    target = parts.path
    if not target or target.endswith("/"):
        target += "index.html"
    if target not in PUBLIC:
        raise ValueError(f"Broken link in {page}: {link}")
    if target.endswith(ASSET_SUFFIXES) and parts.query != f"v={asset_version(dest / target)}":
        raise ValueError(f"Missing or stale asset version in {page}: {link}")
    return target


class Links(HTMLParser):
    def __init__(self, dest, page):
        super().__init__()
        self.dest = dest
        self.page = page
        self.targets = set()

    def handle_starttag(self, tag, attrs):
        for attr, link in attrs:
            if attr not in {"href", "src"} or not link:
                continue
            if tag == "a" and link.startswith("https://"):
                continue
            self.targets.add(resolve(self.dest, self.page, link))


def check(dest):
    if dest.is_symlink() or not dest.is_dir():
        raise ValueError(f"Expected a build directory: {dest}")
    files = set()
    for path in dest.rglob("*"):
        name = path.relative_to(dest).as_posix()
        if path.is_symlink():
            raise ValueError(f"Symlink in public build: {name}")
        if name in {"classic", "playground"} and path.is_dir():
            continue
        if name not in PUBLIC or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Unexpected or empty public file: {name}")
        files.add(name)
    if files != PUBLIC:
        raise ValueError(f"Missing public files: {sorted(PUBLIC - files)}")

    linked = {"index.html"}
    for page in ("index.html", "classic/index.html"):
        links = Links(dest, page)
        links.feed((dest / page).read_text())
        linked.update(links.targets)

    # Worker URLs resolve against the document, imports against the worker.
    offline = (dest / "playground/offline.js").read_text()
    worker = (dest / "playground/worker.js").read_text()
    for link in re.findall(r"""new Worker\(\s*["']([^"']+)["']""", offline):
        linked.add(resolve(dest, "index.html", link))
    for args in re.findall(r"importScripts\(([^)]*)\)", worker):
        for link in re.findall(r"""["']([^"']+)["']""", args):
            linked.add(resolve(dest, "playground/worker.js", link))
    if linked != PUBLIC:
        raise ValueError(f"Unreferenced public files: {sorted(PUBLIC - linked)}")
    print(f"Verified {len(files)} public demo files and their links under /Rewind/")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        check(args.destination)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

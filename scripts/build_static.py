#!/usr/bin/env python3
"""Package the standalone worker-based demonstration. No runtime server or build dependencies."""
import argparse
import re
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from package_sdk import ROOT, main as package_sdk


ASSET_SUFFIXES = (".css", ".js", ".svg", ".zip")


def asset_version(path):
    return sha256(path.read_bytes()).hexdigest()[:16]


def versioned_asset(directory, link):
    return f"{link}?v={asset_version(directory / link)}"


def version_html_assets(directory, html):
    def version_link(match):
        link = match[2]
        if link.endswith(ASSET_SUFFIXES) and ":" not in link and not link.startswith(("/", "#")):
            link = versioned_asset(directory, link)
        return f'{match[1]}{link}"'

    return re.sub(r'(\b(?:href|src)=")([^"]+)"', version_link, html)


def build(dest, *, demo_only=False):
    # Keep the public build separate from any earlier build that includes the kit.
    if demo_only and dest.exists() and any(dest.iterdir()):
        raise ValueError("Choose an empty directory for a demo-only build")
    ui = dest / "playground"
    classic = dest / "classic"
    for directory in (ui, classic):
        directory.mkdir(parents=True, exist_ok=True)
    for path in ("app.js", "offline.js", "worker.js", "mark.svg", "receipt.svg", "wallet.svg",
                 "robot.svg", "styles.css"):
        copyfile(ROOT / "playground" / path, ui / path)
    if not demo_only:
        package_sdk()
        copyfile(ROOT / "playground/rewind-sdk.zip", ui / "rewind-sdk.zip")
    for path in ("rules.js", "scenarios.js", "check.js", "refund.js"):
        copyfile(ROOT / "crashtest" / path, ui / path)
    for path in ("marketplace.js", "retail-fixture.js", "dropdowns.js"):
        copyfile(ROOT / path, dest / path)
        copyfile(ROOT / path, classic / path)
    source = (ROOT / "index.html").read_text()
    engine = re.search(r"/\* REWIND_ENGINE_START \*/(.*?)/\* REWIND_ENGINE_END \*/", source, re.S)
    if not engine:
        raise ValueError("Missing Rewind simulation engine")
    (ui / "rewind-engine.js").write_text(engine.group(1))
    # Version dependencies before the scripts that reference them. A worker
    # change then also invalidates the cached script that launches it.
    worker = ui / "worker.js"
    worker.write_text(re.sub(
        r'"(\./[^"]+\.js)"',
        lambda match: f'"{versioned_asset(ui, match[1])}"',
        worker.read_text(),
    ))
    offline = ui / "offline.js"
    worker_link = "./playground/worker.js"
    offline.write_text(offline.read_text().replace(
        f'new Worker("{worker_link}")',
        f'new Worker("{versioned_asset(dest, worker_link)}")',
    ))
    (classic / "index.html").write_text(version_html_assets(classic, source))
    html = (ROOT / "playground/index.html").read_text()
    if demo_only:
        html = re.sub(r"<!-- kit-only -->.*?<!-- end-kit -->", "", html, flags=re.S)
        if "rewind-sdk.zip" in html or "<!-- kit-only -->" in html:
            raise ValueError("SDK content remains in the demo-only build")
    marker = "<!-- browser-runtime -->"
    if html.count(marker) != 1:
        raise ValueError("Missing browser runtime hook")
    scripts = "\n".join(f'<script src="/playground/{name}.js" defer></script>'
                        for name in ("check", "scenarios", "offline"))
    # Keep assets relative so the standalone demo also works in a subdirectory.
    html = re.sub(r'(\b(?:href|src)=")/(?!/)', r'\1./', html.replace(marker, scripts))
    (dest / "index.html").write_text(version_html_assets(dest, html))
    print(f"Static playground ready at {dest}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, default=ROOT / "dist", nargs="?")
    parser.add_argument("--demo-only", action="store_true",
                        help="Exclude the SDK download and local setup steps from the public site")
    args = parser.parse_args()
    destination = args.destination.resolve()
    if destination == ROOT or ROOT.is_relative_to(destination):
        parser.error("Choose a separate build directory")
    build(destination, demo_only=args.demo_only)

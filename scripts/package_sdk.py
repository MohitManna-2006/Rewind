#!/usr/bin/env python3
"""Build the downloadable Rewind test kit from an explicit file list."""

from pathlib import Path
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "playground" / "rewind-sdk.zip"
FILES = (
    "action.yml",
    "crashtest/agent.js",
    "crashtest/brains.js",
    "crashtest/check.js",
    "crashtest/cli.js",
    "crashtest/harness.js",
    "crashtest/refund.js",
    "crashtest/rules.js",
    "crashtest/scenarios.js",
    "crashtest/suite.js",
    "sdk/README.md",
    "sdk/examples/refund_agent.py",
    "sdk/pyproject.toml",
    "sdk/src/rewind_sdk/__init__.py",
    "sdk/tests/test_refund_sdk.py",
)


def main():
    # Never walk the checkout. It can contain local venvs, reports or credentials.
    members = {name: name for name in FILES}
    members["README.md"] = "sdk/kit.md"
    members["docs/rewind.yml"] = ".github/workflows/rewind.yml"
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=OUTPUT.parent) as tmp:
        target = Path(tmp) / OUTPUT.name
        with ZipFile(target, "w") as archive:
            for name, source in members.items():
                path = ROOT / source
                if path.resolve(strict=True) != path or not path.is_file():
                    raise ValueError(f"Expected a regular source file at {source}")
                data = path.read_bytes()
                if name == "sdk/README.md":
                    data = data.replace(b"../.github/workflows/rewind.yml", b"../docs/rewind.yml")
                # A fixed timestamp keeps identical builds reproducible.
                entry = ZipInfo(name)
                entry.external_attr = 0o100644 << 16
                archive.writestr(entry, data, compress_type=ZIP_DEFLATED)
        target.replace(OUTPUT)
    print(f"Wrote {OUTPUT.relative_to(ROOT)} with {len(members)} files")


if __name__ == "__main__":
    main()

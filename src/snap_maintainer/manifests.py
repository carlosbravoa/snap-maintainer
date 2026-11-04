"""What a published revision contains: its build manifest, file list and build time.

snapcraft embeds a manifest (``snap/manifest.yaml``) only when the build ran with
SNAPCRAFT_BUILD_INFO=1 (Launchpad and snapcore/action-build do this by default).
When present, its ``primed-stage-packages`` gives the exact version of every staged
deb, which makes the security check exact.

With or without a manifest, the snap's file list says which packages are really in
it, and the squashfs creation time says when it was built. Both are kept, so that a
notice only counts when the package's files are in the snap, and so that the date
bound of an inferred check is the build, not the later upload.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

import yaml

from snap_maintainer.cache import cache_dir, cached_json, fetch

# A revision's contents never change, so what we learn about it can be cached forever.
FOREVER = 100 * 365 * 24 * 3600

# the snap's own metadata, never part of a staged package
_OWN_DIRS = ("meta/", "snap/")


class ManifestUnavailable(RuntimeError):
    pass


def parse_staged(manifest: dict) -> dict[str, str]:
    """{binary package: version} from a manifest's primed-stage-packages."""
    out = {}
    for item in manifest.get("primed-stage-packages") or []:
        name, sep, version = str(item).partition("=")
        if sep:
            out[name.split(":")[0]] = version
    return out


def parse_listing(text: str) -> list[str]:
    """Files and symlinks (not directories) from ``unsquashfs -ll`` output, relative
    to the snap root, leaving out the snap's own metadata."""
    out = []
    for line in text.splitlines():
        if not line or line[0] == "d" or "squashfs-root/" not in line:
            continue
        path = line.split("squashfs-root/", 1)[1]
        if line[0] == "l":
            path = path.split(" -> ", 1)[0]
        if path and not path.startswith(_OWN_DIRS):
            out.append(path)
    return out


def parse_creation_time(text: str) -> str | None:
    """UTC ISO timestamp from ``unsquashfs -s`` output (which prints local time)."""
    m = re.search(r"Creation or last append time\s+(.+)", text)
    if not m:
        return None
    try:
        local = datetime.strptime(m.group(1).strip(), "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None
    return local.astimezone().isoformat(timespec="seconds")


def _run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"})


def _extract_manifest(snap_file: Path, workdir: Path) -> dict | None:
    dest = workdir / "root"
    proc = _run(["unsquashfs", "-q", "-n", "-d", str(dest), str(snap_file), "snap/manifest.yaml"])
    path = dest / "snap" / "manifest.yaml"
    if not path.exists():
        if proc.returncode not in (0, 1):  # 1 just means some requested paths didn't exist
            raise ManifestUnavailable(f"unsquashfs failed: {proc.stderr.strip()[:200]}")
        return None
    return yaml.safe_load(path.read_text()) or {}


def _inspect_file(snap_file: Path, workdir: Path) -> dict:
    listing = _run(["unsquashfs", "-ll", str(snap_file)])
    if listing.returncode != 0:
        raise ManifestUnavailable(f"unsquashfs failed: {listing.stderr.strip()[:200]}")
    stats = _run(["unsquashfs", "-s", str(snap_file)])
    manifest = _extract_manifest(snap_file, workdir)
    facts = {
        "files": parse_listing(listing.stdout),
        "built_at": parse_creation_time(stats.stdout),
        "has_manifest": manifest is not None,
    }
    if manifest is not None:
        facts.update({
            "snapcraft_version": manifest.get("snapcraft-version"),
            "manifest_built_at": manifest.get("snapcraft-started-at"),
            "packages": parse_staged(manifest),
        })
    return facts


def inspect(name: str, revision: int, download_url: str | None) -> dict:
    """What a published revision contains:

    ``files``: every file and symlink in it; ``built_at``: when it was built;
    ``has_manifest``, and with a manifest ``packages``: {binary package: version}.

    Raises ManifestUnavailable when the snap can't be fetched or read (nothing is cached then).
    """
    def build() -> dict:
        if not download_url:
            raise ManifestUnavailable("no public download (private snap?)")
        if not shutil.which("unsquashfs"):
            raise ManifestUnavailable("unsquashfs not installed (squashfs-tools)")
        with tempfile.TemporaryDirectory(dir=cache_dir()) as tmp:
            snap_file = Path(tmp) / f"{name}_{revision}.snap"
            try:
                snap_file.write_bytes(fetch(download_url, timeout=600))
            except Exception as e:
                raise ManifestUnavailable(f"download failed: {e}") from e
            return _inspect_file(snap_file, Path(tmp))

    safe = re.sub(r"[^\w.-]", "_", name)
    key = f"snap-{safe}-{revision}"
    old = cache_dir() / f"manifest-{safe}-{revision}.json"  # versions up to 0.1.4
    if old.exists():
        old.unlink()
    facts = cached_json(key, build, ttl=FOREVER)
    if "files" not in facts:  # cached by an older version: look again
        facts = cached_json(key, build, ttl=FOREVER, refresh=True)
    return facts

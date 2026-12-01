"""Repack an upstream transcribe.cpp native pack as a Mynah release asset (CI).

Parakeet runs on transcribe.cpp (MIT, handy-computer/transcribe.cpp). Upstream ships its native
runtime as a ``.tar.gz``; the component manager installs ``.zip`` packs. This script downloads
the pinned upstream archive, checks its sha256, and writes a flat zip (the transcribe library at
the root, with the ggml backends, ``contract.json`` and the ``licenses/`` folder):

    windows  transcribe-native-0.5.2-windows-x86_64-cpu-vulkan.tar.gz -> transcribecpp-vulkan-x64.zip
    macos    transcribe-native-0.5.2-macos-arm64-metal.tar.gz         -> transcribecpp-metal-arm64.zip

CI bundles the pack in the app (``scripts/stage_engines.py``) and also publishes it as a release
asset; the app downloads it into ``engines/transcribecpp-<pack>`` only when the bundled copy is
missing. Standalone — no third-party deps.

Usage (CI):
    python scripts/pack_transcribecpp.py --target windows --out dist/transcribecpp-vulkan-x64.zip
    python scripts/pack_transcribecpp.py --target macos --out dist/transcribecpp-metal-arm64.zip
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

VERSION = "0.5.2"
BASE = f"https://github.com/handy-computer/transcribe.cpp/releases/download/v{VERSION}"
# target -> (upstream asset, its sha256, the library that marks the pack root)
PACKS = {
    "windows": (f"transcribe-native-{VERSION}-windows-x86_64-cpu-vulkan.tar.gz",
                "1a6e671b2cbf12020772583b14aad0ee0b23b8264cd5fec376fee1112eb028ae",
                "transcribe.dll"),
    "macos": (f"transcribe-native-{VERSION}-macos-arm64-metal.tar.gz",
              "e61421afccf8fb3d93154e6c84b518b485fb45a06e33038628555d96f8e720f7",
              "libtranscribe.dylib"),
}
# zip can't store dates before 1980 (the upstream files are dated 1970): use one fixed date.
_ZIP_DATE = (1980, 1, 1, 0, 0, 0)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _fetch(asset: str, dest: Path) -> None:
    req = urllib.request.Request(f"{BASE}/{asset}", headers={"User-Agent": "mynah-pack"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:  # noqa: S310
        while chunk := r.read(1 << 20):
            f.write(chunk)


def build_zip(tar_path: Path, expected_sha: str, marker: str, out_zip: Path) -> None:
    actual = _sha256(tar_path)
    if actual != expected_sha:
        sys.exit(f"ERROR: sha256 mismatch for {tar_path.name}: {actual} != {expected_sha}")
    with tarfile.open(tar_path, "r:gz") as tf:
        members = [m for m in tf.getmembers() if m.isfile()]
        roots = [m.name[: -len(marker)] for m in members
                 if m.name == marker or m.name.endswith("/" + marker)]
        if len(roots) != 1:
            sys.exit(f"ERROR: expected one {marker} in {tar_path.name}, found {len(roots)}")
        root = roots[0]
        out_zip.parent.mkdir(parents=True, exist_ok=True)
        total = 0
        with zipfile.ZipFile(out_zip, "w", zipfile.ZIP_DEFLATED) as zf:
            for m in sorted(members, key=lambda m: m.name):
                if not m.name.startswith(root):
                    continue
                rel = m.name[len(root):]
                if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                    sys.exit(f"ERROR: unsafe path in archive: {m.name}")
                info = zipfile.ZipInfo(rel, _ZIP_DATE)
                info.external_attr = (m.mode & 0o777 | 0o100000) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(info, tf.extractfile(m).read())
                total += m.size
    if not (out_zip.stat().st_size and total):
        sys.exit("ERROR: empty pack")
    print(f"packed {tar_path.name} ({total/1e6:.1f} MB) -> {out_zip}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--target", choices=sorted(PACKS), required=True)
    ap.add_argument("--out", type=Path, required=True, help="output zip path")
    ap.add_argument("--tar", type=Path, default=None,
                    help="a local copy of the upstream .tar.gz (skips the download)")
    args = ap.parse_args(argv)
    asset, sha, marker = PACKS[args.target]
    if args.tar is not None:
        build_zip(args.tar, sha, marker, args.out)
        return 0
    with tempfile.TemporaryDirectory() as td:
        tar_path = Path(td) / asset
        print(f"downloading {asset}...")
        _fetch(asset, tar_path)
        build_zip(tar_path, sha, marker, args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

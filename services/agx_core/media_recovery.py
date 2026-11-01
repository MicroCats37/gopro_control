"""Recovery del catálogo de media: registra MP4 existentes no catalogados.

Uso interno (no expuesto al frontend):

    python -m services.agx_core.media_recovery
    python -m services.agx_core.media_recovery --root /home/jetson/gopro_media

Nunca borra ni mueve archivos.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from services.agx_core.media_catalog import MediaCatalog
from services.agx_core.media_storage import (
    CAMERA_ID_PATTERN,
    FILENAME_PATTERN,
    catalog_path,
    iter_media_files,
    media_root,
    probe_media,
    sha256_file,
)


def recover_media(
    root: str | Path | None = None,
    catalog: MediaCatalog | None = None,
) -> dict[str, Any]:
    base = Path(root).expanduser().resolve() if root else media_root().resolve()
    target = catalog or MediaCatalog(catalog_path())

    stats: dict[str, Any] = {
        "root": str(base),
        "catalog": str(target.path),
        "scanned": 0,
        "registered": 0,
        "already_catalogued": 0,
        "duplicate_sha": 0,
        "invalid": 0,
        "errors": [],
    }

    if not base.is_dir():
        stats["errors"].append(f"la raíz de media no existe: {base}")
        return stats

    for path in iter_media_files(base):
        stats["scanned"] += 1
        try:
            relative_path = path.relative_to(base).as_posix()
        except ValueError:
            stats["invalid"] += 1
            continue

        parts = Path(relative_path).parts
        camera_id = parts[0] if parts else ""
        filename = path.name

        if not CAMERA_ID_PATTERN.fullmatch(camera_id) or not FILENAME_PATTERN.fullmatch(
            filename
        ):
            stats["invalid"] += 1
            continue

        if target.has_relative_path(relative_path):
            stats["already_catalogued"] += 1
            continue

        try:
            digest = sha256_file(path)
            metadata = probe_media(path)
            outcome = target.upsert_video(
                camera_id=camera_id,
                filename=filename,
                relative_path=relative_path,
                size_bytes=path.stat().st_size,
                sha256=digest,
                metadata=metadata,
            )
        except Exception as exc:
            stats["errors"].append(
                {
                    "path": relative_path,
                    "error": type(exc).__name__,
                    "message": str(exc),
                }
            )
            continue

        if outcome["duplicate_sha"]:
            stats["duplicate_sha"] += 1
        elif outcome["created"]:
            stats["registered"] += 1
        else:
            stats["already_catalogued"] += 1

    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None)
    parser.add_argument("--catalog", default=None)
    args = parser.parse_args(argv)

    catalog = MediaCatalog(args.catalog) if args.catalog else None
    result = recover_media(args.root, catalog)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if not result["errors"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

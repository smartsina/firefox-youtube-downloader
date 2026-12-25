"""Package the `extension/` directory into ready-to-load `.zip` and `.xpi` archives."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path


def build_extension_package(root_dir: Path | None = None) -> tuple[Path, Path]:
    """Create `dist/firefox-youtube-bridge.zip` and `.xpi` from `extension/`."""
    base = root_dir or Path(__file__).resolve().parent
    ext_dir = base / "extension"
    dist_dir = base / "dist"
    dist_dir.mkdir(parents=True, exist_ok=True)

    zip_path = dist_dir / "firefox-youtube-bridge.zip"
    xpi_path = dist_dir / "firefox-youtube-bridge.xpi"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(ext_dir.rglob("*")):
            if file_path.is_file() and file_path.name != ".DS_Store":
                arcname = file_path.relative_to(ext_dir).as_posix()
                zf.write(file_path, arcname)

    shutil.copy2(zip_path, xpi_path)
    return zip_path, xpi_path


if __name__ == "__main__":
    z_path, x_path = build_extension_package()
    print(f"Built extension packages:\n  - {z_path}\n  - {x_path}")

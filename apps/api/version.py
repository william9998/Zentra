"""平台版本：repo 根目錄的 VERSION（image 裡在 /srv/VERSION）。升級腳本與 Console 都看它（deploy/README.md）。"""

from functools import lru_cache
from pathlib import Path


@lru_cache
def version() -> str:
    path = Path(__file__).resolve().parents[2] / "VERSION"
    try:
        return path.read_text().strip() or "unknown"
    except OSError:
        return "unknown"

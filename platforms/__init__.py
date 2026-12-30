"""Platform registry and shared metadata for Taiwan library e-book adapters."""

from ._types import Book, LibraryError, PlatformAdapter, PlatformResult, PlatformSpec, SkippedLibrary, make_book

# Single source of truth for platform ordering, display titles, merge priority, and search flags.
PLATFORM_SPECS: tuple[PlatformSpec, ...] = (
    PlatformSpec(name="hyread", title="HyRead（需 Camoufox）", priority=4, uncapped=True),
    PlatformSpec(name="ebookservice", title="台灣雲端書庫", priority=0, tai_split=True),
    PlatformSpec(name="udn", title="udn 讀書館", priority=1, tai_split=True),
    PlatformSpec(name="airiti", title="華藝 iRead", priority=2),
    PlatformSpec(name="pubu", title="Pubu", priority=3),
)

SPECS_BY_NAME: dict[str, PlatformSpec] = {s.name: s for s in PLATFORM_SPECS}
PLATFORM_TITLES: dict[str, str] = {s.name: s.title for s in PLATFORM_SPECS}
PRIORITY: list[str] = [s.name for s in sorted(PLATFORM_SPECS, key=lambda s: s.priority)]
TAI_SPLIT: frozenset[str] = frozenset(s.name for s in PLATFORM_SPECS if s.tai_split)
UNCAPPED: frozenset[str] = frozenset(s.name for s in PLATFORM_SPECS if s.uncapped)

__all__ = [
    "Book",
    "LibraryError",
    "PLATFORM_SPECS",
    "PLATFORM_TITLES",
    "PRIORITY",
    "PlatformAdapter",
    "PlatformResult",
    "PlatformSpec",
    "SPECS_BY_NAME",
    "SkippedLibrary",
    "TAI_SPLIT",
    "UNCAPPED",
    "make_book",
]

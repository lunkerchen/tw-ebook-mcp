"""Shared data structures and type definitions for platform adapters."""

from dataclasses import dataclass
from typing import Protocol, TypedDict


class Book(TypedDict):
    platform: str
    library: str
    title: str
    author: str | None
    publisher: str | None
    isbn: str | None
    url: str
    status: str | None


class LibraryError(TypedDict):
    library: str
    error: str


class SkippedLibrary(TypedDict):
    library: str
    reason: str


class PlatformResult(TypedDict, total=False):
    books: list[Book]
    errors: list[LibraryError]
    skipped: list[SkippedLibrary]


class PlatformAdapter(Protocol):
    async def search(self, keyword: str, max_results: int | None) -> PlatformResult: ...


@dataclass(frozen=True, slots=True)
class PlatformSpec:
    """Metadata describing a platform adapter for server elicitation and merge orchestration."""

    name: str
    title: str
    priority: int  # Lower value = preferred metadata source when merging books
    tai_split: bool = False  # True if platform does not equate 「台」 and 「臺」
    uncapped: bool = False  # True if search_all passes max_results=None before merge/sort


def make_book(
    *,
    platform: str,
    library: str,
    title: str,
    url: str,
    author: str | None = None,
    publisher: str | None = None,
    isbn: str | None = None,
    status: str | None = None,
) -> Book:
    """Create a normalized Book dict matching the shared adapter contract."""
    return {
        "platform": platform,
        "library": library,
        "title": title,
        "author": author,
        "publisher": publisher,
        "isbn": isbn,
        "url": url,
        "status": status,
    }

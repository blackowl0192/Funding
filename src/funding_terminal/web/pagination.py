from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from urllib.parse import urlencode

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200


@dataclass(frozen=True, slots=True)
class Pagination:
    page: int
    page_size: int
    total_items: int
    query: dict[str, str]
    page_param: str = "page"

    @property
    def total_pages(self) -> int:
        if self.total_items <= 0:
            return 1
        return max(1, ceil(self.total_items / self.page_size))

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size

    @property
    def start_item(self) -> int:
        if self.total_items <= 0:
            return 0
        return self.offset + 1

    @property
    def end_item(self) -> int:
        return min(self.offset + self.page_size, self.total_items)

    @property
    def has_previous(self) -> bool:
        return self.page > 1

    @property
    def has_next(self) -> bool:
        return self.page < self.total_pages

    @property
    def previous_url(self) -> str:
        return self.url_for(max(1, self.page - 1))

    @property
    def next_url(self) -> str:
        return self.url_for(min(self.total_pages, self.page + 1))

    def url_for(self, page: int) -> str:
        params = {key: value for key, value in self.query.items() if value != ""}
        params[self.page_param] = str(max(1, page))
        return f"?{urlencode(params)}"


def normalize_page(page: int | str | None) -> int:
    try:
        parsed = int(page) if page is not None else 1
    except (TypeError, ValueError):
        return 1
    return max(1, parsed)


def normalize_page_size(page_size: int | str | None = DEFAULT_PAGE_SIZE) -> int:
    try:
        parsed = int(page_size) if page_size is not None else DEFAULT_PAGE_SIZE
    except (TypeError, ValueError):
        return DEFAULT_PAGE_SIZE
    return min(max(1, parsed), MAX_PAGE_SIZE)


def build_pagination(
    *,
    page: int | str | None,
    total_items: int,
    query: dict[str, str],
    page_param: str = "page",
    page_size: int = DEFAULT_PAGE_SIZE,
) -> Pagination:
    normalized_size = normalize_page_size(page_size)
    normalized_page = normalize_page(page)
    total_pages = max(1, ceil(max(0, total_items) / normalized_size))
    normalized_page = min(normalized_page, total_pages)
    return Pagination(
        page=normalized_page,
        page_size=normalized_size,
        total_items=max(0, total_items),
        query=query,
        page_param=page_param,
    )

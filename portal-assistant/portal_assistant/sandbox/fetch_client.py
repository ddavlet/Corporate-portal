"""Client of the page loader. The protocol is described in fetch/server.py.

What it gives comes from strangers: the answer is checked like any other, see frames.py. Which addresses
may be asked for is decided in url_policy.py.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path

from .frames import FrameClient, clean

SOCKET = Path("/run/portal-assistant-fetch/fetch.sock")

MAX_SECONDS = 30
# So many files of the largest size fit into the memory of the loader.
_PARALLEL = 2
_IO_SECONDS = 15


class FetchError(Exception):
    """The page is not loaded; the text is for the model."""


class FetchUnavailable(FetchError):
    def __init__(self) -> None:
        super().__init__("The page loader is not available now. Go on without the page, or try again later.")


@dataclass(frozen=True)
class Page:
    # The last address, after the redirects.
    url: str
    status: int
    # The data are a text in UTF-8. Otherwise they are a file as it is.
    is_text: bool
    content_type: str
    name: str
    title: str
    data: bytes = field(repr=False)
    hops: tuple[str, ...] = ()
    links: tuple[str, ...] = ()


_FIELDS: dict[str, tuple[type, ...]] = {
    "url": (str,),
    "status": (int,),
    "kind": (str,),
    "type": (str,),
    "name": (str,),
    "title": (str,),
    "hops": (list,),
    "links": (list,),
}


class FetchClient:
    def __init__(self, path: Path = SOCKET) -> None:
        self._frames = FrameClient(path, "page loader", error=FetchError, unavailable=FetchUnavailable)
        # The wait for a neighbour does not count as time of the page.
        self._slots = asyncio.Semaphore(_PARALLEL)

    async def open(self, url: str) -> Page:
        async with self._slots:
            answer, data = await self._frames.exchange(
                {"op": "open", "url": url}, _FIELDS, gives_data=True, seconds=MAX_SECONDS + _IO_SECONDS
            )
        if answer["kind"] not in ("text", "file") or not all(
            isinstance(item, str) for item in (*answer["hops"], *answer["links"])
        ):
            raise self._frames.broken
        return Page(
            url=clean(answer["url"]),
            status=answer["status"],
            is_text=answer["kind"] == "text",
            content_type=clean(answer["type"]),
            name=clean(answer["name"]),
            title=clean(answer["title"]),
            data=data,
            hops=tuple(map(clean, answer["hops"])),
            links=tuple(map(clean, answer["links"])),
        )

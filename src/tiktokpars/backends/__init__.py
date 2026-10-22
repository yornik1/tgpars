"""Backend registry. Each backend exposes the same ``fetch_account`` signature."""

from __future__ import annotations

from collections.abc import Callable

from ..config import Settings
from ..records import AccountRecord, VideoRecord
from ..targets import Channel

FetchFn = Callable[..., tuple[AccountRecord, list[VideoRecord]]]


def get_backend(name: str) -> FetchFn:
    # Imported lazily so a missing optional dependency only breaks its own backend.
    if name == "ytdlp":
        from .ytdlp_backend import fetch_account
    elif name == "tiktokapi":
        from .tiktokapi_backend import fetch_account
    else:
        raise ValueError(f"unknown backend {name!r}")
    return fetch_account


def fetch(
    name: str, settings: Settings, account: str | Channel, *, limit: int, download: bool = False,
    sec_uid: str | None = None,
) -> tuple[AccountRecord, list[VideoRecord]]:
    if name == "ytdlp":
        return get_backend(name)(settings, account, limit=limit, download=download, sec_uid=sec_uid)
    return get_backend(name)(settings, account, limit=limit, download=download)

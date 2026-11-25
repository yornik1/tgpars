"""Collector configuration, loaded from environment / the project's .env.

Shares the project's .env with tgpars; every key is prefixed ``TT_`` so the two
never collide. Nothing here is required: a bare run works for public channels.

Relative paths are resolved against the project root, not the current
directory, so the CLIs (and the global ``video-transcript`` skill) behave the
same from any working directory.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
BACKENDS = ("ytdlp", "tiktokapi")


def _under_root(value: str) -> str:
    path = Path(value).expanduser()
    return str(path if path.is_absolute() else PROJECT_ROOT / path)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Channels to collect (comma-separated): @username, a profile/channel URL,
    # or yt:@handle for YouTube. A bare @name means TikTok.
    tt_target_accounts_raw: str = Field("", alias="TT_TARGET_ACCOUNTS")

    # Which backend(s) `tiktokpars-collect` uses by default: ytdlp, tiktokapi or both.
    tt_backend: str = Field("ytdlp", alias="TT_BACKEND")
    # How many latest videos per channel to fetch (0 = all the backend returns).
    tt_max_videos: int = Field(30, alias="TT_MAX_VIDEOS")

    # Storage
    database_url: str = Field("sqlite:///data/tiktok.db", alias="TT_DATABASE_URL")
    # Root for downloaded files: media/ (mp4), thumbs/, transcripts/, reports/.
    data_dir: str = Field("data/tiktok", alias="TT_DATA_DIR")

    # Optional proxy for both backends, e.g. http://user:pass@host:port.
    proxy: str = Field("", alias="TT_PROXY")

    # Cookies exported from a browser logged in to tiktok.com, Netscape cookies.txt
    # format (e.g. the "Get cookies.txt LOCALLY" extension). Used by BOTH backends;
    # TikTok-Api also takes its msToken from here when TT_MS_TOKEN is empty.
    cookies_file: str = Field("", alias="TT_COOKIES_FILE")

    # yt-dlp: read cookies from a local browser (chrome, firefox, safari...)
    # when TikTok starts refusing anonymous profile requests. Empty = no cookies.
    ytdlp_cookies_from_browser: str = Field("", alias="TT_COOKIES_FROM_BROWSER")
    # yt-dlp: delay between requests, seconds.
    ytdlp_sleep_seconds: float = Field(1.0, alias="TT_YTDLP_SLEEP")

    # TikTok-Api: the `msToken` cookie from tiktok.com (DevTools → Application →
    # Cookies). Optional, but without it TikTok blocks the session much sooner.
    ms_token: str = Field("", alias="TT_MS_TOKEN")
    # Playwright browser for TikTok-Api: chromium, firefox or webkit.
    browser: str = Field("chromium", alias="TT_BROWSER")
    # TikTok detects headless browsers more often; set 0 to see the window.
    headless: bool = Field(True, alias="TT_HEADLESS")

    # Transcripts: subtitle languages to prefer, in order. The video's own
    # language is tried first anyway.
    subtitle_langs_raw: str = Field("ru,en", alias="TT_SUBTITLE_LANGS")
    # Speech-to-text when a video has no subtitles (TikTok almost never has):
    # the existing local whisper.cpp wrapper, so there is ONE model on disk
    # (~/.cache/whisper-models/ggml-large-v3.bin, set inside the script via
    # WHISPER_MODEL). It handles VAD and strips Whisper's repeat loops.
    whisper_script: str = Field(
        str(Path.home() / "me/job/prepare/bin/whisper.sh"), alias="TT_WHISPER_SCRIPT"
    )

    # Claude Code CLI used by the distill pipeline (`claude -p` on the subscription).
    # launchd's PATH lacks /opt/homebrew/bin, so the plist sets an absolute path.
    claude_bin: str = Field(
        default_factory=lambda: shutil.which("claude") or "claude", alias="TT_CLAUDE_BIN"
    )
    # Which agent CLI the pipeline calls: "claude" (Claude subscription, default) or
    # "vibe" (Mistral Vibe subscription; counts against the Vibe allowance).
    llm_backend: Literal["claude", "vibe"] = Field("claude", alias="TT_LLM_BACKEND")
    vibe_bin: str = Field(
        default_factory=lambda: shutil.which("vibe") or str(Path.home() / ".local/bin/vibe"),
        alias="TT_VIBE_BIN",
    )
    # Stage presets name Claude tiers; this maps each tier to a Vibe model alias.
    # Anything not in the map is passed to Vibe unchanged.
    vibe_models_raw: str = Field(
        "haiku=deepseek-v4-1-flash-1017,sonnet=mistral-medium-3.5,opus=mistral-large-4",
        alias="TT_VIBE_MODELS",
    )
    # Neutral working directory for `claude -p`, outside the repo, so no project
    # CLAUDE.md / settings / git context leaks into the (paid) prompt.
    llm_cwd: str = Field(
        str(Path.home() / "Library/Caches/tiktokpars/llm-cwd"), alias="TT_LLM_CWD"
    )

    # PoC stage: the burn skill's prototype factory (registry script + folder).
    factory_script: str = Field(
        str(Path.home() / ".claude/skills/burn/factory_db.py"), alias="TT_FACTORY_SCRIPT"
    )
    prototypes_dir: str = Field("prototypes", alias="TT_PROTOTYPES_DIR")

    # Telegram alerts of the pipeline (same bot variables as tgpars). Empty = silent.
    tg_bot_token: str = Field("", alias="TG_BOT_TOKEN")
    tg_alert_chat_id: str = Field("", alias="TG_ALERT_CHAT_ID")

    @field_validator("data_dir", "cookies_file", "whisper_script", "llm_cwd", "prototypes_dir")
    @classmethod
    def _resolve_path(cls, value: str) -> str:
        return _under_root(value) if value else value

    @field_validator("database_url")
    @classmethod
    def _resolve_sqlite(cls, value: str) -> str:
        prefix = "sqlite:///"
        if value.startswith(prefix) and value != prefix:
            return prefix + _under_root(value[len(prefix) :])
        return value

    @property
    def media_dir(self) -> str:
        return str(Path(self.data_dir) / "media")

    @property
    def thumbs_dir(self) -> str:
        return str(Path(self.data_dir) / "thumbs")

    @property
    def transcripts_dir(self) -> str:
        return str(Path(self.data_dir) / "transcripts")

    @property
    def reports_dir(self) -> str:
        return str(Path(self.data_dir) / "reports")

    @property
    def target_accounts(self) -> list[str]:
        return [a.strip() for a in self.tt_target_accounts_raw.split(",") if a.strip()]

    @property
    def subtitle_langs(self) -> list[str]:
        return [lang.strip() for lang in self.subtitle_langs_raw.split(",") if lang.strip()]

    @property
    def vibe_models(self) -> dict[str, str]:
        pairs = (item.split("=", 1) for item in self.vibe_models_raw.split(",") if "=" in item)
        return {k.strip(): v.strip() for k, v in pairs if k.strip() and v.strip()}

    @property
    def backends(self) -> list[str]:
        return parse_backends(self.tt_backend)


def parse_backends(value: str) -> list[str]:
    """Turn ``ytdlp`` / ``tiktokapi`` / ``both`` / ``ytdlp,tiktokapi`` into a list."""
    value = value.strip().lower()
    if not value:
        return ["ytdlp"]
    if value in ("both", "all"):
        return list(BACKENDS)
    names = [v.strip() for v in value.split(",") if v.strip()]
    unknown = [n for n in names if n not in BACKENDS]
    if unknown:
        raise ValueError(f"unknown backend(s) {unknown}; expected {BACKENDS} or 'both'")
    return names


def load_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]

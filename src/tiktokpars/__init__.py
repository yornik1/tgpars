"""Collect public TikTok channel data via two interchangeable backends.

- ``ytdlp``: yt-dlp's TikTok extractor (no login, can download the videos).
- ``tiktokapi``: davidteather/TikTok-Api (Playwright session, richer account stats).

Both backends normalise into the same records (see ``records``) so their output
can be stored side by side and compared.
"""

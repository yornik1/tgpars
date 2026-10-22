import json
import textwrap

from tiktokpars.config import Settings
from tiktokpars.media import (
    Cue,
    cached_transcript,
    choose_subtitle,
    paragraphs,
    parse_subtitles,
    to_srt,
    whisper_cues,
)

# YouTube auto captions: every cue repeats the previous line, with word timing tags.
YT_AUTO_VTT = textwrap.dedent("""\
    WEBVTT
    Kind: captions
    Language: en

    00:00:00.160 --> 00:00:02.310 align:start position:0%
    we<00:00:00.480><c> are</c><00:00:00.640><c> launching</c>

    00:00:02.310 --> 00:00:02.320 align:start position:0%
    we are launching

    00:00:02.320 --> 00:00:05.000 align:start position:0%
    we are launching
    a<00:00:02.600><c> whole</c><00:00:02.900><c> new</c><00:00:03.100><c> channel</c>

    00:00:09.000 --> 00:00:10.000
    Second &amp; last paragraph.
    """)


def test_parse_youtube_auto_vtt_collapses_rolling_lines():
    cues = parse_subtitles(YT_AUTO_VTT)
    assert [c.text for c in cues] == [
        "we are launching", "a whole new channel", "Second & last paragraph."]
    assert cues[0].start == 0.16


def test_parse_srt():
    cues = parse_subtitles("1\n00:00:01,000 --> 00:00:02,500\nПривет\nмир\n\n2\n00:00:03,000 --> 00:00:04,000\nдальше\n")
    assert [(c.start, c.text) for c in cues] == [(1.0, "Привет мир"), (3.0, "дальше")]


def test_paragraphs_break_on_pause_and_mark_time():
    cues = [Cue(0, 1, "one"), Cue(1.2, 2, "two."), Cue(65, 66, "after pause")]
    assert paragraphs(cues) == "[00:00] one two.\n\n[01:05] after pause"


def test_to_srt():
    assert to_srt([Cue(61.5, 62.25, "hi")]) == "1\n00:01:01,500 --> 00:01:02,250\nhi\n"


def test_choose_prefers_manual_then_original_auto_never_translated():
    info = {
        "language": "en",
        "subtitles": {"de": [{}], "live_chat": [{}]},
        "automatic_captions": {"en-orig": [{}], "en": [{}], "ru": [{}]},
    }
    # Manual German is not wanted/original → original-language auto track wins.
    assert choose_subtitle(info, ["ru"]) == ("auto", "en-orig")
    info["subtitles"]["en"] = [{}]
    assert choose_subtitle(info, ["ru"]) == ("subtitles", "en")


def test_choose_regional_language_uses_base_orig_track():
    info = {"language": "en-US", "subtitles": {}, "automatic_captions": {"en-orig": [{}], "en": [{}], "ru": [{}]}}
    assert choose_subtitle(info, ["ru"]) == ("auto", "en-orig")
    dubbed = {"automatic_captions": {"en-orig": [{}], "fr-orig": [{}]}}
    assert choose_subtitle(dubbed, ["ru"]) is None  # unknown language, ambiguous
    assert choose_subtitle({"automatic_captions": {"de-orig": [{}], "ru": [{}]}}, []) == ("auto", "de-orig")


def test_choose_tiktok_style_keys_and_whisper_fallback():
    assert choose_subtitle({"subtitles": {"eng-US": [{}]}}, ["ru", "en"]) == ("subtitles", "eng-US")
    assert choose_subtitle({"subtitles": {}, "automatic_captions": {}}, ["ru"]) is None
    # Only a non-wanted manual track: still better than Whisper.
    assert choose_subtitle({"subtitles": {"es": [{}]}}, ["ru"]) == ("subtitles", "es")


FAKE_WHISPER = """#!/usr/bin/env bash
# Stand-in for whisper.sh: writes the files the real wrapper produces.
in="$1"; dir="$(dirname "$in")"; stem="$(basename "${in%.*}")"
echo "$@" > "$dir/args.txt"
cat > "$dir/$stem.raw.json" <<'JSON'
{"result": {"language": "ru"}, "transcription": [
  {"offsets": {"from": 0, "to": 1500}, "text": " Привет всем"},
  {"offsets": {"from": 1500, "to": 3000}, "text": " Привет всем"},
  {"offsets": {"from": 3000, "to": 4000}, "text": " Субтитры сделал DimaTorzok"},
  {"offsets": {"from": 9000, "to": 10000}, "text": " Пока"}
]}
JSON
cat > "$dir/$stem.sanitize.json" <<'JSON'
{"removed": [{"start": 1500, "end": 3000, "reason": "immediate-repeat"}]}
JSON
"""


def test_whisper_cues_uses_script_output_minus_loops_and_hallucinations(tmp_path):
    script = tmp_path / "whisper.sh"
    script.write_text(FAKE_WHISPER)
    media = tmp_path / "clip.mp4"
    media.write_bytes(b"fake")
    work = tmp_path / "work"
    work.mkdir()
    settings = Settings(TT_WHISPER_SCRIPT=str(script), TT_DATA_DIR=str(tmp_path))

    cues, lang = whisper_cues(settings, str(media), work)

    assert lang == "ru"
    assert [(c.start, c.text) for c in cues] == [(0.0, "Привет всем"), (9.0, "Пока")]
    assert "-l auto" in (work / "args.txt").read_text()


def test_cached_transcript_roundtrip(tmp_path):
    settings = Settings(TT_DATA_DIR=str(tmp_path))
    base = tmp_path / "transcripts" / "youtube"
    base.mkdir(parents=True)
    (base / "ONAuUyml0yI.txt").write_text("[00:00] hi", encoding="utf-8")
    meta = {"platform": "youtube", "video_id": "ONAuUyml0yI", "url": "u", "title": "t",
            "language": "en", "source": "auto:en-orig", "txt_path": "p", "srt_path": None}
    (base / "ONAuUyml0yI.json").write_text(json.dumps(meta), encoding="utf-8")

    hit = cached_transcript(settings, "https://youtu.be/ONAuUyml0yI")
    assert hit.cached and hit.text == "[00:00] hi" and hit.source == "auto:en-orig"
    assert cached_transcript(settings, "https://youtu.be/AAAAAAAAAAA") is None

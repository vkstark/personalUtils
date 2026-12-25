"""
Reads transcript files: plain text, Markdown, and SubRip/WebVTT subtitles.
"""

import html
import re
from pathlib import Path
from typing import List, Optional

SUBTITLE_SUFFIXES = (".srt", ".vtt")
TRANSCRIPT_SUFFIXES = (".txt", ".md") + SUBTITLE_SUFFIXES

_TIMING = re.compile(r"(\d+:)+\d+([.,]\d+)?\s*-->")


def find_transcript_file(text: str) -> Optional[Path]:
    """
    Interprets a message as the path of a transcript file, if it is one.

    Args:
        text (str): The message. The path may be quoted and may start with `~`.

    Returns:
        Optional[Path]: The file, or None if the message is not a path.

    Raises:
        FileNotFoundError: If the message can only be a path (it has a
            transcript suffix and no spaces) but there is no such file.
    """
    text = text.strip()
    if "\n" in text:
        return None
    if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1]
    if not text.lower().endswith(TRANSCRIPT_SUFFIXES):
        return None
    try:
        path = Path(text).expanduser()
        if path.is_file():
            return path
    except (OSError, RuntimeError):  # name too long, or no home for "~user"
        return None
    if not re.search(r"\s", text):
        raise FileNotFoundError(f"Transcript file not found: {text}")
    return None


def read_transcript_file(path: Path) -> str:
    """
    Reads the text of a transcript file.

    Args:
        path (Path): The file. UTF-8, UTF-16 with a byte-order mark, and
            Windows-1252 are supported.

    Returns:
        str: The transcript; for subtitles, only the spoken text.
    """
    data = path.read_bytes()
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1252", errors="replace")
    if path.suffix.lower() in SUBTITLE_SUFFIXES:
        text = subtitles_to_text(text)
    return text


def subtitles_to_text(text: str) -> str:
    """Extracts the spoken lines from SubRip or WebVTT subtitles."""
    lines = [line.strip() for line in text.splitlines()]
    spoken: List[str] = []
    in_header = False
    for i, line in enumerate(lines):
        starts_block = i == 0 or not lines[i - 1]
        if starts_block:
            in_header = bool(re.match(r"(WEBVTT|NOTE|STYLE|REGION)\b", line))
        if _TIMING.match(line):
            in_header = False
            continue
        if in_header:
            continue
        if i + 1 < len(lines) and _TIMING.match(lines[i + 1]) and (starts_block or line.isdigit()):
            continue  # cue number or name; some files have no blank line before it
        line = re.sub(r"<v(?:\.[^\s>]*)?\s+([^>]+)>", r"\1: ", line)
        line = html.unescape(re.sub(r"</?[a-z0-9][^>]*>", "", line)).strip()
        # Auto-generated captions repeat the previous line in each cue
        if line and (not spoken or spoken[-1] != line):
            spoken.append(line)
    return "\n".join(spoken)

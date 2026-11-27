"""Subtitle detection, Whisper model selection, and multi-language translation engine."""

from __future__ import annotations

import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

import imageio_ffmpeg

WHISPER_MODELS: dict[str, str] = {
    "tiny": "Tiny (~75 MB, fastest, basic accuracy)",
    "base": "Base (~145 MB, very fast)",
    "small": "Small (~460 MB, great speed/accuracy balance)",
    "medium": "Medium (~1.5 GB, high accuracy, ~5 GB VRAM)",
    "large-v3-turbo": "Large v3 Turbo (~1.6 GB, fast + near-best accuracy on 6GB+ GPU)",
    "large-v3": "Large v3 (~3 GB, highest accuracy, slowest)",
}

SUPPORTED_SOURCE_LANGUAGES: dict[str, str] = {
    "auto": "Auto-Detect Spoken Language",
    "ko": "Korean",
    "zh": "Chinese (Mandarin/Cantonese)",
    "hi": "Hindi",
    "ja": "Japanese",
    "th": "Thai",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
}

SUPPORTED_TARGET_LANGUAGES: dict[str, str] = {
    "en": "English",
    "hi": "Hindi",
    "es": "Spanish",
    "fr": "French",
    "ko": "Korean",
    "zh-CN": "Chinese (Simplified)",
    "ja": "Japanese",
}

VIDEO_EXT_RE = re.compile(r"\.(?:mkv|mp4|webm|avi|mov|m4v|ts|flv)$", re.IGNORECASE)
STREAM_SUB_RE = re.compile(
    r"Stream\s+#\d+:(\d+)(?:\(([^)]+)\))?:\s+Subtitle:\s+([^\r\n]+)",
    re.IGNORECASE,
)
SRT_BLOCK_RE = re.compile(
    r"(\d+)\s*\r?\n(\d{2}:\d{2}:\d{2}[,\.]\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}[,\.]\d{3}[^\r\n]*)\r?\n(.*?)(?=\r?\n\r?\n|\Z)",
    re.S,
)


@dataclass(frozen=True)
class SubtitleTrack:
    stream_index: int
    lang: str
    codec: str
    title: str = ""

    @property
    def is_english(self) -> bool:
        combined = f"{self.lang} {self.title}".lower()
        return any(tok in combined for tok in ("eng", "english")) or self.lang.lower() == "en"

    def matches_language(self, target_lang: str) -> bool:
        t = target_lang.lower()
        if t.startswith("en"):
            return self.is_english
        combined = f"{self.lang} {self.title}".lower()
        return t in combined


def validate_model_name(model_name: str) -> str:
    clean = (model_name or "").strip()
    if clean in WHISPER_MODELS:
        return clean
    return "small"


def build_srt_filename(video_name: str, fallback_title: str = "") -> str:
    """Return `<clean_stem>.srt` without extra language or 'English subtitles' suffixes."""
    raw = (video_name or "").strip() or (fallback_title or "").strip() or "subtitles"
    stem = VIDEO_EXT_RE.sub("", raw).strip(" ._-")
    stem = re.sub(r"\b(?:english\s+subtitles?|eng\s+subs?)\b", "", stem, flags=re.IGNORECASE).strip(" ._-")
    return f"{stem or 'subtitles'}.srt"


def parse_ffmpeg_subtitle_tracks(stderr_text: str) -> list[SubtitleTrack]:
    """Extract embedded subtitle streams from `ffmpeg -i` stderr output."""
    tracks: list[SubtitleTrack] = []
    lines = stderr_text.splitlines()
    for idx, line in enumerate(lines):
        m = STREAM_SUB_RE.search(line)
        if not m:
            continue
        stream_idx = int(m.group(1))
        lang = (m.group(2) or "").strip()
        codec = m.group(3).strip()
        title = ""
        for sub_line in lines[idx + 1 : idx + 6]:
            if "Stream #" in sub_line:
                break
            tm = re.search(r"^\s*title\s*:\s*(.+)$", sub_line, re.IGNORECASE)
            if tm:
                title = tm.group(1).strip()
                break
        tracks.append(SubtitleTrack(stream_index=stream_idx, lang=lang, codec=codec, title=title))
    return tracks


def probe_subtitle_tracks(source: str, timeout: int = 20) -> list[SubtitleTrack]:
    """Inspect subtitle tracks in a local file or PikPak HTTP stream URL."""
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", source],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    return parse_ffmpeg_subtitle_tracks(proc.stderr or "")


def folder_has_matching_srt(sibling_names: Iterable[str], video_name: str) -> str | None:
    """Return matching `.srt`/`.ass`/`.vtt` filename in the same folder if already present."""
    target_stem = VIDEO_EXT_RE.sub("", (video_name or "").strip()).lower()
    for fname in sibling_names:
        low = fname.strip().lower()
        if low.endswith((".srt", ".ass", ".vtt")):
            stem = re.sub(r"\.(?:srt|ass|vtt)$", "", low)
            stem_no_lang = re.sub(r"\.(?:en|eng|english)$", "", stem)
            if stem == target_stem or stem_no_lang == target_stem:
                return fname
    return None


def _format_ts(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hrs, rem = divmod(ms_total, 3600000)
    mins, rem = divmod(rem, 60000)
    secs, ms = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{ms:03d}"


def segments_to_srt(segments: Iterable[tuple[float, float, str]]) -> str:
    """Convert `(start_sec, end_sec, text)` tuples into valid `.srt` content."""
    blocks: list[str] = []
    idx = 1
    for start, end, text in segments:
        clean = re.sub(r"\s+", " ", (text or "")).strip()
        if not clean:
            continue
        blocks.append(f"{idx}\n{_format_ts(start)} --> {_format_ts(end)}\n{clean}")
        idx += 1
    return "\n\n".join(blocks) + ("\n" if blocks else "")


def translate_srt_text(srt_text: str, target_lang: str = "en") -> str:
    """Translate cues in an `.srt` string into `target_lang` while preserving timestamps."""
    from deep_translator import GoogleTranslator

    matches = SRT_BLOCK_RE.findall(srt_text.strip())
    if not matches:
        return srt_text

    translator = GoogleTranslator(source="auto", target=target_lang)
    cues = [re.sub(r"<[^>]+>", "", body).strip() for _, _, body in matches]

    translated_cues: list[str] = []
    batch_size = 25
    for start in range(0, len(cues), batch_size):
        chunk = cues[start : start + batch_size]
        joined = "\n|||SEP|||\n".join(c.replace("\n", " ") for c in chunk)
        try:
            res = translator.translate(joined)
            parts = [p.strip() for p in res.split("|||SEP|||")]
            if len(parts) == len(chunk):
                translated_cues.extend(parts)
                continue
        except Exception:
            pass
        for single in chunk:
            try:
                translated_cues.append(translator.translate(single.replace("\n", " ")) or single)
            except Exception:
                translated_cues.append(single)

    out_blocks: list[str] = []
    for idx, ((_, ts, _), out_text) in enumerate(zip(matches, translated_cues), start=1):
        out_blocks.append(f"{idx}\n{ts.replace('.', ',')}\n{out_text}")
    return "\n\n".join(out_blocks) + "\n"


def extract_embedded_sub(source: str, sub_order_index: int = 0) -> str:
    """Extract an embedded subtitle stream as `.srt` text using bundled ffmpeg."""
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", source, "-map", f"0:s:{sub_order_index}", "-f", "srt", "pipe:1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=90,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        err = proc.stderr.decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"Could not extract embedded subtitle track: {err}")
    return proc.stdout.decode("utf-8", errors="replace")


_MODEL_CACHE: dict[str, object] = {}


def get_whisper_model(model_name: str = "small"):
    """Load and cache a faster-whisper model (prefers CUDA GPU when available)."""
    chosen = validate_model_name(model_name)
    if chosen in _MODEL_CACHE:
        return _MODEL_CACHE[chosen]

    import ctranslate2
    from faster_whisper import WhisperModel

    if ctranslate2.get_cuda_device_count() > 0:
        try:
            model = WhisperModel(chosen, device="cuda", compute_type="float16")
            _MODEL_CACHE[chosen] = model
            return model
        except Exception:
            pass
    model = WhisperModel(chosen, device="cpu", compute_type="int8")
    _MODEL_CACHE[chosen] = model
    return model


def transcribe_stream_to_srt(
    source: str,
    model_name: str = "small",
    source_lang: str = "auto",
    target_lang: str = "en",
) -> tuple[str, str]:
    """Generate `.srt` from video audio using the selected Whisper model and languages."""
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as tmp:
        wav_path = Path(tmp) / "audio.wav"
        proc = subprocess.run(
            [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                source,
                "-vn",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-f",
                "wav",
                str(wav_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=300,
        )
        if proc.returncode != 0 or not wav_path.exists():
            err = proc.stderr.decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"Audio extraction failed: {err}")

        model = get_whisper_model(model_name)
        use_direct_en = target_lang.lower().startswith("en")
        kwargs: dict[str, object] = {
            "task": "translate" if use_direct_en else "transcribe",
            "vad_filter": True,
        }
        if source_lang and source_lang != "auto":
            kwargs["language"] = source_lang

        segs, info = model.transcribe(str(wav_path), **kwargs)
        detected_lang = getattr(info, "language", source_lang) or source_lang
        srt_text = segments_to_srt((float(s.start), float(s.end), str(s.text)) for s in segs)

        if not use_direct_en and srt_text.strip() and detected_lang != target_lang:
            srt_text = translate_srt_text(srt_text, target_lang=target_lang)

        return srt_text, str(detected_lang)


def generate_srt_for_source(
    source: str,
    model_name: str = "small",
    source_lang: str = "auto",
    target_lang: str = "en",
    tracks: Sequence[SubtitleTrack] | None = None,
) -> tuple[str, str]:
    """Generate `.srt` by translating an embedded text track first, else running Whisper."""
    detected = list(tracks) if tracks is not None else probe_subtitle_tracks(source)
    text_tracks = [
        (idx, tr)
        for idx, tr in enumerate(detected)
        if not any(img in tr.codec.lower() for img in ("pgs", "dvd_subtitle", "vobsub", "hdmv"))
    ]
    if text_tracks:
        try:
            raw_srt = extract_embedded_sub(source, sub_order_index=text_tracks[0][0])
            if raw_srt.strip():
                translated = translate_srt_text(raw_srt, target_lang=target_lang)
                return translated, "embedded_sub_translated"
        except Exception:
            pass

    chosen_model = validate_model_name(model_name)
    srt_text, detected_lang = transcribe_stream_to_srt(
        source,
        model_name=chosen_model,
        source_lang=source_lang,
        target_lang=target_lang,
    )
    return srt_text, f"whisper:{chosen_model} ({detected_lang}->{target_lang})"
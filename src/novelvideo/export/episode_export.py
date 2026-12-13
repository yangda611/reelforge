"""Episode subtitle and archive export helpers shared by API and legacy UI."""

from __future__ import annotations

import math
import subprocess
from collections.abc import Sequence
from pathlib import Path

from novelvideo.utils.async_ops import call_blocking
from novelvideo.utils.ffmpeg import resolve_media_tool
from novelvideo.utils.media_io import get_audio_duration_async


def format_srt_time(seconds: float) -> str:
    """Format seconds as SRT time: HH:MM:SS,mmm."""
    total_ms = max(0, round(float(seconds) * 1000))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def beat_planned_duration(beat: dict) -> float:
    for candidate in (
        beat.get("duration_seconds"),
        beat.get("estimated_duration"),
        (beat.get("s9_segment_meta") or {}).get("planned_duration_seconds")
        if isinstance(beat.get("s9_segment_meta"), dict)
        else None,
    ):
        try:
            parsed = float(candidate)
            if math.isfinite(parsed) and parsed > 0:
                return parsed
        except (TypeError, ValueError):
            continue
    return 5.0


def _probe_video_clip_duration_sync(video_path: Path, *, timeout: float = 10.0) -> float | None:
    if not video_path.exists():
        return None
    try:
        ffprobe = resolve_media_tool("ffprobe")
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=duration:format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        token = line.strip()
        if not token or token.upper() == "N/A":
            continue
        try:
            value = float(token)
        except ValueError:
            continue
        if math.isfinite(value) and value > 0.0:
            return value
    return None


def build_srt_from_timeline(entries: Sequence[tuple[dict, float]]) -> str:
    """Build SRT text from ordered ``(beat, duration_seconds)`` clip entries.

    Silent beats advance the timeline clock without emitting a cue so later
    subtitles remain aligned with the composed episode video.
    """
    srt_lines: list[str] = []
    current_time = 0.0
    seq = 0

    for beat, raw_duration in entries:
        duration = max(0.0, float(raw_duration))
        start = current_time
        end = current_time + duration
        current_time = end

        narration = str(beat.get("narration_segment") or "").strip()
        if not narration or duration <= 0.0:
            continue

        seq += 1
        srt_lines.append(f"{seq}")
        srt_lines.append(f"{format_srt_time(start)} --> {format_srt_time(end)}")
        srt_lines.append(narration)
        srt_lines.append("")

    return "\n".join(srt_lines)


async def _resolve_beat_subtitle_duration(
    project_dir: Path,
    episode: int,
    beat_num: int,
    beat: dict,
) -> float:
    from novelvideo.utils.path_resolver import PathResolver

    paths = PathResolver(str(project_dir), episode)
    video_path = paths.video(beat_num)
    if video_path.exists():
        video_duration = await call_blocking(_probe_video_clip_duration_sync, video_path)
        if video_duration is not None and video_duration > 0:
            return float(video_duration)
        try:
            duration = await get_audio_duration_async(str(video_path))
            if duration > 0:
                return float(duration)
        except Exception:
            pass

    audio_path = paths.audio(beat_num)
    if audio_path.exists():
        try:
            duration = await get_audio_duration_async(str(audio_path))
            if duration > 0:
                return float(duration)
        except Exception:
            pass

    return beat_planned_duration(beat)


async def build_srt_content(project_dir: Path, episode: int, beats: list[dict]) -> str:
    from novelvideo.utils.path_resolver import PathResolver

    paths = PathResolver(str(project_dir), episode)
    indexed_beats = [
        (int(beat.get("beat_number") or index), beat)
        for index, beat in enumerate(beats, 1)
    ]
    filter_to_composed_clips = paths.final_video().exists() and any(
        paths.video(beat_num).exists() for beat_num, _ in indexed_beats
    )

    entries: list[tuple[dict, float]] = []
    for beat_num, beat in indexed_beats:
        if filter_to_composed_clips and not paths.video(beat_num).exists():
            continue
        duration = await _resolve_beat_subtitle_duration(
            project_dir, episode, beat_num, beat
        )
        entries.append((beat, duration))

    return build_srt_from_timeline(entries)


async def build_episode_srt_file(project_dir: Path, episode: int, beats: list[dict]) -> Path | None:
    """Generate and return the episode SRT file path."""
    if not beats:
        return None

    srt_content = await build_srt_content(project_dir, episode, beats)
    if not srt_content:
        return None

    srt_dir = project_dir / "videos" / "episodes"
    srt_dir.mkdir(parents=True, exist_ok=True)
    srt_path = srt_dir / f"ep{episode:03d}.srt"
    srt_path.write_text(srt_content, encoding="utf-8")
    return srt_path


async def build_episode_zip_file(
    project_dir: Path,
    project_name: str,
    episode: int,
    beats: list[dict],
) -> Path | None:
    """Generate and return the episode ZIP file path."""
    import zipfile

    from novelvideo.utils.path_resolver import PathResolver

    paths = PathResolver(str(project_dir), episode)
    files_to_pack: list[tuple[Path, str]] = []

    for beat in beats:
        beat_num = beat.get("beat_number", 0)
        if beat_num <= 0:
            continue
        audio_path = paths.audio(beat_num)
        if audio_path.exists():
            files_to_pack.append((audio_path, f"audio/{audio_path.name}"))
        video_path = paths.video(beat_num)
        if video_path.exists():
            files_to_pack.append((video_path, f"video/{video_path.name}"))

    final_path = paths.final_video()
    if final_path.exists():
        files_to_pack.append((final_path, final_path.name))

    srt_path = await build_episode_srt_file(project_dir, episode, beats)
    if srt_path and srt_path.exists():
        files_to_pack.append((srt_path, srt_path.name))

    if not files_to_pack:
        return None

    zip_dir = project_dir / "videos" / "episodes"
    zip_dir.mkdir(parents=True, exist_ok=True)
    zip_path = zip_dir / f"{project_name}_第{episode}集.zip"

    def _write_zip_file() -> None:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_STORED) as zip_file:
            for local_path, arc_name in files_to_pack:
                zip_file.write(local_path, arc_name)

    await call_blocking(_write_zip_file)
    return zip_path


__all__ = [
    "beat_planned_duration",
    "build_episode_srt_file",
    "build_episode_zip_file",
    "build_srt_content",
    "build_srt_from_timeline",
    "format_srt_time",
]

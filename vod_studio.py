"""Free-first VOD utilities powered by the local FFmpeg installation.

The first version deliberately avoids a paid AI dependency. It gives the app a
real media workflow now and leaves the highlight detector behind a small,
replaceable function that can later use a local model or an API.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path
from typing import Any


logger = logging.getLogger(__name__)


class VideoProcessingError(RuntimeError):
    """Raised when FFmpeg cannot inspect or render a video."""


VIDEO_EXTENSIONS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".webm",
    ".avi",
    ".m4v",
    ".ts",
}


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise VideoProcessingError(
            "FFmpeg is not installed. Install FFmpeg before processing videos."
        ) from exc
    except subprocess.CalledProcessError as exc:
        output = (exc.stderr or exc.stdout or "").strip()
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        error_lines = [
            line
            for line in lines
            if any(
                marker in line.lower()
                for marker in (
                    "error",
                    "failed",
                    "invalid",
                    "could not",
                    "unable",
                    "not found",
                    "no such",
                )
            )
        ]
        detail = error_lines[-1] if error_lines else (
            lines[-1]
            if lines
            else f"FFmpeg exited with code {exc.returncode} without diagnostics."
        )
        raise VideoProcessingError(detail[:1200]) from exc


def probe_media(path: Path) -> dict[str, Any]:
    """Return basic media metadata using ffprobe."""

    result = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration,format_name,size",
            "-of",
            "json",
            str(path),
        ]
    )
    try:
        format_data = json.loads(result.stdout).get("format", {})
        duration = float(format_data.get("duration", 0))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise VideoProcessingError("FFprobe returned invalid media metadata.") from exc
    if duration <= 0:
        raise VideoProcessingError("The uploaded file has no readable video duration.")
    return {
        "duration_seconds": round(duration, 3),
        "format": format_data.get("format_name"),
        "size_bytes": int(format_data.get("size") or path.stat().st_size),
    }


def candidate_windows(
    duration_seconds: float,
    *,
    clip_length: float = 30,
    count: int = 3,
    activity_points: list[dict[str, Any]] | None = None,
) -> list[dict[str, float | int | str]]:
    """Suggest windows around recorded activity, with a free fallback.

    Chat spikes are the first real signal used by the studio. They are not a
    complete highlight detector, so videos without matching activity still
    receive evenly distributed starting points.
    """

    duration = max(0.0, float(duration_seconds))
    length = min(max(5.0, float(clip_length)), 60.0, duration)
    if length <= 0:
        return []
    if duration <= length:
        return [{"start_seconds": 0.0, "duration_seconds": round(length, 3), "label": "Full video"}]

    scored: list[dict[str, float | int | str]] = []
    latest_start = duration - length
    for point in activity_points or []:
        try:
            center = float(point.get("relative_seconds", -1))
            recent_messages = int(point.get("recent_messages", 0))
            baseline_rate = float(point.get("baseline_messages_per_second", 0))
        except (TypeError, ValueError):
            continue
        if center < 0 or center > duration or recent_messages <= 0:
            continue

        # A spike is detected after its recent chat window has elapsed. Put
        # the clip mostly before the spike so the viewer sees the setup and
        # the reaction, rather than starting at the reaction's end.
        start = min(latest_start, max(0.0, center - length * 0.65))
        scored.append(
            {
                "start_seconds": round(start, 3),
                "duration_seconds": round(length, 3),
                "label": f"Chat spike · {recent_messages} messages",
                "recent_messages": recent_messages,
                "baseline_messages_per_second": round(baseline_rate, 3),
                "score": round(recent_messages / max(0.1, baseline_rate + 1), 3),
            }
        )

    if scored:
        # Keep the strongest non-overlapping moments. Multiple notifications
        # can describe the same busy section of a stream.
        scored.sort(key=lambda item: float(item["score"]), reverse=True)
        selected: list[dict[str, float | int | str]] = []
        separation = max(5.0, length * 0.5)
        for candidate in scored:
            start = float(candidate["start_seconds"])
            if all(abs(start - float(existing["start_seconds"])) >= separation for existing in selected):
                selected.append(candidate)
            if len(selected) >= max(1, min(count, 3)):
                break
        return sorted(selected, key=lambda item: float(item["start_seconds"]))

    anchors = [0.25, 0.5, 0.75][: max(1, min(count, 3))]
    return [
        {
            "start_seconds": round(min(latest_start, max(0.0, duration * anchor - length / 2)), 3),
            "duration_seconds": round(length, 3),
            "label": f"Suggested moment {index}",
        }
        for index, anchor in enumerate(anchors, start=1)
    ]


FONT_CANDIDATES = (
    # Linux (Debian/Ubuntu, including the Docker image)
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    # Windows
    "C:/Windows/Fonts/arialbd.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    # macOS
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/Library/Fonts/Arial Bold.ttf",
)


def _font_file() -> str | None:
    """Return a bold font for caption overlays; CAPTION_FONT_FILE overrides."""

    override = os.getenv("CAPTION_FONT_FILE")
    candidates = (override, *FONT_CANDIDATES) if override else FONT_CANDIDATES
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    return None


def _filter_path(path: str | Path) -> str:
    """Escape a file path for use inside an FFmpeg filter argument.

    FFmpeg treats ``:`` as an option separator, so Windows drive letters such
    as ``C:/`` must be escaped, and backslashes are converted to forward slashes.
    """

    return str(path).replace("\\", "/").replace(":", "\\:")


# How far before the requested start the fast input seek lands. FFmpeg then
# decodes only this short lead-in and trims precisely with an output seek.
SEEK_LEAD_IN_SECONDS = 10.0


def _split_seek(start: float) -> tuple[float, float]:
    """Split a start time into a fast input seek and a short accurate output seek.

    Seeking only after ``-i`` decodes the whole file up to the start point, so a
    clip three hours into a VOD would decode three hours of video. Seeking only
    before ``-i`` is fast but can be imprecise on VFR recordings and files with
    unusual timestamps. Doing both keeps renders fast and accurate.
    """

    input_seek = max(0.0, start - SEEK_LEAD_IN_SECONDS)
    return round(input_seek, 3), round(start - input_seek, 3)


def _render_command(
    source: Path,
    output: Path,
    *,
    start: float,
    duration: float,
    video_filter: str,
    include_audio: bool,
) -> list[str]:
    """Build a timestamp-tolerant FFmpeg render command."""

    input_seek, output_seek = _split_seek(start)
    command = [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-loglevel",
        "error",
        "-fflags",
        "+genpts",
        "-ss",
        str(input_seek),
        "-i",
        str(source),
        "-ss",
        str(output_seek),
        "-t",
        str(duration),
        "-map",
        "0:v:0",
        "-vf",
        video_filter,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-fps_mode",
        "cfr",
        "-preset",
        "veryfast",
        "-crf",
        "27",
    ]
    if include_audio:
        command.extend(
            [
                "-map",
                "0:a:0?",
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-af",
                "aresample=async=1:first_pts=0",
            ]
        )
    else:
        command.append("-an")
    command.extend(
        [
            "-avoid_negative_ts",
            "make_zero",
            "-movflags",
            "+faststart",
            str(output),
        ]
    )
    return command


def _copy_command(
    source: Path,
    output: Path,
    *,
    start: float,
    duration: float,
) -> list[str]:
    """Build a no-transcode fallback for unusual source containers.

    Stream copy can only cut on keyframes anyway, so a single fast input seek
    is used; the clip may start up to one keyframe interval early.
    """

    return [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-loglevel",
        "error",
        "-ss",
        str(start),
        "-i",
        str(source),
        "-t",
        str(duration),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
        "-avoid_negative_ts",
        "make_zero",
        "-movflags",
        "+faststart",
        str(output),
    ]


def render_clip(
    source: Path,
    output: Path,
    *,
    start_seconds: float,
    duration_seconds: float,
    orientation: str = "vertical",
    caption: str = "",
) -> dict[str, Any]:
    """Render a social-ready clip with FFmpeg."""

    if orientation not in {"vertical", "landscape"}:
        raise VideoProcessingError("Orientation must be vertical or landscape.")
    start = max(0.0, float(start_seconds))
    # The UI requests at least five seconds, but a short test upload may be
    # shorter. FFmpeg can still render that media without padding it.
    duration = min(max(0.5, float(duration_seconds)), 60.0)
    output.parent.mkdir(parents=True, exist_ok=True)

    if orientation == "vertical":
        video_filter = (
            "scale=720:1280:force_original_aspect_ratio=increase,"
            "crop=720:1280"
        )
    else:
        video_filter = "scale=1280:-2:force_original_aspect_ratio=decrease"

    caption_file: Path | None = None
    if caption.strip():
        font_file = _font_file()
        if not font_file:
            # Previously the caption was silently dropped, which looked like a
            # successful render. Tell the user how to fix it instead.
            raise VideoProcessingError(
                "No caption font was found. Set CAPTION_FONT_FILE to a .ttf font "
                "file, or render without a caption."
            )
        caption_file = output.with_suffix(".caption.txt")
        caption_file.write_text(caption.strip(), encoding="utf-8")
        video_filter += (
            f",drawtext=fontfile='{_filter_path(font_file)}'"
            f":textfile='{_filter_path(caption_file)}'"
            # Treat the caption as plain text; otherwise "%" starts a filter code.
            ":expansion=none"
            ":fontcolor=white:fontsize=38:line_spacing=8:" 
            "x=(w-text_w)/2:y=h-text_h-70:box=1:boxcolor=black@0.65:boxborderw=18"
        )

    warning: str | None = None
    command = _render_command(
        source,
        output,
        start=start,
        duration=duration,
        video_filter=video_filter,
        include_audio=True,
    )
    try:
        _run(command)
    except VideoProcessingError as audio_error:
        # Some screen-recording MP4s contain audio timestamps that end before
        # the first video frame. A silent fallback still produces a usable
        # social clip instead of returning a zero-frame FFmpeg log.
        output.unlink(missing_ok=True)
        try:
            _run(
                _render_command(
                    source,
                    output,
                    start=start,
                    duration=duration,
                    video_filter=video_filter,
                    include_audio=False,
                )
            )
            warning = "The audio could not be processed, so this clip is silent."
            logger.warning("Rendered without audio: %s", audio_error)
        except VideoProcessingError as video_error:
            output.unlink(missing_ok=True)
            try:
                _run(_copy_command(source, output, start=start, duration=duration))
                warning = (
                    "FFmpeg could not edit this video, so this is an unedited copy "
                    "without the chosen format or caption."
                )
                logger.warning("Fell back to an unedited copy: %s", video_error)
            except VideoProcessingError as copy_error:
                raise VideoProcessingError(
                    "FFmpeg could not render this video. "
                    f"Video-only attempt: {video_error} "
                    f"Direct-copy attempt: {copy_error}"
                ) from audio_error
    finally:
        if caption_file:
            caption_file.unlink(missing_ok=True)

    if not output.exists() or output.stat().st_size == 0:
        raise VideoProcessingError("FFmpeg did not produce a usable clip.")
    try:
        output_metadata = probe_media(output)
    except VideoProcessingError as exc:
        raise VideoProcessingError(
            f"FFmpeg created an unreadable clip: {exc}"
        ) from exc
    if output_metadata["duration_seconds"] <= 0:
        raise VideoProcessingError("FFmpeg created a clip with no video duration.")
    return {
        "size_bytes": output.stat().st_size,
        "orientation": orientation,
        "start_seconds": round(start, 3),
        "duration_seconds": output_metadata["duration_seconds"],
        "warning": warning,
    }


def remux_to_mp4(source: Path, output: Path) -> None:
    """Repackage a captured MPEG-TS moment as MP4 without re-encoding."""

    output.parent.mkdir(parents=True, exist_ok=True)
    try:
        _run(
            [
                "ffmpeg",
                "-y",
                "-nostdin",
                "-loglevel",
                "error",
                "-fflags",
                "+genpts+discardcorrupt",
                "-i",
                str(source),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0?",
                "-c",
                "copy",
                "-avoid_negative_ts",
                "make_zero",
                "-movflags",
                "+faststart",
                str(output),
            ]
        )
    except VideoProcessingError:
        output.unlink(missing_ok=True)
        raise
    if not output.exists() or output.stat().st_size == 0:
        output.unlink(missing_ok=True)
        raise VideoProcessingError("FFmpeg did not produce an MP4 for this moment.")


def copy_upload(source, destination: Path, max_bytes: int) -> int:
    """Copy an UploadFile-like object while enforcing a size limit."""

    destination.parent.mkdir(parents=True, exist_ok=True)
    total = 0
    with destination.open("wb") as target:
        while True:
            chunk = source.file.read(1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                destination.unlink(missing_ok=True)
                raise VideoProcessingError(
                    f"The video is too large. The current limit is {max_bytes // (1024 * 1024)} MB."
                )
            target.write(chunk)
    return total


def remove_media(path: Path) -> None:
    """Remove a media file if it exists."""

    if path.exists():
        path.unlink()

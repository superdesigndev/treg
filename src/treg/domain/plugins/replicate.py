"""Replicate reports video duration and reference charges on the completed prediction."""

from __future__ import annotations

from . import Answer, Request, at


def _duration(request: Request, maximum: int, default: int) -> int:
    value = (at(request.body, "input") or {}).get("duration", default)
    return value if type(value) is int and 1 <= value <= maximum else maximum


def video_held(request: Request) -> int:
    # P-Video ignores duration when given an audio track and can choose its own length.
    return 20 if at(request.body, "input", "audio") else _duration(request, 20, 20)


def avatar_held(request: Request) -> int:
    return 180


def motion_held(request: Request) -> int:
    return 10 if at(request.body, "input", "character_orientation") in (None, "image") else 30


def video_seconds(request: Request, answer: Answer) -> int | float | None:
    seconds = at(answer.body, "metrics", "video_output_duration_seconds")
    if type(seconds) in (int, float) and 0 < seconds <= 180:
        return seconds
    return None


def _references(mode: str, resolution: str, seconds: int | float, images: int,
                video: int | float, audio: int | float) -> dict:
    return {f"{mode}_{resolution}": seconds, f"{mode}_images": images,
            "video_480p_" + mode if resolution == "480p" else "video": video,
            f"{mode}_audio": audio}


def references_held(request: Request) -> dict:
    data = at(request.body, "input") or {}
    mode = data.get("mode", "speed")
    resolution = data.get("resolution", "768p")
    images = len(data.get("image") or [])
    images += sum(bool(data.get(key)) for key in ("first_frame_image", "last_frame_image"))
    seconds = 15 if data.get("keep_audio") else _duration(request, 15, 5)
    return _references(mode, resolution, seconds,
                       images, 15 if data.get("video") else 0, 15 if data.get("audio") else 0)


def references_billed(request: Request, answer: Answer) -> dict | None:
    metrics = at(answer.body, "metrics") or {}
    seconds = video_seconds(request, answer)
    images = metrics.get("image_input_count")
    video = metrics.get("reference_video_seconds")
    audio = metrics.get("reference_audio_seconds")
    if not seconds or seconds > 15 or type(images) is not int or not 0 <= images <= 9:
        return None
    if not all(type(n) in (int, float) and 0 <= n <= 15 for n in (audio, video)):
        return None
    return _references(metrics.get("mode_requested", metrics.get("mode")), metrics.get("resolution_target"),
                       seconds, images, video, audio)


def h3_held(request: Request) -> int:
    # H3 includes reference video seconds in video_output_duration_seconds.
    inputs = 15 if at(request.body, "input", "reference_video_urls") else 0
    return inputs + _duration(request, 15, 5)

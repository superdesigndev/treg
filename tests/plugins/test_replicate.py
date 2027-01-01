import json

import pytest

from treg.application.call import cost
from treg.domain.catalog import store
from treg.domain.plugins import Answer, Request, replicate


def request(**inputs):
    return Request(method="POST", query={}, body={"input": inputs})


def prediction(**metrics):
    return Answer(status=200, headers={}, raw=b"", body={"metrics": metrics})


def test_media_controls_the_duration_hold():
    assert replicate.video_held(request(duration=4)) == 4
    assert replicate.video_held(request(duration=4, audio="track")) == 20
    assert replicate.video_held(request()) == 20
    assert replicate.avatar_held(request(voice_script="Hello")) == 180
    assert replicate.motion_held(request()) == 10
    assert replicate.motion_held(request(character_orientation="video")) == 30


@pytest.mark.parametrize("seconds", [None, False, 0, -1, "5", 181])
def test_missing_or_invalid_duration_keeps_the_hold(seconds):
    assert replicate.video_seconds(request(), prediction(video_output_duration_seconds=seconds)) is None


def test_reference_input_and_output_are_separate_charges():
    req = request(mode="cost", resolution="480p", duration=5, image=["a"], video=["b"], audio=["c"])
    assert replicate.references_held(req) == {
        "cost_480p": 5, "cost_images": 1, "video_480p_cost": 15, "cost_audio": 15,
    }
    result = prediction(mode="cost", resolution_target="480p", video_output_duration_seconds=5,
                        image_input_count=1, reference_video_seconds=4, reference_audio_seconds=2.5)
    assert replicate.references_billed(req, result) == {
        "cost_480p": 5, "cost_images": 1, "video_480p_cost": 4, "cost_audio": 2.5,
    }
    assert replicate.references_billed(req, prediction(video_output_duration_seconds=5)) is None


def test_terminal_duration_uses_the_frozen_rate_after_polling():
    cat = store.load()
    ep = cat.by_id["replicate.video-gen.kling-3-motion-control"]
    hold, _, _, terms = cost.price(ep, cat, {"body": {"input": {"mode": "std"}}})
    basis = cost.persisted(cost.basis(cat, ep, hold, terminal=True), terms)
    assert hold == 700_000
    result = {"metrics": {"video_output_duration_seconds": 4.5}}
    assert cost.settle_terminal(json.loads(json.dumps(basis)), "success", result) == 315_000
    assert cost.settle_terminal(basis, "success", {}) == hold


def test_h3_counts_reference_seconds_once():
    assert replicate.h3_held(request(duration=4)) == 4
    assert replicate.h3_held(request(duration=4, reference_video_urls=["clip"])) == 19
    assert replicate.video_seconds(request(), prediction(video_output_duration_seconds=9)) == 9


def test_reference_holds_cover_keyframes_and_audio_override():
    held = replicate.references_held(request(image=["a"], first_frame_image="b", last_frame_image="c",
                                             audio=["d"], keep_audio=True, duration=5))
    assert held == {"speed_768p": 15, "speed_images": 3, "video": 0, "speed_audio": 15}
    assert replicate.references_held(request(image=["a"]))["speed_768p"] == 5
    assert replicate.h3_held(request()) == 5

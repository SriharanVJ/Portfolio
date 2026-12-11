# ##############################
# # MURF TURN DETECTION TESTS ###
# ##############################
"""§6: Murf end-of-turn smoothing — the continuer-word hold, hold extension
when the user keeps talking, cancellation, the duplicate-final window, and
the echo guard used for barge-in detection during playback."""
import asyncio
import time

import pytest

import stt_murf
from stt_murf import (
    _looks_unfinished,
    _is_user_barge_in,
    _schedule_turn,
    extend_turn_hold,
    cancel_pending_turn,
    _norm_text,
)


def _state(spawn) -> dict:
    return {"spawn_answer": spawn, "turn_timer": None, "held_texts": []}


class TestContinuerHeuristic:
    def test_finished_questions(self):
        assert not _looks_unfinished("what are his skills")
        assert not _looks_unfinished("tell me about his projects and his experience")
        assert not _looks_unfinished("")
        assert not _looks_unfinished("hello there")

    def test_unfinished_questions(self):
        assert _looks_unfinished("tell me about his projects and")
        assert _looks_unfinished("so what")
        assert _looks_unfinished("does he know")
        assert _looks_unfinished("he worked with python and")

    def test_barge_in_vs_echo(self):
        answer = "He is a Python developer. He builds voice AI."
        # genuinely new speech during playback -> barge-in
        assert _is_user_barge_in("what is his email", answer)
        assert _is_user_barge_in("stop", answer)
        # echo of the bot's own words (any case/punctuation) -> not a barge-in
        assert not _is_user_barge_in("he is a python developer", answer)
        assert not _is_user_barge_in("He is a Python developer!", answer)
        assert not _is_user_barge_in("he builds voice ai", answer)
        # empty transcript is never a barge-in
        assert not _is_user_barge_in("", answer)

    def test_norm_text(self):
        assert _norm_text("He is a Python developer!") == "he is a python developer"


class TestScheduleTurn:
    def test_finished_text_fires_immediately(self):
        calls = []

        async def run():
            state = _state(calls.append)
            _schedule_turn(state, ["what are his skills"])
            await asyncio.sleep(0.05)
            assert calls == ["what are his skills"]
            assert state["turn_timer"] is None
            assert state["held_texts"] == []

        asyncio.run(run())

    def test_unfinished_text_holds_then_fires(self, monkeypatch):
        monkeypatch.setattr(stt_murf, "TURN_HOLD_SECONDS", 0.05)
        calls = []

        async def run():
            state = _state(calls.append)
            _schedule_turn(state, ["tell me about his projects and"])
            await asyncio.sleep(0.01)
            assert calls == []  # still on hold
            await asyncio.sleep(0.1)
            assert calls == ["tell me about his projects and"]

        asyncio.run(run())

    def test_newer_final_supersedes_the_hold(self, monkeypatch):
        # a second final arriving during the hold re-arms the timer — the first
        # one must never fire separately (no duplicate answers)
        monkeypatch.setattr(stt_murf, "TURN_HOLD_SECONDS", 0.1)
        calls = []

        async def run():
            state = _state(calls.append)
            _schedule_turn(state, ["so what"])
            await asyncio.sleep(0.02)
            # the follow-up final carries the continuation; merged text answers once
            _schedule_turn(state, (state["held_texts"] or []) + ["so what languages does he know"])
            await asyncio.sleep(0.05)
            assert calls == ["so what so what languages does he know"]

        asyncio.run(run())

    def test_speech_start_extends_the_hold(self, monkeypatch):
        # §6: the user kept talking during the hold — the follow-up final must
        # merge into ONE turn instead of the hold firing early
        monkeypatch.setattr(stt_murf, "TURN_HOLD_SECONDS", 0.15)
        calls = []

        async def run():
            state = _state(calls.append)
            _schedule_turn(state, ["tell me about his projects and"])
            await asyncio.sleep(0.05)  # half the hold elapsed
            extend_turn_hold(state)   # client Silero VAD: speech continues
            await asyncio.sleep(0.12)  # original hold would have fired by now
            assert calls == [], "extended hold must not fire at the original deadline"
            # the continuing final arrives and merges
            _schedule_turn(state, (state["held_texts"] or []) + ["his skills and experience"])
            await asyncio.sleep(0.05)
            assert calls == ["tell me about his projects and his skills and experience"]

        asyncio.run(run())

    def test_cancel_pending_turn(self, monkeypatch):
        monkeypatch.setattr(stt_murf, "TURN_HOLD_SECONDS", 0.05)
        calls = []

        async def run():
            state = _state(calls.append)
            _schedule_turn(state, ["so what"])
            cancel_pending_turn(state)
            await asyncio.sleep(0.1)
            assert calls == []
            assert state["turn_timer"] is None
            assert state["held_texts"] == []

        asyncio.run(run())

    def test_duplicate_final_within_window_dropped(self, monkeypatch):
        # Murf re-delivers the same final occasionally; a duplicate must not
        # spawn a second answer for the same question
        monkeypatch.setattr(stt_murf, "TURN_HOLD_SECONDS", 0.0)
        monkeypatch.setattr(stt_murf, "DUPLICATE_TURN_WINDOW", 5.0)
        calls = []

        async def run():
            state = _state(calls.append)
            state["last_spawned_turn"] = ("what are his skills", time.monotonic() - 1.0)
            _schedule_turn(state, ["what are his skills"])
            await asyncio.sleep(0.05)
            assert calls == [], "duplicate final must be dropped"

        asyncio.run(run())

    def test_duplicate_final_outside_window_answers(self, monkeypatch):
        monkeypatch.setattr(stt_murf, "TURN_HOLD_SECONDS", 0.0)
        monkeypatch.setattr(stt_murf, "DUPLICATE_TURN_WINDOW", 5.0)
        calls = []

        async def run():
            state = _state(calls.append)
            state["last_spawned_turn"] = ("what are his skills", time.monotonic() - 10.0)
            _schedule_turn(state, ["what are his skills"])
            await asyncio.sleep(0.05)
            assert calls == ["what are his skills"], "an old repeat is a genuine new question"

        asyncio.run(run())

    def test_hold_duration_recorded_for_timing_log(self, monkeypatch):
        monkeypatch.setattr(stt_murf, "TURN_HOLD_SECONDS", 0.05)
        calls = []

        async def run():
            state = _state(calls.append)
            _schedule_turn(state, ["so what"])
            await asyncio.sleep(0.1)
            assert calls
            assert isinstance(state.get("stt_hold_s"), float)
            assert state["stt_hold_s"] >= 0.04

        asyncio.run(run())

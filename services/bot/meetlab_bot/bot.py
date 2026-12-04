import asyncio
import json
import os
import re
import sys
import time
import uuid as _uuid_mod
from dataclasses import replace
from datetime import datetime, timezone

from loguru import logger
from PIL import Image

from livekit import rtc

from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InterruptionFrame,
    InterruptionTaskFrame,
    LLMFullResponseStartFrame,
    MetricsFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    UserAudioRawFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import TextAggregationMetricsData, TTFBMetricsData
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.turns.user_mute import BaseUserMuteStrategy
from pipecat.observers.loggers.metrics_log_observer import MetricsLogObserver
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker, ProcessorUnusablePolicy
from pipecat.workers.runner import WorkerRunner
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMAssistantAggregatorParams,
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.utils.context.llm_context_summarization import LLMAutoContextSummarizationConfig, LLMContextSummaryConfig
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.tts_service import TextAggregationMode
from pipecat.services.deepgram.stt import DeepgramSTTService
from pipecat.services.openai.stt import OpenAIRealtimeSTTService, OpenAIRealtimeSTTSettings
from pipecat.transports.livekit.transport import LiveKitParams, LiveKitTransport  # one resampler per participant (F11, 1.13+)
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from meetlab_bot import audio_tracks
from meetlab_core.config import load_config, require
from meetlab_core.db.config_loader import load_bot_config
from meetlab_core.heartbeat import beat_forever
from meetlab_bot.presence import humans, wait_until_empty
from meetlab_core.sessions import end
from meetlab_core.db.engine import AsyncSessionLocal
from meetlab_core.db.models import Conversation, MediaFile, Speaker, Utterance
from meetlab_core.turns import (
    FORMAT_INSTRUCTIONS, RESPONSE_FORMAT, BotReply, assistant_message, parse_turns, user_message,
)
from meetlab_bot.floor_room import FloorRoom
from meetlab_bot.interruption import InterruptionTracker
from meetlab_bot.study_support import closing_due, speaker_meta
from meetlab_bot.turn_latency import TurnLatency
from meetlab_bot.session_end import PlaybackClock, SessionEnd, after_limit_utterance, close_with_retries
from meetlab_bot.multi_speaker_stt import MultiSpeakerSTT, SpeakerLabelInjector
from meetlab_bot.speech_onset_vad import build_speech_onset_silero
from meetlab_bot.runner_types import LiveKitRunnerArguments

_STT_DELAY_VALUES = frozenset({"minimal", "low", "medium", "high", "xhigh"})

# Silence, in ms, after which a participant's VAD closes a speech segment. This is
# the first half of the turn-end window; user_speech_timeout_ms is the second.
# (A `vad_stop_secs` column used to sit here doing nothing at all; removed
# 2026-08-10, see v1.0.0:docs/distillation-audit.md.)
#
# The pilot ran at 100ms, which is far shorter than an ordinary thinking pause, so
# a single sentence was chopped into as many as 31 fragments and the bot cut people
# off mid-thought. 450ms survives a normal pause while still feeling responsive.
# Used when a config row has no explicit value; the DB column default matches.
_DEFAULT_ENDPOINTING_MS = 450

# Extra silence the turn aggregator waits after VAD reports the speaker stopped,
# before committing the turn. This ADDS to the endpointing window — a turn ends
# after roughly _DEFAULT_ENDPOINTING_MS + USER_SPEECH_TIMEOUT of quiet.
#
# Calibrated against real pilot audio rather than guessed. Running production's
# own Silero analyzer over three participants from 2026-07-30 (407 intra-speaker
# silences) and comparing predicted segments against the 80 turns they actually
# took:
#
#     effective silence   segments   vs 80 real turns
#              450 ms         107        1.34x   over-splits
#              600 ms          91        1.14x
#              750 ms          78        0.97x   <- matches reality
#             1050 ms          61        0.76x   merges separate turns
#
# The pause (stt_endpointing_ms, 450) is what splits turns: each speaker's VAD closes the
# segment, then the transcript arrives, and only then does the aggregator wait this long.
# It was assumed to add up to 750 ms; B4 (2026-10-05) measured that it doesn't: the wait
# can't join fragments (the next words need their own pause first), so it only delays the
# reply. 300 → 50 ms: 0.24 s faster, fragmentation unchanged. 450 over-splits (1.34x, the
# cheap direction); smart turn is the fix. See tests/integration/test_turn_calibration.py.
_DEFAULT_USER_SPEECH_TIMEOUT_MS = 50



def _user_speech_timeout_secs(bot_config) -> float:
    """Aggregator wait, in seconds, from config — falling back to the default.

    Config-driven so the turn-end window can be tuned against live conversations
    without a deploy. Remember it ADDS to stt_endpointing_ms; judge changes by the
    sum, not this value alone (tests/integration/test_turn_calibration.py).
    """
    ms = getattr(bot_config, "user_speech_timeout_ms", None) or _DEFAULT_USER_SPEECH_TIMEOUT_MS
    return ms / 1000.0

# ── Phase 1 diagnostics tunables ─────────────────────────────────────────────
# stt_ms above this is logged + counted as a spike so we can capture the
# conditions (queue depth, model, length) when extreme latency occurs.
_STT_SPIKE_THRESHOLD_MS = float(os.getenv("STT_SPIKE_THRESHOLD_MS", "2000"))
# Word-overlap above this between a user transcript and recent bot TTS flags a
# likely speaker re-capture (browser AEC failure). Heuristic, not exact.
_SELF_ECHO_SIMILARITY = float(os.getenv("STT_SELF_ECHO_SIMILARITY", "0.65"))
# How many recent bot utterances to compare incoming user transcripts against.
_RECENT_BOT_TEXT_WINDOW = 5


_WORD_RE = re.compile(r"[a-z0-9]+")


def _normalize_words(text: str) -> list[str]:
    """Lowercase word tokens, stripping punctuation."""
    return _WORD_RE.findall((text or "").lower())


def _text_similarity(a: str, b: str) -> float:
    """Word-level Jaccard similarity in [0, 1]; 0 if either side is empty.

    Cheap self-echo heuristic: a user transcript that overlaps heavily with
    recent bot TTS text is likely the bot's own voice re-captured by a speaker.
    """
    wa, wb = set(_normalize_words(a)), set(_normalize_words(b))
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


class _OpenAIRealtimeSTT(OpenAIRealtimeSTTService):
    """OpenAIRealtimeSTTService extended with transcription delay support.

    Pipecat 1.2.1 does not expose the `delay` field from OpenAI's realtime
    transcription API. This subclass injects it into the session.update
    payload when provided, so callers can tune latency vs accuracy tradeoffs.
    """

    def __init__(self, *, transcription_delay: str | None = None, **kwargs):
        super().__init__(**kwargs)
        self._transcription_delay = transcription_delay

    async def _send_session_update(self):
        if not self._transcription_delay:
            return await super()._send_session_update()

        # Replicate parent payload and inject delay into transcription dict.
        # Only gpt-realtime-whisper supports this field.
        from pipecat.services.openai.stt import OPENAI_SAMPLE_RATE

        settings: OpenAIRealtimeSTTSettings = self._settings
        transcription: dict = {"model": settings.model, "delay": self._transcription_delay}

        language_code = self._language_to_code(settings.language) if settings.language else None
        if language_code:
            transcription["language"] = language_code
        if settings.prompt:
            transcription["prompt"] = settings.prompt

        input_audio: dict = {
            "format": {"type": "audio/pcm", "rate": OPENAI_SAMPLE_RATE},
            "transcription": transcription,
        }

        if self._turn_detection is False:
            input_audio["turn_detection"] = None
        elif self._turn_detection is not None:
            input_audio["turn_detection"] = self._turn_detection

        if settings.noise_reduction:
            input_audio["noise_reduction"] = {"type": settings.noise_reduction}

        await self._ws_send({
            "type": "session.update",
            "session": {"type": "transcription", "audio": {"input": input_audio}},
        })


def _build_vad_processor(bot_config, vad_handlers=None, pause_handlers=None):
    """Per-participant Silero VADProcessor for segmented STT chains.

    stop_secs mirrors Deepgram's endpointing_ms so stt_ms numbers stay
    comparable across providers.

    The analyzer also reports its QUIET -> STARTING edge when vad_handlers is
    given. That edge is the interruption signal: the earliest moment this analyzer
    will admit someone is talking, several frames before the SPEAKING transition
    the STT segments on. See speech_onset_vad.py.
    """
    from pipecat.audio.vad.vad_analyzer import VADParams
    from pipecat.processors.audio.vad_processor import VADProcessor

    endpointing_ms = getattr(bot_config, "stt_endpointing_ms", _DEFAULT_ENDPOINTING_MS) or _DEFAULT_ENDPOINTING_MS
    analyzer = build_speech_onset_silero(VADParams(stop_secs=endpointing_ms / 1000))
    if vad_handlers is not None:
        on_detected, on_cleared = vad_handlers
        analyzer.set_onset_handlers(on_detected=on_detected, on_cleared=on_cleared)
    if pause_handlers is not None:
        on_paused, on_resumed = pause_handlers
        analyzer.set_pause_handlers(on_paused=on_paused, on_resumed=on_resumed)
    return VADProcessor(vad_analyzer=analyzer)


def make_speech_onset_handler(tracker, enqueue_frame):
    """Handler for real per-participant speech onset — makes the bot actually yield.

    RC3 from the Jul/Aug 2026 pilot: talk-over was measured in detail (52 events,
    up to 4743ms of the bot carrying on after someone else started) and nothing
    ever acted on it. We shipped the gauge and skipped the brake.

    Why this signal rather than Pipecat's built-in path
    --------------------------------------------------
    The usual route is transport VAD -> UserStartedSpeakingFrame -> interruption.
    Not available here: the 0.0.x-era ``allow_interruptions`` and
    ``interruption_strategies`` fields on PipelineParams do not exist (1.4.0, 1.12.0),
    and most published examples still assume they do.

    A transport-level ``vad_analyzer`` would also be the worse option even if it
    worked: MultiSpeakerSTT already runs per-participant VAD, so we have onset
    attributed to a *specific speaker*, while a transport analyzer would re-run
    VAD over the mixed stream to produce an unattributed signal.

    So we request the interruption ourselves. We push an InterruptionTaskFrame
    *upstream* rather than an InterruptionFrame downstream, because the task
    handles the two differently: queue_frame() puts a downstream frame on
    _push_queue, a plain FIFO that the interruption then waits in. An upstream
    InterruptionTaskFrame reaches PipelineWorker._source_push_frame, which injects
    the InterruptionFrame straight into the pipeline — pipeline/worker.py calls this
    out explicitly as "bypassing the push queue".

    From there every FrameProcessor treats InterruptionFrame as a SystemFrame and
    cancels in-flight work (frame_processor.py: InterruptionFrame ->
    _start_interruption), which stops LLM generation and TTS mid-sentence, and
    LiveKitOutputTransport clears the AudioSource queue so audio already handed to
    LiveKit is dropped instead of played out.

    ``enqueue_frame`` is an async callable taking one frame, or None before the
    PipelineWorker exists. The handler never raises: it runs inside frame
    processing, so losing an interruption is bad but killing the audio path for
    the rest of the session is worse.
    """

    async def _on_speech_onset(sid: str) -> None:
        should_yield = tracker.user_onset(time.monotonic(), sid)
        if not should_yield or enqueue_frame is None:
            return
        try:
            await enqueue_frame(InterruptionTaskFrame(), FrameDirection.UPSTREAM)
            logger.info(f"Interruption: yielding to {sid} — cancelling bot output")
        except Exception as e:
            logger.warning(f"failed to interrupt bot output for {sid}: {e}")

    return _on_speech_onset


def build_user_aggregator_params(bot_config=None, session_end=None):
    """User-turn aggregation params — how the bot decides you have finished talking.

    This is the single most consequential setting in the pipeline. Getting it
    wrong cost us the Jul/Aug 2026 pilot: 49% of turns took over three seconds
    and the median substantive answer waited 5.2s. See
    v1.0.0:docs/pilot-postmortem-2026-08.md (RC1).

    Why the defaults cannot work here
    ---------------------------------
    Pipecat's default stop strategy is TurnAnalyzerUserTurnStopStrategy, an ONNX
    smart-turn model that decides the user has finished by analysing *audio*. Our
    pipeline never gives the aggregator any: MultiSpeakerSTT consumes every
    UserAudioRawFrame to route it to a per-participant STT and deliberately does
    not forward it downstream. So the analyzer is starved, never fires, and every
    single turn falls through to `user_turn_stop_timeout` — 5.0s by default.

    That is why the fix is a different *strategy*, not merely a smaller timeout,
    and why passing a `vad_analyzer` here would not help either: the VADController
    it builds would be starved of the same audio.

    What we use instead
    -------------------
    SpeechTimeoutUserTurnStopStrategy ends the turn a short pause after the user
    stops speaking, driven by signals this pipeline does deliver — the
    VADUserStoppedSpeakingFrame emitted by each per-participant VAD chain, with a
    fallback that measures inactivity since the last transcript and rearms on each
    new one. A mid-sentence pause therefore extends the turn instead of ending it.

    `user_turn_stop_timeout` stays as a backstop for the case where no strategy
    fires at all, but at 1.5s rather than 5.0s: it should be an emergency exit,
    not the normal path it silently became.
    """
    from pipecat.turns.user_stop import SpeechTimeoutUserTurnStopStrategy
    from pipecat.turns.user_turn_strategies import (
        UserTurnStrategies,
        default_user_turn_start_strategies,
    )

    return LLMUserAggregatorParams(
        # Deliberately None: the aggregator receives no audio, so a VAD analyzer
        # here would build a controller that never sees a sample.
        vad_analyzer=None,
        user_turn_strategies=UserTurnStrategies(
            start=default_user_turn_start_strategies(),
            stop=[SpeechTimeoutUserTurnStopStrategy(
                user_speech_timeout=_user_speech_timeout_secs(bot_config)
            )],
        ),
        user_turn_stop_timeout=1.5,
        # From the session limit on, nobody starts a new reply or cuts one off (session_end.py).
        user_mute_strategies=[_SessionEndMute(session_end)] if session_end else [],
    )


class _SessionEndMute(BaseUserMuteStrategy):
    def __init__(self, session_end):
        super().__init__()
        self._end = session_end

    async def process_frame(self, frame) -> bool:
        await super().process_frame(frame)
        return self._end.muted


def _build_parakeet_chain(bot_config, vad_handlers=None):
    """Parakeet chain: (VADProcessor, NemotronHTTPSTTService). A segmented STT transcribes only
    the audio between VAD start/stop, so the chain carries its own VADProcessor (per-participant
    audio never passes the transport's VAD). The tail POSTs each segment to NEMOTRON_STT_URL:
    our CPU server (stt-cpu) or the GPU NIM (infra/stack/runner.tf)."""
    from meetlab_bot.nemotron_stt import NemotronHTTPSTTService, nemotron_stt_url

    stt = NemotronHTTPSTTService(base_url=nemotron_stt_url(), model=bot_config.stt_model)
    # The pause starts the transcription; the silence wait then runs alongside it.
    vad = _build_vad_processor(bot_config, vad_handlers, (stt.speech_paused, stt.speech_resumed))
    return _link_chain(bot_config, vad, stt)


def _link_chain(bot_config, vad, stt):
    """A person's segmented chain: VAD → STT, or VAD → their smart-turn gate → STT when the
    room ends turns by smart turn (smart_turn.py); the gate's verdict goes to their collector."""
    from meetlab_bot.smart_turn import effective_turn_detection
    if effective_turn_detection(getattr(bot_config, "turn_detection", "silence"), bot_config.stt_model) != "smart_turn":
        vad.link(stt)
        return (vad, stt)
    from meetlab_bot.smart_turn import SmartTurnGate, TurnVerdict
    verdict = TurnVerdict(wait_secs=(getattr(bot_config, "smart_turn_wait_ms", 3000) or 3000) / 1000)
    gate = SmartTurnGate(verdict)
    vad.link(gate)
    gate.link(stt)
    return (vad, stt, verdict)


def _apply_stt_model_override(bot_config):
    """Force the bot's STT model regardless of the DB config, when STT_MODEL_OVERRIDE is set.

    The stack sets it from which speech server runs (infra/stack/runner.tf: Parakeet on our
    CPU server or GPU, else Deepgram); the local stack mirrors that with its own stt-cpu. Applied
    only to the running bot, not to the /config store/API, which reflects what's persisted.
    """
    override = (os.environ.get("STT_MODEL_OVERRIDE") or "").strip()
    if override and override != bot_config.stt_model:
        logger.info(f"STT_MODEL_OVERRIDE active: {bot_config.stt_model} → {override}")
        return replace(bot_config, stt_model=override)
    return bot_config


def _build_stt(bot_config, openai_api_key: str, deepgram_api_key: str | None):
    """Instantiate the STT service based on stt_model prefix.

    Models starting with 'gpt-' use OpenAI Realtime STT; 'parakeet-' returns a
    (VADProcessor, NemotronHTTPSTTService) chain; everything else (nova-*) uses Deepgram.
    """
    if bot_config.stt_model.startswith("gpt-"):
        return _OpenAIRealtimeSTT(
            api_key=openai_api_key,
            turn_detection=False,  # our local VAD decides turns (server VAD was removed)
            transcription_delay=bot_config.stt_delay,
            settings=_OpenAIRealtimeSTT.Settings(
                model=bot_config.stt_model,
                noise_reduction="near_field",
            ),
        )
    if bot_config.stt_model.startswith("parakeet-"):
        return _build_parakeet_chain(bot_config)
    # Deepgram path — disable server endpointing so local Silero VAD drives commits
    if not deepgram_api_key:
        raise ValueError("DEEPGRAM_API_KEY is required for Deepgram STT models")
    return DeepgramSTTService(
        api_key=deepgram_api_key,
        settings=DeepgramSTTService.Settings(
            model=bot_config.stt_model,
            endpointing=False,
        ),
    )


_AVATAR_PATH = os.path.join(os.path.dirname(__file__), "avatar.png")
_avatar_tasks: set = set()


async def _publish_avatar(room: rtc.Room) -> None:
    img = Image.open(_AVATAR_PATH).convert("RGBA")
    w, h = img.size
    frame = rtc.VideoFrame(w, h, rtc.VideoBufferType.RGBA, img.tobytes())
    source = rtc.VideoSource(w, h)

    track = rtc.LocalVideoTrack.create_video_track("avatar", source)
    await room.local_participant.publish_track(track)
    logger.info("Avatar video track published")

    async def _frame_loop():
        try:
            while True:
                source.capture_frame(frame)
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass

    task = asyncio.create_task(_frame_loop())
    _avatar_tasks.add(task)
    task.add_done_callback(_avatar_tasks.discard)


logger.remove()
# INFO: Pipecat's DEBUG lines print each transcript and each reply, and what people say is
# study data, which must not reach the logs. LOG_LEVEL=DEBUG is for the local stack only.
def _without_unspoken_reply(record) -> bool:
    """Pipecat's TTS warns with the whole sentence it could not speak when the voice service
    has failed (tts_service.py): keep the warning, drop the sentence."""
    head, found, _ = record["message"].partition("not speaking [")
    if found:
        record["message"] = head + "not speaking"
    return True


logger.add(sys.stderr, level=(os.getenv("LOG_LEVEL") or "INFO").upper(), filter=_without_unspoken_reply)


async def _finalize_conversation(session_id: str, status: str) -> None:
    """Write a conversation's terminal status + ended_at, resilient to cancellation.

    Conversation.status would otherwise stay stuck on 'running' if the bot task is
    cancelled mid-write — an empty room fires leave_when_empty → task.cancel(), and a
    plain `await` inside the shutdown path can be interrupted
    before the UPDATE commits. The write runs inside asyncio.shield so a cancellation
    of the surrounding bot() coroutine cannot abort the commit; if our await is the
    one cancelled, we still wait for the shielded write to finish before re-raising.
    """
    async def _write() -> None:
        # Compare-and-set (sessions.py): a session the sweep or Stop already ended keeps its status.
        async with AsyncSessionLocal() as db, db.begin():
            await end(db, [session_id], {"completed": "finished", "error": "crashed"}[status])

    write_task = asyncio.ensure_future(_write())
    try:
        await asyncio.shield(write_task)
    except asyncio.CancelledError:
        await write_task  # shielded write is still running — let it commit
        raise
    except Exception as e:
        logger.error(f"Failed to finalize conversation {session_id}: {e}")


def _require_stt_backend(bot_config) -> None:
    """Fail at setup, not silently per turn: a parakeet-* model with no NIM URL posts
    every utterance to a bare /v1/audio/transcriptions and the bot never replies."""
    if bot_config.stt_model.startswith("parakeet-") and not os.environ.get("NEMOTRON_STT_URL"):
        raise ValueError(f"stt_model={bot_config.stt_model} needs NEMOTRON_STT_URL (a Parakeet NIM)")


# A group room's greeting waits for the whole group, but no longer than this after the
# first person joined (R18): someone who never arrives must not keep the others waiting.
_GREETING_WAIT_S = 60


def greeting_due(humans_present: int, expected: int | None, first_join_s: float, now_s: float) -> bool:
    return humans_present >= (expected or 1) or now_s - first_join_s >= _GREETING_WAIT_S


async def first_join(*, start_close, greet, humans_present, expected, now=time.monotonic, sleep=asyncio.sleep):
    """The first human is here: start the closing timer now, so it matches the browser's
    (anchored at the first join), then greet once the group is (greet=None: a resumed bot)."""
    joined = now()
    start_close(joined)
    if greet is None:
        return
    await sleep(1)
    while not greeting_due(humans_present(), expected, joined, now()):
        await sleep(1)
    await greet()


async def _close_room(room_name: str) -> None:
    """End the meeting for everyone: each page sees ROOM_DELETED and shows the completion code."""
    from livekit import api as lkapi

    cfg = load_config()
    url = require(cfg.livekit_url, "LIVEKIT_URL").replace("wss://", "https://").replace("ws://", "http://")

    async def delete():
        async with lkapi.LiveKitAPI(url=url, api_key=require(cfg.livekit_api_key, "LIVEKIT_API_KEY"),
                                    api_secret=require(cfg.livekit_api_secret, "LIVEKIT_API_SECRET")) as lk:
            await lk.room.delete_room(lkapi.DeleteRoomRequest(room=room_name))

    if not await close_with_retries(delete, sleep=asyncio.sleep):
        logger.error(f"could not close room {room_name} after the session limit")


async def bot(runner_args: LiveKitRunnerArguments):
    """Run one bot session; whatever happens, the session ends with a recorded status.

    _bot() records its own end once the pipeline is running (its finally). A failure
    before that (transport, config, STT backend) is recorded here.
    """
    try:
        await _bot(runner_args)
    except Exception:
        await _finalize_conversation(runner_args.session_id, "error")
        raise


async def _bot(runner_args: LiveKitRunnerArguments):
    logger.info(f"Bot starting - joining room: {runner_args.room_name}")

    # sid → identity lookup: populated at on_participant_connected / on_participant_disconnected
    _sid_to_identity: dict[str, str] = {}
    # sid → clean display name (LiveKit token name field, strips __randomPostfix)
    _sid_to_name: dict[str, str] = {}
    # SID of the participant who triggered the current user turn.
    # Written by _SpeakerTracker from TranscriptionFrame.user_id. Never from LiveKit's
    # loudest speaker: with people overlapping, that hands a turn to the wrong person.
    _current_speaker_sid: list[str | None] = [None]
    # Raw SID of the last participant who sent a data-channel message.
    # Set in on_data_received before queueing frames so on_user_turn_stopped
    # can fall back to it when _sid_to_identity is not yet populated.
    _last_data_sender: list[str | None] = [None]
    # Whom the model addressed in the reply being spoken (ReplyStreamer's on_reply, at the LLM's
    # end), until on_assistant_turn_stopped stores that reply, after its audio.
    _addressed_to: list[list[str] | None] = [None]
    # last utterance ids for reply_to chaining
    _last_user_utt_id: list[str | None] = [None]
    _last_bot_utt_id: list[str | None] = [None]
    # Strong refs to fire-and-forget background tasks (e.g. auto-record start), so
    # they aren't garbage-collected mid-flight.
    _bg_tasks: set = set()

    transport = LiveKitTransport(
        url=runner_args.url,
        token=runner_args.token,
        room_name=runner_args.room_name,
        params=LiveKitParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            video_in_enabled=False,
        ),
    )

    env_config = load_config()
    openai_api_key = require(env_config.openai_api_key, "OPENAI_API_KEY")
    elevenlabs_api_key = require(env_config.elevenlabs_api_key, "ELEVENLABS_API_KEY")

    bot_config = _apply_stt_model_override(await load_bot_config(runner_args.room_name))
    _require_stt_backend(bot_config)
    logger.info(
        f"Loaded bot config for room '{runner_args.room_name}': "
        f"model={bot_config.llm_model} voice={bot_config.tts_voice} "
        f"turn_window={bot_config.stt_endpointing_ms}+{bot_config.user_speech_timeout_ms}ms"
    )

    # Per-participant STT: each participant gets a dedicated STT instance so
    # TranscriptionFrame.user_id is always the correct LiveKit participant SID.
    # The factory is called once per participant join — OpenAI Realtime STT uses
    # server-side VAD (turn_detection=None) so each instance handles its own
    # turn boundaries and emits UserStarted/StoppedSpeakingFrames independently.
    def _stt_factory(sid=None):
        # Bind this participant's interruption handlers to their own VAD. The
        # analyzer reports its QUIET -> STARTING edge, which is the earliest
        # evidence they started talking — several frames before the SPEAKING
        # transition the STT segments on.
        handlers = None
        if sid:
            handlers = (
                lambda: _on_speech_onset(sid),
                lambda: _on_speech_offset(sid),
            )
        return _build_stt_for_multi_speaker(
            bot_config, openai_api_key, env_config.deepgram_api_key, vad_handlers=handlers
        )

    # Interruption tracking: the bot should yield, not talk over users. The tracker
    # is fed bot-speaking frames (via _InterruptionObserver) and REAL user speech
    # onset from the per-participant VAD (via MultiSpeakerSTT's on_speech_onset).
    interruptions = InterruptionTracker()

    # The PipelineWorker does not exist yet, so the handler reaches it through this
    # holder, filled in once the task is built. Audio cannot flow before the
    # pipeline runs, so in practice it is always set by the time onset fires — the
    # handler tolerates None anyway rather than risk raising inside frame
    # processing.
    _task_ref: list = [None]

    async def _enqueue_frame(frame, direction=FrameDirection.DOWNSTREAM) -> None:
        task_ = _task_ref[0]
        if task_ is not None:
            await task_.queue_frame(frame, direction)

    # Who may speak, in ptt and baton rooms (floor_room.py). Normal rooms have none.
    floor = None if bot_config.audio_mode == "normal" else FloorRoom(
        bot_config.audio_mode, bot_identity=runner_args.bot_identity, room_name=runner_args.room_name,
        conv_id=runner_args.session_id, enqueue=_enqueue_frame,
        vad_stop_secs=(bot_config.stt_endpointing_ms or _DEFAULT_ENDPOINTING_MS) / 1000,
        now=lambda: time.monotonic(),  # looked up per call: the clock tests replace
    )

    if floor:
        floor.listen_from_connect(transport._client)

    _yield_to_onset = make_speech_onset_handler(interruptions, _enqueue_frame)

    async def _on_speech_onset(sid: str) -> None:
        if floor:
            floor.heard(sid)
        await _yield_to_onset(sid)

    async def _on_speech_offset(sid: str) -> None:
        turn_latency.speech_stopped(sid, time.monotonic())
        if floor:
            floor.quiet(sid)
        # Clears the speaker so bot_started's already-speaking check stays honest.
        # Never interrupts anything itself.
        interruptions.user_offset(time.monotonic(), sid)

    def _on_still_speaking(sid: str) -> None:
        if floor:
            floor.heard(sid)
        interruptions.user_speaking(time.monotonic(), sid)

    multi_stt = MultiSpeakerSTT(
        _stt_factory,
        on_speech_onset=_on_speech_onset,
        on_speech_offset=_on_speech_offset,
        # Without this, anyone talking past 3.2 s reads as silent (interruption.py).
        on_still_speaking=_on_still_speaking,
    )
    logger.info(
        f"STT: model={bot_config.stt_model} mode=per-participant delay={bot_config.stt_delay}"
    )
    from meetlab_bot.smart_turn import effective_turn_detection
    _turn = effective_turn_detection(getattr(bot_config, "turn_detection", "silence"), bot_config.stt_model)
    if _turn != getattr(bot_config, "turn_detection", "silence"):
        logger.warning(f"turn_detection=smart_turn needs Parakeet or Whisper; {bot_config.stt_model} ends turns on silence")
    logger.info(f"Turn detection: {_turn}")

    # Per-speaker audio capture. The sink buffers each participant's PCM and writes
    # one WAV per speaker on flush; it stays disabled until recording is requested
    # (auto_record, or the recording_requested flag read on the heartbeat). The
    # recorder tap is inserted before multi_stt (which consumes UserAudioRawFrame) and forwards frames on.
    audio_sink = build_audio_track_sink(
        runner_args.room_name, runner_args.session_id, _sid_to_identity,
        bot_identity=runner_args.bot_identity,
    )
    if bot_config.auto_record:  # the runner starts the room recording with the session
        audio_sink.enable()
    audio_recorder = audio_tracks.PerSpeakerAudioRecorder(audio_sink)
    bot_audio_recorder = audio_tracks.BotAudioRecorder(audio_sink, runner_args.bot_identity)
    llm = _build_llm(openai_api_key, bot_config)
    _tts_mode = (
        TextAggregationMode.TOKEN
        if bot_config.tts_aggregation_mode == "token"
        else TextAggregationMode.SENTENCE
    )
    tts = _build_tts(bot_config, openai_api_key, elevenlabs_api_key, _tts_mode)
    from meetlab_bot.clause_aggregator import install
    install(tts, bot_config.tts_aggregation_mode)  # "clause": the first clause, then sentences
    logger.info(
        f"TTS: provider={bot_config.tts_provider} voice={bot_config.tts_voice}"
        f" aggregation={bot_config.tts_aggregation_mode}"
    )

    # The system prompt is an LLM setting (_build_llm). A resumed session (its bot died with
    # people in the room, rejoin.py) starts from the conversation so far.
    resume = runner_args.resume
    context = LLMContext(messages=list(resume["messages"]) if resume else None)
    # How a timed session ends (session_end.py); None when the room has no limit.
    session_end = SessionEnd(
        grace_s=bot_config.closing_grace_seconds,
        has_closing=bool((bot_config.closing_message or "").strip()),
    ) if bot_config.session_limit_minutes > 0 else None
    _reply_open = [False]  # an LLM reply has started and its turn hasn't stopped
    playback = PlaybackClock()  # how long the audio sent so far really plays
    context_aggregator = LLMContextAggregatorPair(
        context,
        user_params=build_user_aggregator_params(bot_config, session_end=session_end),
        assistant_params=_assistant_params(_build_llm(openai_api_key, bot_config, structured=False)),
    )
    _write_turns_as_user_message(context_aggregator.user())

    # Per-turn timing — stt_done/tts_first anchors for E2E (stt_done → tts_first).
    # Per-stage breakdown (llm_ttft_ms, sentence_agg_ms, tts_ttfb_ms) comes from
    # Pipecat's MetricsFrame via _MetricsObserver and is stored in _metrics_data.
    _turn_timing: dict[str, float] = {}
    _metrics_data: dict[str, float] = {}
    # Monotonic timestamp of the last UserAudioRawFrame received per participant SID.
    # Used to compute real STT latency: last audio frame → transcript committed.
    # Covers endpointing silence wait + transcription + network roundtrip.
    _last_audio_times: dict[str, float] = {}
    turn_latency = TurnLatency()  # speech-to-text time and user-bot latency, as Pipecat counts them
    # Recent bot TTS texts, for the self-echo heuristic in on_user_turn_stopped.
    _recent_bot_texts: list[str] = []

    class _MetricsObserver(BaseObserver):
        """Intercepts Pipecat MetricsFrame to capture per-stage TTFB values.

        Writes to _metrics_data (shared closure dict) so on_assistant_turn_stopped
        can persist them to Utterance.meta and observe Prometheus histograms.
        Prometheus observations are also made immediately here so they aren't lost
        if on_assistant_turn_stopped fires before all MetricsFrames arrive.
        """

        def __init__(self):
            super().__init__()
            self._seen: set = set()

        async def on_push_frame(self, data: FramePushed):
            frame = data.frame
            if not isinstance(frame, MetricsFrame) or frame.id in self._seen:
                return
            self._seen.add(frame.id)
            for m in frame.data:
                try:
                    self._handle(m)
                except Exception:
                    pass

        def _handle(self, m):
            if isinstance(m, TTFBMetricsData):
                val_ms = m.value * 1000
                stage = _ttfb_stage(m.processor)
                if stage == "llm_ttft_ms":
                    _metrics_data["llm_ttft_ms"] = val_ms
                elif stage == "tts_ttfb_ms":
                    _metrics_data["tts_ttfb_ms"] = val_ms
            elif isinstance(m, TextAggregationMetricsData):
                val_ms = m.value * 1000
                _metrics_data["sentence_agg_ms"] = val_ms

    class _InterruptionObserver(BaseObserver):
        """Feeds the bot's TTS speaking window to the InterruptionTracker.

        Pairs with MultiSpeakerSTT's on_speech_onset (real user speech start) so the
        tracker can tell when a user spoke while the bot was still talking.
        """

        def __init__(self):
            super().__init__()
            self._seen: set = set()

        async def on_push_frame(self, data: FramePushed):
            frame = data.frame
            if frame.id in self._seen:
                return
            if isinstance(frame, BotStartedSpeakingFrame):
                self._seen.add(frame.id)
                if interruptions.bot_started(time.monotonic()):
                    # Someone is still mid-utterance at a sentence boundary, and
                    # the bot has had its floor. Edge-triggered onset cannot catch
                    # this: their speech began before this response existed and no
                    # second onset is coming while they keep going.
                    try:
                        await _enqueue_frame(InterruptionTaskFrame(), FrameDirection.UPSTREAM)
                        logger.info(
                            "Interruption: yielding — user was already speaking "
                            "when the bot started"
                        )
                    except Exception as e:
                        logger.warning(f"failed to yield to an already-speaking user: {e}")
            elif isinstance(frame, BotStoppedSpeakingFrame):
                self._seen.add(frame.id)
                interruptions.bot_stopped(time.monotonic())
            elif isinstance(frame, LLMFullResponseStartFrame):
                self._seen.add(frame.id)
                _reply_open[0] = True
            elif isinstance(frame, TTSAudioRawFrame):
                # Once per frame, where it reaches the room; ids aren't kept (thousands a minute).
                if data.destination is transport.output():
                    playback.sent(time.monotonic(),
                                  len(frame.audio) / (2 * frame.sample_rate * frame.num_channels))
            elif isinstance(frame, InterruptionFrame):
                playback.cut(time.monotonic())

    class _AudioTimestampRecorder(FrameProcessor):
        """Records the monotonic time of each participant's last audio frame.

        Must sit before multi_stt in the pipeline — multi_stt consumes
        UserAudioRawFrame and does not re-emit it downstream.
        The timestamp is later read by _SpeakerTracker to compute stt_ms.
        """

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if direction == FrameDirection.DOWNSTREAM and isinstance(frame, UserAudioRawFrame):
                if frame.user_id:
                    _last_audio_times[frame.user_id] = time.monotonic()
            await self.push_frame(frame, direction)

    async def _store_after_limit(frame) -> None:
        said = after_limit_utterance(frame.text, frame.user_id, _sid_to_identity)
        if not said:
            return
        try:
            async with AsyncSessionLocal() as db, db.begin():
                db.add(Utterance(id=_new_id(), conv_id=runner_args.session_id, reply_to=_last_bot_utt_id[0],
                                 ts=time.time(), **said))
        except Exception as e:
            logger.warning(f"could not store speech after the limit for session {runner_args.session_id}: {e}")

    class _SpeakerTracker(FrameProcessor):
        """Records the SID of whoever sent the most recent TranscriptionFrame.

        Sits between the STT service and the context aggregator so it fires on
        every transcription, regardless of turn order or when participants joined.

        Data-channel path: TranscriptionFrame.user_id is the sender's SID (set
        explicitly in on_data_received) — perfectly accurate.

        Audio path: each participant has their own STT, which tags its frames with
        that participant's identity (multi_speaker_stt.py).
        """

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if direction == FrameDirection.DOWNSTREAM and isinstance(frame, TranscriptionFrame):
                if frame.user_id:
                    _current_speaker_sid[0] = frame.user_id
                    identity = _sid_to_identity.get(frame.user_id, frame.user_id)
                    logger.debug("SpeakerTracker: {} ({} chars)", identity, len(frame.text))
                    # Latch the last-audio timestamp for this speaker so stt_ms
                    # measures: last audio frame → transcript committed.
                    last_ts = _last_audio_times.get(frame.user_id)
                    if last_ts is not None:
                        _turn_timing["last_audio_ts"] = last_ts
                    stt_ttfb = turn_latency.transcript(frame.user_id, time.monotonic())
                    if stt_ttfb is not None:
                        _turn_timing["stt_ttfb_ms"] = stt_ttfb
                if session_end and session_end.muted:
                    # Muted for the bot from the limit (the aggregator drops this frame), kept
                    # for the transcript. ponytail: words transcribed just before the limit in
                    # a turn not yet closed are lost; store open turns at the limit if it matters.
                    await _store_after_limit(frame)
            await self.push_frame(frame, direction)

    class _TTSFirstTimer(FrameProcessor):
        """Records when TTS produces its first audio chunk of each turn."""

        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if direction == FrameDirection.DOWNSTREAM and isinstance(frame, TTSAudioRawFrame) \
                    and "tts_first" not in _turn_timing:
                now = _turn_timing["tts_first"] = time.monotonic()
                user_bot = turn_latency.bot_started(now)
                if user_bot is not None:
                    _turn_timing["user_bot_latency_ms"] = user_bot
            await self.push_frame(frame, direction)

    async def _on_reply(reply: BotReply) -> None:
        _addressed_to[0] = reply.addressed_to

    from meetlab_bot.reply_stream import ReplyStreamer  # speaks only the reply of the model's JSON
    # After the recorder, so it keeps everyone's audio; before the bot's, so it holds what was played.
    mic_gate, reply_gate, played = ([floor.mic_gate], [floor.reply_gate], [floor.played]) if floor else ([], [], [])
    pipeline = Pipeline(
        [
            transport.input(),
            _AudioTimestampRecorder(),
            audio_recorder,
            *mic_gate,
            multi_stt,
            _SpeakerTracker(),
            SpeakerLabelInjector(_sid_to_identity, _sid_to_name),
            context_aggregator.user(),
            llm,
            ReplyStreamer(_on_reply),
            tts,
            *reply_gate,
            bot_audio_recorder,
            _TTSFirstTimer(),
            transport.output(),
            *played,
            context_aggregator.assistant(),
        ]
    )

    async def _chat_turn(participant_id, text: str) -> None:
        """Typed chat (RTVI send-text, rtvi.py): the sender's turn, labelled and stored like speech."""
        logger.info(f"chat from participant {participant_id} ({len(text)} chars)")
        # Guard against race with on_participant_connected: if this sender isn't
        # in our SID→identity map yet, look them up directly from the room now.
        if participant_id not in _sid_to_identity:
            room = transport._client.room
            p = _find_participant(room.remote_participants, participant_id)
            if p:
                _sid_to_identity[participant_id] = p.identity
                _sid_to_name[participant_id] = p.name or p.identity.split("__")[0]
                logger.info(f"chat: self-registered {p.identity} (sid={participant_id})")
                async with AsyncSessionLocal() as db:
                    async with db.begin():
                        await db.execute(
                            pg_insert(Speaker)
                            .values(id=p.identity, meta={
                                "role": "participant",
                                "display_name": _sid_to_name[participant_id],
                            })
                            .on_conflict_do_nothing(index_elements=["id"])
                        )
        _last_data_sender[0] = participant_id
        typed = TranscriptionFrame(user_id=participant_id, timestamp=datetime.now(timezone.utc).isoformat(), text=text)
        typed.metadata["source"] = "chat"  # SpeakerLabelInjector writes it as a Turn of source chat
        await task.queue_frames([InterruptionFrame(), UserStartedSpeakingFrame(), typed, UserStoppedSpeakingFrame()])

    from meetlab_bot.rtvi import OBSERVER_PARAMS, RoomRTVIProcessor
    task = PipelineWorker(
        pipeline,
        # RTVI to the room: bot ready and who is speaking only (rtvi.py); chat is send-text.
        rtvi_processor=RoomRTVIProcessor(on_chat=_chat_turn),
        rtvi_observer_params=OBSERVER_PARAMS,
        params=PipelineParams(
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        observers=[MetricsLogObserver(), _MetricsObserver(), _InterruptionObserver()],
        processor_unusable_policy=UNUSABLE_POLICY,
        conversation_id=runner_args.session_id,
        additional_span_attributes={
            "room.name": runner_args.room_name,
            "bot.identity": runner_args.bot_identity,
            "llm.model": bot_config.llm_model,
            "tts.voice": bot_config.tts_voice,
        },
    )

    # The speech-onset handler was built before the task existed; give it the
    # handle it needs to push an InterruptionFrame when someone talks over the bot.
    _task_ref[0] = task

    # --- transcript hooks ---

    @context_aggregator.user().event_handler("on_user_turn_stopped")
    async def on_user_turn_stopped(aggregator, strategy, message):
        # Anchor for E2E: moment the transcript is committed to the LLM context.
        # Per-stage breakdown (llm_ttft, sentence_agg, tts_ttfb) comes from MetricsFrame.
        stt_done_time = time.monotonic()
        _turn_timing["stt_done"] = stt_done_time
        _turn_timing.pop("tts_first", None)
        _metrics_data.clear()
        # NOT speech-to-text time, despite the name: audio packets never stop arriving (silence
        # is audio), so this is only transcript -> turn committed. The transcription itself is
        # stt_ttfb_ms (turn_latency.py). Kept under its name for the reports that compare it.
        last_audio_ts = _turn_timing.pop("last_audio_ts", None)
        if last_audio_ts is not None:
            _turn_timing["stt_ms"] = (stt_done_time - last_audio_ts) * 1000
        # Spike diagnostics: capture the conditions when stt_ms goes extreme so we
        # can attribute it (queue backlog vs held-open VAD vs provider stall).
        stt_ms = _turn_timing.get("stt_ms")
        # Record queue depth on every turn so the overlap scenario can see backlog
        # even when no individual turn crosses the spike threshold.
        _turn_timing["diag_queue_depth"] = multi_stt.qsize()
        if stt_ms is not None and stt_ms > _STT_SPIKE_THRESHOLD_MS:
            _turn_timing["diag_stt_spike"] = True
            _ep = getattr(bot_config, "stt_endpointing_ms", 200)
            logger.warning(
                "STT latency spike: stt_ms={:.0f} model={} endpointing_ms={} "
                "queue_depth={} chars={}",
                stt_ms, bot_config.stt_model, _ep, multi_stt.qsize(),
                len(message.content or ""),
            )
        # Everyone who talked in this end-of-turn window, as the context holds them (user_message)
        # (F11: people talking over each other share one turn; each is stored apart).
        turns = parse_turns(message.content or "")
        if not turns:
            # VAD/STT fired but produced no transcript.
            logger.debug("Phantom segment: user turn committed with empty content")
            return
        # Self-echo heuristic: does this user transcript echo recent bot TTS?
        _heard = " ".join(t.text for t in turns)
        for _bot_text in _recent_bot_texts:
            sim = _text_similarity(_heard, _bot_text)
            if sim >= _SELF_ECHO_SIMILARITY:
                _turn_timing["diag_self_echo"] = True
                logger.warning(
                    "Possible bot self-echo (sim={:.2f}): user {} chars ~ bot {} chars",
                    sim, len(_heard), len(_bot_text),
                )
                break
        # Resolution order for speaker identity:
        #   1. SID stored by _SpeakerTracker from TranscriptionFrame.user_id
        #   2. Raw SID stored directly from on_data_received (_last_data_sender)
        #   3. First known participant (audio-mixed-STT path, no per-frame user_id)
        speaker_sid = _current_speaker_sid[0] or _last_data_sender[0]
        try:
            _roster = transport._client.room.remote_participants
        except Exception:
            _roster = {}
        identity, _learned = resolve_speaker_identity(speaker_sid, _sid_to_identity, _roster)
        for _sid, (_ident, _name) in _learned.items():
            # on_participant_connected lost its race with the SDK roster. Recover
            # here rather than discard the turn — see resolve_speaker_identity.
            _sid_to_identity[_sid] = _ident
            _sid_to_name[_sid] = _name
            logger.info(f"Recovered identity {_ident} for {_sid} (connect callback missed it)")
        if not identity:
            logger.warning("on_user_turn_stopped: no known participant identity, skipping utterance")
            return
        # The shape of what the model receives across speakers (roles only; the words are in
        # the database). DEBUG: the local stack with LOG_LEVEL=DEBUG.
        logger.debug(
            "LLM context snapshot — {} messages, last speaker={}, roles={}",
            len(context.messages),
            identity,
            [m["role"] for m in context.messages],
        )

        ts = _iso_to_unix(message.timestamp)
        if len(turns) > 1:
            logger.info(f"user turn held {len(turns)} speakers' words: stored as one utterance each")
        utt_id = None
        async with AsyncSessionLocal() as db:
            async with db.begin():
                for _sid, (_ident, _name) in _learned.items():
                    # utterances.speaker_id is a NOT NULL FK onto speakers.id, and a
                    # recovered participant never went through the connect handler
                    # that would have created the row.
                    _p = _roster.get(_ident)
                    await db.execute(
                        pg_insert(Speaker)
                        .values(id=_ident, meta=speaker_meta(_name, getattr(_p, "metadata", "")))
                        .on_conflict_do_nothing(index_elements=["id"])
                    )
                for i, t in enumerate(turns):
                    utt_id = _new_id()
                    db.add(
                        Utterance(
                            id=utt_id,
                            speaker_id=_speaker_of(t.speaker_id, _sid_to_identity, identity),
                            conv_id=runner_args.session_id,
                            reply_to=_last_bot_utt_id[0],
                            # Spoken order kept apart in the transcript: 1 ms each, same turn start.
                            ts=None if ts is None else ts + i / 1000,
                            text=t.text,
                            meta={"source": t.source},  # typed or said
                        )
                    )
                    await _set_root_utterance_if_needed(db, runner_args.session_id, utt_id)
        _last_user_utt_id[0] = utt_id
        # IDs only, never the words: participants' speech stays out of logs. Live
        # acceptance (transcript) waits for this line.
        logger.info(f"user utterance {utt_id} stored for session {runner_args.session_id}")

    @context_aggregator.assistant().event_handler("on_assistant_turn_stopped")
    async def on_assistant_turn_stopped(aggregator, message):
        # Closes the interruption enforcement window. Gating on
        # BotStoppedSpeakingFrame instead meant an onset landing in a >350ms
        # inter-sentence gap was ignored (BOT_VAD_STOP_SECS), so interruption
        # worked only intermittently. See interruption.py.
        interruptions.assistant_turn_stopped(time.monotonic())
        _reply_open[0] = False
        # This turn's addressees, taken even when nothing is stored so a later spoken line
        # (the closing message) can't inherit them. None: no model reply (a spoken line).
        addressed_to, _addressed_to[0] = _addressed_to[0], None
        # Remember recent bot speech so on_user_turn_stopped can flag self-echo.
        if message.content:
            _recent_bot_texts.append(message.content)
            if len(_recent_bot_texts) > _RECENT_BOT_TEXT_WINDOW:
                del _recent_bot_texts[0]
        if not message.content:
            # Nothing reached the context. A spoken greeting's words arrive with its
            # audio, after Pipecat has closed its turn (1.12; 1.4 kept only the first
            # word). Don't store an empty bot turn or spend the reply's timing on it.
            return
        # message.content is what was said: the reply only (ReplyStreamer), cut short if interrupted.
        _reply_in_context(context, message.content, addressed_to or [])
        if addressed_to is None and claim_spoken_line(_spoken_lines, message.content):
            return  # say() stored this line when it was queued
        ts = _iso_to_unix(message.timestamp)
        utt_id = _new_id()
        meta: dict = {} if addressed_to is None else {"addressed_to": addressed_to}
        t = _turn_timing.copy()
        _turn_timing.clear()
        m = _metrics_data.copy()
        # Don't clear _metrics_data here — MetricsFrames for TTS may still be in flight.
        # _MetricsObserver already observed Prometheus; we just read for DB storage.
        timing: dict = {}
        # stt_ms from _turn_timing (real measurement: last audio → transcript committed)
        if "stt_ms" in t:
            timing["stt_ms"] = round(t["stt_ms"], 1)
        for key in ("llm_ttft_ms", "sentence_agg_ms", "tts_ttfb_ms"):
            if key in m:
                timing[key] = round(m[key], 1)
        for key in ("stt_ttfb_ms", "user_bot_latency_ms"):  # Pipecat's two (turn_latency.py)
            if key in t:
                timing[key] = round(t[key], 1)
        # Post-STT E2E: stt_done → tts_first (transcript committed → first TTS audio chunk).
        if "stt_done" in t and "tts_first" in t:
            meta["latency_ms"] = round((t["tts_first"] - t["stt_done"]) * 1000, 1)
        # Total user-perceived latency: last audio → first TTS audio chunk.
        if "stt_ms" in timing and meta.get("latency_ms") is not None:
            meta["total_latency_ms"] = round(timing["stt_ms"] + meta["latency_ms"], 1)
        if timing:
            meta["timing"] = timing
        # Diagnostics surfaced to the DB so the simulation harness (and prod
        # debugging) can see spikes/echo/backlog without scraping logs/Prometheus.
        diag: dict = {}
        if t.get("diag_stt_spike"):
            diag["stt_spike"] = True
        if t.get("diag_self_echo"):
            diag["self_echo"] = True
        if "diag_queue_depth" in t:
            diag["queue_depth"] = t["diag_queue_depth"]
        if diag:
            meta["diag"] = diag
        async with AsyncSessionLocal() as db:
            async with db.begin():
                db.add(
                    Utterance(
                        id=utt_id,
                        speaker_id=runner_args.bot_identity,
                        conv_id=runner_args.session_id,
                        reply_to=_last_user_utt_id[0],
                        ts=ts,
                        text=message.content,
                        meta=meta,
                    )
                )
                await _set_root_utterance_if_needed(db, runner_args.session_id, utt_id)
        _last_bot_utt_id[0] = utt_id
        # Read back by load tests (load_plan.parse_reply): which stage slows down under load.
        logger.info(f"bot reply {utt_id} stored for session {runner_args.session_id} "
                    f"latency_ms={meta.get('latency_ms')} timing={json.dumps(timing, separators=(',', ':'))}")

    # --- transport hooks ---

    @transport.event_handler("on_connected")
    async def on_connected(transport):
        if floor:
            floor.connected()
        # Everyone already here: no on_participant_connected will come for them.
        for p in list(transport._client.room.remote_participants.values()):
            if not p.identity.startswith("bot_"):
                try:
                    await _register(p)
                except Exception as e:
                    logger.warning(f"could not register {p.identity} at join: {e}")
        try:
            await _publish_avatar(transport._client.room)
        except Exception as e:
            logger.warning(f"Avatar publish failed (non-fatal): {e}")

    async def _announce_close(joined_at: float) -> None:
        """Tell the participant the session is over, once, when time runs out.

        bot_config.session_limit_minutes has existed since July but only the
        browser ever read it (services/web/lib/SessionTimer.tsx): the countdown hit zero
        and the bot carried on as if nothing had happened. A paid study needs the
        opposite — the participant has to know the session ended and that they
        must copy their completion code into the survey, or the run is unpaid
        work.

        Then (session_end.py): people are muted and the bot holds the floor, so its reply
        plays out and nobody cuts the closing line; it waits for a pause, speaks the line,
        and closes the room closing_grace_seconds after it, for everyone at once. Closing
        the room is what shows each person their completion code (lib/join.ts endsStudy).

        Polls rather than sleeping once so the decisions stay in the tested pure
        functions, matching how the browser derives the same deadline.
        """
        while not closing_due(
            joined_at=joined_at,
            now=time.monotonic(),
            limit_minutes=bot_config.session_limit_minutes,
        ):
            await asyncio.sleep(1)
        sid = runner_args.session_id
        session_end.limit_reached(time.monotonic())
        interruptions.holding = True
        logger.info(f"Session limit reached for session {sid}: finishing the reply, then the closing message")
        heard_logged = False
        while True:
            t = time.monotonic()
            action = session_end.tick(t, bot_busy=interruptions.bot_audio_on or _reply_open[0] or playback.playing(t),
                                      someone_talking=interruptions.someone_talking(t))
            if session_end.closing_heard and not heard_logged:
                heard_logged = True
                logger.info(f"closing message heard for session {sid}")
            if action == "say_closing":
                logger.info(f"Session limit: speaking the closing message for session {sid}")
                if floor:
                    floor.closing()  # ptt, baton: said whoever holds the floor
                await say(bot_config.closing_message)
            elif action == "close_room":
                # Logged first: deleting the room disconnects this bot and ends this task.
                logger.info(f"room closed for session {sid}, {bot_config.closing_grace_seconds} s after the closing message")
                await _close_room(runner_args.room_name)
                return
            await asyncio.sleep(0.25)

    async def _register(p) -> None:
        """Know a person by name and keep their speaker record (name, Prolific ID), whether
        they joined before the bot or after. People already in the room never trigger
        on_participant_connected, so on_connected registers them: before, their first
        sentence reached the LLM unnamed and their Prolific ID was never stored (2026-10-04)."""
        identity = p.identity
        _sid_to_identity[identity] = identity  # Pipecat 1.8+ names participants by identity
        _sid_to_name[identity] = p.name or identity.split("__")[0]
        logger.info(f"Participant registered: {identity}")
        stmt = pg_insert(Speaker).values(id=identity, meta=speaker_meta(_sid_to_name[identity], getattr(p, "metadata", "")))
        async with AsyncSessionLocal() as db:
            async with db.begin():
                await db.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["id"],
                        # Merge rather than replace: a reconnect without the URL parameter
                        # must not erase an ID captured on the first join.
                        set_={"meta": Speaker.meta + stmt.excluded.meta},
                    )
                )

    @transport.event_handler("on_participant_connected")
    async def on_participant_connected(transport, participant_id: str):
        p = _find_participant(transport._client.room.remote_participants, participant_id)
        if p:
            await _register(p)

    @transport.event_handler("on_participant_disconnected")
    async def on_participant_disconnected(transport, participant_id: str):
        # Flush this speaker's buffered audio to a WAV now that they've left —
        # BEFORE popping the identity map, so the track resolves to the right speaker.
        try:
            await audio_sink.flush(participant_id)
        except Exception as e:
            logger.warning(f"audio_track flush on disconnect failed for {participant_id}: {e}")
        identity = _sid_to_identity.pop(participant_id, participant_id)
        _sid_to_name.pop(participant_id, None)
        # Clear current speaker if this participant just left.
        if _current_speaker_sid[0] == participant_id:
            _current_speaker_sid[0] = None
        await multi_stt.remove_participant(participant_id)
        if floor:
            floor.disconnected(participant_id)
        logger.info(f"Participant disconnected: {identity}")

    @transport.event_handler("on_disconnected")
    async def on_disconnected(transport):
        # The bot itself left the room: removed by an operator, or the room closed.
        # Without this the pipeline runs on, headless, and the session never ends.
        logger.info("Bot disconnected from the room — ending the session")
        await task.cancel()

    _spoken_lines: list[str] = []  # lines say() stored, until their spoken turn arrives

    async def say(text: str) -> None:
        """Speak a fixed line and store it as the bot's turn. Its words reach Pipecat only
        with the audio, after Pipecat has closed the turn, so it would be missing from the
        transcript (1.12 stores nothing; 1.4 kept only the first word)."""
        if floor:
            floor.saying(text)
        await task.queue_frame(TTSSpeakFrame(text))
        utt_id = _new_id()
        try:
            async with AsyncSessionLocal() as db, db.begin():
                db.add(Utterance(id=utt_id, speaker_id=runner_args.bot_identity, conv_id=runner_args.session_id,
                                 reply_to=_last_user_utt_id[0], ts=time.time(), text=text))
                await _set_root_utterance_if_needed(db, runner_args.session_id, utt_id)
            _spoken_lines.append(text)  # its spoken turn is not stored again
            _last_bot_utt_id[0] = utt_id
            logger.info(f"bot line {utt_id} stored for session {runner_args.session_id}")
        except Exception as e:
            logger.warning(f"could not store a spoken line for session {runner_args.session_id}: {e}")

    @transport.event_handler("on_first_participant_joined")
    async def on_first_participant_joined(transport, participant_id):
        logger.info(f"First participant joined: {participant_id}")

        def start_close(joined_at: float) -> None:
            if bot_config.session_limit_minutes > 0:
                # The session clock started with the conversation, not with this bot.
                close_task = asyncio.create_task(_announce_close(joined_at - (resume or {}).get("elapsed_s", 0)))
                _bg_tasks.add(close_task)
                close_task.add_done_callback(_bg_tasks.discard)

        await first_join(
            start_close=start_close,
            # A resumed bot carries on: the room already heard its greeting.
            greet=None if resume else lambda: say(bot_config.greeting),
            humans_present=lambda: humans(transport._client.room.remote_participants.keys()),
            expected=(runner_args.body or {}).get("expected_humans"),
        )

    runner = WorkerRunner(handle_sigterm=runner_args.handle_sigterm)
    status = "error"
    # Proof of life for the reconciler (heartbeat.py): a bot that dies hard stops beating.
    heartbeat_task = asyncio.create_task(beat_forever(
        AsyncSessionLocal, runner_args.session_id, on_recording=audio_sink.enable))

    # Leave when the live roster has been empty past its grace (presence.py, F1).
    async def leave_when_empty():
        await wait_until_empty(lambda: transport._client.room.remote_participants.keys(),
                               arrival=float(os.environ.get("BOT_ARRIVAL_GRACE_SECONDS", "900")),
                               rejoin=float(os.environ.get("BOT_REJOIN_GRACE_SECONDS", "60")))
        logger.info("Room empty past its grace — ending the session")
        await task.cancel()

    presence_task = asyncio.create_task(leave_when_empty())
    floor_task = asyncio.create_task(floor.run()) if floor else None
    try:
        await runner.add_workers(task)
        await runner.run()
        status = "completed"
    except asyncio.CancelledError:
        # Graceful end: the room stayed empty (leave_when_empty → task.cancel()) or
        # the runner's background task was cancelled. Record a clean completion,
        # then re-raise so the cancellation isn't swallowed.
        status = "completed"
        raise
    except Exception as e:
        logger.error(f"Bot pipeline error in room {runner_args.room_name}: {e}")
    finally:
        heartbeat_task.cancel()
        presence_task.cancel()
        if floor_task:
            floor_task.cancel()
        # Flush any audio still buffered (speakers who never fired a disconnect, or
        # the final drain). Shielded so end-of-call cancellation can't abort a write
        # mid-flight.
        try:
            await asyncio.shield(asyncio.ensure_future(audio_sink.flush_all()))
        except Exception as e:
            logger.warning(f"audio_track flush_all on shutdown failed: {e}")
        await _finalize_conversation(runner_args.session_id, status)
        _isum = interruptions.summary()
        logger.info(
            f"Bot session {runner_args.session_id} ended ({status}) — "
            f"interruptions={_isum['interruptions']} "
            f"talkover_ms(max={_isum['talkover_ms_max']:.0f} avg={_isum['talkover_ms_avg']:.0f})"
        )


def _build_stt_for_multi_speaker(bot_config, openai_api_key: str, deepgram_api_key: str | None, vad_handlers=None):
    """Build an STT instance for a single participant in per-participant mode.

    OpenAI Realtime STT: turn_detection=None (server VAD) so each instance drives
    its own turn boundaries and emits UserStarted/StoppedSpeakingFrames.

    Deepgram: endpointing driven by bot_config.stt_endpointing_ms (default 200ms,
    reducible to 100ms for lower latency). _FrameCollector wraps final transcripts
    in VAD frame sandwiches for the context aggregator.

    Parakeet: each participant gets a (VADProcessor, NemotronHTTPSTTService) chain.
    _FrameCollector wraps TranscriptionFrames in VAD sandwiches (needs_vad_wrap=True)
    the same way it does for Deepgram, and drops the chain's raw VAD frames so they
    don't double-fire the observer.
    """
    if bot_config.stt_model.startswith("gpt-"):
        return _OpenAIRealtimeSTT(
            api_key=openai_api_key,
            turn_detection=None,  # server VAD per-participant instance
            transcription_delay=bot_config.stt_delay,
            settings=_OpenAIRealtimeSTT.Settings(
                model=bot_config.stt_model,
                noise_reduction="near_field",
            ),
        )
    if bot_config.stt_model.startswith("parakeet-"):
        return _build_parakeet_chain(bot_config, vad_handlers)
    if not deepgram_api_key:
        raise ValueError("DEEPGRAM_API_KEY is required for Deepgram STT models")
    endpointing_ms = getattr(bot_config, "stt_endpointing_ms", 200)
    return DeepgramSTTService(
        api_key=deepgram_api_key,
        settings=DeepgramSTTService.Settings(
            model=bot_config.stt_model,
            endpointing=endpointing_ms,
        ),
    )


def build_audio_track_sink(
    room_name: str, session_id: str, sid_to_identity: dict, bot_identity: str | None = None
) -> audio_tracks.AudioTrackSink:
    """Assemble the per-speaker WAV sink for a session.

    Wires audio_tracks.build_track_flush to this conversation: speakers resolve
    through the live _sid_to_identity map, and each finished track is written to
    storage and recorded as an available MediaFile(type="audio_track").

    The bot's own track (fed by BotAudioRecorder) is keyed by bot_identity, which
    isn't in sid_to_identity — so the resolver maps that sid straight to the bot
    identity, giving the bot a labelled track alongside the human participants.
    """
    def _resolve(sid: str) -> str | None:
        if bot_identity is not None and sid == bot_identity:
            return bot_identity
        return sid_to_identity.get(sid)

    async def _persist(fields: dict) -> None:
        async with AsyncSessionLocal() as db:
            async with db.begin():
                db.add(MediaFile(id=_new_id(), conv_id=session_id, **fields))

    on_flush = audio_tracks.build_track_flush(
        room_name=room_name,
        resolve_speaker=_resolve,
        persist=_persist,
    )
    return audio_tracks.AudioTrackSink(on_flush)


def claim_spoken_line(pending: list[str], content: str) -> bool:
    """True if this assistant turn is a fixed line say() already stored (the greeting, the
    closing message), which is then claimed: Pipecat delivers its words as a turn too."""
    said = " ".join(content.split())
    for i, line in enumerate(pending):
        if " ".join(line.split()) == said:
            del pending[i]
            return True
    return False


def _build_llm(api_key: str, bot_config, structured: bool = True) -> OpenAILLMService:
    """Model and system prompt as settings (Pipecat 1.9+; a "system" context message is removed in 2.0).
    The researchers' prompt, then how the conversation reaches the model and how it answers
    (FORMAT_INSTRUCTIONS), the answer held to the BotReply schema (RESPONSE_FORMAT; Pipecat
    merges settings.extra into each request). OpenAI's models here and vLLM both take a
    json_schema response_format; a model that ignores it is still spoken (parse_reply).
    The model our vLLM serves (SELFHOSTED_LLM_MODEL) goes to our server; any other to OpenAI.
    structured=False: the same model with no schema, for the context summariser (plain text)."""
    ours = bot_config.llm_model == os.environ.get("SELFHOSTED_LLM_MODEL")
    return OpenAILLMService(
        api_key=api_key, base_url=os.environ["SELFHOSTED_LLM_URL"] if ours else None,
        settings=OpenAILLMService.Settings(
            model=bot_config.llm_model, system_instruction=bot_config.system_prompt + "\n\n" + FORMAT_INSTRUCTIONS,
            extra={"response_format": RESPONSE_FORMAT} if structured else {}))


def _write_turns_as_user_message(user_aggregator) -> None:
    """The user aggregator writes a committed turn to the context as user_message (one JSON list
    of turns, as FORMAT_INSTRUCTIONS describes and rejoin rebuilds), not Pipecat's space-joined
    turn objects."""
    joined = user_aggregator.aggregation_string
    user_aggregator.aggregation_string = lambda: user_message(parse_turns(joined()))["content"]


def _speaker_of(speaker_id: str, sid_to_identity: dict, default: str) -> str:
    """Whom a turn is stored under: the participant it names, or, for a sid SpeakerLabelInjector
    didn't know yet, that sid's participant if now known, else the turn's resolved speaker."""
    return speaker_id if speaker_id in sid_to_identity.values() else sid_to_identity.get(speaker_id) or default


def _reply_in_context(context, said: str, addressed_to: list[str]) -> None:
    """The bot's last turn in the context in the shape the model answers in (assistant_message),
    so its history matches what it is asked to produce; the reply is what was said (Pipecat's
    assistant aggregator writes the spoken text). Rejoin rebuilds the same from the stored row."""
    for m in reversed(context.messages):
        if isinstance(m, dict) and m.get("role") == "assistant":
            if m.get("content") == said:
                m.update(assistant_message(BotReply(said, addressed_to)))
            return


# A bot whose LLM can no longer work ends its session (recorded, visible in the console)
# rather than stay in the room mute: Pipecat's default keeps running (L6 run, 2026-10-03).
UNUSABLE_POLICY = ProcessorUnusablePolicy.END


def _assistant_params(summary_llm) -> LLMAssistantAggregatorParams:
    """Older turns are summarised once the context nears 6,000 tokens, keeping the last 20
    messages: a conversation outlives the model's context (Qwen on vLLM: 8,192; L6 run, rooms
    ~40 min old went silent on vLLM's 400). Pipecat's own summariser, on summary_llm: the bot's
    model without the reply schema, so a summary is plain text."""
    return LLMAssistantAggregatorParams(
        enable_auto_context_summarization=True,
        auto_context_summarization_config=LLMAutoContextSummarizationConfig(
            max_context_tokens=6000, max_unsummarized_messages=20,
            summary_config=LLMContextSummaryConfig(llm=summary_llm)))


def _ttfb_stage(processor: str) -> str | None:
    """The stage a time-to-first-byte belongs to, by the processor that reported it.
    By service kind, not vendor: OpenAITTSService (and Kokoro through it) is speech."""
    p = processor.lower()
    return "tts_ttfb_ms" if "ttsservice" in p else "llm_ttft_ms" if "llmservice" in p else None  # not "tts": s-TTS-ervice


def _build_tts(bot_config, openai_api_key: str, elevenlabs_api_key: str, mode):
    """The voice the config names. "kokoro" is our own server (Kokoro-FastAPI), which speaks
    OpenAI's API and maps OpenAI voice names to Kokoro voices."""
    if bot_config.tts_provider in ("openai", "kokoro"):
        from pipecat.services.openai.tts import OpenAITTSService

        base_url = None
        if bot_config.tts_provider == "kokoro":
            base_url = os.environ.get("KOKORO_TTS_URL")
            if not base_url:
                raise ValueError("tts_provider=kokoro needs KOKORO_TTS_URL (our Kokoro server)")
        return OpenAITTSService(api_key=openai_api_key, base_url=base_url,
                                voice=bot_config.tts_voice or "alloy", text_aggregation_mode=mode)
    return ElevenLabsTTSService(api_key=elevenlabs_api_key,
                                settings=ElevenLabsTTSService.Settings(voice=bot_config.tts_voice),
                                text_aggregation_mode=mode)


def _find_participant(remote_participants: dict, participant_id: str):
    """The participant Pipecat names. Since Pipecat 1.8 that's the LiveKit identity,
    which is also room.remote_participants' key (1.4 passed the session id)."""
    return remote_participants.get(participant_id)


def resolve_speaker_identity(sid, sid_to_identity: dict, remote_participants: dict):
    """Work out whose turn this was. Returns (identity | None, newly_learned).

    Resolution order:
      1. the SID cache, populated by on_participant_connected
      2. the live LiveKit roster, for when that callback lost its race
      3. any known participant, so a single-speaker room is never dropped

    Step 2 is the fix for the 2026-08-19 defect. Identity used to be learned only
    in on_participant_connected, which bails out when the SDK roster has not caught
    up with the SID pipecat handed it — and nothing ever retried, so every later
    turn from that participant was discarded. Under load that was almost every
    participant: 8 and 13 bots started against 1 and 2 identities recorded, and
    335 dropped utterances in a six-minute eight-room run.

    Consulting the roster at use-time makes a missed connect event cost one dict
    scan rather than the whole session's transcript. `newly_learned` maps
    sid -> (identity, display_name) for the caller to fold into its caches, so the
    scan happens once per participant rather than once per turn.
    """
    if sid and sid in sid_to_identity:
        return sid_to_identity[sid], {}

    if sid:
        p = _find_participant(remote_participants, sid)
        if p:
            # Same display-name rule as on_participant_connected: prefer the token
            # name, else strip the __randomPostfix connection-details appends.
            name = p.name or p.identity.split("__")[0]
            return p.identity, {sid: (p.identity, name)}

    known = next(iter(sid_to_identity), None)
    if known:
        return sid_to_identity.get(known, known), {}
    return None, {}


def _new_id() -> str:
    return str(_uuid_mod.uuid4())


def _iso_to_unix(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except Exception:
        return None


async def _set_root_utterance_if_needed(db, conv_id: str, utt_id: str) -> None:
    result = await db.execute(
        select(Conversation.root_utterance_id).where(Conversation.id == conv_id)
    )
    if result.scalar_one_or_none() is None:
        await db.execute(
            update(Conversation)
            .where(Conversation.id == conv_id)
            .values(root_utterance_id=utt_id)
        )

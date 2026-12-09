"""The terminal: mic -> wake word / button -> brain -> speaker, plus the touchscreen page.

Local states:
  idle       listening for "hey Jarvis" (or a button tap)
  listening  streaming the mic to the brain until you stop talking
  waiting    brain is thinking or speaking; the mic only listens for an interruption

Interrupting (barge-in, JARVIS_BARGE_IN): "hey Jarvis" stops Jarvis and listens, whether it's
thinking or talking. With an echo-cancelling mic (a speakerphone such as the Jabra Speak, which
takes Jarvis's own voice out of what the mic hears), simply talking over Jarvis does too: a run
of clear voice, well above what's left of Jarvis's voice in the mic, stops it and the words are
kept. "voice" (default for echo-cancelling devices), "wake" (only "hey Jarvis"; the default
otherwise, since plain speakers would let Jarvis interrupt itself) or "off".

Permanent listening (switched by voice through the brain, or the toggle on the screen): while
idle, any clear voice starts listening instead of "hey Jarvis". It still needs a run of voiced
frames, and never triggers while Jarvis is speaking or just after, so it doesn't hear itself.

On Windows the terminal also lets the brain read its drive (FileRequest -> FileReply, read-only,
with its own privacy checks; see files.py), so Jarvis can read notes kept on this machine.
"""

from __future__ import annotations

import asyncio
import base64
import collections
import json
import uuid
import logging
import os
import time
from pathlib import Path

import aiohttp
import numpy as np
from aiohttp import WSMsgType, web

from jarvis_protocol import (
    AudioEnd, AudioStart, CoderDecision, Decision, Emote, FileReply, FileRequest, Hello,
    ListenCancel, ListenEnd,
    ListenMode, ListenStart, ReplyText, SetTheme, State, Transcript, UserInput, WakeCheck,
    WakeResult, decode, encode,
)

from .audio import (
    DeviceChoice, Microphone, Player, chime, device_name, find_device, list_devices,
    refresh_devices, rms,
)
from .wake import MAYBE, WAKE, WakeWord

log = logging.getLogger(__name__)

UI_DIR = Path(__file__).resolve().parents[2] / "ui"

FRAME_S = 0.08
# Stop listening after this much non-speech following speech. People pause mid-sentence
# ("I'm just testing a... new microphone"), so this needs to be over a second.
SILENCE_TO_END_S = float(os.environ.get("JARVIS_END_SILENCE_S", "1.3"))
# Silero voice detector score (0..1) that counts as speech
VAD_THRESHOLD = float(os.environ.get("JARVIS_VAD_THRESHOLD", "0.5"))
# Silero's window at 16 kHz is 512 samples (32 ms): each 80 ms frame is split into those, and
# what's left over is carried into the next frame
VAD_WINDOW = 512
# While listening, a frame no louder than this times the room's quiet level isn't speech, even if
# the voice detector thinks so (a fan or hum it mistakes for voice must not hold the mic open)
QUIET_FACTOR = float(os.environ.get("JARVIS_QUIET_FACTOR", "1.5"))
# Give up if nothing is said this long after "hey Jarvis" or a tap
NO_SPEECH_CANCEL_S = float(os.environ.get("JARVIS_LISTEN_TIMEOUT_S", "10"))
MAX_LISTEN_S = 25.0
# After Jarvis answers, keep listening this long for a follow-up without "hey Jarvis" (0 = off)
FOLLOW_UP_S = float(os.environ.get("JARVIS_FOLLOW_UP_S", "10"))
# Floor for "someone is talking". Headset mics with a noise gate read ~0 in silence and only
# ~100-700 for normal speech, so keep this low; raise it for noisy rooms.
MIN_SPEECH_RMS = float(os.environ.get("JARVIS_SPEECH_RMS", "120"))
EYE_HZ = 20                # how often the eye's tracking state goes to the page
MIC_STALL_S = 2.0          # no audio at all for this long = mic unplugged; reopen the default
# Exact digital silence this long while idle = the device has probably gone (a headset
# reconnected, the default device changed): Windows keeps feeding such a stream zeros instead of
# raising an error. Reopening also picks up the new default speaker. Long, because a mic with a
# noise gate can send zeros in a quiet room; reopening it then is harmless.
MIC_DEAD_S = 30.0
# Recent audio kept while idle. Sent with a wake, so Jarvis hears the wake phrase too ("Good
# morning Jarvis" gets "Good morning, Sir"), and used for the brain's wake-phrase check.
PREROLL_S = 3.5
# Wake-model score above which a phrase is checked with the brain (see wake.py)
# (0.02: tested on synthetic voices, ordinary sentences stay at ~0.00-0.01)
WAKE_CANDIDATE = float(os.environ.get("JARVIS_WAKE_CANDIDATE", "0.02"))
WAKE_CHECK_MAX_AGE_S = 3.0  # ignore a brain "yes" that arrives later than this
# Permanent listening: this many voiced frames in a row open the mic (0.24 s; a cough or a
# door is shorter), sending this much audio from just before so the first word isn't lost
ONSET_FRAMES = int(os.environ.get("JARVIS_ONSET_FRAMES", "3"))
ONSET_PREROLL_S = 1.0
# ...and nothing opens it while Jarvis is speaking or for this long after (its own voice)
ECHO_GUARD_S = float(os.environ.get("JARVIS_ECHO_GUARD_S", "0.8"))
# Barge-in (see the top): mode, then for talking over Jarvis how long the voice must last, how
# long after Jarvis starts before it counts, and how far above Jarvis's leftover echo it must be
BARGE_IN = os.environ.get("JARVIS_BARGE_IN", "").strip().lower()   # "" = by the device
BARGE_FRAMES = int(os.environ.get("JARVIS_BARGE_FRAMES", "4"))      # 0.32 s
BARGE_GRACE_S = 0.4
BARGE_ECHO_FACTOR = float(os.environ.get("JARVIS_BARGE_ECHO_FACTOR", "4"))
BARGE_KEEP_S = 1.2     # audio from just before the interruption, sent so the first words count
MIC_LAG_WARN_FRAMES = 6    # mic frames waiting to be handled (0.48 s): we've fallen behind live audio


def _load_vad():
    """Silero voice activity detector (ships with openWakeWord). None if unavailable."""
    try:
        from openwakeword.vad import VAD
        vad = VAD()
        log.info("voice detector ready (Silero VAD)")
        return vad
    except Exception as e:
        log.warning("no voice detector (%s); falling back to mic volume to tell when you stop", e)
        return None


class Terminal:
    def __init__(self, brain_url: str, terminal_id: str, ui_port: int,
                 wake_threshold: float, use_wake: bool, mic_device=None, speaker_device=None,
                 eye=None, devices: DeviceChoice | None = None, files=None, obsidian=None,
                 coder=None):
        self.coder = coder  # jarvis_terminal.coder.Coder (Claude Code in Sir's projects), or None
        if coder is not None:
            coder.send = self.send_to_brain
        self.eye = eye  # jarvis_terminal.eye.Eye, or None
        self.files = files  # jarvis_terminal.files.TerminalFiles (read-only), or None
        self.obsidian = obsidian  # jarvis_terminal.obsidian.ObsidianBridge, or None
        self.brain_url = brain_url
        self.terminal_id = terminal_id
        self.ui_port = ui_port
        self.wake = WakeWord(threshold=wake_threshold, candidate=WAKE_CANDIDATE) if use_wake else None
        self.preroll: collections.deque[bytes] = collections.deque(maxlen=int(PREROLL_S / FRAME_S))
        self.theme: str | None = None   # set by the brain (SetTheme)
        self._wake_check: tuple[str, float] | None = None   # (check_id, sent at)
        # The chosen mic and speaker (by name, "" = system default); the picker on the page
        # changes them. What's actually open is looked up from these at every (re)open.
        self.devices = devices or DeviceChoice(None, mic_device, speaker_device)
        self._reopen_audio = asyncio.Event()   # set to make the mic loop reopen both devices
        self.mic_open = ""          # the mic actually in use, for the picker
        self.mic_level = 0.0        # loudness of the last mic frame, 0..1
        self.meter = False          # the picker is showing, so send mic levels to the page

        self.state = "idle"
        self.brain_state = "idle"
        self.brain_ws: aiohttp.ClientWebSocketResponse | None = None
        self.ui_sockets: set[web.WebSocketResponse] = set()
        self.player = Player(self._speaker_device())
        self.vad = _load_vad()
        self.noise_floor = 100.0
        # Mic levels while idle, for the room's quiet level (see QUIET_FACTOR)
        self.idle_levels: collections.deque[float] = collections.deque(maxlen=int(PREROLL_S / FRAME_S))
        self.quiet_level = 0.0
        self._vad_carry = np.zeros(0, dtype=np.int16)
        self._vad_score = 0.0
        # Timing of the current turn, for the log: when listening ended, which stages are logged
        self._turn_t0 = 0.0
        self._turn_seen: set[str] = set()
        self._lag_warned = 0.0
        self._listen = {"started": 0.0, "speech": False, "last_voice": 0.0,
                        "no_speech_s": NO_SPEECH_CANCEL_S}
        self._replied = False
        self.always_listening = False   # permanent listening; off at startup
        self._onset = 0                 # voiced frames in a row while idle
        self._quiet_until = 0.0         # echo guard: ignore voices until then
        # Barge-in: recent mic audio while Jarvis talks, Jarvis's leftover echo level, voiced run
        self._barge_buf: collections.deque[bytes] = collections.deque(
            maxlen=int(BARGE_KEEP_S / FRAME_S))
        self._echo_levels: collections.deque[float] = collections.deque(maxlen=int(4 / FRAME_S))
        self._speak_started = 0.0
        self._barge_run = 0
        self._speak_stats: list[tuple[float, bool]] = []   # (level, voiced) while Jarvis talks

    @property
    def barge_mode(self) -> str:
        if BARGE_IN in ("voice", "wake", "off"):
            return BARGE_IN
        return "voice" if "echo cancel" in (self.mic_open or "").lower() else "wake"

    # ---- outputs -------------------------------------------------------

    async def send_to_brain(self, msg) -> None:
        """For the coder: raises if the brain isn't connected, so it can say it later."""
        if self.brain_ws is None or self.brain_ws.closed:
            raise ConnectionError("not connected to the brain")
        await self.brain_ws.send_str(encode(msg))

    @property
    def runs_coder(self) -> bool:
        return bool(self.coder and self.coder.available)

    async def to_brain(self, msg) -> bool:
        if self.brain_ws is None or self.brain_ws.closed:
            await self.to_ui({"type": "error", "message": "Not connected to the brain"})
            return False
        await self.brain_ws.send_str(encode(msg))
        return True

    async def to_ui(self, payload: dict) -> None:
        raw = json.dumps(payload)
        for ws in list(self.ui_sockets):
            try:
                await ws.send_str(raw)
            except ConnectionError:
                self.ui_sockets.discard(ws)

    async def set_state(self, state: str) -> None:
        self.state = state
        await self.to_ui({"type": "terminal_state", "state": state})

    # ---- talking -------------------------------------------------------

    async def start_listening(self, reason: str, no_speech_s: float = NO_SPEECH_CANCEL_S,
                              with_preroll: bool = False, preroll_s: float = PREROLL_S) -> None:
        self.player.clear()  # tapping while Jarvis talks interrupts it
        self._wake_check = None
        if not await self.to_brain(ListenStart(reason)):
            return
        now = time.monotonic()
        self._listen = {"started": now, "speech": False, "last_voice": now, "no_speech_s": no_speech_s}
        if len(self.idle_levels) >= 10:
            # The quieter moments just before (gaps between words): the room's own level
            self.quiet_level = float(np.percentile(self.idle_levels, 20))
        if with_preroll and self.preroll:
            # Send the wake phrase too. It counts as speech, so a bare "Good morning Jarvis"
            # ends after the usual pause and gets a reply instead of waiting for more.
            for frame in list(self.preroll)[-max(1, int(preroll_s / FRAME_S)):]:
                await self.brain_ws.send_bytes(frame)
            self._listen["speech"] = True
        self.preroll.clear()
        self._replied = False
        self._reset_vad()
        await self.set_state("listening")
        log.info("listening (%s); room quiet level %.0f", reason, self.quiet_level)

    async def send_wake_check(self) -> None:
        """The wake model half-heard "...Jarvis": ask the brain whether a wake phrase was said."""
        if self._wake_check and time.monotonic() - self._wake_check[1] > WAKE_CHECK_MAX_AGE_S:
            self._wake_check = None   # the brain never answered; don't block future checks
        if self._wake_check or self.state != "idle" or not self.brain_ws or not self.preroll:
            return
        check_id = uuid.uuid4().hex[:8]
        self._wake_check = (check_id, time.monotonic())
        audio = base64.b64encode(b"".join(self.preroll)).decode()
        await self.to_brain(WakeCheck(check_id, audio))

    async def on_wake_result(self, msg: WakeResult) -> None:
        pending = self._wake_check
        if not pending or pending[0] != msg.check_id:
            return
        self._wake_check = None
        fresh = time.monotonic() - pending[1] < WAKE_CHECK_MAX_AGE_S
        if msg.ok and fresh and self.state == "idle":
            await self.start_listening("wake_phrase", with_preroll=True)

    @property
    def shares_files(self) -> bool:
        return bool(self.files and self.files.available)

    async def on_file_request(self, msg: FileRequest) -> None:
        """The brain wants to read something on this machine: answer it (read-only), off the
        event loop so audio keeps flowing during a long search."""
        if msg.op.startswith("coder_"):
            if self.runs_coder:
                ok, text = await self.coder.handle(msg.op, msg.args)
            else:
                ok, text = False, "This terminal can't run coding jobs."
        elif msg.op.startswith("obsidian_"):
            if self.obsidian and self.obsidian.available:
                ok, text = await asyncio.to_thread(self.obsidian.handle, msg.op, msg.args)
            else:
                ok, text = False, "Obsidian isn't connected on this terminal."
        elif self.shares_files:
            ok, text = await asyncio.to_thread(self.files.handle, msg.op, msg.args)
        else:
            ok, text = False, "This terminal isn't sharing its files."
        ws = self.brain_ws
        if ws is not None and not ws.closed:
            await ws.send_str(encode(FileReply(msg.request_id, ok, text)))

    async def stop_listening(self, cancel: bool = False, why: str = "") -> None:
        now = time.monotonic()
        log.info("[timing] %s after %.2fs listening (%s; last voice %.2fs before)",
                 "cancelled" if cancel else "end of speech", now - self._listen["started"],
                 why or "button", now - self._listen["last_voice"])
        self._turn_t0, self._turn_seen = (0.0 if cancel else now), set()
        await self.to_brain(ListenCancel() if cancel else ListenEnd())
        await self.set_state("idle" if cancel else "waiting")
        if self.wake:
            self.wake.reset()

    async def toggle(self, reason: str) -> None:
        """The big button: talk / stop talking / interrupt."""
        if self.state == "listening":
            await self.stop_listening()
        else:
            await self.start_listening(reason)

    # ---- loops ---------------------------------------------------------

    def _speaker_device(self):
        return find_device(self.devices.speaker, "output")

    def _try_mic(self, device) -> Microphone:
        mic = Microphone(asyncio.get_running_loop(), device)
        mic.start()
        return mic

    async def _open_mic(self) -> Microphone:
        """Open the chosen mic (or the default if it isn't plugged in), retrying until there's one
        (the screen and eye work without one)."""
        warned = False
        while True:
            self._reopen_audio.clear()
            chosen = self.devices.mic
            device = find_device(chosen, "input")
            if chosen not in ("", None) and device is None and not warned:
                log.warning("microphone %r isn't plugged in; using the default", chosen)
            for attempt in dict.fromkeys([device, None]):   # the chosen one, then the default
                try:
                    mic = self._try_mic(attempt)
                    self.mic_open = device_name(attempt, "input")
                    return mic
                except Exception as e:  # PortAudioError, ValueError (no such device)
                    last = e
            if not warned:
                log.warning("no microphone (%s); tap-to-talk and wake word are off until one "
                            "is plugged in. Checking every 10 s.", last)
                warned = True
            self.mic_open = ""
            await self.send_devices()
            try:   # a new choice on the screen tries again straight away
                await asyncio.wait_for(self._reopen_audio.wait(), 10)
            except asyncio.TimeoutError:
                pass
            refresh_devices()

    async def mic_loop(self) -> None:
        while True:
            mic = await self._open_mic()
            self.player.device = self._speaker_device()
            log.info("microphone open: %s; speaker: %s", self.mic_open,
                     device_name(self.player.device, "output"))
            await self.send_devices()
            silent_s = 0.0
            try:
                while True:
                    try:
                        frame = await asyncio.wait_for(mic.queue.get(), MIC_STALL_S)
                    except asyncio.TimeoutError:
                        # An unplugged mic just stops delivering audio, without an error.
                        # Reopen, picking up whatever mic is the default now.
                        log.warning("microphone stopped sending audio (unplugged?); reopening")
                        break
                    if self._reopen_audio.is_set():
                        log.info("switching audio devices")
                        break
                    silent_s = silent_s + FRAME_S if not any(frame) else 0.0
                    if silent_s >= MIC_DEAD_S and self.state == "idle" and not self.player.busy:
                        log.info("microphone has sent only zeros for %.0f s (device changed?); "
                                 "reopening the default mic and speaker", silent_s)
                        break
                    self._check_lag(mic.queue.qsize())
                    await self._on_frame(frame)
            finally:
                try:
                    mic.stop()
                except Exception:
                    pass
            self.player.close()   # re-scanning devices invalidates open streams; it reopens on demand
            refresh_devices()
            if self.state == "listening":
                await self.stop_listening(cancel=True, why="microphone lost")

    def _check_lag(self, waiting: int) -> None:
        """Warn (at most every 10 s) if mic frames pile up: everything would be heard late."""
        now = time.monotonic()
        if waiting >= MIC_LAG_WARN_FRAMES and now - self._lag_warned > 10:
            self._lag_warned = now
            log.warning("[timing] microphone audio is %.1fs behind (this machine is too slow "
                        "for the wake word / voice detector)", waiting * FRAME_S)

    def _reset_vad(self) -> None:
        if self.vad:
            self.vad.reset_states()
        self._vad_carry = np.zeros(0, dtype=np.int16)
        self._vad_score = 0.0

    # ---- choosing the mic and speaker (the picker on the page) ----------

    async def send_devices(self) -> None:
        """Tell the page which devices there are, which are chosen and which are in use."""
        if not self.ui_sockets:
            return
        try:
            found = list_devices()
        except Exception as e:
            log.warning("couldn't list audio devices: %s", e)
            found = {"inputs": [], "outputs": []}
        await self.to_ui({
            "type": "audio_devices", **found,
            "mic": self.devices.mic if isinstance(self.devices.mic, str) else "",
            "speaker": self.devices.speaker if isinstance(self.devices.speaker, str) else "",
            "mic_open": self.mic_open or "none",
            "speaker_open": device_name(self.player.device, "output"),
        })

    async def choose_devices(self, mic: str | None, speaker: str | None) -> None:
        self.devices.set(mic, speaker)
        log.info("audio devices chosen: mic %r, speaker %r", self.devices.mic, self.devices.speaker)
        self._reopen_audio.set()   # the mic loop reopens both (and re-scans) between frames

    def test_speaker(self) -> None:
        if self.player.busy or self.state != "idle":
            return   # don't talk over Jarvis
        self.player.begin(24000)
        self.player.feed(chime(24000))

    def _is_voice(self, frame: bytes, level: float) -> bool:
        if self.vad:
            # A voice detector copes with quiet syllables and mid-sentence pauses far better
            # than mic volume, and ignores fans and keyboard clatter
            pcm = np.concatenate([self._vad_carry, np.frombuffer(frame, dtype=np.int16)])
            usable = len(pcm) // VAD_WINDOW * VAD_WINDOW
            if usable:
                self._vad_score = float(self.vad.predict(pcm[:usable], frame_size=VAD_WINDOW))
            self._vad_carry = pcm[usable:]
            return self._vad_score >= VAD_THRESHOLD
        return level >= max(MIN_SPEECH_RMS, self.noise_floor * 3)

    def _voice_onset(self, frame: bytes, level: float) -> bool:
        """Permanent listening, while idle: has someone clearly started talking?"""
        now = time.monotonic()
        if self.player.busy:
            self._quiet_until = now + ECHO_GUARD_S   # Jarvis talking (e.g. an announcement)
        if now < self._quiet_until:
            self._onset = 0
            return False
        # Voice-like and loud enough: distant chatter and a quiet radio stay below the floor
        if self._is_voice(frame, level) and level >= MIN_SPEECH_RMS:
            self._onset += 1
        else:
            self._onset = 0
        return self._onset >= ONSET_FRAMES

    def set_always_listening(self, on: bool) -> None:
        """The brain switched permanent listening for this terminal."""
        if on == self.always_listening:
            return
        self.always_listening = on
        self._onset = 0
        self._quiet_until = time.monotonic() + ECHO_GUARD_S
        if self.wake:
            self.wake.reset()
        self._reset_vad()
        log.info("permanent listening %s", "on" if on else "off")

    async def _barge_in(self, frame: bytes, level: float) -> bool:
        """While Jarvis is thinking or talking: has someone interrupted? Then stop it and listen."""
        busy = self.player.busy
        if not busy:
            if self._speak_started and self._speak_stats:
                self._log_echo()
            self._speak_started, self._barge_run = 0.0, 0
        mode = self.barge_mode
        if mode == "off" or not self.brain_ws or self.state == "listening" or (
                self.state == "idle" and not busy):
            return False
        self._barge_buf.append(frame)
        # "Hey Jarvis" (idle already listens for it, through the usual path)
        if self.state == "waiting" and self.wake and self.wake.check(frame) == WAKE:
            await self._interrupt("wake word")
            return True
        if mode != "voice" or not busy:
            return False
        now = time.monotonic()
        if not self._speak_started:
            self._speak_started = now
            self._echo_levels.clear()
            self._speak_stats = []
            self._reset_vad()
        voiced = self._is_voice(frame, level)
        self._speak_stats.append((level, voiced))
        self._echo_levels.append(level)
        if len(self._speak_stats) * FRAME_S < BARGE_GRACE_S:   # counted in audio, not wall time
            return False
        echo = float(np.median(self._echo_levels))
        if voiced and level >= max(MIN_SPEECH_RMS, echo * BARGE_ECHO_FACTOR):
            self._barge_run += 1
        else:
            self._barge_run = 0
        if self._barge_run >= BARGE_FRAMES:
            await self._interrupt(f"voice at {level:.0f}, Jarvis's echo about {echo:.0f}")
            return True
        return False

    async def _interrupt(self, why: str) -> None:
        log.info("[barge-in] interrupted Jarvis (%s)", why)
        if self._speak_stats:
            self._log_echo()
        self._speak_started, self._barge_run = 0.0, 0
        self.preroll.clear()
        self.preroll.extend(self._barge_buf)
        self._barge_buf.clear()
        await self.start_listening("barge_in", with_preroll=True, preroll_s=BARGE_KEEP_S)

    def _log_echo(self) -> None:
        """How loud Jarvis's own voice is in the mic while it talks, for tuning barge-in."""
        levels = np.array([lv for lv, _ in self._speak_stats])
        voiced = sum(1 for _, v in self._speak_stats if v)
        log.info("[barge-in] while Jarvis talked (%.1fs): mic level median %.0f, 90%% %.0f, max "
                 "%.0f; voice detector on %d%% of frames", len(levels) * FRAME_S,
                 np.median(levels), np.percentile(levels, 90), levels.max(),
                 100 * voiced // max(1, len(levels)))
        self._speak_stats = []

    async def _on_frame(self, frame: bytes) -> None:
        level = rms(frame)
        self.mic_level = min(1.0, level / 3000.0)
        if await self._barge_in(frame, level):
            return
        if self.state == "idle":
            self.noise_floor = 0.95 * self.noise_floor + 0.05 * level
            self.preroll.append(frame)
            self.idle_levels.append(level)
            if self.always_listening:
                if self.brain_ws and self._voice_onset(frame, level):
                    self._onset = 0
                    await self.start_listening("permanent", with_preroll=True,
                                               preroll_s=ONSET_PREROLL_S)
            elif self.wake and self.brain_ws:
                heard = self.wake.check(frame)
                if heard == WAKE:
                    log.info("[timing] wake word heard")
                    await self.start_listening("wake", with_preroll=True)
                elif heard == MAYBE:
                    # The score rises partway through "Jarvis": wait for the end of the word
                    asyncio.get_running_loop().call_later(
                        0.4, lambda: asyncio.create_task(self.send_wake_check()))
        elif self.state == "listening":
            await self._listening_frame(frame, level)
        elif self.state == "waiting":
            if self.brain_state == "idle" and not self.player.busy:
                if self.always_listening:
                    # Already listening for anything: just don't hear the end of the reply
                    self._quiet_until = time.monotonic() + ECHO_GUARD_S
                    await self.set_state("idle")
                elif FOLLOW_UP_S > 0 and self.brain_ws and self._replied:
                    # Jarvis just answered: carry on the conversation without the wake word.
                    # If nothing is said in time it cancels back to idle (no chain).
                    await self.start_listening("follow_up", no_speech_s=FOLLOW_UP_S)
                else:
                    await self.set_state("idle")
                if self.wake:
                    self.wake.reset()

    async def _listening_frame(self, frame: bytes, level: float) -> None:
        if self.brain_ws is None or self.brain_ws.closed:
            await self.set_state("idle")
            return
        await self.brain_ws.send_bytes(frame)
        now = time.monotonic()
        voice = self._is_voice(frame, level)
        if voice and self.vad and level <= self.quiet_level * QUIET_FACTOR:
            voice = False   # no louder than the room was before: not someone talking to us
        if voice:
            self._listen["speech"] = True
            self._listen["last_voice"] = now
        elapsed = now - self._listen["started"]
        if self._listen["speech"] and now - self._listen["last_voice"] > SILENCE_TO_END_S:
            await self.stop_listening(why=f"{SILENCE_TO_END_S:.1f}s pause")
        elif not self._listen["speech"] and elapsed > self._listen["no_speech_s"]:
            log.info("nothing said, cancelling")
            await self.stop_listening(cancel=True, why="nothing said")
        elif elapsed > MAX_LISTEN_S:
            log.warning("[timing] still hearing voice after %.0fs, so stopping there. If nobody "
                        "was talking, the voice detector is hearing the room: raise "
                        "JARVIS_VAD_THRESHOLD or JARVIS_QUIET_FACTOR", MAX_LISTEN_S)
            await self.stop_listening(why="time limit")

    def _log_turn_timing(self, msg) -> None:
        """Log how long after the end of speech each stage of the brain's answer arrived."""
        if not self._turn_t0:
            return
        stage = {Transcript: "transcript", ReplyText: "first reply text",
                 AudioStart: "first reply audio"}.get(type(msg))
        if stage and stage not in self._turn_seen:
            self._turn_seen.add(stage)
            log.info("[timing] %s %.2fs after end of speech", stage, time.monotonic() - self._turn_t0)
            if isinstance(msg, AudioStart):
                self._turn_t0 = 0.0

    async def brain_loop(self) -> None:
        """Stay connected to the brain, reconnecting if it restarts."""
        delay = 1.0
        async with aiohttp.ClientSession() as http:
            while True:
                try:
                    async with http.ws_connect(self.brain_url, heartbeat=20,
                                               max_msg_size=4 * 1024 * 1024) as ws:
                        self.brain_ws = ws
                        delay = 1.0
                        await ws.send_str(encode(Hello(
                            self.terminal_id, files=self.shares_files,
                            obsidian=bool(self.obsidian and self.obsidian.available),
                            coder=self.runs_coder)))
                        if self.runs_coder:          # anything still waiting on the brain
                            asyncio.create_task(self.coder.reconnected())
                        if self.always_listening:   # the brain restarted: carry on, quietly
                            await ws.send_str(encode(ListenMode(True, quiet=True)))
                        await self.to_ui({"type": "connection", "connected": True})
                        log.info("connected to brain at %s", self.brain_url)
                        async for msg in ws:
                            if msg.type == WSMsgType.TEXT:
                                await self._from_brain(msg.data)
                            elif msg.type == WSMsgType.BINARY and self.state != "listening":
                                # (while listening, any audio still arriving is from a reply
                                # Sir has just interrupted)
                                self.player.feed(msg.data)
                except (aiohttp.ClientError, OSError) as e:
                    log.warning("brain unavailable (%s); retrying in %.0fs", e, delay)
                finally:
                    self.brain_ws = None
                    self.brain_state = "idle"
                    await self.to_ui({"type": "connection", "connected": False})
                    if self.state != "idle":
                        await self.set_state("idle")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15.0)

    async def _from_brain(self, raw: str) -> None:
        msg = decode(raw)
        self._log_turn_timing(msg)
        if isinstance(msg, WakeResult):
            await self.on_wake_result(msg)
            return  # nothing for the page to show
        if isinstance(msg, FileRequest):
            asyncio.create_task(self.on_file_request(msg))
            return  # nor for this
        if isinstance(msg, CoderDecision):
            if self.coder:
                self.coder.decide(msg.request_id, bool(msg.allow), msg.message)
            return
        if isinstance(msg, Emote):
            # Show it when its sentence is actually heard, not when it arrives
            delay = self.player.buffered_seconds
            payload = json.loads(raw)
            asyncio.get_running_loop().call_later(
                delay, lambda: asyncio.create_task(self.to_ui(payload)))
            return
        if isinstance(msg, AudioStart):
            self._replied = True  # Jarvis is answering, so a follow-up makes sense afterwards
            if msg.follow_up and self.state == "idle":
                # Said unprompted (a reminder): ignore the mic while it plays, then listen
                # for an answer as after any reply
                await self.set_state("waiting")
            self.player.begin(msg.sample_rate)
        elif isinstance(msg, AudioEnd):
            pass  # playback drains on its own
        elif isinstance(msg, State):
            self.brain_state = msg.state
        elif isinstance(msg, SetTheme):
            self.theme = msg.theme   # remembered for pages that connect later
        elif isinstance(msg, ListenMode):
            self.set_always_listening(msg.on)
        await self.to_ui(json.loads(raw))  # the page shows everything the brain says

    # ---- touchscreen page ---------------------------------------------

    async def ui_events(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=32 * 1024 * 1024)  # pictures
        await ws.prepare(request)
        self.ui_sockets.add(ws)
        await ws.send_str(json.dumps({"type": "connection", "connected": self.brain_ws is not None}))
        await ws.send_str(json.dumps({"type": "terminal_state", "state": self.state}))
        if self.theme:
            await ws.send_str(json.dumps({"type": "set_theme", "theme": self.theme}))
        await ws.send_str(json.dumps({"type": "listen_mode", "on": self.always_listening}))
        await self.send_devices()
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                action = json.loads(msg.data)
                if action.get("action") == "talk":
                    await self.toggle("button")
                elif action.get("action") == "decision":
                    await self.to_brain(Decision(action["card_id"], action["decision"]))
                elif action.get("action") == "say":
                    # Typed text / pictures: stop listening if we were, then send it on
                    if self.state == "listening":
                        await self.stop_listening(cancel=True, why="typed instead")
                    self.player.clear()
                    images = [{"media_type": str(i.get("media_type", "")), "data": str(i.get("data", ""))}
                              for i in action.get("images", [])][:5]
                    self._replied = False
                    if await self.to_brain(UserInput(str(action.get("text", "")), images)):
                        await self.set_state("waiting")
                elif action.get("action") == "theme":
                    await self.to_brain(SetTheme(str(action.get("theme", ""))))
                elif action.get("action") == "listen_mode":
                    # The toggle: the brain switches it, says so, and tells us (ListenMode)
                    await self.to_brain(ListenMode(bool(action.get("on", not self.always_listening))))
                elif action.get("action") == "audio_rescan":
                    self._reopen_audio.set()   # re-scan for newly plugged-in devices
                elif action.get("action") == "set_audio":
                    mic, speaker = action.get("mic"), action.get("speaker")
                    await self.choose_devices(None if mic is None else str(mic),
                                              None if speaker is None else str(speaker))
                elif action.get("action") == "test_speaker":
                    self.test_speaker()
                elif action.get("action") == "meter":
                    self.meter = bool(action.get("on"))
        finally:
            self.ui_sockets.discard(ws)
        return ws

    async def serve_ui(self) -> web.AppRunner:
        app = web.Application()
        app.router.add_get("/events", self.ui_events)
        app.router.add_get("/", lambda r: web.FileResponse(UI_DIR / "index.html"))
        app.router.add_static("/", UI_DIR)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "0.0.0.0", self.ui_port).start()
        log.info("touchscreen page on http://localhost:%d", self.ui_port)
        return runner

    async def eye_loop(self) -> None:
        """Send the eye's tracking state to the page, and mute it while Jarvis is busy."""
        self.eye.start()
        while True:
            self.eye.mute(self.state == "waiting" or self.player.busy)
            if self.ui_sockets:
                await self.to_ui({"type": "eye", **self.eye.snapshot()})
            await asyncio.sleep(1 / EYE_HZ)

    async def voice_level_loop(self) -> None:
        """While Jarvis speaks, send how loud it is (~20 times a second) so the face moves with it."""
        was_busy = False
        while True:
            busy = self.player.busy
            if self.ui_sockets and (busy or was_busy):
                await self.to_ui({"type": "voice_level", "level": round(self.player.level if busy else 0, 3)})
            was_busy = busy
            if self.meter and self.ui_sockets:   # the device picker's mic level bar
                await self.to_ui({"type": "mic_level", "level": round(self.mic_level, 3)})
            await asyncio.sleep(1 / EYE_HZ)

    async def keyboard_loop(self) -> None:
        """Press Enter in the console to talk (handy when developing)."""
        while True:
            await asyncio.to_thread(input)
            await self.toggle("key")

    async def run(self, keyboard: bool) -> None:
        runner = await self.serve_ui()
        tasks = [asyncio.create_task(self.brain_loop()), asyncio.create_task(self.mic_loop())]
        if keyboard:
            tasks.append(asyncio.create_task(self.keyboard_loop()))
        if self.eye:
            tasks.append(asyncio.create_task(self.eye_loop()))
        tasks.append(asyncio.create_task(self.voice_level_loop()))
        try:
            await asyncio.gather(*tasks)
        finally:
            self.player.close()
            await runner.cleanup()

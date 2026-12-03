"""
Sam - a local AI voice assistant.

Listens on the microphone, wakes up when you say "Sam", transcribes your speech
with Whisper, asks a local Gemma 4 model (via Ollama) for a reply, and speaks it
back in a male voice (Windows "Microsoft David").

Run:   python sam.py           (voice mode)
       python sam.py --text    (type instead of speaking; replies are still spoken)
"""

import argparse
import json
import queue
import re
import sys
import threading
import time

from pathlib import Path

import numpy as np
import requests
import sounddevice as sd

from sam_context import LiveContext
from sam_hud import HudServer, HudState

# ----------------------------------------------------------------- settings --
ASSISTANT_NAME = "Sam"
OLLAMA_URL = "http://localhost:11434/api/chat"
OLLAMA_MODEL = "gemma4:e4b"
WHISPER_MODEL = "base.en"          # tiny.en / base.en / small.en (bigger = more accurate, slower)
VOICE_NAME = "David"               # Windows male voice
SPEECH_RATE = 185                  # words per minute

SAMPLE_RATE = 16000
BLOCK_MS = 30
SILENCE_END_S = 0.9                # stop recording after this much silence
MAX_UTTERANCE_S = 20
FOLLOW_UP_WINDOW_S = 8             # after Sam replies, you can talk without saying "Sam"

LOCATION = ""                      # e.g. "Dublin". Empty = detect automatically from your internet connection
PROJECT_DIRS = [                   # folders Sam treats as your projects
    Path(__file__).parent,
]
HUD_PORT = 8765
HUD_AUTO_HIDE_S = 90               # hide the screen after this long with no conversation (0 = never)

WAKE_WORDS = {"sam", "sam's", "psalm", "salm", "sammy", "samuel"}

SYSTEM_PROMPT = (
    f"You are {ASSISTANT_NAME}, a friendly, helpful personal voice assistant running locally "
    "on the user's Windows computer. Your replies are spoken aloud, so: keep them short "
    "(usually one to three sentences), conversational, and never use markdown, bullet "
    "points, emojis, code blocks or special symbols. Spell out things the way a person "
    "would say them. Round numbers and say units in words (say degrees, percent, megabytes). "
    "You are given live information about the user's PC, local weather, local news and their "
    "projects below; use it to answer questions about those things, and only mention it when "
    "relevant. If you don't know something, say so briefly. You cannot yet execute tasks on the "
    "computer; if asked to, say that ability is coming soon."
)


# ------------------------------------------------------------------- speech --
class Voice:
    """Text-to-speech on a background thread using Windows SAPI (male voice)."""

    def __init__(self):
        self._q: "queue.Queue[str | None]" = queue.Queue()
        self.speaking = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        tts = win32com.client.Dispatch("SAPI.SpVoice")
        for v in tts.GetVoices():
            if VOICE_NAME.lower() in v.GetDescription().lower():
                tts.Voice = v
                break
        # SAPI rate is -10..10; map roughly from words per minute (~180 = 0)
        tts.Rate = max(-10, min(10, round((SPEECH_RATE - 180) / 15)))

        while True:
            text = self._q.get()
            if text is None:
                break
            self._idle.clear()
            self.speaking.set()
            try:
                tts.Speak(text)
            except Exception as e:  # keep the assistant alive if TTS hiccups
                print(f"[voice error] {e}")
            if self._q.empty():
                self.speaking.clear()
                self._idle.set()

    def say(self, text: str):
        text = text.strip()
        if text:
            self._idle.clear()
            self.speaking.set()
            self._q.put(text)

    def wait(self):
        self._idle.wait()


class Ears:
    """Microphone capture with a simple energy-based voice activity detector."""

    def __init__(self, voice: Voice):
        from faster_whisper import WhisperModel

        self.voice = voice
        print(f"Loading speech recognition ({WHISPER_MODEL})...")
        self.model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        self.block = int(SAMPLE_RATE * BLOCK_MS / 1000)
        self._audio: "queue.Queue[np.ndarray]" = queue.Queue()
        self.stream = sd.InputStream(
            samplerate=SAMPLE_RATE, channels=1, dtype="float32",
            blocksize=self.block, callback=self._callback,
        )
        self.stream.start()
        self.threshold = self._calibrate()

    def _callback(self, indata, frames, t, status):
        # Ignore the mic while Sam is talking so he doesn't hear himself.
        if not self.voice.speaking.is_set():
            self._audio.put(indata[:, 0].copy())

    def _calibrate(self) -> float:
        print("Calibrating microphone - please stay quiet for a second...")
        levels = []
        end = time.time() + 1.2
        while time.time() < end:
            try:
                levels.append(self._rms(self._audio.get(timeout=1)))
            except queue.Empty:
                break
        noise = float(np.median(levels)) if levels else 0.005
        threshold = max(noise * 3.0, 0.012)
        print(f"Mic ready (noise {noise:.4f}, threshold {threshold:.4f}).")
        return threshold

    @staticmethod
    def _rms(x: np.ndarray) -> float:
        return float(np.sqrt(np.mean(x * x)) + 1e-9)

    def _flush(self):
        while not self._audio.empty():
            self._audio.get_nowait()

    def listen(self, timeout: float | None = None) -> np.ndarray | None:
        """Block until someone speaks, return the utterance audio (or None on timeout)."""
        pre_roll: list[np.ndarray] = []
        start_wait = time.time()

        # wait for speech to start
        while True:
            if timeout is not None and time.time() - start_wait > timeout:
                return None
            try:
                chunk = self._audio.get(timeout=0.5)
            except queue.Empty:
                continue
            pre_roll.append(chunk)
            pre_roll = pre_roll[-10:]  # keep ~300 ms before speech starts
            if self._rms(chunk) > self.threshold:
                break

        frames = list(pre_roll)
        silence = 0.0
        began = time.time()
        while time.time() - began < MAX_UTTERANCE_S:
            try:
                chunk = self._audio.get(timeout=0.5)
            except queue.Empty:
                break
            frames.append(chunk)
            if self._rms(chunk) < self.threshold:
                silence += BLOCK_MS / 1000
                if silence >= SILENCE_END_S:
                    break
            else:
                silence = 0.0

        audio = np.concatenate(frames)
        if len(audio) < SAMPLE_RATE * 0.35:  # too short - probably a click or bump
            return None
        return audio

    def transcribe(self, audio: np.ndarray) -> str:
        segments, _ = self.model.transcribe(
            audio, language="en", beam_size=1, vad_filter=True,
            initial_prompt=f"Hey {ASSISTANT_NAME}.",
        )
        return " ".join(s.text for s in segments).strip()


# --------------------------------------------------------------------- brain --
class Brain:
    def __init__(self, context=None):
        self.context = context
        self.history = [{"role": "system", "content": SYSTEM_PROMPT}]

    def check(self):
        try:
            tags = requests.get(OLLAMA_URL.replace("/api/chat", "/api/tags"), timeout=5).json()
        except requests.RequestException:
            sys.exit("Can't reach Ollama. Start it (open the Ollama app or run `ollama serve`) and try again.")
        names = [m["name"] for m in tags.get("models", [])]
        if not any(n.startswith(OLLAMA_MODEL) for n in names):
            sys.exit(f"Model '{OLLAMA_MODEL}' isn't installed. Run:  ollama pull {OLLAMA_MODEL}")

    def reply(self, user_text: str):
        """Stream the model's reply, yielding complete sentences as they arrive."""
        self.history.append({"role": "user", "content": user_text})
        messages = list(self.history)
        if self.context is not None:
            # Live info goes on the newest message only, so the unchanged start of the
            # conversation stays cached by Ollama and replies start faster.
            # include the previous question too, so follow-ups like "and tomorrow?" keep their topic
            prev = next((m["content"] for m in reversed(self.history[:-1]) if m["role"] == "user"), "")
            live = ("[LIVE INFORMATION - for reference, updated just now]\n"
                    + self.context.summary(user_text + " " + prev)
                    + "\n[END LIVE INFORMATION]\n\nUser says: " + user_text)
            messages[-1] = {"role": "user", "content": live}
        payload = {
            "model": OLLAMA_MODEL,
            "messages": messages,
            "stream": True,
            "think": False,
            "keep_alive": "30m",
        }
        full, buf = "", ""
        with requests.post(OLLAMA_URL, json=payload, stream=True, timeout=300) as r:
            r.raise_for_status()
            for line in r.iter_lines():
                if not line:
                    continue
                data = json.loads(line)
                piece = data.get("message", {}).get("content", "")
                full += piece
                buf += piece
                # emit finished sentences so Sam starts talking right away
                while True:
                    m = re.search(r"[.!?](\s|$)", buf)
                    if not m or m.end() < 2:
                        break
                    yield buf[: m.end()].strip()
                    buf = buf[m.end():]
                if data.get("done"):
                    break
        if buf.strip():
            yield buf.strip()
        self.history.append({"role": "assistant", "content": full.strip()})
        # keep the conversation from growing forever
        if len(self.history) > 21:
            self.history = [self.history[0]] + self.history[-20:]

    def warm_up(self):
        payload = {"model": OLLAMA_MODEL, "messages": [{"role": "user", "content": "hi"}],
                   "stream": False, "think": False, "keep_alive": "30m",
                   "options": {"num_predict": 1}}
        try:
            requests.post(OLLAMA_URL, json=payload, timeout=300)
        except requests.RequestException:
            pass


def clean_for_speech(text: str) -> str:
    text = re.sub(r"[*_`#>~]", "", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def strip_wake_word(text: str) -> tuple[bool, str]:
    """Return (was_addressed, command_without_wake_word)."""
    words = re.findall(r"[A-Za-z']+|[^A-Za-z'\s]+", text)
    for i, w in enumerate(words):
        if w.lower() in WAKE_WORDS:
            rest = " ".join(words[i + 1:])
            rest = re.sub(r"^[\s,.!?]+", "", rest).strip()
            rest = re.sub(r"\s+([,.!?])", r"\1", rest)
            return True, rest
    return False, text


# ---------------------------------------------------------------------- main --
class Sam:
    def __init__(self, brain: Brain, voice: Voice, hud: HudServer | None, state: HudState):
        self.brain, self.voice, self.hud, self.state = brain, voice, hud, state

    def show(self):
        if self.hud:
            self.hud.show()

    def hide(self):
        if self.hud:
            self.hud.hide()

    def speak(self, text: str):
        """Say a short fixed line and show it on screen."""
        print(f"{ASSISTANT_NAME}: {text}")
        self.state.add("SAM", text)
        self.state.set_status("SPEAKING")
        self.voice.say(text)
        self.voice.wait()

    def respond(self, text: str):
        print(f"\nYou: {text}")
        self.state.add("YOU", text)
        self.state.set_status("THINKING")
        print(f"{ASSISTANT_NAME}: ", end="", flush=True)
        mid = self.state.add("SAM", "")
        try:
            for sentence in self.brain.reply(text):
                print(sentence, end=" ", flush=True)
                self.state.append(mid, sentence)
                self.state.set_status("SPEAKING")
                self.voice.say(clean_for_speech(sentence))
        except requests.RequestException as e:
            print(f"\n[error talking to Ollama] {e}")
            msg = "Sorry, I couldn't reach my brain just now."
            self.state.append(mid, msg)
            self.voice.say(msg)
        print()
        self.voice.wait()

    def handle(self, command: str) -> bool:
        """Built-in commands. Returns False when Sam should quit."""
        c = command.lower().strip(" .!?")
        if c in {"goodbye", "bye", "exit", "quit", "stop listening", "go to sleep", "shut down"}:
            self.speak("Goodbye!")
            self.hide()
            return False
        if re.fullmatch(r"(please )?(hide|close|dismiss) (the |your )?(screen|display|hud|interface)( please)?", c):
            self.speak("Hiding the screen.")
            self.hide()
            return True
        if re.fullmatch(r"(please )?(show|open) (me )?(the |your )?(screen|display|hud|interface)( please)?", c):
            self.show()
            self.speak("Here you go.")
            return True
        self.respond(command)
        return True


def run_text_mode(sam: Sam):
    sam.show()
    print(f"\n{ASSISTANT_NAME} is ready. Type a message (or 'quit').")
    while True:
        sam.state.set_status("LISTENING")
        try:
            text = input("\n> ").strip()
        except (EOFError, KeyboardInterrupt):
            break
        if text and not sam.handle(text):
            break


def run_voice_mode(sam: Sam):
    ears = Ears(sam.voice)
    sam.voice.say(f"Hi, I'm {ASSISTANT_NAME}. Say my name when you need me.")
    sam.voice.wait()
    print(f"\nListening... say \"{ASSISTANT_NAME}, <your question>\". Press Ctrl+C to quit.")

    follow_up_until = 0.0
    while True:
        in_follow_up = time.time() < follow_up_until
        sam.state.set_status("LISTENING" if in_follow_up else "IDLE")
        audio = ears.listen(timeout=max(0.1, follow_up_until - time.time()) if in_follow_up else 1.0)

        if audio is None:
            if in_follow_up:
                follow_up_until = 0.0
                print("(waiting for wake word)")
            idle = time.time() - sam.state.last_activity
            if HUD_AUTO_HIDE_S and sam.hud and sam.hud.window.visible and idle > HUD_AUTO_HIDE_S:
                sam.hide()
            continue

        sam.state.set_status("THINKING")
        text = ears.transcribe(audio)
        if not text:
            continue

        addressed, command = strip_wake_word(text)
        if not addressed and not in_follow_up:
            print(f"(heard, ignoring: {text})")
            continue
        if not addressed:
            command = text

        sam.show()  # "Hey Sam" / "Sam, are you there?" pops the screen up
        if not command:
            sam.speak("Yes?")
            follow_up_until = time.time() + FOLLOW_UP_WINDOW_S
            continue

        if not sam.handle(command):
            break
        ears._flush()  # drop anything picked up while Sam was thinking
        follow_up_until = time.time() + FOLLOW_UP_WINDOW_S


def main():
    parser = argparse.ArgumentParser(description=f"{ASSISTANT_NAME} - local AI voice assistant")
    parser.add_argument("--text", action="store_true", help="type instead of using the microphone")
    parser.add_argument("--no-hud", action="store_true", help="don't show the on-screen interface")
    args = parser.parse_args()

    context = LiveContext(LOCATION, PROJECT_DIRS)
    brain = Brain(context)
    brain.check()
    state = HudState(OLLAMA_MODEL, f"{VOICE_NAME} (male)")
    hud = None if args.no_hud else HudServer(state, context, HUD_PORT)
    if hud:
        print(f"Screen: {hud.url}")
    voice = Voice()
    print(f"Waking up {OLLAMA_MODEL}...")
    brain.warm_up()

    sam = Sam(brain, voice, hud, state)
    try:
        if args.text:
            run_text_mode(sam)
        else:
            run_voice_mode(sam)
    except KeyboardInterrupt:
        print("\nBye!")
    finally:
        sam.hide()


if __name__ == "__main__":
    main()

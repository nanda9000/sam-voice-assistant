# Sam – local AI voice assistant

Whisper (speech → text) → Gemma 4 e4b via Ollama (thinking) → Windows "David" male voice (text → speech),
with a full-screen HUD showing live PC performance, weather, local news and your projects.

## Run
- Double-click `run_sam.bat` (or `.venv\Scripts\python.exe sam.py`)
- Say **"Hey Sam"** / **"Sam, are you there?"** → the HUD pops up full screen and Sam answers.
- Ask about anything on screen: "How's my PC doing?", "What's the weather?", "Any local news?", "What's the status of my project?"
- After he answers you have 8 seconds to follow up without saying his name.
- "Sam, hide the screen" / "Sam, show the screen", or press **Esc** / **✕ HIDE**. It also hides itself after 90 s of quiet.
- "Sam, goodbye" or Ctrl+C quits.
- Options: `--text` (type instead of speak), `--no-hud` (no screen).

Ollama must be running (it starts automatically with Windows after install).

## Files
- `sam.py` – listening, wake word, model, voice, main loop. **Settings at the top.**
- `sam_context.py` – live feeds: PC stats (psutil + Windows GPU counters), weather (Open-Meteo), local news (Google News RSS), project scanner.
- `sam_hud.py` – local web server (127.0.0.1:8765) + Edge/Chrome app window for the HUD.
- `ui/sam_hud.html` – the HUD screen.

## Settings (top of `sam.py`)
- `LOCATION` – empty = auto-detect city from your internet connection; set e.g. `"Dublin"` to fix it.
- `PROJECT_DIRS` – folders Sam treats as your projects (add more paths to this list).
- `HUD_AUTO_HIDE_S`, `OLLAMA_MODEL`, `WHISPER_MODEL`, `VOICE_NAME`, `SPEECH_RATE`, wake words, system prompt.

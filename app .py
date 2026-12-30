"""
Viora Cloud Backend (Render-ready)
Created by Bismark Dogbey | STARBULLET TECH

Derived from desktop backend.py with headless-safe cloud dependencies only
(no pyaudio, pygame, pyautogui, pyttsx3, pyperclip, or opencv-python).

Environment variables (set in Render Dashboard -> Environment):
  GEMINI_API_KEY      AI service 1 (set at least one service)
  OTHER_AI_URL        AI service 2: full chat completions address
  OTHER_AI_KEY        AI service 2: key
  OTHER_AI_MODEL      AI service 2: model name
  ANTHROPIC_API_KEY   AI service 3: Claude (paid)
  VIORA_APP_KEY       Optional Bearer token (>=16 chars) for /api/v1/ask
  GEMINI_MODEL        Optional (default: gemini-flash-latest)
  ALLOWED_ORIGINS     Optional comma-separated CORS origins (default: *)
"""

import ast
import collections
import concurrent.futures as futures
import datetime
import hmac
import json
import operator
import os
import re
import time
import urllib.parse
import urllib.request

import requests
from flask import Flask, abort, jsonify, request, send_from_directory
from flask_cors import CORS

CREDIT = "Created by Bismark Dogbey | STARBULLET TECH"
MODEL = os.getenv("GEMINI_MODEL", "gemini-flash-latest")

# Reused connections save a new secure handshake on every question
HTTP = requests.Session()
# Services that just failed are tried last for a while
_cooldown = {}
POOL = futures.ThreadPoolExecutor(max_workers=16)
HEDGE_AFTER = 6  # seconds before the backup service is started as well

def post_json(url, payload, headers, timeout=45):
    r = HTTP.post(url, json=payload, headers={"User-Agent": "Viora", **headers}, timeout=(5, timeout))
    r.raise_for_status()
    return r.json()


def env(name):
    return os.getenv(name, "").strip()


def ask_other(system, messages):
    """Any service with an OpenAI-compatible chat completions address (Groq and others)."""
    data = post_json(
        env("OTHER_AI_URL"),
        {"model": env("OTHER_AI_MODEL"), "messages": [{"role": "system", "content": system}, *messages]},
        {"Authorization": f"Bearer {env('OTHER_AI_KEY')}"},
    )
    return (data["choices"][0]["message"]["content"] or "").strip()


def ask_claude(system, messages):
    data = post_json(
        "https://api.anthropic.com/v1/messages",
        {"model": env("VIORA_MODEL") or "claude-haiku-5-5", "max_tokens": 1500,
         "system": system, "messages": messages},
        {"x-api-key": env("ANTHROPIC_API_KEY"), "anthropic-version": "2023-06-01"},
    )
    return "".join(b.get("text", "") for b in data["content"] if b["type"] == "text").strip()


def available_ai():
    """AI services that have their settings filled in, in the order they are tried."""
    services = []
    if env("OTHER_AI_URL") and env("OTHER_AI_KEY") and env("OTHER_AI_MODEL"):
        services.append(("other", ask_other))
    if env("GEMINI_API_KEY"):
        services.append(("gemini", ask_gemini))
    if env("ANTHROPIC_API_KEY"):
        services.append(("claude", ask_claude))
    return services


ROYAL_VOICES = {
    "amethyst": {"voice": "en-GB-SoniaNeural", "style": "regal", "accent": "British"},
    "violet": {"voice": "en-GB-LibbyNeural", "style": "graceful", "accent": "British"},
    "orchid": {"voice": "en-US-AvaNeural", "style": "velvet", "accent": "American"},
    "lavender": {"voice": "en-US-JennyNeural", "style": "calm", "accent": "American"},
    "iris": {"voice": "en-NG-EzinneNeural", "style": "graceful", "accent": "Nigerian"},
    "plum": {"voice": "en-ZA-LeahNeural", "style": "regal", "accent": "South African"},
}

MODES = {
    "general": "",
    "study": "Study coach. Ask one question at a time, explain mistakes kindly, and keep score.",
    "interview": "Practice job interviewer. Ask the role first, then one question at a time with short honest feedback.",
    "maths": "Maths and science tutor. State given values, formula, steps with units, then final answer.",
    "chatbot": "Live Chat mode. Reply naturally in 1 to 3 short sentences, warm and conversational.",
    "research": "You have no live web search. Compare what you know, give dates, and note what is uncertain.",
    "translator": "Translate whatever the user says and reply with the translation only.",
    "coding": "Patient programming helper. Provide clean code and explain briefly how to run it.",
    "advice": "Give honest, practical options with trade-offs.",
    "writing": "Help write and edit clearly while keeping the user's voice.",
}

# Names the web page uses for its mode buttons
MODE_ALIASES = {"chat": "general", "translate": "translator", "math": "maths"}
MODES.update({
    "summarize": "Summarize the text clearly and briefly.",
    "music": "Help with music ideas and original lyrics. You cannot play audio.",
    "image": "You cannot create images here. Say so, and offer a detailed image prompt.",
    "video": "You cannot create videos here. Say so, and offer a script or storyboard.",
})

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLIC_FILES = {"index.html", "styles.css", "app.js", "viora-link.js", "manifest.json"}

app = Flask(__name__, static_folder=None)
raw_origins = os.getenv("ALLOWED_ORIGINS", "*").strip()
origins = "*" if raw_origins == "*" else [o.strip() for o in raw_origins.split(",") if o.strip()]
CORS(app, resources={r"/api/*": {"origins": origins}})

_rate_windows = collections.defaultdict(lambda: collections.deque(maxlen=40))
_weather_cache = {}

MATHS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

UNITS = {
    "km": ("length", 1000),
    "kilometres": ("length", 1000),
    "kilometers": ("length", 1000),
    "miles": ("length", 1609.344),
    "metres": ("length", 1),
    "meters": ("length", 1),
    "feet": ("length", 0.3048),
    "inches": ("length", 0.0254),
    "cm": ("length", 0.01),
    "kg": ("mass", 1),
    "kilograms": ("mass", 1),
    "pounds": ("mass", 0.45359237),
    "grams": ("mass", 0.001),
}

SKY = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "cloudy",
    45: "fog", 48: "fog", 51: "light drizzle", 53: "drizzle", 55: "heavy drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain",
    80: "light showers", 81: "showers", 82: "violent showers",
    95: "thunderstorm", 96: "thunderstorm with hail", 99: "thunderstorm with hail",
}


def ask_gemini(system, messages):
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set in Render Environment Variables.")
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [
            {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
            for m in messages
        ],
        "generationConfig": {"maxOutputTokens": 4000},
    }
    data = post_json(
        f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent",
        payload,
        {"x-goog-api-key": api_key},
        timeout=45,
    )
    parts = data["candidates"][0]["content"]["parts"]
    answer = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not answer:
        raise ValueError("empty reply")
    return answer


def _eval_math(node):
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_eval_math(node.operand)
    if isinstance(node, ast.BinOp) and type(node.op) in MATHS:
        left, right = _eval_math(node.left), _eval_math(node.right)
        if isinstance(node.op, ast.Pow) and (abs(left) > 1e6 or abs(right) > 100):
            raise ValueError("too large")
        result = MATHS[type(node.op)](left, right)
        if isinstance(result, complex) or abs(result) > 1e15:
            raise ValueError("too large")
        return result
    raise ValueError("not arithmetic")


def _plain(n):
    return f"{n:,.6f}".rstrip("0").rstrip(".")


def try_instant_reply(text):
    low = text.lower().strip(" .!?")
    now = datetime.datetime.now(datetime.timezone.utc)
    if low in ("what time is it", "what is the time", "what's the time"):
        return f"It's {now:%I:%M %p} UTC."
    if low in ("what is the date", "what's the date", "what day is it", "what is today's date"):
        return f"Today is {now:%A %d %B %Y}."

    m_conv = re.fullmatch(r"convert (-?[\d.]+) (\w+) to (\w+)", low)
    if m_conv:
        val, src, dst = m_conv.groups()
        try:
            num = float(val)
            if {src, dst} == {"celsius", "fahrenheit"}:
                res = num * 9 / 5 + 32 if src == "celsius" else (num - 32) * 5 / 9
                return f"{_plain(num)} {src} is {_plain(round(res, 2))} {dst}."
            if src in UNITS and dst in UNITS and UNITS[src][0] == UNITS[dst][0]:
                res = num * UNITS[src][1] / UNITS[dst][1]
                return f"{_plain(num)} {src} is {_plain(round(res, 2))} {dst}."
        except ValueError:
            pass

    m_calc = re.fullmatch(r"(?:calculate|what is|what's|work out) (.+)", low)
    if m_calc:
        expr = re.sub(r"(?<=\d),(?=\d{3})", "", m_calc.group(1))
        for words, sign in [
            ("divided by", "/"), ("multiplied by", "*"), ("to the power of", "**"),
            ("times", "*"), ("plus", "+"), ("minus", "-"),
            ("percent of", "/100*"), ("% of", "/100*"), ("×", "*"), ("÷", "/"),
        ]:
            expr = expr.replace(words, sign)
        expr = re.sub(r"(?<=\d)\s*x\s*(?=\d)", "*", expr)
        if len(expr) <= 80 and re.fullmatch(r"[\d\s.+*/%()-]+", expr) and re.search(r"\d\s*[+*/%-]", expr):
            try:
                return f"That's {_plain(_eval_math(ast.parse(expr.strip(), mode='eval').body))}."
            except ZeroDivisionError:
                return "You can't divide by zero."
            except (ValueError, SyntaxError, OverflowError, RecursionError):
                return None
    return None


def get_json(url, **params):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    cached = _weather_cache.get(url)
    if cached and time.time() - cached[0] < 1800:
        return cached[1]
    req = urllib.request.Request(url, headers={"User-Agent": "Viora"})
    with urllib.request.urlopen(req, timeout=10) as r:
        data = json.load(r)
    _weather_cache[url] = (time.time(), data)
    return data


def rate_limited():
    now = time.time()
    if len(_rate_windows) > 5000:
        _rate_windows.clear()
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    window = _rate_windows[ip]
    if len(window) == window.maxlen and now - window[0] < 60:
        return True
    window.append(now)
    return False


def check_optional_bearer():
    key = os.getenv("VIORA_APP_KEY", "").strip()
    if not key:
        return  # Public mode if VIORA_APP_KEY is not configured
    if len(key) < 16:
        abort(500, description="VIORA_APP_KEY must be at least 16 characters.")
    sent = request.headers.get("Authorization", "")
    if not hmac.compare_digest(sent.encode(), f"Bearer {key}".encode()):
        abort(401)


@app.get("/")
def root():
    return send_from_directory(BASE_DIR, "index.html")


@app.get("/<path:name>")
def web_files(name):
    # Only the web files are public; app.py itself is never served
    if name.startswith("assets/"):
        return send_from_directory(os.path.join(BASE_DIR, "assets"), name[len("assets/"):])
    if name in PUBLIC_FILES:
        return send_from_directory(BASE_DIR, name)
    abort(404)


@app.get("/api/health")
def health():
    return jsonify(
        ok=True,
        ai_configured=bool(available_ai()),
        credit=CREDIT,
    )


@app.get("/api/royal-voices")
def royal_voices():
    return jsonify(voices=ROYAL_VOICES, credit=CREDIT)


@app.get("/api/weather")
def weather():
    city = request.args.get("city", "Accra").strip() or "Accra"
    try:
        found = get_json("https://geocoding-api.open-meteo.com/v1/search", name=city, count=1)
        if not found.get("results"):
            return jsonify(error=f"Could not find a place called {city}."), 404
        place = found["results"][0]
        w = get_json(
            "https://api.open-meteo.com/v1/forecast",
            latitude=place["latitude"],
            longitude=place["longitude"],
            timezone="auto",
            current="temperature_2m,relative_humidity_2m,wind_speed_10m,weather_code",
        )
        cur = w["current"]
        return jsonify(
            location=f"{place['name']}, {place.get('country', '')}",
            temperature_c=cur["temperature_2m"],
            condition=SKY.get(cur["weather_code"], "mixed"),
            humidity_pct=cur["relative_humidity_2m"],
            wind_kmh=cur["wind_speed_10m"],
            credit=CREDIT,
        )
    except Exception:
        return jsonify(error="Weather service unavailable right now."), 502


@app.post("/api/chat")
@app.post("/api/v1/ask")
def ask():
    if request.path.startswith("/api/v1/"):
        check_optional_bearer()
    if rate_limited():
        return jsonify(error="Too many requests. Try again in a minute."), 429

    body = request.get_json(silent=True)
    body = body if isinstance(body, dict) else {}
    question = str(body.get("question") or body.get("message") or "").strip()
    if not question or len(question) > 4000:
        return jsonify(error="Send a question of 1 to 4000 characters."), 400

    instant = try_instant_reply(question)
    if instant is not None:
        return jsonify(answer=instant, reply=instant, source="instant", credit=CREDIT)

    mode = str(body.get("mode", "general")).lower().strip()
    mode = MODE_ALIASES.get(mode, mode)
    mode_note = MODES.get(mode, "")
    extra_instructions = str(body.get("instructions", ""))[:2000]
    history = body.get("history", [])
    messages = []
    if isinstance(history, list):
        for item in history[-6:]:
            if isinstance(item, dict) and item.get("role") in ("user", "assistant"):
                content = str(item.get("content", "")).strip()
                if content:
                    messages.append({"role": item["role"], "content": content[:2000]})
    while messages and messages[0]["role"] != "user":
        messages.pop(0)
    messages.append({"role": "user", "content": question})

    system = (
        "You are Viora, an elegant, warm, intelligent AI assistant created by "
        "Bismark Dogbey | STARBULLET TECH. Be concise, honest, and helpful. "
        f"{mode_note} {extra_instructions}"
    ).strip()

    services = available_ai()
    if not services:
        return jsonify(error="No AI key is set in Render Environment Variables."), 503

    now = time.time()
    services.sort(key=lambda item: _cooldown.get(item[0], 0) > now)

    def attempt(name, ask_service):
        try:
            answer = ask_service(system, messages)
            if answer:
                return name, answer, False
        except requests.HTTPError as e:
            status = e.response.status_code
            print(f"{name} error {status}: {e.response.text[:500]}", flush=True)
            _cooldown[name] = time.time() + 60
            return name, None, status == 429
        except Exception as e:
            print(f"{name} failed: {e!r}", flush=True)
        _cooldown[name] = time.time() + 60
        return name, None, False

    # Start the first service. Add the next one if it is slow or fails; first answer wins.
    limited = False
    waiting = set()
    queue = list(services)
    deadline = time.time() + 60
    while (queue or waiting) and time.time() < deadline:
        if queue:
            waiting.add(POOL.submit(attempt, *queue.pop(0)))
        wait_for = HEDGE_AFTER if queue else max(0, deadline - time.time())
        done, waiting = futures.wait(waiting, timeout=wait_for, return_when=futures.FIRST_COMPLETED)
        for job in done:
            name, answer, hit_limit = job.result()
            limited = limited or hit_limit
            if answer:
                return jsonify(answer=answer, reply=answer, source=name, credit=CREDIT)

    if limited:
        return jsonify(error="Usage limit reached. Please try again later."), 429
    return jsonify(error="Viora could not answer. Please try again."), 502


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)

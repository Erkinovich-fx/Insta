import json
import os
import re
import time
import threading
import random
from collections import deque
from datetime import datetime
from urllib.parse import unquote

import requests
from instagrapi import Client
from instagrapi.exceptions import (
    LoginRequired,
    PleaseWaitFewMinutes,
    RateLimitError,
    FeedbackRequired,
    ChallengeRequired,
    ClientThrottledError,
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

_builtin_print = print
_print_lock = threading.Lock()


def print(*args, **kwargs):
    """Har bir log qatori boshida hozirgi vaqt: [24.11 21:40:05]. Bir nechta akkaunt bir vaqtda
    yozganda qatorlar aralashib ketmasligi uchun lock ishlatiladi."""
    stamp = datetime.now().strftime("%d.%m %H:%M:%S")
    with _print_lock:
        _builtin_print(f"[{stamp}]", *args, **kwargs)


def fmt_time(ts):
    """Xabar/izoh yozilgan vaqt (telefoningiz vaqt mintaqasida)."""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%d.%m %H:%M:%S") if ts else "?"
    except (TypeError, ValueError, OSError):
        return "?"


# 1. AI SOZLAMALARI
# Bot bir nechta bepul AI xizmatidan foydalanadi: biri kunlik limitga yetsa, avtomatik keyingisiga
# o'tadi (yuqoridagisi birinchi). Kalitni qo'shtirnoq ichiga yozing. Bir xizmatdan bir nechta kalit
# bo'lsa vergul bilan yozing: "kalit1,kalit2". "*****" qolgan qatorlar e'tiborga olinmaydi.
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or "AIza*****"              # 1 (TAVSIYA): https://aistudio.google.com/apikey
CEREBRAS_API_KEY = os.getenv("CEREBRAS_API_KEY") or "csk-*****"          # 2: https://cloud.cerebras.ai
GROQ_API_KEY = os.getenv("GROQ_API_KEY") or "gsk_*****"                  # 3: https://console.groq.com/keys
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY") or "sk-or-*****"    # 4: https://openrouter.ai/keys


def describe_key(key):
    """Kalitni to'liq ko'rsatmasdan: gsk_WmJO…vL00 (56 belgi)."""
    return f"{key[:8]}…{key[-4:]} ({len(key)} belgi)" if key else "YO'Q"


ACCOUNTS_FILE = "accounts.json"
DB_FILE = "replied_data.json"

# Katta akkauntlar uchun sozlamalar
# Tezlik: DM lar tez-tez, izohlar va so'rovlar kamroq tekshiriladi.
# DM_POLL_DELAY ni juda kichik qilmang — Instagram ko'p so'rovda cheklov (PleaseWait) qo'yadi.
DM_POLL_DELAY = (18, 26)         # Asosiy/Umumiy DM lar har necha sekundda tekshiriladi
PENDING_INTERVAL = 45            # So'rovlar (Requests) jildi har necha sekundda
COMMENTS_INTERVAL = 90           # Izohlar har necha sekundda tekshiriladi
DEEP_SCAN_INTERVAL = 300         # Har 5 daqiqada inbox chuqurroq (bir necha sahifa) o'qiladi
REQUEST_DELAY = [0.3, 1.0]       # Har bir Instagram so'rovidan oldingi pauza (instagrapi)
DM_THREADS_PER_BOX = 50          # Chuqur tekshiruvda har bir jilddan nechta chat olinadi
PENDING_PAGES = 3                # So'rovlar jildidan nechta sahifa (har biri ~20 chat)
MEDIA_TO_WATCH = 10              # Eng yangi nechta post/reels kuzatiladi
MEDIA_REFRESH_SEC = 600          # Postlar ro'yxati har 10 daqiqada yangilanadi
COMMENT_PAGES = 3                # Har bir postdan nechta izoh sahifasi o'qiladi
MAX_REPLIES_PER_CYCLE = 16       # Bir aylanishda maksimum javoblar (spam-blokdan himoya)
MAX_REPLIES_PER_HOUR = 120       # Bir akkaunt uchun soatiga maksimum javob

# Salbiy izohlar: SHIKOYAT — javob yozilmaydi, log'ga yoziladi (o'zingiz javob berasiz).
# HAQORAT (so'kinish/haqorat/spam) — javob yozilmaydi; o'chirish yoqilgan bo'lsa o'chiriladi.
DELETE_INSULT_COMMENTS = True    # True = haqorat/spam izohlar o'chiriladi, False = faqat javob yozilmaydi
MAX_DELETES_PER_HOUR = 30        # Bir akkaunt soatiga ko'pi bilan nechta izoh o'chiradi
NEGATIVE_LOG_FILE = "salbiy_izohlar.log"
ACTION_DELAY = (2, 5)            # Har bir javobdan keyingi pauza
DB_MAX_IDS = 20000               # Bazada saqlanadigan maksimum ID lar

# Eski (bot ishga tushishidan oldingi) xabar/izohlarga ham javob berish.
# 0 = faqat bot ishga tushgandan keyin kelganlariga javob beradi.
DM_MAX_AGE_HOURS = 48            # Javobsiz qolgan DM / so'rovlarga necha soatgacha javob beriladi
COMMENT_MAX_AGE_HOURS = 720      # Izohlarga necha soatgacha (720 = 30 kun) javob beriladi

DEFAULT_BEHAVIOR = (
    "Sen juda xushmuomala yordamchisan. Mijoz qaysi tilda yozsa, o'sha tilda javob qaytar "
    "(asosan O'zbek tilida). Qisqa, lo'nda va kamida 2 ta emoji ishlat."
)

# Instagram cheklov/sessiya xatolari — bular yuqoriga uzatiladi va asosiy siklda qayta ishlanadi
IG_FATAL_ERRORS = (LoginRequired, PleaseWaitFewMinutes, RateLimitError,
                   ChallengeRequired, ClientThrottledError, FeedbackRequired)

# --- AI XIZMATLARI (bir nechta, avtomatik almashinadi) ---
def _parse_keys(raw):
    """"k1,k2" ham, "k1", "k2" (qo'shtirnoqlar alohida) ham qabul qilinadi."""
    if isinstance(raw, (list, tuple)):
        raw = ",".join(str(x) for x in raw if x)
    keys = []
    for k in (raw or "").split(","):
        k = k.strip().strip('"').strip("'").strip()
        if k and "*" not in k:
            keys.append(k)
    return keys


def _version(model_id):
    m = re.search(r"(\d+(?:\.\d+)?)", model_id)
    return float(m.group(1)) if m else 0.0


def _rank_by_keywords(keywords):
    def rank(model_id):
        mid = model_id.lower()
        for i, kw in enumerate(keywords):
            if kw in mid:
                return (i, -_version(mid))
        return (len(keywords), -_version(mid))
    return rank


AI_PROVIDERS = [
    {
        "name": "Gemini",
        "keys": _parse_keys(GEMINI_API_KEY),
        "base": "https://generativelanguage.googleapis.com/v1beta/openai",
        # flash-lite: eng tez, eng ko'p bepul limit, "o'ylash" (thinking) o'chiq
        "models": ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-2.0-flash"],
        "include": lambda m: "gemini" in m and "flash" in m and not any(
            x in m for x in ("image", "tts", "audio", "live", "embedding", "thinking", "exp", "native", "computer")),
        # Barqaror (preview emas) birinchi, keyin "lite" (tez, bepul limiti ko'p), keyin eng yangi versiya.
        # Har bir modelning o'z limiti bor — bittasi tugasa keyingisiga o'tiladi.
        "rank": lambda m: ("preview" in m, "lite" not in m, -_version(m)),
        "max_models": 8,
        # Gemini'da max_tokens ichiga "o'ylash" tokenlari ham kiradi — cheklasak javob bo'sh qoladi
        "max_tokens": None,
    },
    {
        "name": "Cerebras",
        "keys": _parse_keys(CEREBRAS_API_KEY),
        "base": "https://api.cerebras.ai/v1",
        "models": ["llama-3.3-70b", "gpt-oss-120b", "qwen-3-32b", "llama3.1-8b"],
        "include": lambda m: True,
        "rank": _rank_by_keywords(["llama-3.3", "llama-4", "gpt-oss", "qwen", "llama"]),
        "max_tokens": 400,
    },
    {
        "name": "Groq",
        "keys": _parse_keys(GROQ_API_KEY),
        "base": "https://api.groq.com/openai/v1",
        "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
        "include": lambda m: not any(x in m for x in ("whisper", "guard", "vision", "tts", "audio", "embed", "compound")),
        "rank": _rank_by_keywords(["llama-3.3-70b", "llama-4", "llama-3.1-8b", "gemma", "gpt-oss", "kimi", "qwen", "deepseek"]),
        "max_tokens": 400,
    },
    {
        "name": "OpenRouter",
        "keys": _parse_keys(OPENROUTER_API_KEY),
        "base": "https://openrouter.ai/api/v1",
        "models": ["meta-llama/llama-3.3-70b-instruct:free", "google/gemma-3-27b-it:free"],
        "include": lambda m: m.endswith(":free"),
        "rank": _rank_by_keywords(["llama-3.3-70b", "gemini", "gemma-3-27b", "deepseek", "qwen", "mistral", "llama"]),
        "max_tokens": 400,
        "max_models": 5,
    },
]

http = requests.Session()  # ulanishni qayta ishlatadi (har safar yangi TLS emas)
ai_lock = threading.Lock()
ai_status = {"down": False, "last_warn": 0, "current": None}
_cooldown = {}        # (xizmat, kalit, model yoki None) -> qachongacha kutish (epoch)
_dead_models = set()  # (xizmat, model) — mavjud bo'lmagan modellar
_warned = set()


def _auth(key):
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _warn_once(tag, text):
    with ai_lock:
        if tag in _warned:
            return
        _warned.add(tag)
    print(text)


def _set_cooldown(slot, seconds):
    with ai_lock:
        _cooldown[slot] = max(_cooldown.get(slot, 0), time.time() + seconds)


def _cooled(slot):
    with ai_lock:
        return _cooldown.get(slot, 0) > time.time()


def _retry_after(res):
    """429 javobidan qancha kutish kerakligini aniqlaydi (sekund)."""
    try:
        if res.headers.get("retry-after"):
            return min(max(float(res.headers["retry-after"]), 5), 6 * 3600)
    except (TypeError, ValueError):
        pass
    text = res.text or ""
    m = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m)?(?:([\d.]+)s)?", text)
    if m and any(m.groups()):
        h, mi, s = (float(x) if x else 0 for x in m.groups())
        return min(max(h * 3600 + mi * 60 + s, 5), 6 * 3600)
    m = re.search(r'"retryDelay"\s*:\s*"(\d+)', text)
    if m:
        return min(max(float(m.group(1)), 5), 6 * 3600)
    if re.search(r"per.?day|perday|daily|tpd|rpd", text, re.I):
        return 3600  # kunlik limit — 1 soatdan keyin yana tekshiramiz
    return 60


def _discover_models(p):
    """Xizmatning hozirgi modellar ro'yxatini oladi (modellar nomi vaqt o'tib o'zgaradi)."""
    key = p["keys"][0]
    try:
        res = http.get(f"{p['base']}/models", headers=_auth(key), timeout=15)
    except Exception as e:
        print(f"[AI] {p['name']}: modellar ro'yxatini olib bo'lmadi ({type(e).__name__}), standart ro'yxat ishlatiladi.")
        return
    if res.status_code != 200:
        print(f"[AI] {p['name']}: /models javobi {res.status_code} — {res.text[:150]}")
        return
    try:
        data = res.json()
        items = data.get("data") or data.get("models") or []
        ids = [str(m.get("id") or m.get("name") or "").replace("models/", "") for m in items]
    except Exception:
        return
    ids = sorted({i for i in ids if i and p["include"](i.lower())}, key=lambda i: p["rank"](i.lower()))
    if ids:
        p["models"] = ids[: p.get("max_models", 6)]


def init_ai():
    active = [p for p in AI_PROVIDERS if p["keys"]]
    if not active:
        print("[AI] ❌ HECH BIR AI KALIT YOZILMAGAN! main.py boshidagi GEMINI_API_KEY (tavsiya) qatoriga kalit yozing:\n"
              "     https://aistudio.google.com/apikey  dan bepul kalit oling.")
        return
    for p in AI_PROVIDERS:
        if not p["keys"]:
            continue
        _discover_models(p)
        keys = ", ".join(describe_key(k) for k in p["keys"])
        print(f"[AI] {p['name']}: {len(p['keys'])} ta kalit ({keys}) | modellar: {', '.join(p['models'][:4])}")


def _handle_error(p, key, model, res):
    name, text = p["name"], (res.text or "")[:300]
    low = text.lower()
    if res.status_code == 429:
        wait = _retry_after(res)
        _set_cooldown((name, key, model), wait)
        print(f"[AI] {name} / {model}: limit tugadi, {int(wait // 60)} daq {int(wait % 60)} s dam oladi → keyingisiga o'tildi.")
    elif "location is not supported" in low or "not available in your country" in low or "unsupported_country" in low:
        _set_cooldown((name, key, None), 6 * 3600)
        _warn_once(("region", name), f"[AI] ❌ {name} sizning mamlakatingizda ishlamaydi (VPN kerak). Boshqa xizmatlar ishlatiladi.")
    elif "free tier is not available" in low or "set up billing" in low or "free_tier" in low:
        _set_cooldown((name, key, None), 6 * 3600)
        _warn_once(("billing", name, key),
                   f"[AI] ❌ {name} kaliti {describe_key(key)}: bu Google loyihasida (project) BEPUL tarif yo'q — "
                   f"Google faqat pullik tarifga (billing) ruxsat beryapti. Shu loyihada yangi kalit ochish yordam "
                   f"bermaydi. Boshqa xizmatlar (Cerebras/Groq/OpenRouter) ishlatiladi.")
    elif res.status_code in (401, 403) or "api key not valid" in low or "invalid api key" in low or "api_key_invalid" in low:
        _set_cooldown((name, key, None), 3600)
        _warn_once(("key", name, key), f"[AI] ❌ {name} kaliti noto'g'ri yoki o'chirilgan: {describe_key(key)} ({res.status_code}). "
                                       f"Boshqa kalit/xizmat ishlatiladi.")
    elif res.status_code in (400, 404) and ("model" in low or res.status_code == 404):
        with ai_lock:
            _dead_models.add((name, model))
        print(f"[AI] {name}: '{model}' modeli ishlamaydi ({res.status_code}), ro'yxatdan chiqarildi.")
    elif res.status_code == 402:
        _set_cooldown((name, key, None), 6 * 3600)
        _warn_once(("pay", name, key), f"[AI] ❌ {name}: balans/bepul limit tugagan (402).")
    else:
        _set_cooldown((name, key, model), 20)
        print(f"[AI] {name} / {model}: xato {res.status_code}: {text[:150]}")


def ai_available():
    """Hozir kamida bitta AI (kalit + model) limitda emasmi?"""
    for p in AI_PROVIDERS:
        for key in p["keys"]:
            if _cooled((p["name"], key, None)):
                continue
            for m in p["models"]:
                if (p["name"], m) not in _dead_models and not _cooled((p["name"], key, m)):
                    return True
    return False


def _clean_reply(reply):
    reply = (reply or "").strip()
    if "</think>" in reply:
        reply = reply.split("</think>")[-1].strip()
    elif "<think>" in reply:
        return ""  # fikrlash tugamay kesilgan
    return reply.replace("**", "").strip().strip('"').strip()


def call_ai(system_prompt, user_prompt):
    """Birinchi ishlayotgan AI xizmatidan javob oladi. Limit tugasa — keyingisiga o'tadi."""
    for p in AI_PROVIDERS:
        for key in p["keys"]:
            if _cooled((p["name"], key, None)):
                continue
            for model in list(p["models"]):
                if (p["name"], model) in _dead_models or _cooled((p["name"], key, model)):
                    continue
                data = {
                    "model": model,
                    "messages": [{"role": "system", "content": system_prompt},
                                 {"role": "user", "content": user_prompt}],
                    "temperature": 0.6,
                }
                if p.get("max_tokens"):
                    data["max_tokens"] = p["max_tokens"]
                try:
                    res = http.post(f"{p['base']}/chat/completions", headers=_auth(key), json=data, timeout=25)
                except Exception as e:
                    _set_cooldown((p["name"], key, model), 20)
                    print(f"[AI] {p['name']} / {model}: ulanish xatosi ({type(e).__name__}), keyingisiga o'tildi.")
                    continue
                if res.status_code != 200:
                    _handle_error(p, key, model, res)
                    if _cooled((p["name"], key, None)):
                        break  # bu kalit umuman ishlamaydi — keyingi kalitga
                    continue
                try:
                    reply = _clean_reply(res.json()["choices"][0]["message"].get("content"))
                except Exception:
                    reply = ""
                if not reply:
                    continue
                current = f"{p['name']} / {model}"
                if ai_status["current"] != current:
                    ai_status["current"] = current
                    print(f"[AI] ✅ Hozir ishlatilayotgan AI: {current}")
                ai_status["down"] = False
                return reply

    # Hech biri javob bermadi
    with ai_lock:
        ai_status["down"] = True
        should_warn = time.time() - ai_status["last_warn"] > 300
        if should_warn:
            ai_status["last_warn"] = time.time()
        waits = [t - time.time() for t in _cooldown.values() if t > time.time()]
    if should_warn:
        nxt = f" Eng yaqini ~{int(min(waits) // 60) + 1} daqiqadan keyin bo'shaydi." if waits else ""
        print(f"[AI] ❌ Hech bir AI xizmati javob bermayapti (kalit yo'q, noto'g'ri yoki hammasi limitda).{nxt}\n"
              "     main.py boshidagi GEMINI_API_KEY / CEREBRAS_API_KEY / ... qatorlariga yana kalit qo'shing.")
    return None


init_ai()


# --- BAZA (javob berilgan xabar/izohlar) ---
def load_db():
    data = {"comments": [], "messages": []}
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "r", encoding="utf-8") as f:
                data.update(json.load(f))
        except Exception as e:
            print(f"[DB] {DB_FILE} o'qilmadi, yangidan boshlanadi: {e}")
    return {
        "comments": list(dict.fromkeys(str(x) for x in data.get("comments", []))),
        "messages": list(dict.fromkeys(str(x) for x in data.get("messages", []))),
    }


db_lock = threading.Lock()
_db_data = load_db()
replied = {
    "comments": set(_db_data["comments"]),
    "messages": set(_db_data["messages"]),
}
_replied_order = {k: list(v) for k, v in _db_data.items()}


def is_replied(kind, item_id):
    with db_lock:
        return str(item_id) in replied[kind]


def mark_replied(kind, item_id):
    item_id = str(item_id)
    with db_lock:
        if item_id in replied[kind]:
            return
        replied[kind].add(item_id)
        order = _replied_order[kind]
        order.append(item_id)
        if len(order) > DB_MAX_IDS:
            for old in order[:-DB_MAX_IDS]:
                replied[kind].discard(old)
            del order[:-DB_MAX_IDS]
        tmp = DB_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_replied_order, f)
        os.replace(tmp, DB_FILE)


def load_account_config(username):
    """Dashboard (app.py) da qilingan o'zgarishlar botni qayta ishga tushirmasdan qo'llanadi."""
    try:
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            for acc in json.load(f):
                if acc.get("username") == username:
                    return acc
    except Exception:
        pass
    return None


def get_business_info(acc):
    # app.py "knowledge" kalitini, eski format "business_info" ni ishlatadi
    return acc.get("knowledge") or acc.get("business_info") or ""


# 2. AVTOMATIK JAVOBLAR (AI)
def get_dm_reply(business_info, behavior, user_text):
    system_prompt = (
        f"{behavior}\nSen ushbu biznesning shaxsiy menejerisan. Biznes ma'lumotlari:\n{business_info}\n"
        "Qisqa, lo'nda (1-2 gap) va 2 ta emoji bilan javob yoz."
    )
    return call_ai(system_prompt, f"Mijoz DM da yozdi: '{user_text}'")


# Faqat emoji/belgidan iborat izohlar (👏👏, ❤️🔥) — AI chaqirilmaydi, limit tejaladi
EMOJI_COMMENT_REPLIES = ["Rahmat! 😊🙏", "Katta rahmat! ❤️😊", "Rahmat, kuzatib boring! 🔥😊", "Sizga ham rahmat! 🙌😊"]
EMOJI_COMMENT_DM = False  # True qilsangiz, emoji yozganlarga ham DM yuboriladi


def is_emoji_only(text):
    return not re.search(r"\w", text or "")


INSULT_EMOJIS = ("🖕",)
NEGATIVE_EMOJIS = ("👎", "😡", "🤬", "🤮", "💩", "😠", "🤢", "😒", "😤")

KIND_LABELS = {
    "HAQORAT": ("HAQORAT", "INSULT", "SPAM", "ХАҚОРАТ", "ҲАҚОРАТ"),
    "SHIKOYAT": ("SHIKOYAT", "COMPLAINT", "NEGATIVE", "ШИКОЯТ"),
    "ODDIY": ("ODDIY", "NORMAL", "POSITIVE", "ОДДИЙ"),
}


def _detect_kind(label):
    up = (label or "").upper()
    for kind, words in KIND_LABELS.items():
        if any(w in up for w in words):
            return kind
    return None


def _clean_part(part):
    part = (part or "").strip().strip('"').strip()
    return "" if part in ("-", "—", "") else part


def get_comment_and_dm_reply(business_info, behavior, user_text):
    """Izoh turini aniqlaydi va javob tayyorlaydi.
    Qaytaradi: (tur, izohga_javob, dm_javob). tur: ODDIY / SHIKOYAT / HAQORAT, AI ishlamasa None."""
    if is_emoji_only(user_text):
        if any(e in user_text for e in INSULT_EMOJIS):
            return "HAQORAT", None, None
        if any(e in user_text for e in NEGATIVE_EMOJIS):
            return "SHIKOYAT", None, None
        dm = "Rahmat! 😊 Savollaringiz bo'lsa, shu yerga yozing 📩" if EMOJI_COMMENT_DM else None
        return "ODDIY", random.choice(EMOJI_COMMENT_REPLIES), dm

    system_prompt = (
        f"{behavior}\nBiznes ma'lumotlari:\n{business_info}\n\n"
        "Avval mijoz izohining turini aniqla:\n"
        "ODDIY — savol, maqtov, qiziqish yoki betaraf izoh.\n"
        "SHIKOYAT — norozilik, tanqid yoki shikoyat (masalan: qimmat, sifati yomon, kech keldi), lekin haqoratsiz.\n"
        "HAQORAT — so'kinish, haqorat, tahdid, behayo gap, yoki spam/reklama (begona havola, boshqa sahifani reklama qilish).\n\n"
        "Javobni FAQAT shu formatda yoz, boshqa hech narsa qo'shma:\n"
        "TUR ||| izohga qisqa javob ||| DM uchun qisqa javob\n"
        "TUR o'rniga ODDIY, SHIKOYAT yoki HAQORAT yoz. Agar TUR ODDIY bo'lmasa, ikkala javob o'rniga - yoz."
    )
    res = call_ai(system_prompt, f"Mijoz Reels ostiga izoh yozdi: '{user_text}'")
    if not res:
        return None, None, None

    parts = [p.strip() for p in res.split("|||")]
    kind = _detect_kind(parts[0]) if len(parts) >= 2 else None
    if kind in ("SHIKOYAT", "HAQORAT"):
        return kind, None, None
    if kind == "ODDIY":
        parts = parts[1:]
    # Tur aniqlanmasa — eski format sifatida qabul qilamiz (izoh ||| DM)
    comment_part = _clean_part(parts[0]) if parts else ""
    dm_part = _clean_part(parts[1]) if len(parts) > 1 else ""
    if comment_part and dm_part:
        return "ODDIY", comment_part, dm_part
    reply = comment_part or dm_part
    if not reply or _detect_kind(reply) and len(reply) < 15:
        return None, None, None
    return "ODDIY", "Rahmat! 😊 Lichkaga yozdik 📩", reply


neg_log_lock = threading.Lock()


def log_negative_comment(account, kind, action, commenter, text, media):
    """Salbiy izohlarni faylga yozadi — nima o'chirilgani / qaysi shikoyatga javob kerakligini ko'rish uchun."""
    link = f"https://www.instagram.com/p/{media['code']}/" if media.get("code") else f"media {media.get('pk')}"
    line = (f"{datetime.now().strftime('%d.%m.%Y %H:%M:%S')} | @{account} | {kind} | {action} | "
            f"@{commenter}: {' '.join(text.split())} | {link}\n")
    try:
        with neg_log_lock, open(NEGATIVE_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception as e:
        print(f"[{account}] ⚠️ {NEGATIVE_LOG_FILE} ga yozib bo'lmadi: {e}")


# 3. AKKAUNTGA KIRISH
def session_user_id(session_id):
    """Session ID ning boshidagi raqam — shu akkauntning Instagram ID si (masalan 24419371704%3A...)."""
    m = re.match(r"^\d+", unquote(session_id or "").strip())
    return m.group() if m else ""


def new_client():
    cl = Client()
    cl.delay_range = REQUEST_DELAY
    return cl


def whoami(cl):
    """Haqiqatda qaysi akkauntga ulanganimizni qaytaradi (username, id)."""
    result = cl.private_request("accounts/current_user/", params={"edit": "true"})
    user = result.get("user") or {}
    return user.get("username", ""), str(user.get("pk") or user.get("pk_id") or cl.user_id)


def login_account(username, session_id):
    """Dashboard'da "password" maydoniga Session ID (cookie) yoziladi.
    accounts.json dagi Session ID har doim asosiy hisoblanadi: agar saqlangan session_*.json
    boshqa Session ID / boshqa akkauntga tegishli bo'lsa, u tashlab yuboriladi."""
    session_id = (session_id or "").strip()
    expected_uid = session_user_id(session_id)
    session_file = f"session_{username}.json"
    cl = None

    if os.path.exists(session_file):
        try:
            cl = new_client()
            cl.load_settings(session_file)
            auth = cl.authorization_data or {}
            saved_uid = str(auth.get("ds_user_id") or "")
            saved_sid = unquote(str(auth.get("sessionid") or ""))
            if expected_uid and saved_uid and saved_uid != expected_uid:
                print(f"[{username}] ⚠️ {session_file} BOSHQA akkauntga tegishli (ID {saved_uid}), "
                      f"accounts.json dagi Session ID esa ID {expected_uid} uchun. Eski fayl tashlab yuborildi.")
                cl = None
            elif saved_sid and session_id and saved_sid != unquote(session_id):
                print(f"[{username}] ℹ️ accounts.json da yangi Session ID — o'shani ishlatamiz.")
                cl = None
            else:
                # Eslatma: cl.login(username, session_id) chaqirilmaydi — session ID parol emas.
                whoami(cl)
        except Exception as e:
            print(f"[{username}] ⚠️ Saqlangan sessiya ishlamadi ({e}), Session ID bilan qayta ulanilmoqda...")
            cl = None

    if cl is None:
        try:
            cl = new_client()
            cl.login_by_sessionid(session_id)
            cl.dump_settings(session_file)
        except Exception as e:
            print(f"[{username}] ❌ Login xatoligi: {e}")
            print(f"[{username}]    Session ID eskirgan bo'lishi mumkin — brauzerdan yangi sessionid oling.")
            return None

    try:
        real_username, real_id = whoami(cl)
    except Exception:
        real_username, real_id = "", str(cl.user_id)
    print(f"[{username}] ✅ Ulandi: @{real_username or '?'} (ID: {real_id}) ⚡")
    if real_username and real_username.lower() != username.lower():
        print(f"[{username}] ⚠️ DIQQAT: Session ID @{real_username} akkauntiga tegishli, @{username} ga emas! "
              f"Bot @{real_username} nomidan ishlaydi. To'g'ri akkauntning Session ID sini kiriting.")
    return cl


# --- DM YORDAMCHI FUNKSIYALAR ---
# instagrapi'ning direct_threads() funksiyasi har bir xabarni qat'iy (pydantic) model bilan
# tekshiradi. Katta akkauntlarda (reels ulashish, ovozli xabar, story javobi, xma va h.k.)
# bitta "g'alati" xabar butun so'rovni ValidationError bilan yiqitadi va bot hech narsa
# ko'rmaydi. Shuning uchun xom (raw) JSON o'zimiz o'qiymiz.
def fetch_inbox_threads(cl, box=None, pending=False, max_threads=20):
    threads = []
    cursor = None
    while True:
        if pending:
            params = {
                "visual_message_return_type": "unseen",
                "persistentBadging": "true",
                "is_prefetching": "false",
                "request_session_id": cl.request_id,
            }
            if cursor:
                params["cursor"] = cursor
            result = cl.private_request("direct_v2/pending_inbox/", params=params)
        else:
            params = {
                "visual_message_return_type": "unseen",
                "thread_message_limit": "10",
                "persistentBadging": "true",
                "limit": "20",
                "is_prefetching": "false",
                "fetch_reason": "initial_snapshot",
            }
            if box:
                # Biznes/Creator akkauntlarda: 0 = Asosiy (Primary), 1 = Umumiy (General)
                params["folder"] = "1" if box == "general" else "0"
            if cursor:
                params.update({"cursor": cursor, "direction": "older", "fetch_reason": "page_scroll"})
            result = cl.private_request("direct_v2/inbox/", params=params)

        inbox = result.get("inbox") or {}
        threads.extend(inbox.get("threads") or [])
        cursor = inbox.get("oldest_cursor")
        if not cursor or not inbox.get("has_older", True) or len(threads) >= max_threads:
            break
    return threads[:max_threads]


def fetch_inbox_threads_retry(cl, box=None, pending=False, max_threads=20, attempts=3):
    """Vaqtinchalik tarmoq xatolarida (ConnectionError, timeout) bir necha marta qayta urinadi."""
    for attempt in range(1, attempts + 1):
        try:
            return fetch_inbox_threads(cl, box=box, pending=pending, max_threads=max_threads)
        except IG_FATAL_ERRORS:
            raise
        except Exception:
            if attempt == attempts:
                raise
            time.sleep(3 * attempt)


# Matnsiz xabarlar (reels/post ulashish, rasm, ovozli xabar...) — AI ga tushunarli tavsif
MEDIA_ITEM_LABELS = {
    "media_share": "post ulashdi",
    "clip": "reels ulashdi",
    "xma_clip": "reels ulashdi",
    "xma_media_share": "post ulashdi",
    "xma_reel_share": "reels ulashdi",
    "story_share": "story ulashdi",
    "xma_story_share": "story ulashdi",
    "reel_share": "story'ga javob yozdi",
    "media": "rasm/video yubordi",
    "raven_media": "rasm/video yubordi",
    "voice_media": "ovozli xabar yubordi",
    "animated_media": "GIF yubordi",
    "felix_share": "video ulashdi",
    "profile": "profil ulashdi",
}


def extract_item_text(item):
    item_type = item.get("item_type")
    if item_type == "text":
        return item.get("text")
    if item_type == "link":
        return (item.get("link") or {}).get("text")
    # Story'ga javob, reels'ga javob va h.k. — matn alohida maydonda bo'ladi
    for key in ("reel_share", "story_share", "clip_share"):
        data = item.get(key)
        if isinstance(data, dict) and data.get("text"):
            return data.get("text")
    return item.get("text")


def thread_sender_name(thread, sender_id):
    for u in thread.get("users") or []:
        if str(u.get("pk") or u.get("pk_id") or u.get("id") or "") == str(sender_id):
            return u.get("username") or ""
    return ""


def thread_items(thread):
    items = thread.get("items") or []
    if not items and isinstance(thread.get("last_permanent_item"), dict):
        # So'rovlar (pending) jildida ba'zan faqat oxirgi xabar keladi
        items = [thread["last_permanent_item"]]
    return items


def collect_new_user_text(thread, my_user_id):
    """Chatdagi oxirgi (bizdan keyingi) mijoz xabarlarini yig'adi.
    Qaytaradi: (oxirgi_xabar_id, oxirgi_xabar_vaqti_sekund, sender_id, birlashtirilgan_matn)"""
    items = thread_items(thread)
    if not items:
        return None
    last = items[0]  # eng yangi xabar
    sender_id = str(last.get("user_id", ""))
    if not sender_id or sender_id == my_user_id:
        return None

    texts = []
    media_note = None
    for item in items:
        if str(item.get("user_id", "")) == my_user_id:
            break
        text = extract_item_text(item)
        if text:
            texts.append(text.strip())
        elif media_note is None and item.get("item_type") in MEDIA_ITEM_LABELS:
            media_note = f"(Mijoz {MEDIA_ITEM_LABELS[item['item_type']]})"
    if not texts and media_note:
        texts = [media_note]
    if not texts:
        return None
    texts.reverse()

    try:
        ts = int(last.get("timestamp", 0)) / 1_000_000  # mikrosekund -> sekund (UTC epoch)
    except (TypeError, ValueError):
        ts = 0
    return str(last.get("item_id")), ts, sender_id, "\n".join(texts[-5:])


# --- IZOH YORDAMCHI FUNKSIYALAR ---
def fetch_recent_medias(cl, my_user_id):
    """Eng yangi postlar va reels. Katta akkauntlarda tepada 3 ta "pinned" (qadalgan) eski post
    bo'ladi — shuning uchun ko'proq olib, sana bo'yicha saralaymiz."""
    result = cl.private_request(
        f"feed/user/{my_user_id}/",
        params={"count": max(15, MEDIA_TO_WATCH + 5), "rank_token": cl.rank_token, "ranked_content": "true"},
    )
    items = result.get("items") or []
    items = [i for i in items if i.get("pk") and not i.get("comments_disabled")]
    items.sort(key=lambda i: i.get("taken_at", 0), reverse=True)
    return [{"pk": str(i["pk"]), "id": str(i.get("id") or i["pk"]), "code": i.get("code") or ""}
            for i in items[:MEDIA_TO_WATCH]]


def fetch_comments(cl, media_pk):
    """Postdagi izohlar (bir necha sahifa). Katta postlarda Instagram izohlarni "mashhurlik"
    bo'yicha beradi, shuning uchun ko'proq olib, keyin vaqt bo'yicha saralaymiz."""
    comments = []
    params = {"can_support_threading": "true", "sort_order": "newest"}
    for _ in range(COMMENT_PAGES):
        result = cl.private_request(f"media/{media_pk}/comments/", params=params)
        comments.extend(result.get("comments") or [])
        if result.get("has_more_comments") and result.get("next_max_id"):
            params = {"can_support_threading": "true", "max_id": result["next_max_id"]}
        elif result.get("has_more_headload_comments") and result.get("next_min_id"):
            params = {"can_support_threading": "true", "min_id": result["next_min_id"]}
        else:
            break
    return comments


def _c_user_id(c):
    user = c.get("user") or {}
    return str(user.get("pk") or user.get("id") or c.get("user_id") or "")


def _c_time(c):
    return c.get("created_at_utc") or c.get("created_at") or 0


def build_comment_candidates(comments, my_user_id):
    """Javob berilishi kerak bo'lgan izohlar: asosiy izohlar + ularga yozilgan javoblar (child).
    Biz allaqachon javob yozgan izohlar o'tkazib yuboriladi.
    Qaytaradi: [(izoh, javob_yoziladigan_asosiy_izoh_pk), ...] — eng yangisi birinchi."""
    seen = set()
    out = []
    for c in comments:
        top_pk = str(c.get("pk") or c.get("id") or "")
        if not top_pk or top_pk in seen:
            continue
        seen.add(top_pk)
        children = c.get("preview_child_comments") or []
        my_reply_times = [_c_time(ch) for ch in children if _c_user_id(ch) == my_user_id]

        if _c_user_id(c) != my_user_id and not my_reply_times:
            out.append((c, top_pk))
        for ch in children:
            ch_pk = str(ch.get("pk") or ch.get("id") or "")
            if not ch_pk or ch_pk in seen or _c_user_id(ch) == my_user_id:
                continue
            seen.add(ch_pk)
            if any(t >= _c_time(ch) for t in my_reply_times):
                continue  # bu javobdan keyin biz allaqachon yozganmiz
            out.append((ch, top_pk))  # Instagram'da javob har doim asosiy izoh ostiga yoziladi
    out.sort(key=lambda pair: _c_time(pair[0]), reverse=True)
    return out


# 4. ASOSIY ISHCHI FUNKSIYA
def run_bot_for_account(acc):
    username = acc["username"]
    session_id = acc["password"]

    cl = login_account(username, session_id)
    if not cl:
        return

    my_user_id = str(cl.user_id)
    # Vaqtni UTC epoch (sekund) da saqlaymiz — timezone muammolari bo'lmaydi.
    bot_start_ts = time.time()

    def dm_cutoff():
        return time.time() - DM_MAX_AGE_HOURS * 3600 if DM_MAX_AGE_HOURS > 0 else bot_start_ts

    def comment_cutoff():
        return time.time() - COMMENT_MAX_AGE_HOURS * 3600 if COMMENT_MAX_AGE_HOURS > 0 else bot_start_ts

    sent_times = deque()  # soatlik limit uchun
    deleted_times = deque()  # soatlik o'chirish limiti uchun

    def can_delete():
        now = time.time()
        while deleted_times and now - deleted_times[0] > 3600:
            deleted_times.popleft()
        return len(deleted_times) < MAX_DELETES_PER_HOUR

    def can_reply(replies_this_cycle):
        now = time.time()
        while sent_times and now - sent_times[0] > 3600:
            sent_times.popleft()
        return replies_this_cycle < MAX_REPLIES_PER_CYCLE and len(sent_times) < MAX_REPLIES_PER_HOUR

    medias_cache = []
    next_pending_ts = 0
    next_comments_ts = 0
    next_deep_scan_ts = 0
    medias_cache_ts = 0
    error_streak = 0
    last_pending_count = None
    hour_limit_warned = 0

    print(f"[{username}] 🚀 Bot ishga tushdi! (Asosiy, Umumiy va So'rovlar jildlari kuzatilmoqda...)")
    delete_state = "YOQILGAN" if DELETE_INSULT_COMMENTS else "O'CHIRILGAN"
    print(f"[{username}] 🗑 Haqoratli/spam izohlarni o'chirish: {delete_state}")

    while True:
        try:
            cfg = load_account_config(username) or acc
            if cfg.get("password") and cfg["password"] != session_id:
                # Dashboard'da Session ID yangilangan — qayta ulanamiz
                print(f"[{username}] 🔄 accounts.json da yangi Session ID, qayta ulanilmoqda...")
                new_cl = login_account(username, cfg["password"])
                if new_cl:
                    cl, session_id = new_cl, cfg["password"]
                    my_user_id = str(cl.user_id)
            business_info = get_business_info(cfg)
            behavior = cfg.get("behavior") or DEFAULT_BEHAVIOR
            automation = cfg.get("automation") or {}
            auto_dm = automation.get("auto_dm", True)
            auto_comment = automation.get("auto_comment", True)
            auto_delete = DELETE_INSULT_COMMENTS
            replies_this_cycle = 0

            if not can_reply(0) and time.time() - hour_limit_warned > 600:
                hour_limit_warned = time.time()
                print(f"[{username}] ⏸ Soatlik limit ({MAX_REPLIES_PER_HOUR} ta javob) tugadi, biroz kutiladi.")

            # --- A. BARCHA DIRECT (DM) XABARLARNI TEKSHIRISH ---
            if auto_dm and can_reply(0):
                deep = time.time() >= next_deep_scan_ts
                if deep:
                    next_deep_scan_ts = time.time() + DEEP_SCAN_INTERVAL
                box_limit = DM_THREADS_PER_BOX if deep else 20

                threads = []  # (thread, pending)
                seen_thread_ids = set()
                sources = [("primary", False), ("general", False)]
                if time.time() >= next_pending_ts:
                    sources.append((None, True))
                    next_pending_ts = time.time() + PENDING_INTERVAL
                for box, pending in sources:
                    limit = PENDING_PAGES * 20 if pending else box_limit
                    try:
                        found = fetch_inbox_threads_retry(cl, box=box, pending=pending, max_threads=limit)
                    except IG_FATAL_ERRORS:
                        raise
                    except Exception as e:
                        name = "So'rovlar" if pending else box
                        print(f"[{username}] ⚠️ DM ({name}) jildini o'qishda xato: {type(e).__name__}: {e}")
                        continue
                    if pending and len(found) != last_pending_count:
                        last_pending_count = len(found)
                        print(f"[{username}] 📥 So'rovlar (Requests) jildida {len(found)} ta chat.")
                    for t in found:
                        tid = str(t.get("thread_id", ""))
                        if tid and tid not in seen_thread_ids:
                            seen_thread_ids.add(tid)
                            threads.append((t, pending))

                # Eng yangi xabarlar birinchi
                candidates = []
                cutoff = dm_cutoff()
                for thread, pending in threads:
                    info = collect_new_user_text(thread, my_user_id)
                    if not info:
                        continue
                    msg_id, msg_ts, sender_id, user_text = info
                    if msg_ts < cutoff or is_replied("messages", msg_id):
                        continue
                    candidates.append((msg_ts, thread, pending, info))
                candidates.sort(key=lambda x: x[0], reverse=True)

                for _, thread, pending, (msg_id, msg_ts, sender_id, user_text) in candidates:
                    if not can_reply(replies_this_cycle):
                        break
                    thread_id = str(thread.get("thread_id"))
                    where = " [So'rov]" if pending else ""
                    sender_name = thread_sender_name(thread, sender_id)
                    who = f"@{sender_name}" if sender_name else f"ID: {sender_id}"
                    print(f"[{username}] 📩 Yangi xabar{where} | {fmt_time(msg_ts)} da yozilgan | {who}: {user_text}")

                    ai_reply = get_dm_reply(business_info, behavior, user_text)
                    if not ai_reply:
                        print(f"[{username}] ⚠️ AI javob bermadi, keyingi aylanishda qayta urinadi.")
                        if not ai_available():
                            break  # kalit noto'g'ri — boshqa xabarlarni ham sinash befoyda
                        continue

                    if pending:
                        try:
                            cl.direct_pending_approve(int(thread_id))
                        except IG_FATAL_ERRORS:
                            raise
                        except Exception as e:
                            print(f"[{username}] ⚠️ So'rovni qabul qilishda xato: {e}")

                    sent = False
                    try:
                        cl.direct_answer(int(thread_id), ai_reply)
                        sent = True
                    except IG_FATAL_ERRORS:
                        raise
                    except Exception:
                        try:
                            cl.direct_send(ai_reply, user_ids=[int(sender_id)])
                            sent = True
                        except IG_FATAL_ERRORS:
                            raise
                        except Exception as de:
                            print(f"[{username}] ❌ Javob yozishda xato: {de}")

                    if sent:
                        print(f"[{username}] ✅ Javob yuborildi: {ai_reply}")
                        mark_replied("messages", msg_id)
                        replies_this_cycle += 1
                        sent_times.append(time.time())
                        time.sleep(random.uniform(*ACTION_DELAY))

            # --- B. REELS VA POST IZOHLARI ---
            if (auto_comment and can_reply(replies_this_cycle)
                    and time.time() >= next_comments_ts):
                next_comments_ts = time.time() + COMMENTS_INTERVAL
                if not medias_cache or time.time() - medias_cache_ts > MEDIA_REFRESH_SEC:
                    try:
                        medias_cache = fetch_recent_medias(cl, my_user_id)
                        medias_cache_ts = time.time()
                    except IG_FATAL_ERRORS:
                        raise
                    except Exception as e:
                        print(f"[{username}] ⚠️ Postlarni olishda xato: {e}")

                cutoff = comment_cutoff()
                for media in medias_cache:
                    if not can_reply(replies_this_cycle):
                        break
                    try:
                        comments = fetch_comments(cl, media["pk"])
                    except IG_FATAL_ERRORS:
                        raise
                    except Exception as e:
                        print(f"[{username}] ⚠️ Izohlarni olishda xato ({media['pk']}): {e}")
                        continue

                    for comment, reply_to_pk in build_comment_candidates(comments, my_user_id):
                        if not can_reply(replies_this_cycle):
                            break
                        comment_id = str(comment.get("pk") or comment.get("id") or "")
                        commenter_id = _c_user_id(comment)
                        commenter_name = (comment.get("user") or {}).get("username", "")
                        text = (comment.get("text") or "").strip()

                        if not text or _c_time(comment) < cutoff or is_replied("comments", comment_id):
                            continue

                        print(f"[{username}] 💬 Yangi izoh | {fmt_time(_c_time(comment))} da yozilgan | "
                              f"@{commenter_name}: {text}")
                        kind, comment_reply, dm_reply = get_comment_and_dm_reply(business_info, behavior, text)
                        if kind is None:
                            print(f"[{username}] ⚠️ AI javob bermadi, keyingi aylanishda qayta urinadi.")
                            if not ai_available():
                                break
                            continue

                        if kind == "SHIKOYAT":
                            print(f"[{username}] ⚠️ SHIKOYAT — javob yozilmadi, o'zingiz javob bering: "
                                  f"@{commenter_name}: {text}")
                            log_negative_comment(username, kind, "javobsiz qoldirildi", commenter_name, text, media)
                            mark_replied("comments", comment_id)
                            continue

                        if kind == "HAQORAT":
                            action = "javobsiz qoldirildi (o'chirish o'chiq)"
                            if auto_delete and can_delete():
                                try:
                                    cl.comment_bulk_delete(media["id"], [int(comment_id)])
                                    deleted_times.append(time.time())
                                    action = "O'CHIRILDI"
                                    print(f"[{username}] 🗑 HAQORAT/SPAM o'chirildi: @{commenter_name}: {text}")
                                    time.sleep(random.uniform(*ACTION_DELAY))
                                except IG_FATAL_ERRORS:
                                    raise
                                except Exception as de:
                                    action = f"o'chirib bo'lmadi ({de})"
                                    print(f"[{username}] ❌ Izohni o'chirishda xato: {de}")
                            elif auto_delete:
                                action = f"javobsiz qoldirildi (soatlik o'chirish limiti {MAX_DELETES_PER_HOUR} tugagan)"
                            if action != "O'CHIRILDI":
                                print(f"[{username}] 🚫 HAQORAT/SPAM — {action}: @{commenter_name}: {text}")
                            log_negative_comment(username, kind, action, commenter_name, text, media)
                            mark_replied("comments", comment_id)
                            continue

                        try:
                            cl.media_comment(
                                media["id"],
                                f"@{commenter_name} {comment_reply}" if commenter_name else comment_reply,
                                replied_to_comment_id=int(reply_to_pk),
                            )
                            print(f"[{username}] ✅ Izohga javob: {comment_reply}")
                        except IG_FATAL_ERRORS:
                            raise
                        except Exception as ce:
                            print(f"[{username}] ❌ Izoh yozishda xato: {ce}")

                        if commenter_id and dm_reply:
                            try:
                                cl.direct_send(dm_reply, user_ids=[int(commenter_id)])
                                print(f"[{username}] ✅ DM yuborildi: {dm_reply}")
                            except IG_FATAL_ERRORS:
                                raise
                            except Exception as de:
                                print(f"[{username}] ❌ DM yuborishda xato: {de}")

                        mark_replied("comments", comment_id)
                        replies_this_cycle += 1
                        sent_times.append(time.time())
                        time.sleep(random.uniform(*ACTION_DELAY))

            error_streak = 0

        except LoginRequired as e:
            print(f"[{username}] 🔑 Sessiya tugadi ({e}). Qayta ulanilmoqda...")
            new_cl = login_account(username, session_id)
            if new_cl:
                cl = new_cl
                my_user_id = str(cl.user_id)
            else:
                print(f"[{username}] ❌ Qayta ulanib bo'lmadi. Dashboard'da yangi Session ID kiriting. 10 daqiqa kutiladi.")
                time.sleep(600)
        except ChallengeRequired as e:
            print(f"[{username}] 🛑 Instagram tasdiqlash (challenge) so'radi: {e}. "
                  f"Telefonda Instagram'ga kirib tasdiqlang. 15 daqiqa kutiladi.")
            time.sleep(900)
        except (PleaseWaitFewMinutes, RateLimitError, FeedbackRequired, ClientThrottledError) as e:
            error_streak += 1
            wait = min(300 * error_streak, 1800)
            print(f"[{username}] ⏳ Instagram cheklov qo'ydi ({type(e).__name__}: {e}). {wait // 60} daqiqa kutiladi.")
            time.sleep(wait)
        except Exception as e:
            # Hech qanday xato bot oqimini o'ldirmasligi kerak
            print(f"[{username}] ❌ Kutilmagan xato: {type(e).__name__}: {e}")
            time.sleep(30)

        # Bloklanmaslik uchun tasodifiy pauza
        time.sleep(random.uniform(*DM_POLL_DELAY))


if __name__ == "__main__":
    if not os.path.exists(ACCOUNTS_FILE):
        print(f"❌ {ACCOUNTS_FILE} topilmadi. accounts.example.json dan nusxa oling yoki app.py orqali akkaunt qo'shing.")
        raise SystemExit(1)
    with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
        accounts = json.load(f)

    threads = []
    for acc in accounts:
        t = threading.Thread(target=run_bot_for_account, args=(acc,), daemon=True)
        t.start()
        threads.append(t)
        time.sleep(2)

    try:
        for t in threads:
            t.join()
    except KeyboardInterrupt:
        print("Bot to'xtatildi.")

"""
speech.py – Lecture à voix haute.

Quatre moteurs, du plus naturel au plus simple :
  - gemini : voix de Google Gemini (API, clé personnelle dans les Paramètres),
            les plus expressives. Le texte part chez Google ; quota de
            requêtes limité : les phrases sont regroupées en longs morceaux ;
  - edge  : voix neuronales de Microsoft, celles de « Lire à voix haute »
            d'Edge (edge-tts, gratuit, sans clé). Le texte part chez
            Microsoft : il faut internet ;
  - piper : voix neuronale locale (onnxruntime, processeur), modèles dans
            ~/.local/share/piper/voices (python -m piper.download_voices …) ;
  - sapi  : voix de Windows (SAPI 5), toujours là.
Un moteur qui ne répond pas (réseau coupé, voix absente) cède la place au
suivant de la liste ; on ne remonte jamais vers gemini ou edge, qui envoient le texte.

Le texte est découpé en phrases. Chacune est synthétisée en PCM 16 bits mono
pendant que la précédente est jouée (la lecture démarre vite, sans trou), puis
jouée par WASAPI (wasapi.RenderStream) : pause, phrase précédente ou suivante et
changement de vitesse en cours de lecture.

Un texte encore en cours d'écriture (réponse d'un modèle) se lit au fil de
l'eau : speak(…, stream=True) lit les phrases déjà finies, feed() apporte le
texte complet à chaque ajout, jusqu'au dernier appel (final=True).

speak(…, duck=0.1) baisse le son des autres applications le temps de la
lecture, à 10 % de leur volume (toutes les lectures, réglage de l'Assistant, ducking.py) ;
duck="pause" met aussi les lecteurs (vidéo, musique) en pause.

Usage :
    tts.speak("Bonjour", on_done=ma_callback, source="notes:1")
    tts.speak(debut, source="chat:1", stream=True); tts.feed("chat:1", suite, final=True)
    tts.pause() / tts.skip(-1) / tts.stop() / tts.set_volume(80)
    tts.subscribe(fn)   # fn(state: dict), voir TTSEngine.state()
"""

import asyncio
import base64
import io
import locale
import math
import re
import ssl
import threading
import time
from collections import OrderedDict, namedtuple
from fractions import Fraction
from pathlib import Path

ENGINES = ("gemini", "edge", "piper", "sapi")          # aussi l'ordre de repli
ENGINE_LABELS = {"gemini": "Gemini", "edge": "Voix naturelle", "piper": "Hors ligne", "sapi": "Windows"}
VOICE_NAMES = {"gemini": "voix Gemini", "edge": "voix naturelle", "piper": "voix hors ligne",
               "sapi": "voix de Windows"}

# Voix de Gemini (toutes parlent français, la langue suit le texte) : id, style, genre
GEMINI_VOICES = (
    ("Kore", "ferme", "F"), ("Aoede", "légère", "F"), ("Leda", "jeune", "F"), ("Zephyr", "claire", "F"),
    ("Callirrhoe", "détendue", "F"), ("Autonoe", "vive", "F"), ("Despina", "douce", "F"),
    ("Erinome", "nette", "F"), ("Laomedeia", "enjouée", "F"), ("Achernar", "feutrée", "F"),
    ("Gacrux", "mûre", "F"), ("Pulcherrima", "assurée", "F"), ("Vindemiatrix", "délicate", "F"),
    ("Sulafat", "chaleureuse", "F"),
    ("Charon", "posé", "M"), ("Puck", "enjoué", "M"), ("Fenrir", "animé", "M"), ("Orus", "ferme", "M"),
    ("Enceladus", "soufflé", "M"), ("Iapetus", "clair", "M"), ("Umbriel", "détendu", "M"),
    ("Algieba", "doux", "M"), ("Algenib", "grave", "M"), ("Rasalgethi", "informatif", "M"),
    ("Alnilam", "ferme", "M"), ("Schedar", "égal", "M"), ("Achird", "amical", "M"),
    ("Zubenelgenubi", "décontracté", "M"), ("Sadachbia", "vif", "M"), ("Sadaltager", "savant", "M"),
)

# Voix françaises d'edge-tts (python -m edge_tts --list-voices) : id, nom, région, genre
EDGE_VOICES = (
    ("fr-FR-DeniseNeural", "Denise", "France", "F"),
    ("fr-FR-HenriNeural", "Henri", "France", "M"),
    ("fr-FR-EloiseNeural", "Éloïse", "France", "F"),
    ("fr-FR-VivienneMultilingualNeural", "Vivienne", "France, multilingue", "F"),
    ("fr-FR-RemyMultilingualNeural", "Rémy", "France, multilingue", "M"),
    ("fr-CA-SylvieNeural", "Sylvie", "Québec", "F"),
    ("fr-CA-AntoineNeural", "Antoine", "Québec", "M"),
    ("fr-CA-JeanNeural", "Jean", "Québec", "M"),
    ("fr-CA-ThierryNeural", "Thierry", "Québec", "M"),
    ("fr-BE-CharlineNeural", "Charline", "Belgique", "F"),
    ("fr-BE-GerardNeural", "Gérard", "Belgique", "M"),
    ("fr-CH-ArianeNeural", "Ariane", "Suisse", "F"),
    ("fr-CH-FabriceNeural", "Fabrice", "Suisse", "M"),
)
DEFAULT_VOICES = {"gemini": "Kore", "edge": "fr-CA-SylvieNeural", "piper": "fr_FR-siwis-medium", "sapi": ""}
SPEEDS = (0.75, 1.0, 1.15, 1.3, 1.5, 1.75, 2.0)
MIN_SPEED, MAX_SPEED = 0.5, 2.0
# Volume en % (curseur) ; amplitude = (%/100)² : la moitié du curseur sonne comme la moitié du volume

PIPER_DIR = Path.home() / ".local" / "share" / "piper" / "voices"
EDGE_RATE = 24000                 # edge-tts renvoie du MP3 mono 24 kHz
SAPI_RATE = 22050
SAPI_FORMAT = 22                  # SAFT22kHz16BitMono
SVSF_IS_NOT_XML = 16              # « < » lu tel quel, pas comme une balise

AHEAD = 3                         # phrases synthétisées d'avance
MIN_CHUNK = 40                    # une phrase plus courte est lue avec la suivante
MAX_CHUNK = 280                   # au-delà, coupée aux virgules (ou aux espaces)
LINE_PAUSE = 0.15                 # silence après une ligne (s)
PARAGRAPH_PAUSE = 0.45            # … après un paragraphe
RESTART_AFTER = 2.5               # « précédent » au-delà : reprend la phrase en cours
EDGE_RETRY_AFTER = 60             # edge ou gemini en panne : pas retenté avant (s)
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_MODEL = "gemini-2.5-flash-preview-tts"   # si la liste des modèles ne répond pas
GEMINI_RATE = 24000               # PCM 16 bits mono 24 kHz
GEMINI_FIRST = 250                # gemini : premier morceau court (la lecture démarre vite)…
GEMINI_CHUNK = 1500               # … les suivants regroupés : moins de requêtes (quota), intonation suivie
GEMINI_AHEAD = 1                  # … synthétisés d'avance : la suite reçue entre-temps grossit le morceau d'après
GEMINI_CACHE = 24 << 20           # audio Gemini brut (changer de vitesse ne refait pas de requête)
CACHE_BYTES = 48 << 20            # audio déjà synthétisé (relecture, retour en arrière)
PIPER_IDLE = 600                  # voix Piper libérée après 10 min sans lecture
STREAM_TIMEOUT = 180              # texte au fil de l'eau : plus rien reçu depuis (s), il est fini
DUCK_WAIT = 1.0                   # attente au plus de la baisse des autres sons avant la première phrase (s)

Audio = namedtuple("Audio", "pcm rate")


class EngineUnavailable(Exception):
    """Moteur inutilisable pour le moment (réseau, module ou voix absents) : on
    passe au suivant."""


# ─────────────────────────────────────────────
#  Préparation du texte
# ─────────────────────────────────────────────
_URL = re.compile(r"\b(?:https?://|www\.)([^\s/?#<>\"']+)[^\s<>\"']*", re.I)
_SYMBOLS = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]")
_ARROW = re.compile(r"\s*(?:-+>|=+>|[→⇒➜➔])\s*")
_SENTENCE_END = re.compile(r"[.!?…]+[\"»”’')\]]*\s+(?=[«\"“'(\[A-ZÀ-ÖØ-Þ0-9—–-])")
_HAS_WORD = re.compile(r"[^\W_]")


def clean_text(text: str) -> str:
    """Ce qui se lit mal : puces de liste et émojis retirés, liens réduits à
    leur site, flèches changées en pause, ponctuation répétée simplifiée."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(?m)^[ \t]*(?:[-*+•◦▪‣·][ \t]+)", "", text)      # puces de liste
    text = _URL.sub(lambda m: m.group(1).removeprefix("www."), text)
    text = _SYMBOLS.sub("", text)
    text = _ARROW.sub(", ", text)
    text = re.sub(r"([!?])\1+", r"\1", text)
    text = re.sub(r"\.{3,}", "…", text)
    return re.sub(r"[ \t\u00A0]+", " ", text)


def _sentences(line: str) -> list[str]:
    out, start = [], 0
    for m in _SENTENCE_END.finditer(line):
        out.append(line[start:m.end()].strip())
        start = m.end()
    out.append(line[start:].strip())
    return [s for s in out if s]


def _cut(sentence: str) -> list[str]:
    """Phrase trop longue : morceaux d'au plus MAX_CHUNK caractères, coupés après
    une virgule ou un point-virgule, sinon à un espace."""
    if len(sentence) <= MAX_CHUNK:
        return [sentence]
    out, cur = [], ""
    for part in re.split(r"(?<=[,;:])\s+", sentence):
        while len(part) > MAX_CHUNK:
            cut = part.rfind(" ", 0, MAX_CHUNK)
            cut = cut if cut > 0 else MAX_CHUNK
            if cur:
                out.append(cur)
                cur = ""
            out.append(part[:cut])
            part = part[cut:].lstrip()
        if cur and len(cur) + 1 + len(part) > MAX_CHUNK:
            out.append(cur)
            cur = part
        else:
            cur = f"{cur} {part}" if cur else part
    if cur:
        out.append(cur)
    return out


def split_text(text: str) -> list[tuple[str, float]]:
    """Morceaux à synthétiser un par un : (texte, silence après, en secondes).
    Une ligne sans lettre ni chiffre (séparateur, cadre) n'est pas lue."""
    chunks: list[tuple[str, float]] = []
    for para in re.split(r"\n\s*\n", clean_text(text)):
        lines = [l.strip() for l in para.split("\n") if _HAS_WORD.search(l)]
        for li, line in enumerate(lines):
            merged: list[str] = []
            for piece in (p for s in _sentences(line) for p in _cut(s)):
                if merged and len(merged[-1]) < MIN_CHUNK and len(merged[-1]) + len(piece) < MAX_CHUNK:
                    merged[-1] += " " + piece
                else:
                    merged.append(piece)
            if len(merged) > 1 and len(merged[-1]) < MIN_CHUNK \
                    and len(merged[-2]) + len(merged[-1]) < MAX_CHUNK:
                last = merged.pop()           # (merged[-2] += merged.pop() viserait l'avant-dernier après le pop)
                merged[-1] += " " + last
            for k, piece in enumerate(merged):
                end_of_line = k == len(merged) - 1
                pause = (PARAGRAPH_PAUSE if li == len(lines) - 1 else LINE_PAUSE) if end_of_line else 0.0
                chunks.append((piece, pause))
    if chunks:
        chunks[-1] = (chunks[-1][0], 0.0)
    return chunks


def merge_chunks(out: list, new, frozen: int = 0, first: int = GEMINI_FIRST,
                 size: int = GEMINI_CHUNK) -> list:
    """Ajoute les morceaux new à out en les regroupant (gemini : une requête par
    morceau) : le dernier morceau de out grossit s'il est d'index ≥ frozen (pas
    encore synthétisé), jusqu'à first caractères pour le premier, size ensuite."""
    for text, pause in new:
        k = len(out) - 1
        if k >= frozen and len(out[k][0]) + 1 + len(text) <= (first if k == 0 else size):
            sep = "\n\n" if out[k][1] >= PARAGRAPH_PAUSE else "\n" if out[k][1] else " "
            out[k] = (out[k][0] + sep + text, pause)
        else:
            out.append((text, pause))
    return out


class _Feed:
    """Texte qui s'allonge pendant la lecture : seules les lignes et les phrases
    finies sont découpées (la fin peut encore changer), jamais un bloc de code
    ou une réflexion (<think>) pas encore refermés."""

    def __init__(self, prepare=None):
        self.prepare = prepare or (lambda s: s)
        self.text = ""                    # texte brut déjà découpé

    def take(self, text: str, final: bool) -> list[tuple[str, float]]:
        text = text or ""
        if not text.startswith(self.text):
            return []                     # autre texte (réponse refaite) : ignoré
        end = len(text) if final else self._stable(text)
        if end <= len(self.text):
            return []
        part = text[len(self.text):end]
        self.text = text[:end]
        chunks = split_text(self.prepare(part))
        if chunks:                        # silence vers la suite, déjà connu
            tail = re.search(r"\n[ \t]*(\n)?\s*$", part)
            pause = 0.0 if final or not tail else PARAGRAPH_PAUSE if tail.group(1) else LINE_PAUSE
            chunks[-1] = (chunks[-1][0], pause)
        return chunks

    def _stable(self, text: str) -> int:
        limit = len(text)
        fences = [m.start() for m in re.finditer(r"(?m)^[ \t]*```", text)]
        if len(fences) % 2:
            limit = fences[-1]
        think = text.rfind("<think>")
        if think > text.rfind("</think>"):
            limit = min(limit, think)
        end = text.rfind("\n", 0, limit) + 1
        # Ligne pas finie : jusqu'à sa dernière phrase finie, si le morceau n'est pas trop court
        start = max(end, len(self.text))
        for m in _SENTENCE_END.finditer(text, end, limit):
            if m.end() - start >= MIN_CHUNK:
                end = m.end()
        return end


# ─────────────────────────────────────────────
#  Moteurs : texte → Audio (PCM 16 bits mono)
# ─────────────────────────────────────────────
def _short_error(error: Exception) -> str:
    text = str(error).strip().splitlines()[0] if str(error).strip() else ""
    return (text or type(error).__name__)[:160]


_edge_ready = False


def _edge_setup():
    """Certificats vérifiés par le magasin de Windows (truststore) : derrière un
    proxy TLS, OpenSSL refuse la chaîne. Limité à edge-tts, sans toucher au
    reste du processus (pas d'inject_into_ssl)."""
    global _edge_ready
    if _edge_ready:
        return
    _edge_ready = True
    try:
        import truststore
        import edge_tts.communicate
        edge_tts.communicate._SSL_CTX = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        pass


def _decode_mp3(data: bytes) -> bytes:
    import av
    out = []
    resampler = av.AudioResampler(format="s16", layout="mono", rate=EDGE_RATE)
    with av.open(io.BytesIO(data)) as container:
        for frame in container.decode(audio=0):
            out += [f.to_ndarray().tobytes() for f in resampler.resample(frame)]
    out += [f.to_ndarray().tobytes() for f in resampler.resample(None)]
    return b"".join(out)


def synth_edge(text: str, voice: str, speed: float) -> Audio:
    try:
        import edge_tts
        from edge_tts.exceptions import NoAudioReceived
    except ImportError as e:
        raise EngineUnavailable("module edge-tts absent (pip install edge-tts)") from e
    _edge_setup()

    async def fetch() -> bytes:
        data = bytearray()
        comm = edge_tts.Communicate(text, voice or DEFAULT_VOICES["edge"],
                                    rate=f"{round((speed - 1) * 100):+d}%",
                                    connect_timeout=6, receive_timeout=20)
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                data += chunk["data"]
        return bytes(data)

    try:
        mp3 = asyncio.run(fetch())
    except NoAudioReceived:
        return Audio(b"", EDGE_RATE)          # rien de prononçable
    except Exception as e:
        raise EngineUnavailable(_short_error(e)) from e
    return Audio(_decode_mp3(mp3), EDGE_RATE)


class GeminiError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(f"{code} {message}")
        self.code = code


_gemini = {"key": "", "model": "", "client": None, "cache": None}
_gemini_lock = threading.Lock()


def set_gemini_key(key: str):
    key = (key or "").strip()
    if key != _gemini["key"]:
        _gemini.update(key=key, model="")


def gemini_ready() -> bool:
    return bool(_gemini["key"])


def _gemini_request(method: str, path: str, key: str, **kw) -> dict:
    """Appel à l'API Gemini ; certificats du magasin de Windows (proxy TLS)."""
    import httpx
    with _gemini_lock:
        if _gemini["client"] is None:
            try:
                import truststore
                verify = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            except Exception:
                verify = True
            _gemini["client"] = httpx.Client(base_url=GEMINI_URL, verify=verify,
                                             timeout=httpx.Timeout(90, connect=8))
        client = _gemini["client"]
    r = client.request(method, path, headers={"x-goog-api-key": key}, **kw)
    if r.status_code >= 400:
        try:
            message = r.json()["error"]["message"]
        except Exception:
            message = r.text[:200] or r.reason_phrase
        raise GeminiError(r.status_code, message.strip().splitlines()[0] if message.strip() else "")
    return r.json()


def _gemini_rank(name: str):
    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", name)
    version = (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)
    # flash (rapide) plutôt que pro, la version la plus récente, stable plutôt que preview
    return ("flash" in name and "lite" not in name, version, "preview" not in name, -len(name))


def gemini_model(key: str) -> str:
    """Meilleur modèle de synthèse vocale offert à cette clé (liste demandée une fois)."""
    if _gemini["model"]:
        return _gemini["model"]
    try:
        data = _gemini_request("GET", "/models", key, params={"pageSize": 1000})
        names = [m["name"].removeprefix("models/") for m in data.get("models", [])
                 if "tts" in m.get("name", "") and "generateContent" in m.get("supportedGenerationMethods", [])]
    except GeminiError as e:
        if e.code in (400, 401, 403):
            raise                          # clé refusée
        names = []
    model = max(names, key=_gemini_rank) if names else GEMINI_MODEL
    _gemini["model"] = model
    return model


def check_gemini_key(key: str) -> str:
    """Vérifie une clé : « » si elle est acceptée, sinon la raison."""
    try:
        _gemini["model"] = ""
        gemini_model(key.strip())
        return ""
    except GeminiError as e:
        return "clé refusée par Google" if e.code in (400, 401, 403) else str(e)
    except Exception as e:
        return f"Google injoignable ({_short_error(e)})"


def _gemini_speak(key: str, text: str, voice: str) -> Audio:
    body = {"contents": [{"parts": [{"text": text}]}],
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}}}
    for attempt in range(3):
        try:
            model = gemini_model(key)
            data = _gemini_request("POST", f"/models/{model}:generateContent", key, json=body)
        except GeminiError as e:
            if e.code == 404 and attempt == 0:          # modèle retiré : liste redemandée
                _gemini["model"] = ""
                continue
            if e.code >= 500 and attempt == 0:          # erreur passagère de Google
                time.sleep(1)
                continue
            raise EngineUnavailable(_short_error(e)) from e
        except Exception as e:
            raise EngineUnavailable(_short_error(e)) from e
        parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
        audio = [p["inlineData"] for p in parts if "inlineData" in p]
        if audio:
            m = re.search(r"rate=(\d+)", audio[0].get("mimeType", ""))
            return Audio(b"".join(base64.b64decode(a.get("data", "")) for a in audio),
                         int(m.group(1)) if m else GEMINI_RATE)
        if attempt == 0:
            # Le modèle a répondu en texte au lieu de lire (texte pris pour une consigne)
            body["contents"][0]["parts"][0]["text"] = f"Lis ce texte à voix haute, tel quel :\n{text}"
            continue
        break
    return Audio(b"", GEMINI_RATE)


def _tempo(pcm: bytes, rate: int, speed: float) -> bytes:
    """Vitesse changée sans changer la hauteur de la voix (filtre atempo de ffmpeg)."""
    if not pcm or abs(speed - 1) < 0.01:
        return pcm
    import av
    import av.filter
    import numpy as np
    graph = av.filter.Graph()
    src = graph.add_abuffer(format="s16", sample_rate=rate, layout="mono", time_base=Fraction(1, rate))
    tempo = graph.add("atempo", f"{speed:.3f}")
    sink = graph.add("abuffersink")
    src.link_to(tempo)
    tempo.link_to(sink)
    graph.configure()
    frame = av.AudioFrame.from_ndarray(np.frombuffer(pcm, np.int16).reshape(1, -1), format="s16", layout="mono")
    frame.sample_rate, frame.pts, frame.time_base = rate, 0, Fraction(1, rate)
    src.push(frame)
    src.push(None)
    out = []
    while True:
        try:
            out.append(sink.pull().to_ndarray().tobytes())
        except (av.error.BlockingIOError, av.error.EOFError):
            break
    return b"".join(out)


def synth_gemini(text: str, voice: str, speed: float) -> Audio:
    key = _gemini["key"]
    if not key:
        raise EngineUnavailable("clé API absente")
    voice = voice or DEFAULT_VOICES["gemini"]
    if _gemini["cache"] is None:
        _gemini["cache"] = _AudioCache(GEMINI_CACHE)
    audio = _gemini["cache"].get((voice, text))
    if audio is None:
        audio = _gemini_speak(key, text, voice)
        _gemini["cache"].put((voice, text), audio)
    return Audio(_tempo(audio.pcm, audio.rate, speed), audio.rate)


_piper_lock = threading.Lock()
_piper_loaded: dict = {}                       # une seule voix gardée en mémoire
_piper_timer: threading.Timer | None = None


def _piper_path(name: str) -> Path:
    path = Path(name)
    if path.suffix == ".onnx" and path.exists():
        return path
    return PIPER_DIR / f"{name.removesuffix('.onnx')}.onnx"


def _piper_voice(name: str):
    name = name or DEFAULT_VOICES["piper"]
    with _piper_lock:
        voice = _piper_loaded.get(name)
        if voice is None:
            path = _piper_path(name)
            if not path.exists() or not Path(f"{path}.json").exists():
                raise EngineUnavailable(f"voix Piper « {name} » absente de {PIPER_DIR}")
            try:
                from piper import PiperVoice
            except ImportError as e:
                raise EngineUnavailable("module piper-tts absent (pip install piper-tts)") from e
            voice = PiperVoice.load(str(path))
            _piper_loaded.clear()
            _piper_loaded[name] = voice
        return voice


def _piper_release_later():
    global _piper_timer
    if _piper_timer:
        _piper_timer.cancel()
    _piper_timer = threading.Timer(PIPER_IDLE, _piper_loaded.clear)
    _piper_timer.daemon = True
    _piper_timer.start()


def synth_piper(text: str, voice: str, speed: float) -> Audio:
    model = _piper_voice(voice)
    from piper import SynthesisConfig
    config = SynthesisConfig(length_scale=(model.config.length_scale or 1.0) / speed)
    pcm = b"".join(chunk.audio_int16_bytes for chunk in model.synthesize(text, config))
    return Audio(pcm, model.config.sample_rate)


_sapi_local = threading.local()


def _sapi_voice(voice_id: str):
    """SpVoice du thread courant (COM initialisé), réglé sur la voix voulue."""
    import comtypes.client
    sp = getattr(_sapi_local, "voice", None)
    if sp is None:
        sp = _sapi_local.voice = comtypes.client.CreateObject("SAPI.SpVoice")
        _sapi_local.id = ""
    if voice_id != _sapi_local.id:
        for token in sp.GetVoices():
            if token.Id == voice_id:
                sp.Voice = token
                break
        _sapi_local.id = voice_id
    return sp


def synth_sapi(text: str, voice: str, speed: float) -> Audio:
    import comtypes.client
    try:
        sp = _sapi_voice(voice or "")
        stream = comtypes.client.CreateObject("SAPI.SpMemoryStream")
        fmt = comtypes.client.CreateObject("SAPI.SpAudioFormat")
        fmt.Type = SAPI_FORMAT
        stream.Format = fmt
        sp.AudioOutputStream = stream
        sp.Rate = max(-10, min(10, round(10 * math.log(speed, 3))))     # ±10 : vitesse ×3 ou ÷3
        sp.Speak(text, SVSF_IS_NOT_XML)
        return Audio(bytes(stream.GetData()), SAPI_RATE)
    except Exception as e:
        raise EngineUnavailable(_short_error(e)) from e


SYNTH = {"gemini": synth_gemini, "edge": synth_edge, "piper": synth_piper, "sapi": synth_sapi}


# ─────────────────────────────────────────────
#  Voix disponibles
# ─────────────────────────────────────────────
def _module_present(name: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(name) is not None


def piper_voices() -> list[dict]:
    quality = {"x_low": "très légère", "low": "légère", "medium": "moyenne", "high": "haute"}
    out = []
    for onnx in sorted(PIPER_DIR.glob("*.onnx")) if PIPER_DIR.is_dir() else []:
        if not Path(f"{onnx}.json").exists():
            continue
        parts = onnx.stem.split("-")              # fr_FR-siwis-medium
        lang = parts[0] if parts else ""
        name = "-".join(parts[1:-1]) if len(parts) > 2 else onnx.stem
        q = quality.get(parts[-1], parts[-1]) if len(parts) > 2 else ""
        out.append({"id": onnx.stem, "label": name[:1].upper() + name[1:] if name.islower() else name,
                    "hint": ", ".join(x for x in (lang.replace("_", "-"), f"qualité {q}" if q else "") if x)})
    return out


def sapi_voices() -> list[dict]:
    import comtypes.client
    from wasapi import com_thread
    out = []
    try:
        with com_thread():
            sp = comtypes.client.CreateObject("SAPI.SpVoice")
            for token in sp.GetVoices():
                name = re.sub(r"^Microsoft\s+|\s+Desktop$", "", token.GetDescription().partition(" - ")[0])
                hint = []
                try:          # « 40C » (LCID, plusieurs possibles séparés par « ; ») → fr-FR
                    lcid = int(token.GetAttribute("Language").split(";")[0], 16)
                    hint.append(locale.windows_locale[lcid].replace("_", "-"))
                except Exception:
                    pass
                try:
                    hint.append({"Female": "femme", "Male": "homme"}[token.GetAttribute("Gender")])
                except Exception:
                    pass
                out.append({"id": token.Id, "label": name, "hint": ", ".join(hint)})
    except Exception:
        pass
    return out


def list_voices() -> dict:
    """Moteurs et voix proposés dans les Paramètres."""
    edge = [{"id": v, "label": name, "hint": f"{region}, {'femme' if g == 'F' else 'homme'}"}
            for v, name, region, g in EDGE_VOICES]
    gemini = [{"id": v, "label": v, "hint": f"{'femme' if g == 'F' else 'homme'}, {style}"}
              for v, style, g in GEMINI_VOICES]
    voices = {
        "gemini": gemini if _module_present("httpx") else [],
        "edge": edge if _module_present("edge_tts") else [],
        "piper": piper_voices() if _module_present("piper") else [],
        "sapi": sapi_voices(),
    }
    return {"engines": [{"id": e, "label": ENGINE_LABELS[e], "available": bool(voices[e])} for e in ENGINES],
            "voices": voices, "speeds": list(SPEEDS), "gemini_key": gemini_ready()}


def warm_up(engine: str):
    """Modules du moteur importés d'avance (la première lecture démarre plus vite)."""
    try:
        if engine == "edge":
            import av, edge_tts  # noqa: F401
            _edge_setup()
        elif engine == "gemini":
            import av, av.filter, httpx  # noqa: F401
        elif engine == "piper":
            import piper  # noqa: F401
    except Exception:
        pass


def voice_label(engine: str, voice: str) -> str:
    if engine == "gemini":
        return voice or DEFAULT_VOICES["gemini"]
    if engine == "edge":
        return next((name for v, name, *_ in EDGE_VOICES if v == voice), voice.split("-")[-1].removesuffix("Neural"))
    if engine == "piper":
        name = "-".join(voice.split("-")[1:-1]) or voice
        return name[:1].upper() + name[1:]
    if engine == "sapi":         # …\Tokens\TTS_MS_FR-FR_HORTENSE_11.0
        m = re.search(r"TTS_MS_[A-Z]{2}-[A-Z]{2}_([A-Z]+)_", voice or "")
        return m.group(1).title() if m else (voice.rsplit("\\", 1)[-1] if voice else "Windows")
    return voice


# ─────────────────────────────────────────────
#  Lecture
# ─────────────────────────────────────────────
class _AudioCache:
    def __init__(self, limit: int):
        self._items: OrderedDict = OrderedDict()
        self._size = 0
        self._limit = limit
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            audio = self._items.get(key)
            if audio is not None:
                self._items.move_to_end(key)
            return audio

    def put(self, key, audio: Audio):
        with self._lock:
            if key in self._items:
                return
            self._items[key] = audio
            self._size += len(audio.pcm)
            while self._size > self._limit and len(self._items) > 1:
                _key, old = self._items.popitem(last=False)
                self._size -= len(old.pcm)


class _Session:
    """Une lecture : un thread synthétise les phrases à venir, un autre les joue."""

    def __init__(self, owner: "TTSEngine", chunks, source, on_done, engines, voice, feed=None, duck=None):
        self.owner = owner
        self.duck = duck                  # volume des autres applications pendant la lecture (ducking.py) ; None : inchangé
        self.ducked = False               # … baissé (au moment de jouer la première phrase prête)
        self.chunks = chunks
        self.feed = feed                  # _Feed : texte au fil de l'eau, des phrases peuvent s'ajouter
        self.open = feed is not None      # … tant que le dernier morceau n'est pas arrivé
        self.fed_at = time.monotonic()
        self.source = source
        self.on_done = on_done
        self.engines = engines            # ordre de repli, le premier sert
        self.first_engine = engines[0]
        self.voice = voice                # voix imposée au premier moteur (essai d'une voix)
        self.speed = owner.speed
        self.cond = threading.Condition()
        self.index = 0
        self.seek = 0                     # incrémenté à chaque saut : le lecteur vide son tampon
        self.paused = False
        self.stopped = False
        self.over = False                 # lecteur terminé : le synthétiseur s'arrête aussi
        self.failed = ""
        self.waiting = True               # phrase courante pas encore prête
        self.ready: dict[int, tuple[Audio, str, str]] = {}
        self.claimed = -1                 # dernier morceau confié au synthétiseur (les suivants peuvent grossir)
        self.grouped = self.first_engine == "gemini"   # morceaux regroupés (merge_chunks)
        self.playing = ("", "")           # (moteur, voix) de la phrase jouée
        self.played = 0.0                 # secondes jouées de la phrase en cours
        self._threads = [threading.Thread(target=self._synth_loop, daemon=True, name="tts-synth"),
                         threading.Thread(target=self._play_loop, daemon=True, name="tts-play")]

    def start(self):
        for t in self._threads:
            t.start()

    def stop(self):
        with self.cond:
            self.stopped = True
            self.cond.notify_all()

    def join(self, timeout: float):
        if threading.current_thread() is not self._threads[1]:
            self._threads[1].join(timeout)

    # ── Synthèse ───────────────────────────
    def _synth_loop(self):
        from wasapi import com_thread
        with com_thread():                # SAPI
            while True:
                with self.cond:
                    while True:
                        if self.stopped or self.over or self.failed:
                            return
                        # (fin du texte : on attend, un retour en arrière reste possible)
                        ahead = GEMINI_AHEAD if self.engines and self.engines[0] == "gemini" else AHEAD
                        end = min(self.index + ahead + 1, len(self.chunks))
                        i = next((k for k in range(self.index, end) if k not in self.ready), None)
                        if i is not None:
                            self.claimed = max(self.claimed, i)
                            break
                        self.cond.wait()
                    speed = self.speed
                result = self._synth(i, speed)
                with self.cond:
                    if result is None:
                        self.cond.notify_all()
                        return
                    if speed == self.speed:
                        self.ready[i] = result
                        for k in [k for k in self.ready if k < self.index - 1]:
                            del self.ready[k]
                        self.cond.notify_all()

    def _synth(self, i: int, speed: float):
        text, pause = self.chunks[i]
        while self.engines and not self.stopped:
            engine = self.engines[0]
            voice = self.owner.voice_for(engine, self.voice if engine == self.first_engine else "")
            key = (engine, voice, round(speed, 2), text)
            audio = self.owner._cache.get(key)
            if audio is None:
                try:
                    audio = SYNTH[engine](text, voice, speed)
                except EngineUnavailable as e:
                    with self.cond:
                        if self.engines and self.engines[0] == engine:
                            self.engines.pop(0)
                    self.owner._engine_failed(self, engine, str(e))
                    continue
                except Exception as e:
                    self.owner._logger.log(f"Lecture : phrase sautée ({VOICE_NAMES[engine]}, {_short_error(e)})")
                    return Audio(b"", EDGE_RATE), engine, voice
                self.owner._cache.put(key, audio)
            silence = bytes(int(pause * audio.rate) * 2) if audio.pcm else b""
            return Audio(audio.pcm + silence, audio.rate), engine, voice
        if not self.stopped:
            with self.cond:
                self.failed = "aucune voix disponible"
        return None

    # ── Lecture ────────────────────────────
    def _play_loop(self):
        import comtypes
        import wasapi
        stream = None
        try:
            with wasapi.com_thread():
                while True:
                    announce = False
                    with self.cond:
                        while not (self.stopped or self.failed or self.index in self.ready
                                   or (self.index >= len(self.chunks) and not self.open)):
                            if self.open and time.monotonic() - self.fed_at > STREAM_TIMEOUT:
                                self.open = False         # la suite n'arrivera plus
                                continue
                            if not self.waiting:
                                self.waiting = announce = True
                                break
                            self.cond.wait(0.25)
                    if announce:
                        self.owner._emit()
                        continue
                    with self.cond:
                        if self.stopped or self.failed:
                            break
                        i, seek = self.index, self.seek
                        if i >= len(self.chunks):
                            item = None
                        else:
                            item = self.ready[i]
                            self.waiting = False
                            self.playing = item[1:]
                            self.played = 0.0
                    if item is None:              # fin du texte : laisser finir le tampon
                        if stream is None or self._drain(stream, seek) == "done":
                            break
                        continue
                    self.owner._emit()
                    try:
                        if item[0].pcm:
                            if stream is not None and stream.rate != item[0].rate:   # repli sur un autre moteur
                                self._drain(stream, seek)
                                stream.close()
                                stream = None
                            if stream is None:
                                stream = wasapi.RenderStream(wasapi.get_device(wasapi.E_RENDER)[0], item[0].rate)
                            if self.duck is not None and not self.ducked:
                                # Autres sons baissés (ou en pause) seulement quand la voix est prête :
                                # pas de blanc pendant la synthèse ; la voix attend la fin de la baisse
                                self.ducked = True
                                self.owner.ducker.hold(self.duck).wait(DUCK_WAIT)
                            outcome = self._play(stream, item[0].pcm, seek)
                        else:
                            outcome = "done"      # rien à dire (phrase sautée)
                    except comtypes.COMError as e:
                        if not wasapi.is_invalidated(e):
                            raise
                        try:
                            stream.close()
                        except Exception:
                            pass
                        stream = None             # sortie débranchée : on reprend la phrase sur l'autre
                        time.sleep(0.2)
                        continue
                    if outcome == "stop":
                        break
                    if outcome == "done":
                        with self.cond:
                            if self.index == i and self.seek == seek:
                                self.index += 1
                                self.cond.notify_all()
        except Exception as e:
            self.owner._logger.log(f"Lecture interrompue : {_short_error(e)}")
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            with self.cond:
                self.over = True
                self.cond.notify_all()
            self.owner._session_ended(self)

    def _interrupted(self, stream, seek: int) -> str:
        """« stop », « seek » ou « » ; gère la pause (attend la reprise) et le volume."""
        stream.set_volume(self.owner.amplitude())
        with self.cond:
            if self.paused and not self.stopped and self.seek == seek:
                stream.pause()
                while self.paused and not self.stopped and self.seek == seek:
                    self.cond.wait()
                if not self.stopped and self.seek == seek:
                    stream.resume()
            if self.stopped:
                stream.flush()
                return "stop"
            if self.seek != seek:
                stream.flush()
                return "seek"
        return ""

    def _play(self, stream, pcm: bytes, seek: int) -> str:
        step = stream.rate * stream.frame // 4    # 250 ms par écriture au plus
        off = 0
        while True:
            outcome = self._interrupted(stream, seek)
            if outcome:
                return outcome
            if off >= len(pcm):
                return "done"
            off += stream.write(pcm[off:off + step])
            self.played = max(0.0, off / stream.frame / stream.rate - stream.pending())
            time.sleep(0.01)

    def _drain(self, stream, seek: int) -> str:
        while stream.pending() > 0:
            outcome = self._interrupted(stream, seek)
            if outcome:
                return outcome
            time.sleep(0.02)
        return "done"


class TTSEngine:
    """Lecture à voix haute. speak() arrête la lecture précédente avant d'en
    démarrer une nouvelle. Thread-safe."""

    def __init__(self, logger):
        self._logger = logger
        self._lock = threading.Lock()
        self._listeners: list = []
        self._session: _Session | None = None
        self._cache = _AudioCache(CACHE_BYTES)
        self._down: dict[str, float] = {}      # moteur → pas retenté avant cet instant
        self.engine = "edge"
        self.voices = dict(DEFAULT_VOICES)
        self.speed = 1.0
        self.volume = 100                      # %, voir amplitude()
        self._ducker = None                    # ducking.Ducker, créé au premier besoin

    @property
    def ducker(self):
        if self._ducker is None:
            from ducking import Ducker
            self._ducker = Ducker(self._logger)
        return self._ducker

    def configure(self, engine: str | None = None, voices: dict | None = None, speed: float | None = None,
                  volume: int | None = None):
        if engine in ENGINES:
            self.engine = engine
            self._down.pop(engine, None)
        if voices:
            self.voices.update({k: v for k, v in voices.items() if k in ENGINES and isinstance(v, str)})
        if speed is not None:
            self.set_speed(speed)
        if volume is not None:
            self.set_volume(volume)

    def subscribe(self, listener):
        """listener(state: dict) à chaque changement (début, phrase, pause, fin)."""
        self._listeners.append(listener)

    def voice_for(self, engine: str, override: str = "") -> str:
        voice = override or self.voices.get(engine) or DEFAULT_VOICES[engine]
        if engine == "piper" and not _piper_path(voice).exists():
            voice = next((v["id"] for v in piper_voices()), voice)
        return voice

    # ── Commandes ──────────────────────────
    def speak(self, text: str, on_done=None, source: str | None = None,
              engine: str | None = None, voice: str = "", stream: bool = False, prepare=None,
              duck: float | str | None = None):
        """Lit text à haute voix. engine / voice : pour essayer une voix sans la
        choisir (sinon, réglages de configure()). stream : texte encore en cours
        d'écriture, la suite arrive par feed() ; prepare(texte) → texte à lire
        (appliqué à chaque morceau, sinon par l'appelant). duck : le son des
        autres applications baisse dès que la première phrase est prête (pas
        pendant la synthèse) et jusqu'à la fin de la lecture, à cette part
        de leur volume (0 : coupé), ou ducking.PAUSE : les lecteurs se mettent
        en pause ; None : il n'est pas touché."""
        with self._lock:
            old, self._session = self._session, None
        if old:
            old.stop()
            old.join(1.0)
        if _piper_timer:
            _piper_timer.cancel()
        feed = _Feed(prepare) if stream else None
        chunks = feed.take(text, final=False) if feed else split_text(prepare(text) if prepare else text)
        engines = self._engines(engine or self.engine)
        if engines[0] == "gemini":
            chunks = merge_chunks([], chunks)
        if not chunks and not feed:
            if old:
                self._emit()
            if on_done:
                try:
                    on_done()
                except Exception:
                    pass
            return
        session = _Session(self, chunks, source, on_done, engines, voice, feed, duck)
        with self._lock:
            self._session = session
        self._emit()
        session.start()

    def feed(self, source: str, text: str, final: bool = False) -> bool:
        """Texte complet, allongé, de la lecture au fil de l'eau source (speak(…, stream=True)) :
        ses nouvelles phrases finies sont ajoutées. final : le texte est complet.
        False : cette lecture n'est plus en cours (arrêtée, finie, remplacée)."""
        session = self._session
        if not session or session.source != source or not session.feed:
            return False
        with session.cond:
            if not session.open or session.stopped:
                return False
            added = session.feed.take(text, final)
            if session.grouped:
                merge_chunks(session.chunks, added, frozen=session.claimed + 1)
            else:
                session.chunks.extend(added)
            session.fed_at = time.monotonic()
            if final:
                session.open = False
            session.cond.notify_all()
        if added or final:
            self._emit()
        return True

    def stop(self):
        """Arrête la lecture en cours."""
        session = self._session
        if session:
            session.stop()
            session.join(1.0)

    def shutdown(self):
        """Fermeture : lecture arrêtée, son des autres applications remonté."""
        self.stop()
        if self._ducker is not None:
            self._ducker.close()

    def pause(self, paused: bool | None = None):
        """Met en pause ou reprend (bascule si paused vaut None)."""
        session = self._session
        if not session:
            return
        with session.cond:
            session.paused = (not session.paused) if paused is None else bool(paused)
            session.cond.notify_all()
        self._emit()

    def skip(self, delta: int):
        """Phrase suivante (+1) ou précédente (-1 : reprend la phrase en cours si
        elle est entamée depuis plus de RESTART_AFTER secondes)."""
        session = self._session
        if not session:
            return
        with session.cond:
            target = session.index + delta
            if delta == -1 and session.played > RESTART_AFTER:
                target = session.index
            session.index = max(0, min(target, len(session.chunks)))
            session.seek += 1
            session.played = 0.0
            session.cond.notify_all()
        self._emit()

    def set_speed(self, speed: float):
        try:
            speed = round(max(MIN_SPEED, min(float(speed), MAX_SPEED)), 2)
        except (TypeError, ValueError):
            return
        self.speed = speed
        session = self._session
        if session and session.speed != speed:
            with session.cond:
                session.speed = speed
                # La phrase en cours finit à l'ancienne vitesse, les suivantes sont refaites
                for k in [k for k in session.ready if k > session.index]:
                    del session.ready[k]
                session.cond.notify_all()
            self._emit()

    def set_volume(self, volume: int):
        """Volume de la lecture, en % (0 à 100) ; appliqué tout de suite, phrase en cours comprise."""
        try:
            volume = round(max(0, min(float(volume), 100)))
        except (TypeError, ValueError):
            return
        if volume != self.volume:
            self.volume = volume
            self._emit()

    def amplitude(self) -> float:
        return (self.volume / 100) ** 2

    # ── État ───────────────────────────────
    @property
    def speaking(self) -> bool:
        return self._session is not None

    def state(self) -> dict:
        session = self._session
        if not session:
            return {"speaking": False, "source": None, "speed": self.speed, "volume": self.volume}
        n = len(session.chunks)
        index = max(0, min(session.index, n - 1))
        engine, voice = session.playing if session.playing[0] else (
            session.engines[0] if session.engines else self.engine, "")
        voice = voice or self.voice_for(engine, session.voice if engine == session.first_engine else "")
        return {
            "speaking": True, "source": session.source, "paused": session.paused,
            "waiting": session.waiting, "index": index, "total": n,
            "streaming": session.open, "ahead": session.open and session.index >= n,   # lu jusqu'au bout du texte reçu
            "text": session.chunks[index][0] if n else "", "speed": session.speed, "volume": self.volume,
            "engine": engine, "voice": voice_label(engine, voice),
        }

    # ── Interne ────────────────────────────
    def _engines(self, first: str) -> list[str]:
        if first not in ENGINES:
            first = "edge"
        order = list(ENGINES[ENGINES.index(first):])
        now = time.monotonic()
        usable = [e for e in order if self._down.get(e, 0) <= now]
        return usable or order[-1:]

    def _emit(self, notice: str = "", error: bool = False):
        state = self.state()
        if notice:
            state["notice"] = notice
            state["notice_kind"] = "error" if error else "info"
        for fn in list(self._listeners):
            try:
                fn(state)
            except Exception:
                pass

    def _engine_failed(self, session: _Session, engine: str, error: str):
        if engine in ("edge", "gemini"):
            self._down[engine] = time.monotonic() + EDGE_RETRY_AFTER
        nxt = session.engines[0] if session.engines else None
        self._logger.log(f"Lecture : {VOICE_NAMES[engine]} indisponible ({error})"
                         + (f", repli sur la {VOICE_NAMES[nxt]}." if nxt else "."))
        if session is self._session:
            if not nxt:
                notice = "Lecture impossible : aucune voix ne répond."
            elif engine == "edge" and error.startswith("403"):
                # Microsoft refuse le client (edge-tts trop ancien) : la connexion n'y est pour rien
                notice = ("Voix naturelle refusée par Microsoft (pip install -U edge-tts) : "
                          f"lecture avec la {VOICE_NAMES[nxt]}.")
            elif engine == "gemini":
                why = ("clé API absente (Paramètres)" if error.startswith("clé")
                       else "quota de requêtes atteint" if error.startswith("429")
                       else "clé API refusée" if error[:3] in ("400", "401", "403")
                       else "injoignable (connexion ?)")
                notice = f"Voix Gemini : {why}. Lecture avec la {VOICE_NAMES[nxt]}."
            elif engine == "edge":
                notice = f"Voix naturelle injoignable (connexion ?) : lecture avec la {VOICE_NAMES[nxt]}."
            else:
                notice = f"{VOICE_NAMES[engine].capitalize()} indisponible : lecture avec la {VOICE_NAMES[nxt]}."
            self._emit(notice, error=not nxt)

    def _session_ended(self, session: _Session):
        with self._lock:
            current = self._session is session
            if current:
                self._session = None
        if current:
            self._emit()
        if session.ducked:
            self.ducker.release()
        if _piper_loaded:
            _piper_release_later()
        if session.on_done:
            try:
                session.on_done()
            except Exception:
                pass

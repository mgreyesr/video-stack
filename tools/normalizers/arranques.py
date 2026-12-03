"""Aviso de arranques en falso / tomas repetidas — para CUALQUIER backend.

Mira el transcript canónico ya hecho: si la frase que termina antes de una pausa
real se repite al inicio de la frase siguiente ("yo pienso … yo pienso que…",
"según Sartre … según Sartre, estamos…"), es un candidato a cortar. No modifica el
transcript: solo avisa. tools/transcribe.py lo imprime y lo guarda en
<proyecto>/work/analysis/avisos-arranques.json (NO en work/transcripts/: ahí
format_transcript.py lee todo .json como transcript).

Ninguna skill ramifica por backend: el aviso se calcula igual venga de donde venga.
"""

import difflib
import re
import unicodedata

PAUSE_S = 0.4      # pausa mínima entre las dos tomas
MAX_WORDS = 5      # largo máximo del fragmento repetido
SIMILAR = 0.75     # parecido mínimo por palabra (tolera "Sartre"/"Sátre", tildes, puntuación)


def _norm(t: str) -> str:
    t = unicodedata.normalize("NFD", t.lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"[^\w]", "", t)


def same_word(a: str, b: str) -> bool:
    a, b = _norm(a), _norm(b)
    return bool(a) and (a == b or difflib.SequenceMatcher(None, a, b).ratio() >= SIMILAR)


def is_prefix(xs: list[dict], ys: list[dict]) -> bool:
    """¿Las palabras xs son el inicio de ys?"""
    return 0 < len(xs) <= len(ys) and all(same_word(x["text"], y["text"]) for x, y in zip(xs, ys))


def phrases(words: list[dict], pause: float = PAUSE_S) -> list[list[dict]]:
    out, cur = [], []
    for w in words:
        if cur and w["start"] - cur[-1]["end"] >= pause:
            out.append(cur); cur = []
        cur.append(w)
    if cur:
        out.append(cur)
    return out


def detect(words: list[dict], pause: float = PAUSE_S) -> list[dict]:
    """Lista de avisos: [{repetido, de, a, retoma, al_inicio}] en segundos de la fuente."""
    ph = phrases(words, pause)
    res = []
    for n, (p, q) in enumerate(zip(ph, ph[1:])):
        tail = p[-MAX_WORDS:]
        for k in range(len(tail), 0, -1):
            if is_prefix(tail[-k:], q):
                res.append({"repetido": " ".join(w["text"] for w in tail[-k:]),
                            "de": tail[-k]["start"], "a": tail[-1]["end"],
                            "retoma": q[0]["start"],
                            "al_inicio": n == 0 and k == len(p)})
                break
    return res

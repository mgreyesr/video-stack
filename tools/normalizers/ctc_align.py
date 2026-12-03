"""Alineación forzada de palabras (CTC) — la parte matemática, solo numpy.

Recibe un transcript YA HECHO y recalcula start/end de cada palabra buscando dónde
suena cada letra en el audio, con un modelo wav2vec2 en español (lo corre
tools/transcribe.py en el python de mlx-whisper; ver docs/DECISIONES.md).
NUNCA cambia el texto: solo los tiempos. Si algo no se puede alinear, se queda el
tiempo que dio Whisper.

Por qué: los tiempos de palabra de Whisper salen de su atención interna y se
"estiran" sobre las pausas (en video-1, 23 de 80 pausas reales quedaban tapadas
por una palabra; alineado, 2 de 80). El motor de corte corta en esas pausas.
"""

import unicodedata

import numpy as np

WINDOW_MAX_S = 20.0   # ventana máxima de audio por alineación (acota memoria)
WINDOW_PAD_S = 0.15   # margen de audio a cada lado de la ventana
MIN_WORD_S = 0.04     # palabra alineada a <= 2 cuadros: no es confiable, se deja el tiempo de Whisper
SPECIAL = {"|", "<pad>", "<s>", "</s>", "<unk>"}


def char_tokens(word: str, vocab: dict) -> list[int]:
    """Letras de la palabra que existen en el vocabulario del modelo (sin puntuación ni dígitos)."""
    t = unicodedata.normalize("NFC", word.lower())
    return [vocab[c] for c in t if c in vocab and c not in SPECIAL]


def ctc_viterbi(logp: np.ndarray, tokens: list[int], blank: int) -> np.ndarray:
    """Camino más probable de CTC sobre (blank, t1, blank, t2, …, blank).
    logp: (T cuadros, C clases) log-probabilidades. Devuelve por cuadro el índice del
    token (0..len-1) o -1 si es blank. Exige len(tokens) <= T."""
    T = logp.shape[0]
    ext = [blank]
    for t in tokens:
        ext += [t, blank]
    ext = np.array(ext)
    S = len(ext)
    NEG = -1e30
    dp = np.full(S, NEG)
    bp = np.zeros((T, S), dtype=np.int8)
    dp[0] = logp[0, ext[0]]
    if S > 1:
        dp[1] = logp[0, ext[1]]
    skip_ok = np.zeros(S, bool)
    skip_ok[2:] = (ext[2:] != blank) & (ext[2:] != ext[:-2])
    for t in range(1, T):
        c1 = np.concatenate([[NEG], dp[:-1]])
        c2 = np.where(skip_ok, np.concatenate([[NEG, NEG], dp[:-2]]), NEG)
        stack = np.stack([dp, c1, c2])
        arg = stack.argmax(0)
        dp = stack[arg, np.arange(S)] + logp[t, ext]
        bp[t] = arg
    s = S - 1 if S == 1 or dp[S - 1] >= dp[S - 2] else S - 2
    path = np.zeros(T, dtype=np.int64)
    for t in range(T - 1, -1, -1):
        path[t] = s
        s -= int(bp[t, s])
    return np.where(path % 2 == 1, (path - 1) // 2, -1)


def windows(words: list[dict], chunks: list[dict] | None, total: float) -> list[tuple[float, float, list[int]]]:
    """Agrupa palabras en ventanas de audio <= WINDOW_MAX_S, cortando solo entre palabras
    y nunca a través de un silencio que el detector de voz quitó.
    Devuelve [(inicio_s, fin_s, [índices de palabras])]."""
    bounds = [(c["src_start"], c["src_start"] + c["dur"]) for c in chunks] if chunks else [(0.0, total)]
    out = []
    for a0, a1 in bounds:
        idx = [i for i, w in enumerate(words) if a0 - 0.05 <= (w["start"] + w["end"]) / 2 <= a1 + 0.05]
        group = []
        for i in idx:
            if group and words[i]["end"] - words[group[0]]["start"] > WINDOW_MAX_S:
                out.append(group); group = []
            group.append(i)
        if group:
            out.append(group)
    res = []
    for g in out:
        lo = max(min(words[g[0]]["start"], words[g[0]]["end"]) - WINDOW_PAD_S, 0.0)
        hi = min(words[g[-1]]["end"] + WINDOW_PAD_S, total)
        res.append((lo, max(hi, lo + 0.1), g))
    return res


def apply_alignment(words: list[dict], group: list[int], owner: list[int], frames: np.ndarray,
                    win_start: float, frame_s: float) -> int:
    """Escribe en words los tiempos alineados de la ventana. Devuelve cuántas palabras alineó."""
    span = {}
    for fr, k in enumerate(frames):
        if k < 0:
            continue
        i = owner[k]
        lo, hi = span.get(i, (fr, fr))
        span[i] = (min(lo, fr), max(hi, fr))
    n = 0
    for i, (lo, hi) in span.items():
        a, b = win_start + lo * frame_s, win_start + (hi + 1) * frame_s
        if b - a <= MIN_WORD_S:
            continue  # letra suelta en un cuadro: no confiable
        words[i]["start"], words[i]["end"] = round(a, 3), round(b, 3)
        n += 1
    return n


def tidy(words: list[dict]) -> None:
    """Orden temporal y sin solapes: las palabras no alineadas (números, sueltas) quedan
    entre sus vecinas."""
    for i, w in enumerate(words):
        lo = words[i - 1]["end"] if i else 0.0
        hi = words[i + 1]["start"] if i + 1 < len(words) else max(w["end"], lo)
        hi = max(hi, lo)
        w["start"] = round(min(max(w["start"], lo), hi), 3)
        w["end"] = round(min(max(w["end"], w["start"]), max(hi, w["start"])), 3)

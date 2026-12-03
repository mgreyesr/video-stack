"""mlx-whisper (Apple Silicon) → transcript canónico.

Usage:
  python tools/normalizers/mlxwhisper_to_canonical.py IN.json OUT.json \
      --source-id IMG_0001 --duration 25.2 [--chunks IN.map.json] [--wav audio.wav]

La entrada es el dict que devuelve `mlx_whisper.transcribe(..., word_timestamps=True)`
({text, language, segments:[{words:[{word, start, end, probability}]}]}).

tools/transcribe.py NO le pasa el audio completo a Whisper: primero el detector de voz
(Silero, el mismo que usa faster-whisper) deja solo los tramos con voz y los concatena.
Así Whisper no inventa texto en los silencios ("Gracias.") ni se salta tomas repetidas
(benchmark en docs/DECISIONES.md). Por eso los tiempos de entrada son del audio
concatenado y aquí se devuelven a la fuente cruda con el mapa de tramos:

  chunks = [{"cat_start": s en el audio concatenado, "src_start": s en la fuente, "dur": s}, ...]

Reglas:
- Una palabra NUNCA cruza el silencio que se quitó: si cae en el borde entre dos
  tramos, se queda en el tramo donde pasa más tiempo.
- Red de seguridad (opcional, con --wav): se borra una palabra solo si casi no hay
  voz bajo ella (< 20 % de cuadros con voz) Y el modelo tenía poca confianza (< 0.5).
  Las dos condiciones a la vez, para no comerse palabras reales dichas en voz baja.
  Cada borrado se reporta.
"""

import argparse
import bisect
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from arranques import is_prefix
from common import build_canonical, dump_json, load_json, validate_canonical

BACKEND = "mlx-whisper"
HOP_S = 0.01            # paso del análisis de volumen
WIN_S = 0.03            # ventana del análisis de volumen
VOICE_DB_BELOW_PEAK = 40  # voz = cuadros a menos de 40 dB del pico (percentil 98) del clip
SILENT_MAX_VOICED = 0.2   # palabra "sobre silencio" si < 20 % de sus cuadros tienen voz
SILENT_MAX_CONF = 0.5     # ... y además confianza < 0.5
GUARD_PAD_S = 0.03        # margen alrededor de la palabra al mirar el volumen
SHORT_CHUNK_S = 2.5       # tramo de voz "corto": candidato a arranque en falso
NEXT_EXTRA_S = 1.5        # del tramo siguiente se revisa: largo del corto + este margen


# ------------------------------------------------------------------ tiempos

def _chunk_index(t: float, starts: list[float]) -> int:
    return max(bisect.bisect_right(starts, t) - 1, 0)


def remap_word(start: float, end: float, chunks: list[dict]) -> tuple[float, float]:
    """Tiempo del audio concatenado (solo voz) → tiempo de la fuente cruda."""
    if not chunks:
        return start, max(end, start)
    starts = [c["cat_start"] for c in chunks]
    end = max(end, start)
    ia = _chunk_index(start, starts)
    ib = _chunk_index(end - 1e-6, starts) if end > start else ia
    if ib > ia:
        # la palabra cruza el borde: se queda donde pasa más tiempo
        split = chunks[ia + 1]["cat_start"]
        if split - start >= end - split:
            end = split
        else:
            start, ia = split, ia + 1
            ib = _chunk_index(end - 1e-6, starts)
            if ib > ia:  # palabra absurda que abarca varios tramos: se recorta al suyo
                end = chunks[ia + 1]["cat_start"]
    c = chunks[ia]
    a = c["src_start"] + min(max(start - c["cat_start"], 0.0), c["dur"])
    b = c["src_start"] + min(max(end - c["cat_start"], 0.0), c["dur"])
    return a, max(a, b)


# ------------------------------------------------------------------ volumen

def voiced_mask(wav_path) -> list[bool]:
    """Un booleano por cuadro de HOP_S: ¿hay voz? (umbral relativo al pico del clip)."""
    import numpy as np
    with wave.open(str(wav_path), "rb") as w:
        sr, n, ch = w.getframerate(), w.getnframes(), w.getnchannels()
        x = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    hop, win = int(HOP_S * sr), int(WIN_S * sr)
    if len(x) < win:
        return []
    frames = np.lib.stride_tricks.sliding_window_view(x, win)[::hop]
    db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-9)
    return (db > np.percentile(db, 98) - VOICE_DB_BELOW_PEAK).tolist()


def voiced_fraction(start: float, end: float, mask: list[bool]) -> float:
    i0 = max(int((start - GUARD_PAD_S) / HOP_S), 0)
    i1 = max(int((end + GUARD_PAD_S) / HOP_S), i0 + 1)
    seg = mask[i0:i1]
    return sum(seg) / len(seg) if seg else 0.0


# ------------------------------------------------------------------ conversión

def extract_words(raw: dict, chunks: list[dict] | None = None,
                  mask: list[bool] | None = None) -> tuple[list[dict], list[dict]]:
    """Palabras canónicas (segundos de la fuente) + lista de palabras borradas por la red."""
    words, dropped = [], []
    last_start = 0.0
    for seg in raw.get("segments", []):
        for w in seg.get("words", []):
            text = w["word"].strip()
            if not text:
                continue
            a, b = remap_word(float(w["start"]), float(w["end"]), chunks or [])
            a = max(a, last_start)  # orden temporal garantizado
            item = {"text": text, "start": round(a, 3), "end": round(max(a, b), 3)}
            if w.get("probability") is not None:
                item["confidence"] = round(min(max(float(w["probability"]), 0.0), 1.0), 4)
            if mask is not None:
                vf = voiced_fraction(item["start"], item["end"], mask)
                if vf < SILENT_MAX_VOICED and item.get("confidence", 1.0) < SILENT_MAX_CONF:
                    dropped.append({**item, "voiced": round(vf, 2)})
                    continue
            words.append(item)
            last_start = a
    return words, dropped


# ------------------------------------------------------------------ arranques en falso

def short_chunk_checks(chunks: list[dict], only_start: bool = False) -> list[dict]:
    """Tramos cortos seguidos de otro tramo: se re-transcriben AISLADOS (el corto y el
    inicio del siguiente) porque Whisper, al verlos juntos, funde la repetición
    ("yo pienso … yo pienso que" -> "yo pienso que"). Devuelve los recortes a pedir:
    [{i, a: (inicio_s, fin_s), b: (inicio_s, fin_s)}] en segundos de la fuente."""
    out = []
    for i, (c, n) in enumerate(zip(chunks, chunks[1:])):
        if only_start and i > 0:
            break
        if c["dur"] <= SHORT_CHUNK_S:
            b_len = min(n["dur"], c["dur"] + NEXT_EXTRA_S)
            out.append({"i": i, "a": (c["src_start"], c["src_start"] + c["dur"]),
                        "b": (n["src_start"], n["src_start"] + b_len)})
    return out


def _in(w: dict, lo: float, hi: float) -> bool:
    mid = (w["start"] + w["end"]) / 2
    return lo - 0.05 <= mid <= hi + 0.05


def repair_false_starts(words: list[dict], chunks: list[dict],
                        isolated: dict[int, tuple[list[dict], list[dict]]]) -> tuple[list[dict], list[str]]:
    """Inserta la repetición que Whisper fundió. isolated[i] = (palabras del tramo corto
    aislado, palabras del inicio del tramo siguiente aislado), ya en segundos de la fuente.
    Solo actúa si el tramo corto aislado es el inicio del siguiente Y el transcript
    principal no lo muestra ya. Devuelve (palabras, textos insertados)."""
    inserted = []
    for i, (iso_a, iso_b) in sorted(isolated.items()):
        if not is_prefix(iso_a, iso_b):
            continue
        c, n = chunks[i], chunks[i + 1]
        c_lo, c_hi = c["src_start"], c["src_start"] + c["dur"]
        n_lo, n_hi = n["src_start"], n["src_start"] + n["dur"]
        main_n = [w for w in words if _in(w, n_lo, n_hi)]
        if is_prefix(iso_a, main_n):
            continue  # el principal ya tiene las dos tomas
        ins = [dict(w) for w in iso_b[:len(iso_a)]]
        end_ins = ins[-1]["end"]
        rest = [w for w in words if not _in(w, n_lo, n_hi)]
        tail = [{**w, "start": round(max(w["start"], end_ins), 3)} for w in main_n if w["end"] > end_ins]
        if not [w for w in rest if _in(w, c_lo, c_hi)]:
            rest += [dict(w) for w in iso_a]  # el principal no puso nada en el tramo corto
        words = sorted(rest + ins + tail, key=lambda w: w["start"])
        inserted.append(" ".join(w["text"] for w in ins))
    return words, inserted


def convert(raw: dict, source_id: str, duration: float, model: str | None = None,
            chunks: list[dict] | None = None, mask: list[bool] | None = None,
            source_path: str | None = None, language: str | None = None) -> dict:
    words, _ = extract_words(raw, chunks, mask)
    return build_canonical(
        source_id=source_id,
        duration=duration,
        language=language or raw.get("language") or "es",
        backend=BACKEND,
        model=model,
        words=words,
        source_path=source_path,
    )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("input")
    ap.add_argument("output")
    ap.add_argument("--source-id", required=True)
    ap.add_argument("--duration", type=float, required=True)
    ap.add_argument("--model", default="large-v3-turbo")
    ap.add_argument("--chunks", help="mapa de tramos del detector de voz (JSON)")
    ap.add_argument("--wav", help="audio de la fuente: activa la red de seguridad de silencios")
    ap.add_argument("--source-path")
    args = ap.parse_args()

    raw = load_json(args.input)
    chunks = load_json(args.chunks) if args.chunks else None
    mask = voiced_mask(args.wav) if args.wav else None
    words, dropped = extract_words(raw, chunks, mask)
    for d in dropped:
        print(f"  aviso: se borró {d['text']!r} en {d['start']:.2f}s (sin voz, confianza {d.get('confidence')})")
    doc = build_canonical(args.source_id, args.duration, raw.get("language") or "es",
                          BACKEND, args.model, words, args.source_path)
    validate_canonical(doc)
    dump_json(doc, args.output)
    print(f"canonical: {len(doc['words'])} palabras, {len(doc['segments'])} segmentos -> {args.output}")


if __name__ == "__main__":
    main()

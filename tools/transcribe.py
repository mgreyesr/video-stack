"""Transcripción con backend local (faster-whisper o mlx-whisper) o nube (AssemblyAI).

Usage:
  python tools/transcribe.py videos/video-1                  # todos los clips
  python tools/transcribe.py videos/video-1 --clips 0233     # clip(s) específicos
  python tools/transcribe.py videos/video-1 --force          # re-transcribir
  python tools/transcribe.py videos/video-1 --yes            # sin confirmación de costo (nube)

El backend, modelo y device salen de .video-stack/config.json (corre
`python tools/setup.py` primero; re-ejecutable por máquina). Local tiene dos motores
(`engine` en la config; si falta = faster-whisper):
  faster-whisper  CPU o NVIDIA (CUDA). El de siempre; default fuera de Mac.
  mlx-whisper     Apple Silicon (chip del Mac). Detector de voz -> Whisper turbo sobre
                  el audio solo-voz -> tiempos de vuelta a la fuente
                  (tools/normalizers/mlxwhisper_to_canonical.py, docs/DECISIONES.md).

Lee:    <project>/work/audio/*.wav   (16 kHz mono, ver clean-cut paso 2)
Escribe por clip:
  <project>/work/<outdir>/<id>.json            formato del engine de corte de L1
                                               (words en ms — cutlib/verify lo leen tal cual)
  <project>/work/<outdir>/<id>.canonical.json  esquema canónico 1.0 (docs/SCHEMA.md)
                                               — el contrato que consumen ambas ramas
Y por proyecto: <project>/work/analysis/avisos-arranques.json — candidatos a arranque
en falso / toma repetida (cualquier backend; tools/normalizers/arranques.py).

Nube: SIEMPRE muestra preview de costo antes de enviar ("este archivo dura 47 min
≈ $0.16"), con precios exclusivamente de tools/pricing.json. Nada del free tier se
promete: verifica tu crédito en el dashboard de AssemblyAI.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "normalizers"))
from common import build_canonical, dump_json, validate_canonical  # noqa: E402
import mlxwhisper_to_canonical as mlxnorm  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO = Path(__file__).resolve().parent.parent
PRICING = json.loads((REPO / "tools" / "pricing.json").read_text(encoding="utf-8"))
API_BASE = "https://api.assemblyai.com/v2"
SPEECH_MODELS = ["universal-3-5-pro", "universal-2"]
PROMPT = (
    "Verbatim transcription of a solo tutorial recording with multiple takes, "
    "mostly in Latin American Spanish with English technical terms (code-switching). "
    "Transcribe exactly as spoken: keep false starts, repeated words, self-corrections, "
    "and filler words — do not clean them up, do not translate English terms."
)


def load_config() -> dict:
    cfg_path = REPO / ".video-stack" / "config.json"
    if not cfg_path.exists():
        sys.exit("No hay .video-stack/config.json — corre primero: python tools/setup.py")
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


def load_keyterms(project: Path) -> list[str]:
    f = project / "work" / "keyterms.txt"
    if not f.exists():
        return []
    return [ln.strip() for ln in f.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")]


def collect_jobs(project: Path, clips, outdir: str, force: bool):
    audio_dir = project / "work" / "audio"
    out_dir = project / "work" / outdir
    out_dir.mkdir(parents=True, exist_ok=True)
    jobs = []
    for wav in sorted(audio_dir.glob("*.wav")):
        cid = wav.stem
        if clips and cid not in clips:
            continue
        if not force and (out_dir / f"{cid}.json").exists():
            print(f"{cid}: transcript existe, se omite (usa --force para rehacer)")
            continue
        jobs.append((cid, wav))
    return jobs, out_dir


def write_outputs(out_dir: Path, cid: str, words_s: list[dict], language: str,
                  duration: float, backend: str, model: str) -> None:
    """words_s = palabras canónicas (segundos-float). Escribe canónico + formato engine (ms)."""
    canonical = build_canonical(source_id=cid, duration=duration, language=language,
                                backend=backend, model=model, words=words_s)
    validate_canonical(canonical)
    dump_json(canonical, out_dir / f"{cid}.canonical.json")

    engine_words = []
    for w in words_s:
        ew = {"text": w["text"], "start": int(round(w["start"] * 1000)),
              "end": int(round(w["end"] * 1000))}
        if "confidence" in w:
            ew["confidence"] = w["confidence"]
        engine_words.append(ew)
    engine = {"language_code": language, "audio_duration": round(duration, 3),
              "speech_model_used": model, "words": engine_words,
              "text": " ".join(w["text"] for w in words_s)}
    (out_dir / f"{cid}.json").write_text(json.dumps(engine, indent=1, ensure_ascii=False),
                                         encoding="utf-8")
    print(f"{cid}: {len(words_s)} palabras -> {cid}.json + {cid}.canonical.json")


# ------------------------------------------------------------------ local

LOCAL_SNIPPET = r"""
import json, sys
from faster_whisper import WhisperModel
wav, model_size, device, compute = sys.argv[1:5]
model = WhisperModel(model_size, device=device, compute_type=compute)
segments, info = model.transcribe(wav, beam_size=5, word_timestamps=True,
                                  vad_filter=True,
                                  vad_parameters=dict(min_silence_duration_ms=500, speech_pad_ms=200))
words = []
for seg in segments:
    for w in (seg.words or []):
        item = {"text": w.word.strip(), "start": round(w.start, 3), "end": round(w.end, 3)}
        if w.probability is not None:
            item["confidence"] = round(w.probability, 4)
        words.append(item)
print(json.dumps({"language": info.language, "duration": info.duration, "words": words}))
"""


def run_local(cfg: dict, jobs, out_dir: Path) -> None:
    py = cfg.get("venv_python")
    if not py or not Path(py).exists():
        sys.exit("config.venv_python no apunta a un python con faster-whisper — re-corre tools/setup.py")
    model, device, compute = cfg["model"], cfg["device"], cfg["compute_type"]
    if model.endswith(".en") or model.startswith("distil"):
        sys.exit(f"modelo {model!r} es English-only — prohibido para contenido en español "
                 "(usa small/medium/large-v3 multilingües)")
    print(f"backend local: faster-whisper {model} ({device}/{compute}) — costo $0")
    for cid, wav in jobs:
        t0 = time.perf_counter()
        r = subprocess.run([py, "-c", LOCAL_SNIPPET, str(wav), model, device, compute],
                           capture_output=True, text=True)
        if r.returncode != 0:
            print(f"{cid}: ERROR — {r.stderr.strip().splitlines()[-1] if r.stderr.strip() else '?'}")
            continue
        data = json.loads(r.stdout.strip().splitlines()[-1])
        dur = data["duration"] or wav_duration(wav)
        print(f"{cid}: transcrito en {time.perf_counter() - t0:.1f}s "
              f"({dur / max(time.perf_counter() - t0, 0.01):.1f}x tiempo real)")
        write_outputs(out_dir, cid, data["words"], data["language"] or "es", dur,
                      "faster-whisper", model)


# ------------------------------------------------------------------ local: mlx-whisper (Apple Silicon)

# Detector de voz (Silero, el que trae faster-whisper, mismos parámetros que el motor
# faster-whisper). Por clip escribe el audio SOLO-VOZ concatenado + el mapa de tramos.
VAD_SNIPPET = r"""
import json, sys, wave
import numpy as np
from faster_whisper.audio import decode_audio
from faster_whisper.vad import VadOptions, get_speech_timestamps
SR = 16000
res = {}
for cid, wav, out_wav in json.load(open(sys.argv[1], encoding="utf-8")):
    a = decode_audio(wav, sampling_rate=SR)
    ts = get_speech_timestamps(a, VadOptions(min_silence_duration_ms=500, speech_pad_ms=200))
    parts, chunks, cum = [], [], 0
    for t in ts:
        parts.append(a[t["start"]:t["end"]])
        chunks.append({"cat_start": cum / SR, "src_start": t["start"] / SR,
                       "dur": (t["end"] - t["start"]) / SR})
        cum += t["end"] - t["start"]
    if parts:
        x = (np.clip(np.concatenate(parts), -1, 1) * 32767).astype(np.int16)
        with wave.open(out_wav, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(SR); w.writeframes(x.tobytes())
    res[cid] = {"chunks": chunks, "duration": len(a) / SR}
print(json.dumps(res))
"""

# Whisper en el chip del Mac. Carga el modelo UNA vez y emite una línea por trabajo
# (clips completos solo-voz + recortes de tramos cortos para los arranques en falso).
# condition_on_previous_text=False: no arrastra texto de una ventana a la siguiente
# (fuente típica de repeticiones y saltos de Whisper).
MLX_SNIPPET = r"""
import json, sys, time
import mlx_whisper
jobs_file, repo, language, normalizers = sys.argv[1:5]
sys.path.insert(0, normalizers)
from arranques import is_prefix
jobs = json.load(open(jobs_file, encoding="utf-8"))
base = dict(path_or_hf_repo=repo, language=language or None,
            condition_on_previous_text=False, verbose=None)


def raw_of(r):
    return {"language": r.get("language"),
            "segments": [{"words": s.get("words", [])} for s in r.get("segments", [])]}


for jid, wav in jobs["main"]:
    t0 = time.perf_counter()
    r = mlx_whisper.transcribe(wav, word_timestamps=True, **base)
    print("RESULT " + json.dumps({"id": jid, "elapsed": time.perf_counter() - t0, "raw": raw_of(r)},
                                 default=float), flush=True)

# Arranques en falso: el tramo corto y el inicio del siguiente, AISLADOS. Primera pasada
# solo texto y sin azar (temperature=0: rápida y repetible); los tiempos de palabra solo
# se piden si de verdad hay repetición.
quick = dict(base, word_timestamps=False, temperature=0.0)
for chk in jobs["checks"]:
    ta = mlx_whisper.transcribe(chk["a"], **quick)["text"].split()
    tb = mlx_whisper.transcribe(chk["b"], **quick)["text"].split() if ta else []
    match = is_prefix([{"text": t} for t in ta], [{"text": t} for t in tb])
    out = {"id": chk["id"], "a_text": ta, "match": match}
    if match:
        out["b_raw"] = raw_of(mlx_whisper.transcribe(chk["b"], word_timestamps=True,
                                                     **dict(base, temperature=0.0)))
    print("RESULT " + json.dumps(out, default=float), flush=True)
"""

# Alineación forzada (wav2vec2 en español, CTC) en el chip gráfico del Mac: recalcula
# start/end de cada palabra SIN tocar el texto. La matemática vive en
# tools/normalizers/ctc_align.py (testeada sin torch).
ALIGN_SNIPPET = r"""
import json, sys, wave
import numpy as np, torch
from transformers import Wav2Vec2ForCTC, Wav2Vec2Processor
sys.path.insert(0, sys.argv[1])
import ctc_align as ca
jobs_file, repo = sys.argv[2:4]
proc = Wav2Vec2Processor.from_pretrained(repo)
dev = "mps" if torch.backends.mps.is_available() else "cpu"
model = Wav2Vec2ForCTC.from_pretrained(repo).eval().to(dev)
vocab = proc.tokenizer.get_vocab(); blank = vocab["<pad>"]
for job in json.load(open(jobs_file, encoding="utf-8")):
    words, n_ok = job["words"], 0
    with wave.open(job["wav"], "rb") as w:
        sr, ch = w.getframerate(), w.getnchannels()
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if sr == 16000:
        for lo, hi, group in ca.windows(words, job["chunks"], len(x) / sr):
            tokens, owner = [], []
            for i in group:
                for t in ca.char_tokens(words[i]["text"], vocab):
                    tokens.append(t); owner.append(i)
            if not tokens:
                continue
            inp = proc(x[int(lo * sr):int(hi * sr)], sampling_rate=sr, return_tensors="pt").input_values
            with torch.inference_mode():
                logp = torch.log_softmax(model(inp.to(dev)).logits[0].float(), -1).cpu().numpy()
            if len(tokens) > logp.shape[0]:
                continue
            frames = ca.ctc_viterbi(logp, tokens, blank)
            n_ok += ca.apply_alignment(words, group, owner, frames, lo, (hi - lo) / logp.shape[0])
        ca.tidy(words)
    print("RESULT " + json.dumps({"id": job["id"], "words": words, "aligned": n_ok, "sr": sr}), flush=True)
"""


def _slice_wav(src: Path, dst: Path, a: float, b: float) -> None:
    with wave.open(str(src), "rb") as r:
        sr, params = r.getframerate(), r.getparams()
        r.setpos(min(int(a * sr), r.getnframes()))
        data = r.readframes(max(int((b - a) * sr), 0))
    with wave.open(str(dst), "wb") as w:
        w.setparams(params)
        w.writeframes(data)


def _run_streaming(cmd: list[str], env: dict, err_path: Path) -> tuple[dict, int, str]:
    """Corre un snippet que emite 'RESULT {json}' por línea. Devuelve (resultados por id,
    código de salida, stderr). stderr va a archivo: un PIPE lleno trabaría el proceso."""
    results = {}
    with open(err_path, "w+", encoding="utf-8") as err_log:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_log, text=True, env=env)
        for line in proc.stdout:
            if line.startswith("RESULT "):
                res = json.loads(line[7:])
                results[res["id"]] = res
        proc.wait()
        err_log.seek(0)
        return results, proc.returncode, err_log.read()


def _last_line(err: str) -> str:
    return err.strip().splitlines()[-1] if err.strip() else "?"


def run_local_mlx(cfg: dict, jobs, out_dir: Path) -> None:
    vpy, mpy = cfg.get("venv_python"), cfg.get("mlx_python")
    if not vpy or not Path(vpy).exists():
        sys.exit("config.venv_python no apunta a un python con faster-whisper (lo usa el detector "
                 "de voz) — re-corre tools/setup.py")
    if not mpy or not Path(mpy).exists():
        sys.exit("config.mlx_python no apunta a un python con mlx-whisper — instala "
                 "requirements-apple.txt y re-corre tools/setup.py")
    model = cfg.get("model") or "large-v3-turbo"
    repo = cfg.get("mlx_repo") or f"mlx-community/whisper-{model}"
    language = cfg.get("language", "es")
    align = bool(cfg.get("align")) and bool(cfg.get("align_repo"))
    print(f"backend local: mlx-whisper {model} (chip Apple)"
          f"{' + alineación de bordes' if align else ''} — costo $0")
    try:
        import numpy  # noqa: F401  (red de seguridad de silencios)
        guard = True
    except ImportError:
        guard = False
        print("  aviso: sin numpy en este python, se omite la red de seguridad de silencios "
              "(corre con ./venv/bin/python)")
    env = {**os.environ, "HF_HUB_OFFLINE": "1"}  # los modelos los descarga setup.py, con permiso

    with tempfile.TemporaryDirectory(prefix="vs-mlx-") as tmp:
        tmp = Path(tmp)
        # 1) detector de voz
        t0 = time.perf_counter()
        vad_jobs = [[cid, str(wav), str(tmp / f"{cid}.wav")] for cid, wav in jobs]
        (tmp / "vad.json").write_text(json.dumps(vad_jobs), encoding="utf-8")
        r = subprocess.run([vpy, "-c", VAD_SNIPPET, str(tmp / "vad.json")],
                           capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit(f"detector de voz: ERROR — {_last_line(r.stderr)}")
        vad = json.loads(r.stdout.strip().splitlines()[-1])
        print(f"detector de voz: {len(jobs)} clip(s) en {time.perf_counter() - t0:.1f}s")

        src = dict(jobs)
        empty = [cid for cid, _ in jobs if not vad[cid]["chunks"]]
        for cid in empty:  # sin voz: canónico vacío, sin pasar por Whisper
            write_outputs(out_dir, cid, [], language or "es", vad[cid]["duration"] or wav_duration(src[cid]),
                          "mlx-whisper", model)
        todo = [cid for cid, _ in jobs if cid not in empty]
        if not todo:
            return

        # 2) Whisper: clip completo (solo voz) + tramos cortos aislados (arranques en falso)
        scope = cfg.get("false_starts", "all")  # all | start | off
        mlx_jobs, checks = {"main": [], "checks": []}, {}
        for cid in todo:
            mlx_jobs["main"].append([cid, str(tmp / f"{cid}.wav")])
            checks[cid] = [] if scope == "off" else mlxnorm.short_chunk_checks(
                vad[cid]["chunks"], only_start=(scope == "start"))
            for c in checks[cid]:
                paths = {}
                for part in ("a", "b"):
                    paths[part] = str(tmp / f"{cid}__{c['i']}{part}.wav")
                    _slice_wav(src[cid], Path(paths[part]), *c[part])
                mlx_jobs["checks"].append({"id": f"{cid}\t{c['i']}", **paths})
        (tmp / "mlx.json").write_text(json.dumps(mlx_jobs), encoding="utf-8")
        n_checks = sum(len(v) for v in checks.values())
        t0 = time.perf_counter()
        res, code, err = _run_streaming(
            [mpy, "-c", MLX_SNIPPET, str(tmp / "mlx.json"), repo, language or "",
             str(Path(__file__).resolve().parent / "normalizers")], env, tmp / "mlx.err")
        done = [cid for cid in todo if cid in res]
        if code != 0 or len(done) < len(todo) or len(res) < len(todo) + n_checks:
            last = _last_line(err)
            if "offline" in err.lower() or "LocalEntryNotFound" in err:
                last = (f"el modelo {repo} no está descargado — corre: "
                        "python tools/setup.py --engine mlx-whisper")
            sys.exit(f"mlx-whisper: ERROR ({len(done)}/{len(todo)} clips listos) — {last}")
        print(f"mlx-whisper: {len(todo)} clip(s) + {n_checks} tramo(s) corto(s) revisados en "
              f"{time.perf_counter() - t0:.1f}s (incluye cargar el modelo una vez)")

        final = {}
        for cid in todo:
            chunks = vad[cid]["chunks"]
            mask = mlxnorm.voiced_mask(src[cid]) if guard else None
            words, dropped = mlxnorm.extract_words(res[cid]["raw"], chunks, mask)
            for d in dropped:
                print(f"  {cid}: se borró {d['text']!r} en {d['start']:.2f}s "
                      f"(sin voz y confianza {d.get('confidence')})")
            isolated = {}
            for c in checks[cid]:
                chk = res[f"{cid}\t{c['i']}"]
                if not chk["match"]:
                    continue
                (a0, a1), (b0, b1) = c["a"], c["b"]
                step = (a1 - a0) / max(len(chk["a_text"]), 1)  # el tramo corto vino solo como texto
                iso_a = [{"text": t, "start": round(a0 + k * step, 3), "end": round(a0 + (k + 1) * step, 3)}
                         for k, t in enumerate(chk["a_text"])]
                iso_b = mlxnorm.extract_words(chk["b_raw"], [{"cat_start": 0.0, "src_start": b0,
                                                              "dur": b1 - b0}])[0]
                isolated[c["i"]] = (iso_a, iso_b)
            words, inserted = mlxnorm.repair_false_starts(words, chunks, isolated)
            for t in inserted:
                print(f"  {cid}: arranque en falso recuperado — se insertó {t!r}")
            dur = vad[cid]["duration"] or wav_duration(src[cid])
            el = res[cid]["elapsed"]
            print(f"{cid}: transcrito en {el:.1f}s ({dur / max(el, 0.01):.1f}x tiempo real)")
            final[cid] = (words, dur, res[cid]["raw"].get("language"))

        # 3) alineación de bordes (proceso aparte: Whisper ya liberó la memoria)
        if align:
            apy = cfg.get("align_python") or mpy
            jobs_al = [{"id": cid, "wav": str(src[cid]), "chunks": vad[cid]["chunks"], "words": final[cid][0]}
                       for cid in todo]
            (tmp / "align.json").write_text(json.dumps(jobs_al, ensure_ascii=False), encoding="utf-8")
            t0 = time.perf_counter()
            al, code, err = _run_streaming(
                [apy, "-c", ALIGN_SNIPPET, str(Path(__file__).resolve().parent / "normalizers"),
                 str(tmp / "align.json"), cfg["align_repo"]], env, tmp / "align.err")
            n_words = 0
            for cid in todo:
                if cid in al and al[cid].get("sr") == 16000:
                    final[cid] = (al[cid]["words"], *final[cid][1:])
                    n_words += al[cid]["aligned"]
                elif cid in al:
                    print(f"  {cid}: alineación omitida (el WAV no es 16 kHz)")
            if code != 0 or len(al) < len(todo):
                print(f"  aviso: la alineación falló en {len(todo) - len(al)} clip(s) — se quedan los "
                      f"tiempos de Whisper ({_last_line(err)})")
            print(f"alineación: {n_words} palabras ajustadas en {time.perf_counter() - t0:.1f}s")

        for cid in todo:
            words, dur, lang = final[cid]
            write_outputs(out_dir, cid, words, language or lang or "es", dur, "mlx-whisper", model)


# ------------------------------------------------------------------ nube

def cost_preview(jobs, keyterms: bool) -> float:
    aai = PRICING["assemblyai"]
    rate = aai["models"]["universal-3-5-pro"]["usd_per_hour"]
    if keyterms:
        rate += aai["addons"]["keyterms_prompt"]["usd_per_hour"]
    total = 0.0
    print(f"Preview de costo (AssemblyAI Universal-3.5 Pro, ${rate:.2f} dólares por hora, "
          "facturación por segundo):")
    for cid, wav in jobs:
        d = wav_duration(wav)
        c = d / 3600 * rate
        total += c
        mins = f"{d / 60:.0f} min" if d >= 60 else f"{d:.0f} s"
        print(f"  {cid}: este archivo dura {mins} ≈ ${c:.2f}")
    print(f"  TOTAL estimado: ${total:.2f} dólares. "
          "(Free tier: verifica tu crédito en el dashboard de AssemblyAI.)")
    return total


def load_env_key(name: str) -> str:
    env = REPO / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line.startswith(name + "="):
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
                if v:
                    return v
    sys.exit(f"{name} no está en .env (copia .env.example)")


def run_cloud(cfg: dict, jobs, out_dir: Path, project: Path, assume_yes: bool) -> None:
    import requests
    keyterms = load_keyterms(project)
    cost_preview(jobs, bool(keyterms))
    if not assume_yes:
        try:
            ok = input("¿Enviar a AssemblyAI? (yes/no) [yes]: ").strip() or "yes"
        except EOFError:
            ok = "yes"
        if ok != "yes":
            sys.exit("cancelado — también existe la ruta local: python tools/setup.py")

    headers = {"authorization": load_env_key("ASSEMBLYAI_API_KEY")}
    print(f"keyterms: {len(keyterms)}" if keyterms
          else "keyterms: ninguno (work/keyterms.txt) — agrégalos para mejor precisión")
    pending = {}
    for cid, wav in jobs:
        with open(wav, "rb") as f:
            up = requests.post(f"{API_BASE}/upload", headers=headers, data=f, timeout=300)
        up.raise_for_status()
        payload = {"audio_url": up.json()["upload_url"], "speech_models": SPEECH_MODELS,
                   "language_detection": True, "punctuate": True, "format_text": True,
                   "disfluencies": True, "prompt": PROMPT}
        if keyterms:
            payload["keyterms_prompt"] = keyterms
        r = requests.post(f"{API_BASE}/transcript", headers=headers, json=payload, timeout=60)
        if r.status_code == 400:
            payload.pop("disfluencies")
            r = requests.post(f"{API_BASE}/transcript", headers=headers, json=payload, timeout=60)
        r.raise_for_status()
        pending[cid] = (r.json()["id"], wav)
        print(f"{cid}: enviado ({pending[cid][0]})")

    while pending:
        time.sleep(5)
        for cid, (tid, wav) in list(pending.items()):
            r = requests.get(f"{API_BASE}/transcript/{tid}", headers=headers, timeout=60)
            r.raise_for_status()
            data = r.json()
            if data["status"] == "completed":
                (out_dir / f"{cid}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
                words_s = []
                for w in data.get("words") or []:
                    item = {"text": w["text"], "start": round(w["start"] / 1000, 3),
                            "end": round(w["end"] / 1000, 3)}
                    if w.get("confidence") is not None:
                        item["confidence"] = round(w["confidence"], 4)
                    words_s.append(item)
                dur = data.get("audio_duration") or wav_duration(wav)
                lang = (data.get("language_code") or "es").split("_")[0]
                model = data.get("speech_model_used") or data.get("speech_model") or "universal-3-5-pro"
                canonical = build_canonical(cid, dur, lang, "assemblyai", model, words_s)
                validate_canonical(canonical)
                dump_json(canonical, out_dir / f"{cid}.canonical.json")
                print(f"{cid}: completado, {len(words_s)} palabras, modelo={model}")
                del pending[cid]
            elif data["status"] == "error":
                print(f"{cid}: ERROR {data.get('error')}")
                del pending[cid]


def write_avisos(project: Path, out_dir: Path, cids) -> None:
    """Aviso de repeticiones tras una pausa, para CUALQUIER backend (no modifica el
    transcript). Se acumula por clip en work/analysis/avisos-arranques.json."""
    import arranques
    path = project / "work" / "analysis" / "avisos-arranques.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data.setdefault("nota", "Candidatos a arranque en falso o toma repetida: la frase antes de una "
                            "pausa se repite al empezar la siguiente. Tiempos en segundos de la fuente.")
    data.setdefault("clips", {})
    total = 0
    for cid in cids:
        f = out_dir / f"{cid}.canonical.json"
        if not f.exists():
            continue
        av = arranques.detect(json.loads(f.read_text(encoding="utf-8"))["words"])
        data["clips"][cid] = av
        for a in av:
            total += 1
            print(f"  aviso {cid}: {a['repetido']!r} en {a['de']:.2f}s se repite en {a['retoma']:.2f}s"
                  f"{' (al inicio del clip)' if a['al_inicio'] else ''}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"arranques en falso / tomas repetidas: {total} aviso(s) -> "
          f"{path.relative_to(project) if path.is_relative_to(project) else path}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("project")
    ap.add_argument("--clips", nargs="*")
    ap.add_argument("--outdir", default="transcripts")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--yes", action="store_true", help="no pedir confirmación de costo (nube)")
    args = ap.parse_args()

    cfg = load_config()
    project = (REPO / args.project) if not Path(args.project).is_absolute() else Path(args.project)
    if not (project / "work" / "audio").exists():
        sys.exit(f"no existe {project}/work/audio — corre tools/project.py new y extrae los WAV")

    jobs, out_dir = collect_jobs(project, args.clips, args.outdir, args.force)
    if not jobs:
        # distinguir "faltan los WAV" de "ya esta todo transcrito" (el mensaje
        # ambiguo costo un primer intento fallido en /empezar — docs/BROLL-RUTAS.md)
        if not any((project / "work" / "audio").glob("*.wav")):
            sys.exit(f"no hay WAVs en {project}/work/audio — extrae el audio primero:\n"
                     f"  ffmpeg -i {project}/<clip>.MP4 -vn -ac 1 -ar 16000 "
                     f"{project}/work/audio/<id>.wav")
        print("nada que transcribir: todos los clips ya tienen transcript "
              "(usa --force para rehacer)")
        return
    if cfg["asr"] == "local" and cfg.get("engine", "faster-whisper") == "mlx-whisper":
        run_local_mlx(cfg, jobs, out_dir)
    elif cfg["asr"] == "local":
        run_local(cfg, jobs, out_dir)
    else:
        run_cloud(cfg, jobs, out_dir, project, args.yes)
    write_avisos(project, out_dir, [cid for cid, _ in jobs])
    print("listo — el canónico es el contrato de ambas ramas (docs/SCHEMA.md)")


if __name__ == "__main__":
    main()

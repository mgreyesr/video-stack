"""Tests de los normalizadores contra fixtures reales pequeñas.

Correr desde la raíz del repo:  python -m pytest tests/ -q
Todos los canónicos producidos se validan contra schema/transcript.schema.json.
"""

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "tools" / "normalizers"))

import assemblyai_to_canonical as aai
import canonical_to_s1_dual as dual
import fasterwhisper_to_canonical as fw
import mlxwhisper_to_canonical as mlx
from common import validate_canonical, SCHEMA_VERSION, SUPPORTED_VERSIONS

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def aai_doc():
    import json
    raw = json.loads((FIXTURES / "assemblyai_sample.json").read_text(encoding="utf-8"))
    return aai.convert(raw, source_id="0233", source_path="DJI_0233.MP4")


@pytest.fixture
def mlx_sample():
    import json
    return json.loads((FIXTURES / "mlxwhisper_sample.json").read_text(encoding="utf-8"))


@pytest.fixture
def mlx_doc(mlx_sample):
    return mlx.convert(mlx_sample["raw"], source_id="clip01", duration=7.0,
                       model="large-v3-turbo", chunks=mlx_sample["chunks"])


@pytest.fixture
def fw_doc():
    import json
    raw = json.loads((FIXTURES / "fasterwhisper_sample.json").read_text(encoding="utf-8"))
    return fw.convert(raw, source_id="raw", source_path="input.mp4")


class TestAssemblyAIToCanonical:
    def test_valida_contra_schema(self, aai_doc):
        validate_canonical(aai_doc)

    def test_ms_a_segundos_float(self, aai_doc):
        # 120 ms -> 0.12 s; 5480 ms -> 5.48 s
        assert aai_doc["words"][0]["start"] == 0.12
        assert aai_doc["words"][-1]["end"] == 5.48

    def test_metadatos(self, aai_doc):
        assert aai_doc["schema_version"] == SCHEMA_VERSION
        assert aai_doc["asr"]["backend"] == "assemblyai"
        assert aai_doc["asr"]["model"] == "universal-3-5-pro"
        assert aai_doc["language"] == "es"
        assert aai_doc["source"] == {"id": "0233", "duration": 6.0, "path": "DJI_0233.MP4"}

    def test_confidence_preservada(self, aai_doc):
        assert aai_doc["words"][0]["confidence"] == 0.99

    def test_segmentos_por_puntuacion_y_gap(self, aai_doc):
        # "…deploy." (puntuación) | "…parece," + gap 0.92s | "en serio."
        assert [(s["first_word"], s["last_word"]) for s in aai_doc["segments"]] == \
            [(0, 5), (6, 12), (13, 14)]
        assert aai_doc["segments"][2]["text"] == "en serio."


class TestFasterWhisperToCanonical:
    def test_valida_contra_schema(self, fw_doc):
        validate_canonical(fw_doc)

    def test_palabras_aplanadas_en_orden(self, fw_doc):
        assert len(fw_doc["words"]) == 14
        starts = [w["start"] for w in fw_doc["words"]]
        assert starts == sorted(starts)
        assert fw_doc["words"][1]["text"] == "hook"  # sin espacio inicial

    def test_metadatos(self, fw_doc):
        assert fw_doc["asr"] == {"backend": "faster-whisper", "model": "medium"}
        assert fw_doc["source"]["duration"] == 7.2

    def test_segmentos(self, fw_doc):
        # "…gap." cierra por puntuación (y hay gap ~1s); "…final." cierra al final
        assert [(s["first_word"], s["last_word"]) for s in fw_doc["segments"]] == \
            [(0, 7), (8, 13)]


def _mask(voiced_ranges, total=7.0):
    """Máscara sintética de volumen: True (voz) dentro de los rangos dados."""
    n = int(total / mlx.HOP_S)
    return [any(a <= i * mlx.HOP_S < b for a, b in voiced_ranges) for i in range(n)]


class TestMlxWhisperToCanonical:
    def test_valida_contra_schema(self, mlx_doc):
        validate_canonical(mlx_doc)

    def test_metadatos(self, mlx_doc):
        assert mlx_doc["schema_version"] == SCHEMA_VERSION == "1.1"
        assert mlx_doc["asr"] == {"backend": "mlx-whisper", "model": "large-v3-turbo"}
        assert mlx_doc["language"] == "es"
        assert mlx_doc["source"] == {"id": "clip01", "duration": 7.0}

    def test_tiempos_vuelven_a_la_fuente(self, mlx_doc):
        w = {x["text"]: x for x in mlx_doc["words"]}
        assert (w["Hola"]["start"], w["Hola"]["end"]) == (0.5, 0.8)      # tramo 1: +0.4 s
        assert (w["motor"]["start"], w["motor"]["end"]) == (4.4, 4.9)    # tramo 2: +1.5 s

    def test_ninguna_palabra_cruza_el_silencio_quitado(self, mlx_doc):
        # 2.9-4.0 s es silencio en la fuente: nada puede tocarlo
        for x in mlx_doc["words"]:
            assert x["end"] <= 2.9 or x["start"] >= 4.0, x
        w = {x["text"]: x for x in mlx_doc["words"]}
        # "probar" pasa más tiempo en el tramo 1 -> se recorta al final del tramo 1
        assert (w["probar"]["start"], w["probar"]["end"]) == (2.35, 2.9)
        # "el" pasa más tiempo en el tramo 2 -> empieza al inicio del tramo 2
        assert (w["el"]["start"], w["el"]["end"]) == (4.0, 4.4)

    def test_sin_tramos_los_tiempos_no_cambian(self, mlx_sample):
        doc = mlx.convert(mlx_sample["raw"], source_id="x", duration=7.0)
        assert doc["words"][0]["start"] == 0.1
        assert "model" not in doc["asr"]

    def test_texto_y_confianza(self, mlx_doc):
        assert mlx_doc["words"][0] == {"text": "Hola", "start": 0.5, "end": 0.8, "confidence": 0.97}
        starts = [x["start"] for x in mlx_doc["words"]]
        assert starts == sorted(starts)

    def test_red_borra_solo_con_doble_prueba(self, mlx_sample):
        # "Gracias." (6.1-6.4 s en la fuente) cae en silencio Y tiene confianza 0.31 -> se borra
        mask = _mask([(0.4, 2.9), (4.0, 6.0)])
        words, dropped = mlx.extract_words(mlx_sample["raw"], mlx_sample["chunks"], mask)
        assert [d["text"] for d in dropped] == ["Gracias."]
        assert "Gracias." not in [x["text"] for x in words]

    def test_red_conserva_palabra_segura_aunque_haya_poco_volumen(self, mlx_sample):
        # todo en "silencio" (habla muy suave): solo cae la de baja confianza
        words, dropped = mlx.extract_words(mlx_sample["raw"], mlx_sample["chunks"], _mask([]))
        assert [d["text"] for d in dropped] == ["Gracias."]
        assert len(words) == 10

    def test_mascara_de_volumen_desde_wav(self, tmp_path):
        import math, struct, wave
        sr, path = 16000, tmp_path / "tono.wav"
        # 0-1 s tono, 1-2 s silencio, 2-3 s tono
        frames = [int(12000 * math.sin(2 * math.pi * 220 * i / sr)) if (i < sr or i >= 2 * sr) else 0
                  for i in range(3 * sr)]
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr)
            w.writeframes(struct.pack(f"<{len(frames)}h", *frames))
        m = mlx.voiced_mask(path)
        assert m[50] and m[250] and not m[150]

    def test_dual_desde_mlx(self, mlx_doc):
        # la rama shorts no sabe de qué backend vino
        out = dual.convert(mlx_doc)
        assert out["captions"][0] == {"text": "Hola", "startMs": 500, "endMs": 800}


class TestVersiones:
    def test_acepta_1_0_y_1_1(self, fw_doc):
        from common import require_version
        for v in ("1.0", "1.1"):
            fw_doc["schema_version"] = v
            require_version(fw_doc)
            validate_canonical(fw_doc)
        assert SUPPORTED_VERSIONS == ("1.0", "1.1")


class TestCanonicalToS1Dual:
    def test_roundtrip_estructura(self, fw_doc):
        out = dual.convert(fw_doc)
        assert set(out) == {"language", "duration", "word_count", "model", "segments", "captions"}
        assert out["word_count"] == 14
        assert len(out["captions"]) == 14

    def test_segmentos_estilo_whisperx(self, fw_doc):
        seg = dual.convert(fw_doc)["segments"][0]
        assert seg["start"] == 0.1 and seg["end"] == 2.94
        assert seg["words"][0] == {"word": "Este", "start": 0.1, "end": 0.38}

    def test_captions_remotion_ms_y_espacios(self, fw_doc):
        caps = dual.convert(fw_doc)["captions"]
        assert caps[0] == {"text": "Este", "startMs": 100, "endMs": 380}
        # palabra no inicial de segmento lleva espacio antepuesto (convención S1)
        assert caps[1]["text"] == " hook"
        # primera palabra del segundo segmento, sin espacio
        assert caps[8]["text"] == "Y"

    def test_rechaza_version_desconocida(self, fw_doc):
        fw_doc["schema_version"] = "9.9"
        from common import require_version
        with pytest.raises(SystemExit):
            require_version(fw_doc)

    def test_desde_assemblyai_tambien(self, aai_doc):
        # el dual no debe saber de qué backend vino
        out = dual.convert(aai_doc)
        assert out["captions"][0]["startMs"] == 120
        assert out["segments"][0]["text"].startswith("Hoy vamos")


# ---------------------------------------------------------------- fase 4: arranques y alineación

import arranques  # noqa: E402
import ctc_align  # noqa: E402


def _w(text, a, b):
    return {"text": text, "start": a, "end": b}


class TestAvisoArranques:
    def test_arranque_en_falso_al_inicio(self):
        words = [_w("Yo", 0.89, 1.0), _w("pienso", 1.03, 1.34),
                 _w("Yo", 2.38, 2.48), _w("pienso", 2.5, 2.8), _w("que", 2.81, 2.92), _w("la", 2.93, 3.06)]
        av = arranques.detect(words)
        assert av == [{"repetido": "Yo pienso", "de": 0.89, "a": 1.34, "retoma": 2.38, "al_inicio": True}]

    def test_toma_repetida_a_mitad_tolera_variantes(self):
        words = [_w("cambia", 9.1, 9.7), _w("la", 9.7, 9.8), _w("pregunta.", 9.8, 10.2),
                 _w("Según", 10.8, 11.2), _w("Sartre,", 11.2, 11.7),
                 _w("según", 23.8, 24.2), _w("Sátre", 24.2, 24.9), _w("estamos", 24.9, 25.4)]
        av = arranques.detect(words)
        assert [(a["repetido"], a["al_inicio"]) for a in av] == [("Según Sartre,", False)]

    def test_sin_falsas_alarmas(self):
        words = [_w("Hola", 0.5, 0.8), _w("a", 0.8, 0.9), _w("todos.", 0.9, 1.4),
                 _w("Hoy", 2.0, 2.3), _w("vamos", 2.3, 2.6), _w("a", 2.6, 2.7), _w("probar", 2.7, 3.2)]
        assert arranques.detect(words) == []

    def test_pausa_corta_no_cuenta(self):
        words = [_w("yo", 0.5, 0.7), _w("yo", 0.8, 1.0), _w("pienso", 1.0, 1.4)]
        assert arranques.detect(words) == []


class TestReparacionTramosCortos:
    CHUNKS = [{"cat_start": 0.0, "src_start": 0.7, "dur": 0.94},
              {"cat_start": 0.94, "src_start": 2.17, "dur": 7.31}]
    MAIN = [_w("Yo", 0.696, 1.016), _w("pienso", 1.016, 1.336),
            _w("que", 2.168, 2.924), _w("la", 2.924, 3.064)]
    ISO = {0: ([_w("Yo", 0.89, 1.0), _w("pienso...", 1.0, 1.34)],
               [_w("Yo", 2.168, 2.488), _w("pienso", 2.488, 2.808), _w("que", 2.808, 2.95)])}

    def test_candidatos(self):
        checks = mlx.short_chunk_checks(self.CHUNKS)
        assert checks == [{"i": 0, "a": (0.7, 1.64), "b": (2.17, 2.17 + 0.94 + 1.5)}]

    def test_candidatos_solo_al_inicio(self):
        chunks = self.CHUNKS + [{"cat_start": 8.25, "src_start": 10.0, "dur": 1.0},
                                {"cat_start": 9.25, "src_start": 12.0, "dur": 3.0}]
        assert [c["i"] for c in mlx.short_chunk_checks(chunks)] == [0, 2]
        assert [c["i"] for c in mlx.short_chunk_checks(chunks, only_start=True)] == [0]

    def test_inserta_la_toma_fundida(self):
        words, ins = mlx.repair_false_starts([dict(w) for w in self.MAIN], self.CHUNKS, self.ISO)
        assert ins == ["Yo pienso"]
        assert [(w["text"], w["start"]) for w in words] == [
            ("Yo", 0.696), ("pienso", 1.016), ("Yo", 2.168), ("pienso", 2.488), ("que", 2.808), ("la", 2.924)]

    def test_no_toca_si_ya_estan_las_dos_tomas(self):
        main = self.MAIN[:2] + [_w("yo", 2.17, 2.4), _w("pienso", 2.4, 2.8), _w("que", 2.8, 2.9)]
        words, ins = mlx.repair_false_starts([dict(w) for w in main], self.CHUNKS, self.ISO)
        assert ins == [] and words == main

    def test_no_toca_si_no_es_repeticion(self):
        iso = {0: ([_w("Entonces", 0.8, 1.4)], [_w("si", 2.2, 2.4), _w("ya", 2.4, 2.6)])}
        words, ins = mlx.repair_false_starts([dict(w) for w in self.MAIN], self.CHUNKS, iso)
        assert ins == [] and words == self.MAIN


class TestCtcAlign:
    def _logp(self, labels, C=4):
        import numpy as np
        lp = np.full((len(labels), C), -10.0)
        for t, c in enumerate(labels):
            lp[t, c] = -0.01
        return lp

    def test_viterbi_ubica_cada_letra(self):
        lp = self._logp([0, 0, 0, 1, 1, 0, 2, 2, 0, 0])
        assert ctc_align.ctc_viterbi(lp, [1, 2], blank=0).tolist() == [-1, -1, -1, 0, 0, -1, 1, 1, -1, -1]

    def test_viterbi_letra_doble_necesita_blank(self):
        lp = self._logp([1, 1, 0, 1, 0])
        assert ctc_align.ctc_viterbi(lp, [1, 1], blank=0).tolist() == [0, 0, -1, 1, -1]

    def test_letras_validas(self):
        vocab = {c: i for i, c in enumerate(["<pad>", "|", "a", "s", "á", "o", "l"])}
        assert ctc_align.char_tokens("Sólo,", vocab) == [3, 6, 5]       # s, l, o (ó no está: se omite)
        assert ctc_align.char_tokens("2022", vocab) == []              # números: no alineables

    def test_ventanas_respetan_tramos_y_largo(self):
        words = [_w(f"p{i}", i * 1.0, i * 1.0 + 0.5) for i in range(30)]
        chunks = [{"cat_start": 0, "src_start": 0.0, "dur": 25.6},
                  {"cat_start": 25.6, "src_start": 26.0, "dur": 4.0}]
        ws = ctc_align.windows(words, chunks, total=31.0)
        groups = [g for _, _, g in ws]
        assert groups[0][0] == 0 and words[groups[0][-1]]["end"] - words[0]["start"] <= ctc_align.WINDOW_MAX_S
        assert all(i >= 26 for i in groups[-1]) and sorted(sum(groups, [])) == list(range(30))

    def test_aplicar_y_ordenar(self):
        import numpy as np
        words = [_w("hola", 0.0, 1.0), _w("2022", 1.0, 1.2), _w("mundo", 1.2, 2.0)]
        # letras 0-3 = 'hola' (cuadros 1-3), letras 4-8 = 'mundo' (cuadros 6-8); '2022' no tiene letras
        frames = np.array([-1, 0, 1, 3, -1, -1, 4, 6, 8, -1])
        n = ctc_align.apply_alignment(words, [0, 1, 2], [0, 0, 0, 0, 2, 2, 2, 2, 2], frames, 0.5, 0.02)
        ctc_align.tidy(words)
        assert n == 2
        assert (words[0]["start"], words[0]["end"]) == (0.52, 0.58)
        assert (words[2]["start"], words[2]["end"]) == (0.62, 0.68)
        assert words[0]["end"] <= words[1]["start"] <= words[1]["end"] <= words[2]["start"]

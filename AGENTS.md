# AGENTS.md — video-stack (para Codex y otros agentes que no son Claude Code)

Este repo está hecho para Claude Code. Este archivo te da a ti (Codex u otro agente)
las mismas reglas, para que puedas **relevar a Claude** cuando al usuario se le acabe
la sesión y seguir un video donde quedó. Responde siempre en **español**, claro y sin
tecnicismos innecesarios: el usuario es creador de contenido, no programador.

## 1. Las reglas son las de `CLAUDE.md`

**Lee `CLAUDE.md` completo antes de hacer nada.** Sus "Reglas duras del repo" valen
igual para ti, sin excepción (correr todo desde la raíz, transcribir UNA vez por
proyecto, precios SOLO de `tools/pricing.json`, loudness una sola pasada, QA no
opcional, etc.). Si algo de aquí contradice a `CLAUDE.md`, gana `CLAUDE.md`.
Antes de tocar cualquier cosa que consuma transcripts, lee `docs/SCHEMA.md`.

## 2. Los "comandos" son archivos de instrucciones

Lo que el usuario llama `/empezar`, `/clean-cut`, `/subtitulos`, etc. son **skills**:
instrucciones en `.claude/skills/<nombre>/SKILL.md`. Tú no las cargas solo, así que:

- Cuando el usuario nombre un comando (con o sin `/`, p. ej. "empezar", "corre
  clean-cut", "haz los subtítulos"), **lee ese `SKILL.md` completo y síguelo paso
  a paso**, con sus gates de aprobación. No improvises un flujo propio.
- Si el `SKILL.md` remite a otros archivos (`references/…`, otra skill, `docs/…`),
  léelos también cuando el paso lo pida.
- La tabla "El usuario pide… → Skill" de `CLAUDE.md` te dice qué skill toca; la
  carpeta tiene el mismo nombre que el comando (`/packaging` → `.claude/skills/packaging/`).
- `empezar` solo se activa si el usuario lo pide por su nombre, nunca por
  frases como "tengo un video".

Las skills mencionan herramientas propias de Claude Code; tradúcelas así:

| En el SKILL.md dice… | Tú haces… |
|---|---|
| AskUserQuestion / "pregunta con opciones" | Pregunta en el chat con opciones numeradas y **espera** la respuesta |
| enviar/entregar un archivo o imagen al usuario | Dale la ruta completa del archivo para que lo abra |
| MCP de Blotato (`/publicar`, imágenes de `/broll-ai`) | Solo si el usuario lo configuró en Codex; si no, dilo y ofrece la ruta sin Blotato |
| `python …` | Usa el Python del venv: `./venv/bin/python` (macOS/Linux) o `venv/Scripts/python` (Windows) |

## 3. Relevo: retomar un video a medias

El avance NO vive en la memoria de ningún agente: vive en archivos dentro de
`videos/video-N/`. Al entrar a retomar:

1. Si hay varios proyectos en `videos/`, pregunta con cuál trabaja.
2. Lee `videos/video-N/work/NOTAS-RELEVO.md` si existe (la nota del agente anterior).
3. Detecta el paso por los archivos — lo primero que falte es donde está:

| Si… | Está en… | Sigue con |
|---|---|---|
| No hay `.video-stack/config.json` | Sin instalar | skill `instalar` |
| Proyecto sin `work/transcripts/*.canonical.json` | Paso 1 | `./venv/bin/python tools/transcribe.py videos/video-N` (NO re-transcribir si ya existe) |
| Sin `work/analysis/cuts.json` | Paso 2 | skill `clean-cut` |
| Con cuts pero sin `output/preview-*.mp4` | Paso 2 (render) | skill `clean-cut`, desde el render |
| Con preview/master | Pasos 3-5 | `clean-audio` (si hay ruido) → `broll-ai` (opcional) → `subtitulos` |
| `work/broll/broll-plan.json` con momentos sin terminar | Paso 4 | skill `broll-ai`: el campo `status` de cada momento dice en qué gate quedó; `mode`/`tools` dicen qué eligió el usuario (no se lo vuelvas a preguntar) |
| Master listo | Publicar | skill `publicar`; clips verticales: skill `shorts` |

4. Dile al usuario en una frase dónde quedó y qué sigue, y **pide su OK antes de
   continuar**. Si un paso quedó cortado a la mitad (un archivo incompleto o sin
   aprobar), rehaz ese paso desde el último archivo aprobado; no adivines lo que el
   agente anterior iba a hacer.

**Al pausar o terminar tu turno de trabajo**, deja (o actualiza) la nota
`videos/video-N/work/NOTAS-RELEVO.md` en 5-10 líneas: paso actual, qué aprobó el
usuario, qué quedó pendiente y cualquier decisión editorial que el siguiente agente
deba respetar. No borres las notas anteriores; agrega arriba con la fecha.

## 4. Reglas de convivencia con Claude

- **Nunca trabajes a la vez que Claude** sobre el mismo proyecto: si el usuario dice
  que Claude sigue activo en ese video, no edites sus archivos.
- La política de corte y la rúbrica son la voz editorial del usuario:
  `.claude/skills/clean-cut/SKILL.md` y `references/scoring-rubric.md`. Síguelas al
  pie de la letra; no las edites salvo que el usuario lo pida.
- Los gates de aprobación (costo antes de generar, corte antes de renderizar, frame
  de muestra antes de quemar subtítulos, confirmación antes de publicar) son
  obligatorios. Nada que cueste dinero o publique sin el OK explícito del usuario.
- **API keys: nunca las pidas en el chat.** Van en `.env`, que el usuario edita;
  tú solo verificas que la variable exista, sin imprimir su valor. `.env` nunca se
  comitea.
- El chat embebido del editor de cortes (`tools/editor`) usa la sesión de Claude;
  si no responde, el editor visual sigue funcionando sin él — no intentes cambiarlo.
- No hagas commits, push ni `/actualizar` salvo que el usuario lo pida.

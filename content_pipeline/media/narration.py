"""Convierte el contenido de una lección (Markdown) en un guion para locución.

El `contenido` está pensado para leerse (encabezados, viñetas, tablas). Para
escuchar suena mal leído literal. Aquí Claude lo reescribe como prosa hablada
natural en español; sin API key, hay un fallback que solo limpia el Markdown.

El guion se audita contra la lección (`audit_script`): cifras nuevas, truncado y
largo relativo. Es REPORTE (como `faithfulness`): no bloquea, sirve para revisar
los guiones antes de pagar el TTS.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from content_pipeline.llm.client import LLMClient, draft_model
from content_pipeline.processors.figure_markers import strip_markers
from content_pipeline.processors.faithfulness import (
    _ANY_NUM_RE,
    _num_core,
    _source_number_cores,
)

NARRATION_SYSTEM = """\
Eres un locutor y guionista de audiocursos en español (Chile). Recibes el
contenido de una lección en Markdown y lo reescribes como GUION para locución.

Reglas:
- Texto corrido, natural y claro para ESCUCHAR (no para leer).
- {tratamiento}
- Sin encabezados de Markdown, sin viñetas, sin asteriscos, sin decir "título" ni "sección".
- Expande abreviaturas y símbolos a su forma hablada: "km/h" → "kilómetros por hora",
  "%" → "por ciento", "art." → "artículo", "N°" → "número".
- Mantén las cifras en DÍGITOS tal como aparecen (ej. "60 kilómetros por hora",
  "Ley 18.290", "1.600 fallecidos"; nunca "1 mil 600"); la voz sintética las lee correctamente.
- Cubre TODO el contenido de la lección, sin resumir ni omitir ideas.
- NO agregues información nueva ni inventes datos: solo reformula lo que ya está.
- Devuelve ÚNICAMENTE el guion, sin comentarios ni marcas.

Tono:
- Eres un instructor de conducción chileno: cercano, sereno y claro. Ni publicitario,
  ni dramático, ni infantil; sin exclamaciones de entusiasmo.
- Frases de largo medio (idealmente menos de 30 palabras), una idea por frase.
- Sin muletillas ni fórmulas repetidas («¡Muy bien!», «Como ya sabes», «Recuerda que» en cada párrafo).
- No remitas a lo visual: nada de «como ves en la imagen», «en la tabla siguiente», «observa el
  modelo» o «gira el modelo»; si el texto lo hace, di la información sin la referencia.
- Las tablas se leen como frases completas, fila por fila.
- Los recuadros se introducen con su rótulo dicho de forma natural («Importante:», «Dato:»,
  «Atención:», «Consejo:», «Norma:») y luego su contenido.
"""

# Trato al estudiante: el de la lección. Los cursos profesionales (A2-A5) tratan de
# «usted»; el resto, de «tú». Entra a ``audio_meta.tratamiento``: cambiarlo rehace el guion.
TRATAMIENTOS = {
    "tu": "Dirígete al estudiante en segunda persona (tú), con el «tú» de Chile: "
          "«tienes», «debes», nunca voseo («tenés», «debés»).",
    "usted": "Trata al estudiante de «usted», como la lección («usted debe», «su vehículo», "
             "«recuerde»); nunca «tú» ni voseo.",
}
TRATAMIENTO_DEFAULT = "tu"


def normalizar_tratamiento(valor: str | None) -> str:
    v = (valor or "").strip().lower().replace("ú", "u")
    if not v:
        return TRATAMIENTO_DEFAULT
    if v not in TRATAMIENTOS:
        raise ValueError(f"Tratamiento desconocido: «{valor}» (tu | usted).")
    return v


def narration_system(tratamiento: str | None = None) -> str:
    return NARRATION_SYSTEM.replace("{tratamiento}", TRATAMIENTOS[normalizar_tratamiento(tratamiento)])


NARRATION_USER = """\
Lección: {nombre}

Contenido (Markdown):
---
{contenido}
---
Devuelve el guion locutado.
"""

# Lecciones largas se locutan por tramos (secciones "## " agrupadas): una sola
# llamada truncaba las lecciones de ~20k caracteres.
NARRATION_CONTINUACION = """\
Este contenido es la CONTINUACIÓN (parte {parte} de {total}) de una lección cuyo guion
ya comenzó: no saludes, no presentes la lección ni la resumas desde el inicio;
continúa con naturalidad desde este tramo.
"""
TRAMO_MAX_CHARS = 7000

# Versión del prompt del guion: subirla invalida la caché de guiones por sección y deja
# obsoletos los guiones generados con una versión anterior (``audio_meta.version_prompt``).
# v2 (2026-12-14): bloque de tono + guion por secciones.
VERSION_PROMPT = 2

# Guion por SECCIONES (``##``/``###``) con caché compartida entre cursos: A2-A5 repiten casi
# todas sus secciones, así que una sección igual se redacta y se sintetiza una sola vez.
SECCION_MIN_CHARS = 400
NARRATION_SECCION_USER = """\
Lección: {nombre}
{posicion}

Contenido de esta sección (Markdown):
---
{contenido}
---
Devuelve el guion locutado de esta sección.
"""
POSICION_PRIMERA = ("Es la PRIMERA sección de la lección: puedes abrir presentando el tema en una "
                    "frase breve, sin saludos largos.")
POSICION_SIGUIENTE = ("Es una sección intermedia de una lección cuyo guion ya comenzó: no saludes, no "
                      "presentes la lección ni la resumas; empieza directo con el contenido.")

# Tokens de salida: una lección ronda 7-8k chars (~2.5k tokens). Si se trunca,
# se reintenta una vez con el tope mayor.
MAX_TOKENS = 4000
MAX_TOKENS_RETRY = 8000

# Guion mucho más corto que la lección ⇒ probable omisión de contenido.
RATIO_MIN = 0.5


@dataclass
class NarrationResult:
    script: str
    truncado: bool = False


def strip_markdown(text: str) -> str:
    """Fallback sin IA: quita la sintaxis Markdown para que se pueda locutar."""
    text = strip_markers(text)                              # {{figura:…}} no se locuta
    text = re.sub(r"`{1,3}[^`]*`{1,3}", "", text)          # code spans/blocks
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.MULTILINE)  # headings
    text = re.sub(r"^\s{0,3}[-*+]\s+", "", text, flags=re.MULTILINE)   # bullets
    text = re.sub(r"[*_]{1,3}([^*_]+)[*_]{1,3}", r"\1", text)          # bold/italic
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)               # links → texto
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def split_sections(contenido: str, max_chars: int = TRAMO_MAX_CHARS) -> list[str]:
    """Agrupa las secciones ``## `` del Markdown en tramos de hasta ``max_chars``.

    Una sección que sola excede el tope queda como su propio tramo (se parte por
    párrafos si hace falta). Texto corto → un solo tramo.
    """
    contenido = (contenido or "").strip()
    if len(contenido) <= max_chars:
        return [contenido] if contenido else []
    partes = re.split(r"(?m)^(?=##\s)", contenido)
    piezas: list[str] = []
    for parte in partes:
        if len(parte) <= max_chars:
            piezas.append(parte)
            continue
        actual = ""
        for parrafo in re.split(r"\n{2,}", parte):
            if actual and len(actual) + len(parrafo) + 2 > max_chars:
                piezas.append(actual)
                actual = parrafo
            else:
                actual = f"{actual}\n\n{parrafo}" if actual else parrafo
        if actual:
            piezas.append(actual)
    tramos: list[str] = []
    for pieza in piezas:
        pieza = pieza.strip()
        if not pieza:
            continue
        if tramos and len(tramos[-1]) + len(pieza) + 2 <= max_chars:
            tramos[-1] = f"{tramos[-1]}\n\n{pieza}"
        else:
            tramos.append(pieza)
    return tramos


def secciones_locutables(contenido: str, max_chars: int = TRAMO_MAX_CHARS) -> list[str]:
    """Texto de la lección (sin marcadores ni sintaxis de componentes) partido en secciones.

    Corta en los encabezados ``#``/``##``/``###``; une hacia adelante las secciones de menos
    de ``SECCION_MIN_CHARS`` (un título suelto va con su contenido) y parte por párrafos las
    que exceden ``max_chars``. Determinista: el mismo texto da las mismas secciones, base
    de la caché por sección.
    """
    texto = strip_markers(contenido if isinstance(contenido, str) else "").strip()
    if not texto:
        return []
    partes = [p.strip() for p in re.split(r"(?m)^(?=#{1,3}\s)", texto) if p.strip()]
    unidas: list[str] = []
    pendiente = ""
    for parte in partes:
        actual = f"{pendiente}\n\n{parte}" if pendiente else parte
        if len(strip_markdown(actual)) < SECCION_MIN_CHARS:
            pendiente = actual
            continue
        unidas.append(actual)
        pendiente = ""
    if pendiente:
        if unidas:
            unidas[-1] = f"{unidas[-1]}\n\n{pendiente}"
        else:
            unidas.append(pendiente)
    secciones: list[str] = []
    for sec in unidas:
        if len(sec) <= max_chars:
            secciones.append(sec)
            continue
        actual = ""
        for parrafo in re.split(r"\n{2,}", sec):
            if actual and len(actual) + len(parrafo) + 2 > max_chars:
                secciones.append(actual)
                actual = parrafo
            else:
                actual = f"{actual}\n\n{parrafo}" if actual else parrafo
        if actual:
            secciones.append(actual)
    return secciones


def clave_seccion(texto: str, *, nombre: str, primera: bool, tratamiento: str | None) -> str:
    """Clave de caché de una sección: texto + lección + posición + trato + versión del prompt."""
    base = "|".join([str(VERSION_PROMPT), normalizar_tratamiento(tratamiento), nombre.strip(),
                     "1" if primera else "n", texto.strip()])
    return hashlib.sha1(base.encode("utf-8")).hexdigest()[:20]


class GuionCache:
    """Caché JSON de guiones por sección (``{clave: {guion, truncado, modelo}}``).

    Se comparte entre cursos (A2-A5); se guarda tras cada sección nueva.
    """

    def __init__(self, path=None):
        from pathlib import Path
        import json

        self.path = Path(path) if path else None
        self.datos: dict = {}
        if self.path and self.path.exists():
            self.datos = json.loads(self.path.read_text(encoding="utf-8") or "{}")

    def get(self, clave: str) -> dict | None:
        return self.datos.get(clave)

    def put(self, clave: str, valor: dict) -> None:
        import json

        self.datos[clave] = valor
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.datos, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(self.path)


@dataclass
class SeccionesResult:
    script: str
    secciones: list
    truncado: bool = False
    nuevas: int = 0          # secciones redactadas en esta llamada (el resto vino de la caché)


def build_narration_sections(
    contenido: str,
    *,
    nombre: str,
    client: LLMClient | None = None,
    model: str | None = None,
    tratamiento: str | None = None,
    cache: GuionCache | None = None,
) -> SeccionesResult:
    """Guion por secciones (con caché). ``secciones`` = ``[{clave, guion, chars_fuente}]``.

    El guion de la lección es la unión de las secciones con una línea en blanco. Sin IA,
    cada sección es su Markdown limpio (no se cachea).
    """
    secciones = secciones_locutables(contenido)
    if not secciones:
        return SeccionesResult("", [])
    sin_ia = client is None and not LLMClient.is_available()
    if not sin_ia:
        client = client or LLMClient()
    salida: list[dict] = []
    truncado = False
    nuevas = 0
    for k, texto in enumerate(secciones):
        primera = k == 0
        clave = clave_seccion(texto, nombre=nombre, primera=primera, tratamiento=tratamiento)
        fuente = len(strip_markdown(texto))
        if sin_ia:
            salida.append({"clave": clave, "guion": strip_markdown(texto), "chars_fuente": fuente})
            continue
        guardado = cache.get(clave) if cache else None
        if guardado and guardado.get("guion"):
            salida.append({"clave": clave, "guion": guardado["guion"], "chars_fuente": fuente})
            truncado = truncado or bool(guardado.get("truncado"))
            continue
        user = NARRATION_SECCION_USER.format(
            nombre=nombre, posicion=POSICION_PRIMERA if primera else POSICION_SIGUIENTE, contenido=texto)
        resp = None
        for max_tokens in (MAX_TOKENS, MAX_TOKENS_RETRY):
            resp = client.complete_meta(
                system=narration_system(tratamiento), user=user, max_tokens=max_tokens,
                model=model or draft_model(), temperature=0.3,
            )
            if not resp.truncated:
                break
        guion = resp.text.strip()
        nuevas += 1
        truncado = truncado or resp.truncated
        if cache and guion:
            cache.put(clave, {"guion": guion, "truncado": bool(resp.truncated), "modelo": model or draft_model()})
        salida.append({"clave": clave, "guion": guion, "chars_fuente": fuente})
    script = "\n\n".join(s["guion"] for s in salida if s["guion"])
    return SeccionesResult(script, salida, truncado=truncado, nuevas=nuevas)


def build_narration_script_meta(
    contenido: str,
    *,
    nombre: str,
    client: LLMClient | None = None,
    model: str | None = None,
    tratamiento: str | None = None,
) -> NarrationResult:
    """Guion hablado con Claude (con detección de truncamiento); sin IA, limpia el Markdown."""
    contenido = (contenido or "").strip()
    if not contenido:
        return NarrationResult("")
    if client is None and not LLMClient.is_available():
        return NarrationResult(strip_markdown(contenido))
    client = client or LLMClient()
    tramos = split_sections(strip_markers(contenido))
    textos: list[str] = []
    truncado = False
    for k, tramo in enumerate(tramos, start=1):
        user = NARRATION_USER.format(nombre=nombre, contenido=tramo)
        if k > 1:
            user = NARRATION_CONTINUACION.format(parte=k, total=len(tramos)) + "\n" + user
        resp = None
        for max_tokens in (MAX_TOKENS, MAX_TOKENS_RETRY):
            resp = client.complete_meta(
                system=narration_system(tratamiento),
                user=user,
                max_tokens=max_tokens,
                model=model or draft_model(),
                temperature=0.3,
            )
            if not resp.truncated:
                break
        textos.append(resp.text.strip())
        truncado = truncado or resp.truncated
    return NarrationResult("\n\n".join(t for t in textos if t), truncado=truncado)


def build_narration_script(
    contenido: str,
    *,
    nombre: str,
    client: LLMClient | None = None,
    model: str | None = None,
    tratamiento: str | None = None,
) -> str:
    """Solo el texto del guion. Ver `build_narration_script_meta`."""
    return build_narration_script_meta(contenido, nombre=nombre, client=client, model=model,
                                       tratamiento=tratamiento).script


def audit_script(script: str, contenido: str, *, truncado: bool = False) -> dict:
    """Audita el guion contra la lección de la que sale (reporte, no bloquea).

    - ``cifras_nuevas``: números del guion que NO están en el contenido (posible
      dato inventado al reformular). Ignora el 0 y números de un dígito, demasiado
      comunes en prosa ("2 tipos", "1 vez") para ser señal fiable.
    - ``truncado``: el LLM cortó por ``max_tokens`` aun tras reintentar.
    - ``ratio_largo``: largo del guion / largo de la lección sin Markdown.
    """
    src = _source_number_cores(contenido or "")
    nuevas: list[str] = []
    seen: set[str] = set()
    for token in _ANY_NUM_RE.findall(script or ""):
        token = token.rstrip(".,")
        core = _num_core(token)
        if len(core) < 2 or core in src or core in seen:
            continue
        seen.add(core)
        nuevas.append(token)
    base = len(strip_markdown(contenido or "")) or 1
    ratio = round(len(script or "") / base, 2)
    return {
        "cifras_nuevas": nuevas,
        "truncado": bool(truncado),
        "ratio_largo": ratio,
        "corto": ratio < RATIO_MIN,
    }


def content_hash(contenido) -> str:
    """Huella del texto locutable de la lección: si cambia, el guion quedó obsoleto."""
    texto = contenido if isinstance(contenido, str) else ""
    return hashlib.sha1(strip_markers(texto).strip().encode("utf-8")).hexdigest()[:16]


def has_findings(audit: dict | None) -> bool:
    """True si la auditoría del guion tiene algo que revisar."""
    if not audit:
        return False
    return bool(audit.get("cifras_nuevas") or audit.get("truncado") or audit.get("corto"))

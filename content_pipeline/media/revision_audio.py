"""Revisión previa a la narración: texto de las lecciones y guiones de audio.

Antes de pagar la voz (ElevenLabs) se revisa:

1. **El texto de la lección** (`revisar_texto`): reglas deterministas (componentes,
   marcadores, Markdown roto, palabras cortadas, mojibake, párrafos repetidos,
   secciones vacías, frases largas, romanos, abreviaturas y tratamiento tú/usted)
   y, opcional, una revisión de ortografía/gramática con IA (`revisar_texto_llm`)
   cuyas citas deben aparecer literales en el contenido.
2. **El guion** (`revisar_guion`): auditoría existente (`narration.audit_script`),
   cifras de la lección que el guion omite, restos de Markdown, abreviaturas,
   tratamiento, referencias visuales, etiquetas, frases largas y velocidad del audio;
   opcional, una rúbrica con IA (`rubrica_guion_llm`).

Cada hallazgo es ``{regla, nivel (error|aviso), cita, detalle, correccion?}``. Cuando
trae ``correccion``, ``cita`` aparece **exactamente una vez** en el contenido (se
amplía con contexto hasta ser única) y ``correccion`` es su reemplazo completo: así
la hoja HTML puede exportar `aprobacion_texto.json` para `corregir_lecciones`.

Es un reporte: no modifica nada.
"""
from __future__ import annotations

import html
import json
import re
from typing import Any, Callable

from content_pipeline.llm.client import PRICING, LLMError, _family, parse_json_object
from content_pipeline.media.narration import (audit_script, normalizar_tratamiento, strip_markdown,
                                               texto_locutable)
from content_pipeline.processors.content_blocks import validate_components
from content_pipeline.processors.faithfulness import _ANY_NUM_RE, _num_core, _source_number_cores

# ---------------------------------------------------------------------------
# Constantes
# ---------------------------------------------------------------------------

MARCADORES_VALIDOS = ("figura", "modelo")
FRASE_MAX_PALABRAS_TEXTO = 60
FRASE_MAX_PALABRAS_GUION = 45
PARRAFO_REPETIDO_MIN_CHARS = 40
CITA_MAX_CHARS = 160
VELOCIDAD_MIN = 11.0   # caracteres por segundo
VELOCIDAD_MAX = 19.0

# Abreviaturas: regex → cómo se lee. En el texto son aviso; en el guion, hallazgo.
ABREVIATURAS: dict[str, str] = {
    r"\bkm/h\b": "kilómetros por hora",
    r"\bk/h\b": "kilómetros por hora",
    r"\bkms?\b": "kilómetros",
    r"\bmts?\b\.?": "metros",
    r"(?<=\d)\s?m\b(?!/)": "metros",
    r"(?<=\d)\s?cm\b": "centímetros",
    r"(?<=\d)\s?kg\b": "kilos",
    r"(?<=\d)\s?cc\b": "centímetros cúbicos",
    r"\bseg\.": "segundos",
    r"\bmin\.": "minutos",
    r"[Nn][°º]": "número",
    r"\bNro\.": "número",
    r"\b[Aa]rt\.": "artículo",
    r"\b[Aa]prox\.": "aproximadamente",
    r"\betc\.": "etcétera",
    r"\b[Pp]\.\s?ej\.": "por ejemplo",
    r"\b[Ee]j\.": "ejemplo",
    r"\b[Ii]nc\.": "inciso",
    r"\bpág\.": "página",
    r"\bg/l\b": "gramos por litro",
    r"\bmg/l\b": "miligramos por litro",
}

# Tratamiento. Formas de «tú» que no deben aparecer en un curso de «usted».
TU_EN_USTED = [
    r"\b(?:tienes|debes|puedes|sabes|quieres|necesitas|eres|estás|haces|conduces|manejas|"
    r"vas|llevas|ves|sientes|recuerdas|conoces|sigues|cruzas|frenas|adelantas)\b",
    r"\btu\s+[a-záéíóúñ]+",          # posesivo: «tu vehículo»
    r"\btus\s+[a-záéíóúñ]+",
    r"\btú\b",
    r"\b(?:para|de|a)\s+ti\b",
    r"\bcontigo\b",
    r"\b(?:recuerda que|asegúrate|fíjate|ten en cuenta|no olvides)\b",
]
# Formas de «usted» que no deben aparecer en un curso de «tú» (solo patrones claros:
# «su vehículo» puede ser de un tercero y no se marca).
USTED_EN_TU = [
    r"\busted\b",
    r"\b(?:recuerde que|asegúrese|fíjese|tenga en cuenta|tenga presente|no olvide)\b",
]
# Voseo (ajeno al español de Chile en ambos tratamientos) → forma de «tú».
VOSEO: dict[str, str] = {
    "tenés": "tienes", "podés": "puedes", "sabés": "sabes", "debés": "debes",
    "querés": "quieres", "sos": "eres", "hacés": "haces", "manejás": "manejas",
    "conducís": "conduces", "necesitás": "necesitas",
    "vos": "tú", "mirá": "mira", "fijate": "fíjate", "acordate": "acuérdate",
    "tené": "ten", "recordá": "recuerda",
}

REFERENCIAS_VISUALES = [
    # «imagen» o «figura» solas no: «imagen profesional», «la figura de un peatón».
    r"\b(?:en|observa|observe|mira|mire) (?:la|esta|esa) (?:imagen|figura|ilustraci[oó]n|foto(?:graf[ií]a)?)\b",
    r"\b(?:la|esta) (?:imagen|figura|ilustraci[oó]n) (?:siguiente|superior|inferior|de (?:abajo|arriba))\b",
    r"\bfigura \d+", r"\bcomo se (?:muestra|ilustra)\b",
    r"\bcomo (?:ves|puedes ver|se ve|se observa|muestra|ve usted|puede ver)\b",
    r"\b(?:la|el) (?:tabla|cuadro|esquema|diagrama) (?:siguiente|de abajo|de arriba|superior|inferior)\b",
    r"\b(?:tabla|cuadro) siguiente\b",
    r"\bmodelo 3D\b", r"\bgir(?:a|e) el modelo\b", r"\ben pantalla\b",
    r"\b(?:arriba|abajo) (?:se muestra|ves|puedes ver)\b",
]
MARKDOWN_EN_GUION = [
    (r"^\s*#", "encabezado «#»"), (r"\*", "asterisco"), (r"\|", "barra «|»"),
    (r"^\s*>", "cita «>»"), (r"\[!", "recuadro «[!»"), (r"\{\{|\}\}", "marcador «{{ }}»"),
    (r"`", "comilla invertida"),
]

_ROMANO_RE = re.compile(r"\b[IVXLCDM]{2,}\b")
_ROMANO_VALIDO = re.compile(r"^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")
_MARCADOR_RE = re.compile(r"\{\{([^{}]*)\}\}")
_NUM_DUP_RE = re.compile(r"^(\s*(?:>\s*)?)(\d+\.)\s+(\*{0,2})\d+\.(\*{0,2})\s+", re.MULTILINE)
_CORTADA_RE = re.compile(r"\b([a-záéíóúñü]{2,})- ([a-záéíóúñü]{2,})\b")
_MOJIBAKE_RE = re.compile(r"\S*(?:Ã|Â|�|â€)\S*")
_SEPARADOR_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_ETIQUETA_RE = re.compile(r"\[[^\]\n]{1,40}\]")
_SECCION_FUENTE_RE = re.compile(r"^##\s+Fuente\b.*", re.MULTILINE | re.DOTALL)


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _h(regla: str, cita: str, detalle: str, *, nivel: str = "error",
       correccion: str | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"regla": regla, "nivel": nivel, "cita": cita, "detalle": detalle}
    if correccion is not None:
        out["correccion"] = correccion
    return out


def cita_unica(texto: str, inicio: int, fin: int) -> tuple[str, int, int]:
    """Amplía ``texto[inicio:fin]`` con palabras vecinas hasta que aparezca una sola vez.

    Devuelve ``(cita, inicio, fin)``; si no logra ser única dentro de
    ``CITA_MAX_CHARS`` devuelve la más amplia alcanzada (puede seguir repetida).
    """
    a, b = inicio, fin
    while texto.count(texto[a:b]) > 1 and (b - a) < CITA_MAX_CHARS and (a > 0 or b < len(texto)):
        if a > 0:
            a -= 1
            while a > 0 and not texto[a - 1].isspace():
                a -= 1
        if b < len(texto) and texto.count(texto[a:b]) > 1:
            b += 1
            while b < len(texto) and not texto[b].isspace():
                b += 1
    return texto[a:b], a, b


def _hallazgo_corregible(regla: str, contenido: str, inicio: int, fin: int, reemplazo: str,
                         detalle: str, *, nivel: str = "error") -> dict[str, Any]:
    """Hallazgo cuyo ``cita`` es única en el contenido y ``correccion`` la reemplaza."""
    cita, a, b = cita_unica(contenido, inicio, fin)
    correccion = contenido[a:inicio] + reemplazo + contenido[fin:b]
    if contenido.count(cita) != 1:
        return _h(regla, cita, detalle + " (cita repetida: corregir a mano)", nivel=nivel)
    return _h(regla, cita, detalle, nivel=nivel, correccion=correccion)


def _frases(texto_plano: str) -> list[str]:
    partes = re.split(r"(?<=[.!?;:])\s+|\n+", texto_plano)
    return [p.strip() for p in partes if p.strip()]


def _texto_plano(contenido: str) -> str:
    return strip_markdown(contenido or "")


def _contexto(texto: str, inicio: int, fin: int, margen: int = 30) -> str:
    a = max(0, inicio - margen)
    b = min(len(texto), fin + margen)
    return ("…" if a else "") + texto[a:b].replace("\n", " ") + ("…" if b < len(texto) else "")


def tratamiento_curso(data: dict) -> str:
    curso = ((data or {}).get("manifest") or {}).get("curso") or {}
    return normalizar_tratamiento(curso.get("tratamiento"))


def codigo_curso(data: dict) -> str:
    curso = ((data or {}).get("manifest") or {}).get("curso") or {}
    return str(curso.get("codigo") or "")


def ref_leccion(lesson: dict) -> dict[str, Any]:
    return {"unidad_orden": lesson.get("unidad_orden"), "posicion": lesson.get("posicion"),
            "nombre": lesson.get("nombre")}


def lecciones_de_texto(data: dict) -> list[dict]:
    """Lecciones de lectura (``tipo='texto'``), sin anexos."""
    return [l for l in (data or {}).get("lessons") or []
            if (l.get("tipo") or "texto") == "texto" and not l.get("anexo")
            and isinstance(l.get("contenido"), str)]


# ---------------------------------------------------------------------------
# Reglas sin IA — texto de la lección
# ---------------------------------------------------------------------------

def regla_componentes(contenido: str) -> list[dict]:
    errores, avisos = validate_components(contenido)
    return ([_h("componente", "", e) for e in errores]
            + [_h("componente", "", a, nivel="aviso") for a in avisos])


def regla_marcadores(contenido: str) -> list[dict]:
    out = []
    for m in _MARCADOR_RE.finditer(contenido):
        tipo = m.group(1).split(":", 1)[0].strip()
        if tipo not in MARCADORES_VALIDOS or ":" not in m.group(1) or not m.group(1).split(":", 1)[1].strip():
            out.append(_h("marcador_desconocido", m.group(0),
                          f"Marcador no reconocido (válidos: {', '.join('{{%s:…}}' % t for t in MARCADORES_VALIDOS)})."))
    sin_cerrar = contenido.count("{{") - len(_MARCADOR_RE.findall(contenido))
    if sin_cerrar > 0:
        i = contenido.find("{{")
        out.append(_h("marcador_desconocido", _contexto(contenido, i, i + 2), "«{{» sin cerrar."))
    return out


def regla_negrita(contenido: str) -> list[dict]:
    out = []
    for linea in contenido.splitlines():
        if linea.count("**") % 2:
            out.append(_h("negrita_sin_cerrar", linea.strip()[:CITA_MAX_CHARS], "«**» sin cerrar en la línea."))
    return out


def regla_barras(contenido: str) -> list[dict]:
    """``|`` fuera de una tabla (grupo de líneas con fila separadora)."""
    out = []
    lineas = contenido.splitlines()
    grupo: list[str] = []

    def cerrar():
        if grupo and not any(_SEPARADOR_RE.match(re.sub(r"^\s*>\s?", "", l)) for l in grupo):
            for l in grupo:
                out.append(_h("barra_suelta", l.strip()[:CITA_MAX_CHARS],
                              "«|» fuera de una tabla (sin fila separadora): se leería como símbolo."))
        grupo.clear()

    for l in lineas:
        if "|" in l:
            grupo.append(l)
        else:
            cerrar()
    cerrar()
    return out


def regla_numeracion(contenido: str) -> list[dict]:
    out = []
    for m in _NUM_DUP_RE.finditer(contenido):
        reemplazo = m.group(1) + m.group(2) + " "
        out.append(_hallazgo_corregible("numeracion_duplicada", contenido, m.start(), m.end(), reemplazo,
                                        "Número de ítem duplicado («1. 1.»)."))
    return out


def regla_palabra_cortada(contenido: str) -> list[dict]:
    out = []
    for m in _CORTADA_RE.finditer(contenido):
        if m.group(2) in ("y", "o", "e", "u", "ni"):
            continue
        out.append(_hallazgo_corregible("palabra_cortada", contenido, m.start(), m.end(),
                                        m.group(1) + m.group(2), "Palabra cortada por guion de fin de línea."))
    return out


def _arreglar_mojibake(token: str) -> str | None:
    for enc in ("cp1252", "latin-1"):
        try:
            arreglado = token.encode(enc).decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            continue
        if arreglado != token and "Ã" not in arreglado and "�" not in arreglado:
            return arreglado
    return None


def regla_mojibake(contenido: str) -> list[dict]:
    out = []
    for m in _MOJIBAKE_RE.finditer(contenido):
        arreglo = _arreglar_mojibake(m.group(0))
        if arreglo:
            out.append(_hallazgo_corregible("mojibake", contenido, m.start(), m.end(), arreglo,
                                            "Caracteres mal codificados."))
        else:
            out.append(_h("mojibake", _contexto(contenido, m.start(), m.end()), "Caracteres mal codificados."))
    return out


def regla_parrafos_repetidos(contenido: str) -> list[dict]:
    vistos: dict[str, int] = {}
    out = []
    for p in re.split(r"\n\s*\n", contenido):
        norm = re.sub(r"\s+", " ", p).strip().lower()
        if len(norm) < PARRAFO_REPETIDO_MIN_CHARS or norm.startswith("{{"):
            continue
        vistos[norm] = vistos.get(norm, 0) + 1
        if vistos[norm] == 2:
            out.append(_h("parrafo_repetido", p.strip()[:CITA_MAX_CHARS], "Párrafo repetido en la lección."))
    return out


def regla_secciones_vacias(contenido: str) -> list[dict]:
    out = []
    heads = list(re.finditer(r"^(#{1,6})\s+(.+)$", contenido, re.MULTILINE))
    for k, m in enumerate(heads):
        if len(m.group(1)) != 2:
            continue
        fin = next((n.start() for n in heads[k + 1:] if len(n.group(1)) <= 2), len(contenido))
        cuerpo = contenido[m.end():fin]
        if not cuerpo.strip():
            out.append(_h("seccion_vacia", m.group(0).strip(), "Sección «##» sin contenido."))
    return out


def regla_frases_largas(texto_plano: str, maximo: int, regla: str = "frase_larga") -> list[dict]:
    out = []
    for f in _frases(texto_plano):
        n = len(f.split())
        if n > maximo:
            out.append(_h(regla, " ".join(f.split()[:14]) + " …",
                          f"Frase de {n} palabras (máximo {maximo}): difícil de seguir al oído.", nivel="aviso"))
    return out


def regla_romanos(texto: str) -> list[dict]:
    out = []
    vistos = set()
    for m in _ROMANO_RE.finditer(texto):
        tok = m.group(0)
        if not _ROMANO_VALIDO.match(tok) or tok in vistos:
            continue
        # Un título en mayúsculas («CAPÍTULO II») sigue siendo romano; una sigla no lo es.
        vistos.add(tok)
        out.append(_h("romano", _contexto(texto, m.start(), m.end()),
                      f"Número romano «{tok}»: la voz puede leerlo como letras.", nivel="aviso"))
    return out


def regla_abreviaturas(texto: str, *, nivel: str = "aviso", regla: str = "abreviatura") -> list[dict]:
    out = []
    for patron, lectura in ABREVIATURAS.items():
        ms = list(re.finditer(patron, texto))
        if not ms:
            continue
        m = ms[0]
        out.append(_h(regla, _contexto(texto, m.start(), m.end()),
                      f"Abreviatura «{m.group(0).strip()}» ({len(ms)}×): se lee «{lectura}».", nivel=nivel))
    return out


def regla_tratamiento(texto: str, tratamiento: str, *, corregible: bool = True) -> list[dict]:
    """Formas del tratamiento contrario y voseo. Solo patrones claros."""
    tratamiento = normalizar_tratamiento(tratamiento)
    out = []
    patrones = TU_EN_USTED if tratamiento == "usted" else USTED_EN_TU
    esperado = "usted" if tratamiento == "usted" else "tú"
    for patron in patrones:
        for m in re.finditer(patron, texto, re.IGNORECASE):
            if m.group(0).lower().startswith("ustedes"):
                continue
            out.append(_h("tratamiento", _contexto(texto, m.start(), m.end()),
                          f"«{m.group(0)}» no corresponde al tratamiento del curso ({esperado})."))
    for voseo, tu in VOSEO.items():
        for m in re.finditer(r"\b" + re.escape(voseo) + r"\b", texto):   # minúsculas: «SOS» no es voseo
            detalle = f"Voseo «{voseo}»: no es español de Chile."
            if corregible and tratamiento == "tu":
                out.append(_hallazgo_corregible("tratamiento", texto, m.start(), m.end(), tu, detalle))
            else:
                out.append(_h("tratamiento", _contexto(texto, m.start(), m.end()), detalle))
    return out


REGLAS_TEXTO: list[Callable[[str], list[dict]]] = [
    regla_componentes, regla_marcadores, regla_negrita, regla_barras, regla_numeracion,
    regla_palabra_cortada, regla_mojibake, regla_parrafos_repetidos, regla_secciones_vacias,
]


def revisar_texto(contenido: str, tratamiento: str = "tu") -> list[dict]:
    """Hallazgos deterministas del texto de una lección."""
    contenido = contenido or ""
    out: list[dict] = []
    for regla in REGLAS_TEXTO:
        out.extend(regla(contenido))
    plano = _texto_plano(contenido)
    out.extend(regla_frases_largas(plano, FRASE_MAX_PALABRAS_TEXTO))
    out.extend(regla_romanos(contenido))
    out.extend(regla_abreviaturas(contenido))
    out.extend(regla_tratamiento(contenido, tratamiento))
    return out


# ---------------------------------------------------------------------------
# Texto con IA
# ---------------------------------------------------------------------------

TEXTO_LLM_SYSTEM = """\
Eres corrector de estilo de un curso chileno para obtener la licencia de conducir.
Revisa SOLO ortografía, tildes, puntuación, gramática y concordancia (género, número,
tiempos verbales) del texto en Markdown que te entregan. No cambies contenido, cifras,
estilo ni terminología; no comentes la sintaxis Markdown ni los marcadores {{…}}.

Responde SOLO un objeto JSON:
{"hallazgos": [{"cita": "fragmento EXACTO copiado del texto (3 a 12 palabras)",
                "problema": "qué está mal, breve",
                "correccion": "el mismo fragmento ya corregido"}]}
Si no hay errores: {"hallazgos": []}. La cita debe copiarse literal, carácter por carácter."""

TEXTO_LLM_MAX_TOKENS = 4000


def _tokens_aprox(texto: str) -> int:
    return max(1, len(texto) // 3)


def estimar_costo(textos: list[str], model: str, *, system: str, salida_por_llamada: int = 400) -> dict:
    price = PRICING[_family(model)]
    ins = sum(_tokens_aprox(system) + _tokens_aprox(t) for t in textos)
    outs = salida_por_llamada * len(textos)
    return {"llamadas": len(textos), "input_tokens": ins, "output_tokens": outs,
            "costo_usd": round((ins * price["in"] + outs * price["out"]) / 1_000_000, 4)}


def revisar_texto_llm(contenido: str, client, *, model: str | None = None) -> list[dict]:
    """Ortografía/gramática con IA. Descarta toda cita que no esté literal en el contenido."""
    resp = client.complete_meta(system=TEXTO_LLM_SYSTEM, user=contenido, max_tokens=TEXTO_LLM_MAX_TOKENS,
                                model=model, temperature=0)
    datos = parse_json_object(resp.text)
    out = []
    for item in datos.get("hallazgos") or []:
        if not isinstance(item, dict):
            continue
        cita = str(item.get("cita") or "")
        corr = item.get("correccion")
        problema = str(item.get("problema") or "").strip() or "Error de redacción."
        if not cita.strip() or cita not in contenido:
            continue                                    # cita inventada o reformulada
        if corr is None or str(corr) == cita:
            out.append(_h("ortografia_ia", cita, problema))
            continue
        i = contenido.find(cita)
        h = _hallazgo_corregible("ortografia_ia", contenido, i, i + len(cita), str(corr), problema)
        if contenido.count(cita) > 1:
            h["detalle"] += f" ({contenido.count(cita)} apariciones: la corrección apunta a la primera)"
        out.append(h)
    if resp.truncated:
        out.append(_h("ortografia_ia", "", "Respuesta de la IA cortada: revisión incompleta.", nivel="aviso"))
    return out


# ---------------------------------------------------------------------------
# Guiones
# ---------------------------------------------------------------------------

def cifras_faltantes(guion: str, contenido: str) -> list[str]:
    """Números de ≥2 dígitos del contenido (sin «## Fuente») que el guion no dice."""
    plano = texto_locutable(contenido or "")
    en_guion = _source_number_cores(guion or "")
    faltan, vistos = [], set()
    for tok in _ANY_NUM_RE.findall(plano):
        tok = tok.rstrip(".,")
        core = _num_core(tok)
        if len(re.sub(r"\D", "", core)) < 2 or core in en_guion or core in vistos:
            continue
        vistos.add(core)
        faltan.append(tok)
    return faltan


def revisar_guion(guion: str, contenido: str, tratamiento: str = "tu",
                  audio_meta: dict | None = None) -> list[dict]:
    guion = guion or ""
    out: list[dict] = []
    aud = audit_script(guion, contenido or "", truncado=bool((audio_meta or {}).get("truncado")))
    if aud["cifras_nuevas"]:
        out.append(_h("cifra_nueva", ", ".join(aud["cifras_nuevas"]),
                      "Cifras del guion que no están en la lección (¿inventadas al reformular?)."))
    if aud["truncado"]:
        out.append(_h("truncado", "", "El guion quedó cortado por el límite de tokens."))
    if aud["corto"]:
        out.append(_h("guion_corto", "", f"Guion corto: {aud['ratio_largo']} del largo de la lección."))
    if aud.get("largo"):
        out.append(_h("guion_largo", "", f"Guion largo: {aud['ratio_largo']}× la lección (¿relleno o "
                                         "explicaciones agregadas?)."))
    faltan = cifras_faltantes(guion, contenido)
    if faltan:
        out.append(_h("cifra_faltante", ", ".join(faltan),
                      "Cifras de la lección que el guion no dice.", nivel="aviso"))
    for patron, nombre in MARKDOWN_EN_GUION:
        m = re.search(patron, guion, re.MULTILINE)
        if m:
            out.append(_h("markdown_en_guion", _contexto(guion, m.start(), m.end()),
                          f"Resto de Markdown en el guion: {nombre}."))
    out.extend(regla_abreviaturas(guion, nivel="error", regla="abreviatura_guion"))
    out.extend(regla_tratamiento(guion, tratamiento, corregible=False))
    for patron in REFERENCIAS_VISUALES:
        for m in re.finditer(patron, guion, re.IGNORECASE):
            out.append(_h("referencia_visual", _contexto(guion, m.start(), m.end()),
                          f"«{m.group(0)}»: el oyente no ve imágenes, tablas ni el modelo 3D."))
    for m in _ETIQUETA_RE.finditer(guion):
        out.append(_h("etiqueta", m.group(0), "Etiqueta entre corchetes: la voz la leería."))
    out.extend(regla_frases_largas(guion, FRASE_MAX_PALABRAS_GUION))
    meta = audio_meta or {}
    dur, chars = meta.get("duracion_seg"), meta.get("chars")
    try:
        dur, chars = float(dur or 0), float(chars or 0)
    except (TypeError, ValueError):
        dur = chars = 0
    if dur > 0 and chars > 0:
        vel = chars / dur
        if not (VELOCIDAD_MIN <= vel <= VELOCIDAD_MAX):
            out.append(_h("velocidad", f"{vel:.1f} caracteres/s",
                          f"Velocidad fuera de {VELOCIDAD_MIN:g}–{VELOCIDAD_MAX:g} caracteres/s "
                          f"({int(chars)} caracteres en {dur:g} s)."))
    return out


GUION_LLM_SYSTEM = """\
Evalúas el guion de audio de una lección de un curso chileno para obtener la licencia
de conducir. El guion lo leerá una voz sintética; el alumno solo escucha.

Puntúa de 1 a 5 cada criterio:
- fidelidad: no agrega, cambia ni contradice datos de la lección.
- cobertura: dice todo lo importante de la lección (reglas, cifras, plazos).
- tono: instructor de conducción chileno, cercano y sereno; trata al alumno de «{tratamiento}»
  de principio a fin.
- naturalidad: suena hablado (frases cortas, sin listas leídas ni símbolos).

Las citas se COPIAN LITERALMENTE, carácter por carácter: en fidelidad, tono y naturalidad,
fragmentos del GUION que muestran el problema; en cobertura, fragmentos de la LECCIÓN que el
guion omite. Una nota menor a 4 exige al menos una cita. No juzgues los datos de la lección
(son la fuente): solo si el guion los respeta.

Responde SOLO un objeto JSON:
{{"fidelidad": {{"nota": n, "citas": ["fragmento literal"], "comentario": "..."}},
  "cobertura": {{...}}, "tono": {{...}}, "naturalidad": {{...}}}}"""

CRITERIOS_RUBRICA = ("fidelidad", "cobertura", "tono", "naturalidad")


def _sin_espacios(texto: str) -> str:
    return re.sub(r"\s+", " ", strip_markdown(texto or "")).strip()
NOTA_MINIMA = 4


def rubrica_guion_llm(guion: str, contenido: str, tratamiento: str, client, *,
                      model: str | None = None) -> tuple[dict, list[dict]]:
    """Rúbrica 1–5 con IA. Devuelve ``(rubrica, hallazgos)`` (nota < 4 → hallazgo)."""
    trat = "usted" if normalizar_tratamiento(tratamiento) == "usted" else "tú"
    user = f"LECCIÓN:\n{texto_locutable(contenido or '')}\n\nGUION:\n{guion}"
    datos = {}
    for max_tokens in (4000, 8000):  # con razonamiento, 2000 a veces no alcanzaba y el JSON llegaba vacío
        resp = client.complete_meta(system=GUION_LLM_SYSTEM.format(tratamiento=trat), user=user,
                                    max_tokens=max_tokens, model=model, temperature=0)
        try:
            datos = parse_json_object(resp.text) or {}
        except LLMError:
            datos = {}
        if any(isinstance(datos.get(c), dict) for c in CRITERIOS_RUBRICA):
            break
    rubrica, out = {}, []
    for c in CRITERIOS_RUBRICA:
        d = datos.get(c) if isinstance(datos.get(c), dict) else {}
        try:
            nota = int(d.get("nota"))
        except (TypeError, ValueError):
            nota = None
        # Solo valen las citas literales (del guion; en cobertura, de la lección): el juez
        # también cita frases que no existen, y una nota baja sin cita verificable es un aviso.
        fuente = _sin_espacios(texto_locutable(contenido) if c == "cobertura" else guion)
        citas = [str(x) for x in d.get("citas") or [] if str(x).strip()]
        validas = [x for x in citas if _sin_espacios(x).strip(" .…") in fuente]
        rubrica[c] = {"nota": nota, "citas": validas, "citas_descartadas": len(citas) - len(validas),
                      "comentario": str(d.get("comentario") or "")}
        if nota is not None and nota < NOTA_MINIMA:
            out.append(_h(f"rubrica_{c}", " · ".join(validas)[:CITA_MAX_CHARS],
                          f"{c.capitalize()} {nota}/5: {rubrica[c]['comentario']}",
                          nivel="error" if validas else "aviso"))
    return rubrica, out


# ---------------------------------------------------------------------------
# Revisión de un curso completo
# ---------------------------------------------------------------------------

def _resumen(lecciones: list[dict]) -> dict:
    por_regla: dict[str, int] = {}
    total = 0
    for l in lecciones:
        for h in l["hallazgos"]:
            por_regla[h["regla"]] = por_regla.get(h["regla"], 0) + 1
            total += 1
    return {"lecciones": len(lecciones), "con_hallazgos": sum(1 for l in lecciones if l["hallazgos"]),
            "hallazgos": total, "por_regla": dict(sorted(por_regla.items()))}


def revisar_curso_texto(data: dict, *, client=None, model: str | None = None, limit: int | None = None,
                        on_progress: Callable[[str], None] | None = None) -> dict:
    trat = tratamiento_curso(data)
    lecciones = lecciones_de_texto(data)[: limit or None]
    salida = []
    for l in lecciones:
        hallazgos = revisar_texto(l["contenido"], trat)
        if client is not None:
            try:
                hallazgos.extend(revisar_texto_llm(l["contenido"], client, model=model))
            except LLMError as exc:
                hallazgos.append(_h("ortografia_ia", "", f"La IA no respondió: {exc}", nivel="aviso"))
        salida.append({**ref_leccion(l), "hallazgos": hallazgos, "contenido": l["contenido"]})
        if on_progress:
            on_progress(f"U{l.get('unidad_orden')}.{l.get('posicion')} {l.get('nombre')}: {len(hallazgos)}")
    return {"curso": codigo_curso(data), "tratamiento": trat, "resumen": _resumen(salida), "lecciones": salida}


def lecciones_con_guion(data: dict) -> list[dict]:
    return [l for l in lecciones_de_texto(data) if (l.get("transcripcion") or "").strip()]


def _audio_url(lesson: dict) -> str:
    for r in lesson.get("recursos") or []:
        if r.get("tipo") == "audio" and r.get("url"):
            return r["url"]
    url = lesson.get("url_audio") or ""
    return url if url.startswith("http") and "placeholder" not in url else ""


def revisar_curso_guiones(data: dict, *, client=None, model: str | None = None, limit: int | None = None,
                          on_progress: Callable[[str], None] | None = None) -> dict:
    trat = tratamiento_curso(data)
    lecciones = lecciones_con_guion(data)[: limit or None]
    salida = []
    for l in lecciones:
        meta = l.get("audio_meta") or {}
        trat_l = meta.get("tratamiento") or trat
        hallazgos = revisar_guion(l["transcripcion"], l["contenido"], trat, meta)
        if normalizar_tratamiento(trat_l) != trat:
            hallazgos.append(_h("tratamiento", "", f"El guion se generó con «{trat_l}» y el curso usa «{trat}»."))
        rubrica = None
        if client is not None:
            try:
                rubrica, extra = rubrica_guion_llm(l["transcripcion"], l["contenido"], trat, client, model=model)
                hallazgos.extend(extra)
            except LLMError as exc:
                hallazgos.append(_h("rubrica", "", f"La IA no respondió: {exc}", nivel="aviso"))
        salida.append({**ref_leccion(l), "hallazgos": hallazgos, "rubrica": rubrica,
                       "contenido": l["contenido"], "transcripcion": l["transcripcion"],
                       "audio_url": _audio_url(l)})
        if on_progress:
            on_progress(f"U{l.get('unidad_orden')}.{l.get('posicion')} {l.get('nombre')}: {len(hallazgos)}")
    return {"curso": codigo_curso(data), "tratamiento": trat, "resumen": _resumen(salida), "lecciones": salida}


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

_CSS = """
body{font:15px/1.5 system-ui,sans-serif;margin:0;background:#f6f5f2;color:#222}
header{position:sticky;top:0;background:#1f3a5f;color:#fff;padding:10px 20px;display:flex;gap:16px;align-items:center;z-index:2}
header button{font:inherit;padding:6px 12px;border:0;border-radius:6px;cursor:pointer}
main{max-width:1200px;margin:0 auto;padding:16px}
.lec{background:#fff;border-radius:8px;padding:12px 16px;margin:12px 0;box-shadow:0 1px 2px #0002}
.lec h2{font-size:16px;margin:0 0 8px}
.h{border-left:4px solid #c0392b;padding:6px 10px;margin:6px 0;background:#fdf3f2}
.h.aviso{border-color:#d4a017;background:#fdf9ec}
.regla{font-weight:600;font-size:12px;text-transform:uppercase;letter-spacing:.03em}
.cita{font-family:ui-monospace,monospace;font-size:13px;background:#0000000d;padding:1px 4px;white-space:pre-wrap}
.corr{font-family:ui-monospace,monospace;font-size:13px;background:#e3f4e8;padding:1px 4px;white-space:pre-wrap}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.cols pre{white-space:pre-wrap;font:13px/1.45 system-ui,sans-serif;background:#fafafa;padding:8px;max-height:420px;overflow:auto;margin:0}
.ok{color:#2e7d32}
details summary{cursor:pointer;color:#555}
"""


def _json_script(obj) -> str:
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def _hallazgo_html(h: dict, idx: int | None = None) -> str:
    e = html.escape
    partes = [f'<div class="h {e(h.get("nivel", "error"))}">']
    if idx is not None:
        partes.append(f'<label><input type="checkbox" class="acepta" data-i="{idx}"> aceptar</label> ')
    partes.append(f'<span class="regla">{e(h["regla"])}</span> — {e(h["detalle"])}')
    if h.get("cita"):
        partes.append(f'<div>«<span class="cita">{e(h["cita"])}</span>»</div>')
    if "correccion" in h:
        partes.append(f'<div>→ «<span class="corr">{e(h["correccion"])}</span>»</div>')
    partes.append("</div>")
    return "".join(partes)


def html_revision_texto(rev: dict) -> str:
    e = html.escape
    candidatos, bloques = [], []
    for l in rev["lecciones"]:
        titulo = f"U{l['unidad_orden']}.{l['posicion']} · {l['nombre']}"
        items = []
        for h in l["hallazgos"]:
            idx = None
            if "correccion" in h:
                idx = len(candidatos)
                candidatos.append({"curso": rev["curso"], "unidad_orden": l["unidad_orden"],
                                   "posicion": l["posicion"], "nombre": l["nombre"],
                                   "buscar": h["cita"], "reemplazar": h["correccion"]})
            items.append(_hallazgo_html(h, idx))
        cuerpo = "".join(items) or '<div class="ok">Sin hallazgos.</div>'
        bloques.append(f'<section class="lec"><h2>{e(titulo)}</h2>{cuerpo}'
                       f'<details><summary>Ver texto</summary><div class="cols"><pre>{e(l["contenido"])}</pre></div>'
                       f'</details></section>')
    r = rev["resumen"]
    return f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<title>Revisión de texto · {e(rev['curso'])}</title><style>{_CSS}</style></head><body>
<header><strong>Revisión de texto · {e(rev['curso'])} ({e(rev['tratamiento'])})</strong>
<span>{r['lecciones']} lecciones · {r['hallazgos']} hallazgos · {len(candidatos)} corregibles</span>
<button id="todas">Marcar todas</button><button id="bajar">Descargar aprobacion_texto.json</button></header>
<main>{''.join(bloques)}</main>
<script id="candidatos" type="application/json">{_json_script(candidatos)}</script>
<script>
const C = JSON.parse(document.getElementById('candidatos').textContent);
document.getElementById('todas').onclick = () => document.querySelectorAll('.acepta').forEach(c => c.checked = true);
document.getElementById('bajar').onclick = () => {{
  const sel = [...document.querySelectorAll('.acepta:checked')].map(c => C[+c.dataset.i]);
  const blob = new Blob([JSON.stringify(sel, null, 2)], {{type: 'application/json'}});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob); a.download = 'aprobacion_texto.json'; a.click();
}};
</script></body></html>"""


def html_revision_guiones(rev: dict) -> str:
    e = html.escape
    bloques = []
    for l in rev["lecciones"]:
        titulo = f"U{l['unidad_orden']}.{l['posicion']} · {l['nombre']}"
        items = "".join(_hallazgo_html(h) for h in l["hallazgos"]) or '<div class="ok">Sin hallazgos.</div>'
        rub = ""
        if l.get("rubrica"):
            rub = "<div>" + " · ".join(f"{e(c)}: <strong>{e(str(v.get('nota')))}</strong>/5"
                                         for c, v in l["rubrica"].items()) + "</div>"
        audio = f'<audio controls preload="none" src="{e(l["audio_url"])}"></audio>' if l.get("audio_url") else ""
        bloques.append(f'<section class="lec"><h2>{e(titulo)}</h2>{rub}{audio}{items}'
                       f'<div class="cols"><div><strong>Lección</strong><pre>{e(l["contenido"])}</pre></div>'
                       f'<div><strong>Guion</strong><pre>{e(l["transcripcion"])}</pre></div></div></section>')
    r = rev["resumen"]
    return f"""<!DOCTYPE html><html lang="es"><head><meta charset="utf-8">
<title>Revisión de guiones · {e(rev['curso'])}</title><style>{_CSS}</style></head><body>
<header><strong>Revisión de guiones · {e(rev['curso'])} ({e(rev['tratamiento'])})</strong>
<span>{r['lecciones']} guiones · {r['con_hallazgos']} con hallazgos · {r['hallazgos']} hallazgos</span></header>
<main>{''.join(bloques)}</main></body></html>"""

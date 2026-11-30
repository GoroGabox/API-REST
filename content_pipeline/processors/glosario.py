"""Glosario de los cursos: términos y definiciones **solo de la fuente** + imagen.

Fuentes, por prioridad (la primera define; las demás suman formas y procedencia):
1. **Libros** (``extraer_de_libro``): capítulos «Glosario…» / «Definiciones…» de los
   libros CONASET, listas «Término: definición.» (determinista).
2. **Guía** (``extraer_de_tablas_guia``): tablas «| Término | Definición… |» de las
   lecciones anexo (guía del alumno A4; determinista).
3. **Lecciones** (``extraer_de_lecciones``, IA Haiku): términos que la lección
   define o explica, con ``cita`` literal obligatoria; si la cita no está en el
   texto de la lección, el término no aparece en él o la definición trae cifras
   que la cita no respalda, se descarta.

Luego ``fusionar`` (clave sin tildes, artículos, número ni género, palabras en orden;
y por forma compartida), ``respaldar_definiciones`` (una definición de lección con
menos del 60 % de sus palabras en la lección se re-redacta desde el extracto o se
descarta), ``agrupar_sinonimos`` (IA opcional: solo agrupa, no redacta),
``asignar_categorias`` (categoría de las lecciones donde más aparece),
``quitar_sin_aparicion``, ``asignar_imagenes`` (figuras cuyo pie nombra el término,
sin pies de prohibición; la IA confirma) y ``aplicar_revision`` (decisiones humanas de
``content_pipeline/glosario_revision.json``). El resultado es un JSON revisable que
``import_glosario`` lleva a la BD sin IA.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Iterable

from content_pipeline import taxonomy
from content_pipeline.llm.client import LLMClient, draft_model, parse_json_object

from .glosario_match import construir_indice, forma_valida, normalizar, terminos_en_texto_plano

PRIORIDAD_ORIGEN = {"libro": 0, "guia": 1, "leccion": 2}
MAX_PALABRAS_TERMINO = 7
MAX_CHARS_TROZO = 12_000
LOTE_IMAGENES = 15
CANDIDATAS_IMAGEN = 5

_STOP = set("""a al ante bajo con contra de del desde durante e el en entre hacia hasta la las lo los mediante
o para por segun sin sobre tras u un una unas unos y su sus que se es son""".split())


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------

def _plano(texto: str) -> str:
    """Texto comparable: sin tildes, minúsculas, sin sintaxis Markdown, espacios colapsados."""
    t = normalizar(texto)
    t = re.sub(r"\{\{\s*figura\s*:[^}]*\}\}", " ", t)
    t = re.sub(r"[*_`]", "", t)                  # «**Tacómetro**:» = «Tacómetro:»
    t = re.sub(r"[>#|\[\]]", " ", t)
    t = re.sub(r"[“”«»\"]", '"', t)
    t = re.sub(r"[‘’]", "'", t)
    t = " ".join(t.split())
    return re.sub(r"\s+([,.;:!?)])", r"\1", t)


def _tokens(texto: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9ñ]+", _plano(texto)) if len(w) >= 3 and w not in _STOP}


_VACIAS_CLAVE = {"a", "al", "de", "del", "el", "la", "las", "lo", "los", "un", "una", "unos", "unas", "y", "o",
                 "e", "u", "en", "para", "por"}


def _raiz(w: str) -> str:
    """Raíz sin número ni género: «cruces»/«cruce» → «cruc», «luces»/«luz» → «luc»,
    «amarres»/«amarre» → «amarr», «conductora»/«conductores» → «conductor»."""
    if len(w) > 4 and w.endswith("es"):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s"):
        w = w[:-1]
    if len(w) > 3 and w[-1] in "aeo":
        w = w[:-1]
    return w[:-1] + "c" if w.endswith("z") else w


def clave(termino: str) -> str:
    """Clave de fusión: sin tildes/casing/paréntesis vacíos, sin artículos ni «de»,
    cada palabra reducida a su raíz y en orden alfabético («Paso cebra» = «Paso de cebra»,
    «Padrón o permiso de circulación» = «Permiso de circulación o padrón»)."""
    palabras = re.findall(r"[a-z0-9ñ]+", normalizar(termino))
    return " ".join(sorted({_raiz(w) for w in palabras if w not in _VACIAS_CLAVE})) or normalizar(termino)


_PARTICULAS = {"que", "cuyo", "cuya", "donde", "cuando",
               "de", "del", "a", "al", "para", "en", "con", "por", "sin", "sobre", "entre", "o", "y", "e", "u",
               "el", "la", "los", "las", "un", "una"}
_SIN_TILDE = str.maketrans("áéíóú", "aeiou")


def _plural_palabra(w: str) -> str | None:
    if not w or not w[-1].isalpha():
        return None
    low = w.lower()
    if low.endswith(("s", "x")) or (len(w) > 1 and w.isupper()):
        return None
    if low.endswith("z"):
        return w[:-1] + "ces"
    if low[-1] in "aeiouáéíóú":
        return w + "s"
    # Aguda terminada en consonante: «camión» → «camiones» (pierde la tilde).
    if len(w) > 2 and w[-2] in "áéíóú":
        w = w[:-2] + w[-2].translate(_SIN_TILDE) + w[-1]
    return w + "es"


def plural(termino: str) -> str | None:
    """Plural del núcleo (las palabras antes de la primera preposición/artículo):
    «Distancia de seguridad» → «Distancias de seguridad», «Zona rural» → «Zonas rurales».
    No pluraliza siglas ni infinitivos. El enlace no distingue tildes."""
    palabras = termino.split()
    if not palabras:
        return None
    w0 = palabras[0]
    if (w0.isupper() and len(w0) <= 5) or (len(palabras) == 1 and w0.lower().endswith(("ar", "er", "ir"))):
        return None
    if normalizar(w0).endswith(("dad", "ismo", "ez")):          # abstractos: «Visibilidad», «Sedentarismo»
        return None
    out = []
    for k, w in enumerate(palabras):
        if k > 0 and w.lower() in _PARTICULAS:
            out += palabras[k:]
            break
        p = _plural_palabra(w)
        if p is None and k == 0:
            return None
        out.append(p or w)
    return " ".join(out)


def _formas_de(termino: str) -> list[str]:
    """Formas base de un término: él mismo, partes «A/B» y «A o B» cortas, y plural."""
    formas = [termino]
    if re.fullmatch(r"\s*\S+\s*/\s*\S+\s*", termino):              # «Conductora/conductor», no «Señal PARE / SIGA»
        formas += [p.strip() for p in termino.split("/") if p.strip()]
    m = re.fullmatch(r"(\S+) o (\S+)", termino)
    if m:
        formas += [m.group(1), m.group(2)]
    m = re.fullmatch(r"(.+?)\s*\(([^)]+)\)", termino)          # «Sistema antibloqueo (ABS)»
    if m:
        formas += [m.group(1).strip(), m.group(2).strip()]
    for f in list(formas):
        if " o " not in f and "/" not in f and (p := plural(f)):
            formas.append(p)
    return _unicas(formas)


def _unicas(formas: Iterable[str]) -> list[str]:
    out, vistos = [], set()
    for f in formas:
        f = " ".join(str(f or "").split()).strip(" .,;:")
        k = normalizar(f)
        if f and k not in vistos:
            vistos.add(k)
            out.append(f)
    return out


def _termino(termino: str, definicion: str, origen: str, fuente: dict, *, formas=None, categoria=None,
             ejemplo: str = "") -> dict[str, Any]:
    termino = " ".join(termino.split()).strip(" .,;:")
    if termino.islower():
        termino = termino[0].upper() + termino[1:]
    definicion = " ".join(definicion.split()).strip()
    if definicion[:1].islower():
        definicion = definicion[0].upper() + definicion[1:]
    return {
        "termino": termino,
        "formas": [f for f in _unicas([*_formas_de(termino), *(formas or [])]) if forma_valida(termino, f)],
        "significado": definicion,
        "ejemplo": ejemplo,
        "categoria": categoria,
        "origen": origen,
        "fuentes": [fuente],
    }


# ---------------------------------------------------------------------------
# 1. Libros: «Término: definición.»
# ---------------------------------------------------------------------------

_CAP_GLOSARIO = re.compile(r"glosario|definiciones", re.I)
_RUIDO_LIBRO = re.compile(r"\b\d{1,3}\s+Libro del Nuevo Conductor[^-–]*[-–]\s*CONASET\b"
                          r"|\bANEXO\s+glosario\b|(?<=\.)\s+glosario\s*$", re.I)
_INICIO_DEF = re.compile(r"(?:^|(?<=[.;]\s))([A-ZÁÉÍÓÚÑ][^:.;]{1,80}?):\s+(?=\S)")


def _es_termino_valido(t: str) -> bool:
    palabras = t.split()
    if not 1 <= len(palabras) <= MAX_PALABRAS_TERMINO or len(t) > 70 or re.search(r"\d", t):
        return False
    return not (t.isupper() and len(palabras) > 2)       # encabezados en mayúsculas


def parsear_definiciones(parrafos: list[tuple[str, int]]) -> list[tuple[str, str, int]]:
    """``[(texto, página)]`` → ``[(término, definición, página)]``.

    Una definición sigue en el párrafo siguiente si este no empieza un término nuevo.
    Lo que precede al primer término de un párrafo (encabezados en mayúsculas, ruido
    de cabecera) se descarta, salvo que continúe la definición previa (minúscula).
    """
    out: list[list] = []
    for texto, pagina in parrafos:
        texto = " ".join(_RUIDO_LIBRO.sub(" ", texto).split())
        cortes = [m for m in _INICIO_DEF.finditer(texto) if _es_termino_valido(m.group(1))]
        previo = texto[:cortes[0].start()] if cortes else texto
        previo = previo.strip()
        if previo and out and previo[:1].islower():
            out[-1][1] += " " + previo
        for i, m in enumerate(cortes):
            fin = cortes[i + 1].start() if i + 1 < len(cortes) else len(texto)
            definicion = texto[m.end():fin].strip()
            termino = m.group(1).strip()
            # Encabezados de columna en mayúsculas pegados al término («… CON LA VÍA Cruce»).
            sin_encabezado = re.sub(r"^(?:[A-ZÁÉÍÓÚÑ]{1,}\s+)+(?=[A-ZÁÉÍÓÚÑ][a-záéíóúñ])", "", termino)
            out.append([sin_encabezado or termino, definicion, pagina])
    return [(t, d.strip(), p) for t, d, p in out if len(d.split()) >= 3]


def extraer_de_libro(path: str | Path, nombre_fuente: str | None = None) -> list[dict[str, Any]]:
    """Definiciones de los capítulos de glosario/definiciones de un libro (PDF/DOCX)."""
    from .outline import build_outline

    path = Path(path)
    nombre = nombre_fuente or path.stem
    out = []
    for cap in build_outline(path):
        if not _CAP_GLOSARIO.search(cap.titulo or ""):
            continue
        for termino, definicion, pagina in parsear_definiciones([(p.text, p.page) for p in cap.paras]):
            out.append(_termino(termino, definicion, "libro",
                                {"tipo": "libro", "documento": nombre, "pagina": pagina,
                                 "cita": f"{termino}: {definicion}"}))
    return out


# ---------------------------------------------------------------------------
# 2. Guía: tablas «| Término | Definición |» de las lecciones anexo
# ---------------------------------------------------------------------------

def extraer_de_tablas_guia(curso: dict[str, Any], nombre_fuente: str | None = None) -> list[dict[str, Any]]:
    from .content_blocks import parse_blocks, parse_inline

    codigo = _codigo(curso)
    out = []
    for lec in curso.get("lessons") or []:
        if not lec.get("anexo"):
            continue
        for b in parse_blocks(lec.get("contenido") or ""):
            if b["t"] != "table" or len(b["header"]) < 2:
                continue
            if not normalizar(b["header"][0]).strip().startswith("termino"):
                continue
            for row in b["rows"]:
                if len(row) < 2:
                    continue
                termino = "".join(tok["v"] for tok in parse_inline(row[0])).strip()
                definicion = "".join(tok["v"] for tok in parse_inline(row[1])).strip()
                if termino and len(definicion.split()) >= 3 and len(termino.split()) <= MAX_PALABRAS_TERMINO:
                    out.append(_termino(termino, definicion, "guia", {
                        "tipo": "guia", "documento": nombre_fuente or f"Guía {codigo}", "curso": codigo,
                        "leccion": lec.get("nombre"), "unidad_orden": lec.get("unidad_orden"),
                        "cita": f"{termino}: {definicion}",
                    }))
    return out


def _codigo(curso: dict[str, Any]) -> str:
    return str(((curso.get("manifest") or {}).get("curso") or {}).get("codigo") or "")


# ---------------------------------------------------------------------------
# 3. Lecciones (IA, con cita literal)
# ---------------------------------------------------------------------------

_SYSTEM_LECCION = (
    "Eres editor de un glosario de un curso teórico de conducción (Chile). Recibes el texto de UNA lección.\n"
    "Extrae los TÉRMINOS TÉCNICOS y CONCEPTOS propios de la conducción, el tránsito, la normativa, el vehículo "
    "o la seguridad vial que la lección DEFINE o EXPLICA (qué es, para qué sirve, cómo funciona). "
    "Ejemplos de lo que sí: «punto ciego», «aquaplaning», «tacógrafo», «freno motor», «licencia clase B», "
    "«alcoholemia», «berma». No incluyas palabras comunes (auto, calle, persona, día), nombres de capítulos, "
    "personas ni instituciones salvo que la lección explique qué son.\n\n"
    "Reglas estrictas (se verifican automáticamente):\n"
    "- `cita`: una o dos oraciones COPIADAS LITERALMENTE del texto (carácter por carácter, sin cambiar nada) "
    "que definen o explican el término. Si no hay una cita así, NO incluyas el término.\n"
    "- `definicion`: 1-2 oraciones que digan qué es el término, usando SOLO lo que dice la cita (misma "
    "redacción en lo posible; nada de conocimiento general, ninguna cifra que la cita no traiga).\n"
    "- `termino`: forma canónica en singular, con mayúscula inicial solo si corresponde (siglas en mayúsculas).\n"
    "- `formas`: cómo aparece el término en el texto (singular/plural, sigla, sinónimo usado en la lección); "
    "al menos una debe aparecer tal cual en el texto.\n"
    "- `categoria`: una de esta lista (texto exacto): " + "; ".join(taxonomy.CATEGORY_NAMES) + ".\n"
    "- Máximo 20 términos, los más importantes para el estudiante.\n\n"
    'Responde SOLO JSON: {"terminos": [{"termino": "...", "formas": ["..."], "definicion": "...", '
    '"cita": "...", "categoria": "..."}]}'
)


def _trozos(texto: str, maximo: int = MAX_CHARS_TROZO) -> list[str]:
    """Parte el texto por secciones «## » sin pasar de ``maximo`` caracteres."""
    if len(texto) <= maximo:
        return [texto]
    partes = re.split(r"(?m)^(?=## )", texto)
    out, actual = [], ""
    for p in partes:
        while len(p) > maximo:
            out.append(p[:maximo])
            p = p[maximo:]
        if len(actual) + len(p) > maximo and actual:
            out.append(actual)
            actual = ""
        actual += p
    if actual.strip():
        out.append(actual)
    return out


def leccion_extraible(lec: dict[str, Any]) -> bool:
    """Lecciones de lectura con contenido propio (sin anexos ni la unidad 0 de presentación)."""
    return (lec.get("tipo") or "texto") == "texto" and not lec.get("anexo") \
        and int(lec.get("unidad_orden") or 0) > 0 and len(lec.get("contenido") or "") >= 300


# Reglas o infracciones redactadas como término («Conducir sin licencia», «Paredes de al
# menos 1,70 metros»): no son conceptos de glosario.
_NO_CONCEPTO = re.compile(
    r"\bprohibid[oa]s?\b|^(?:no|conducir|circular|fumar|falta de|desobediencia|desobedecer|transitar|estacionar en|"
    r"manipulacion de (?:celular|telefono)|uso de (?:celular|telefono)|consumo de .+ al conducir)\b"
    r"|\b(?:al menos|maximo de|minimo de|mas de|menos de|hasta|cada) \d"
    r"|\bsin (?:licencia|placa|revision|silenciador|habilitacion|permiso|seguro)\b"
    r"|\d+(?:[.,]\d+)? ?(?:metros|m|km|cm|°c|horas|minutos|segundos|kg|toneladas|%)(?!\w)")


def es_no_concepto(termino: str) -> bool:
    t = " ".join(normalizar(termino).split())
    return not termino.isupper() and bool(_NO_CONCEPTO.search(t))


def validar_candidato(c: dict[str, Any], texto_plano: str) -> str | None:
    """Motivo de descarte o ``None`` si el término extraído por la IA es fiel a la lección."""
    from .faithfulness import unsupported_figures

    termino = str(c.get("termino") or "").strip()
    definicion = str(c.get("definicion") or "").strip()
    cita = str(c.get("cita") or "").strip()
    if not termino or not definicion or not cita:
        return "incompleto"
    if len(termino.split()) > MAX_PALABRAS_TERMINO or len(termino) > 80:
        return "termino_largo"
    if es_no_concepto(termino):
        return "no_concepto"
    if len(cita) < 20 or _plano(cita) not in texto_plano:
        return "cita_no_literal"
    formas = [termino, *[str(f) for f in (c.get("formas") or [])]]
    if not any(re.search(rf"(?<![a-z0-9ñ]){re.escape(_plano(f))}(?![a-z0-9ñ])", texto_plano)
               for f in formas if _plano(f)):
        return "termino_ausente"
    if unsupported_figures(definicion, cita):
        return "cifra_sin_respaldo"
    if len(definicion) > 500:
        return "definicion_larga"
    return None


def extraer_de_lecciones(
    curso: dict[str, Any],
    *,
    client: LLMClient | None = None,
    progreso: Callable[[str], None] | None = None,
    descartes: list | None = None,
    cache: dict | None = None,
    limite: int | None = None,
) -> list[dict[str, Any]]:
    """``cache`` (``{huella del trozo: candidatos}``) evita volver a pagar trozos ya
    procesados al re-correr; ``limite`` = máximo de lecciones (pruebas)."""
    import hashlib

    from .figure_markers import strip_markers

    cli = client or LLMClient(model=draft_model())
    codigo = _codigo(curso)
    out = []
    hechas = 0
    for lec in curso.get("lessons") or []:
        if not leccion_extraible(lec):
            continue
        if limite is not None and hechas >= limite:
            break
        hechas += 1
        contenido = lec.get("contenido") or ""
        plano = _plano(strip_markers(contenido)) + " " + _plano(contenido)
        n_ok = 0
        for trozo in _trozos(contenido):
            huella = hashlib.sha1(f"{cli.model}|{_SYSTEM_LECCION}|{trozo}".encode("utf-8")).hexdigest()[:20]
            candidatos = (cache or {}).get(huella)
            if candidatos is None:
                candidatos = []
                for _ in range(2):
                    try:
                        raw = cli.complete(system=_SYSTEM_LECCION, user=f"Lección: {lec.get('nombre')}\n\n{trozo}",
                                           max_tokens=6000, temperature=0.0)
                        candidatos = parse_json_object(raw).get("terminos") or []
                        if cache is not None:
                            cache[huella] = candidatos
                        break
                    except Exception:
                        candidatos = []
            for c in candidatos:
                if not isinstance(c, dict):
                    continue
                motivo = validar_candidato(c, plano)
                if motivo:
                    if descartes is not None:
                        descartes.append({"curso": codigo, "leccion": lec.get("nombre"),
                                          "termino": c.get("termino"), "motivo": motivo})
                    continue
                n_ok += 1
                out.append(_termino(
                    str(c["termino"]), str(c["definicion"]), "leccion",
                    {"tipo": "leccion", "curso": codigo, "leccion": lec.get("nombre"),
                     "unidad_orden": lec.get("unidad_orden"), "posicion": lec.get("posicion"),
                     "cita": str(c["cita"]).strip()},
                    formas=[str(f) for f in (c.get("formas") or []) if isinstance(f, str)],
                    categoria=taxonomy.resolve(c.get("categoria")) if c.get("categoria") else None,
                ))
        if progreso:
            progreso(f"  {codigo} · {lec.get('nombre')}: {n_ok} términos")
    return out


# ---------------------------------------------------------------------------
# 3b. Respaldo de la definición en la lección
# ---------------------------------------------------------------------------

MIN_RESPALDO = 0.6          # fracción de palabras de la definición presentes en la lección
_CONTEXTO_REDEF = 1500

_SYSTEM_REDEF = (
    "Eres editor de un glosario de un curso de conducción (Chile). Recibes un TÉRMINO y un EXTRACTO de la "
    "lección donde aparece. Redacta su definición (1-2 oraciones) usando SOLO palabras y datos del extracto: "
    "copia la redacción del extracto en lo posible, sin agregar nada de conocimiento general. La definición "
    "dice QUÉ ES el término (o para qué sirve); una regla sobre él («está prohibido…», «debe revisarse…») "
    "no lo define. Si el extracto no dice qué es, responde null. "
    'Responde SOLO JSON: {"definicion": "..."} o {"definicion": null}'
)


def _palabras_respaldo(texto: str) -> set[str]:
    return {_raiz(w) for w in _tokens(texto)}


def respaldo(definicion: str, texto: str) -> float:
    """Fracción de las palabras de contenido de la definición que están en el texto."""
    d = _palabras_respaldo(definicion)
    return len(d & _palabras_respaldo(texto)) / len(d) if d else 1.0


def _extracto(texto: str, cita: str) -> str:
    plano = " ".join(texto.split())
    i = normalizar(plano).find(normalizar(" ".join(cita.split()))[:60]) if cita else -1
    if i < 0:
        return plano[:2 * _CONTEXTO_REDEF]
    return plano[max(0, i - _CONTEXTO_REDEF): i + len(cita) + _CONTEXTO_REDEF]


def lecciones_por_nombre(cursos: list[dict[str, Any]]) -> dict[tuple[str, str], str]:
    return {(_codigo(c), lec.get("nombre")): lec.get("contenido") or ""
            for c in cursos for lec in c.get("lessons") or []}


def respaldar_definiciones(terminos: list[dict[str, Any]], cursos: list[dict[str, Any]], *,
                           client: LLMClient | None = None, cache: dict | None = None,
                           descartes: list | None = None, minimo: float = MIN_RESPALDO) -> list[dict[str, Any]]:
    """Las definiciones que la IA redactó desde una lección deben salir de esa lección:
    si menos de ``minimo`` de sus palabras están en el texto, se re-redacta desde el
    extracto (IA, cacheado) y se vuelve a medir; si sigue sin respaldo, el término se
    descarta. Sin ``client`` no re-redacta (solo descarta). Libro y guía no se tocan."""
    import hashlib

    from .faithfulness import unsupported_figures
    from .figure_markers import strip_markers

    textos = lecciones_por_nombre(cursos)
    out = []
    for t in terminos:
        f0 = t["fuentes"][0]
        if t["origen"] != "leccion" or f0.get("tipo") != "leccion":
            out.append(t)
            continue
        texto = strip_markers(textos.get((f0.get("curso"), f0.get("leccion")), ""))
        if not texto or respaldo(t["significado"], texto) >= minimo:
            out.append(t)
            continue
        nueva = None
        if client is not None:
            extracto = _extracto(texto, f0.get("cita") or "")
            huella = "redef:" + hashlib.sha1(f"{client.model!s}|{_SYSTEM_REDEF}|{t['termino']}|{extracto}"
                                            .encode("utf-8")).hexdigest()[:20]
            if cache is not None and huella in cache:
                nueva = cache[huella]
            else:
                try:
                    nueva = parse_json_object(client.complete(
                        system=_SYSTEM_REDEF, user=f"Término: {t['termino']}\n\nExtracto:\n{extracto}",
                        max_tokens=600, temperature=0.0)).get("definicion")
                    if cache is not None:
                        cache[huella] = nueva
                except Exception:
                    nueva = None
        if (isinstance(nueva, str) and len(nueva.split()) >= 3 and respaldo(nueva, texto) >= minimo
                and not unsupported_figures(nueva, texto)):
            nueva = " ".join(nueva.split())
            t["significado"] = nueva[0].upper() + nueva[1:]
            t["redefinido"] = True
            out.append(t)
        elif descartes is not None:
            descartes.append({"curso": f0.get("curso"), "leccion": f0.get("leccion"), "termino": t["termino"],
                              "motivo": "definicion_sin_respaldo"})
    return out


# ---------------------------------------------------------------------------
# 4. Fusión y sinónimos
# ---------------------------------------------------------------------------

def _unir(base: dict[str, Any], otro: dict[str, Any]) -> None:
    base["formas"] = _unicas([*base["formas"], *otro["formas"]])
    for f in otro["fuentes"]:
        if f not in base["fuentes"]:
            base["fuentes"].append(f)
    if not base.get("categoria") and otro.get("categoria"):
        base["categoria"] = otro["categoria"]
    if not base.get("ejemplo") and otro.get("ejemplo"):
        base["ejemplo"] = otro["ejemplo"]


def fusionar(terminos: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Une por clave canónica; define el de mayor prioridad (libro > guía > lección,
    y dentro del mismo origen, el primero en llegar)."""
    orden = sorted(enumerate(terminos), key=lambda x: (PRIORIDAD_ORIGEN.get(x[1]["origen"], 9), x[0]))
    por_clave: dict[str, dict] = {}
    for _, t in orden:
        k = clave(t["termino"])
        if k in por_clave:
            _unir(por_clave[k], t)
        else:
            por_clave[k] = {**t, "formas": list(t["formas"]), "fuentes": list(t["fuentes"])}
    return fusionar_por_forma(list(por_clave.values()))


MAX_GRUPO_FORMA = 4


def fusionar_por_forma(terminos: list[dict[str, Any]], ambiguos: list | None = None) -> list[dict[str, Any]]:
    """Une los términos que comparten una forma (sigla y nombre completo, «Bus» y «Bus
    o autobús»): si no, el enlace siempre iría a uno y el otro quedaría sin aparición.
    Grupos de más de ``MAX_GRUPO_FORMA`` (cadenas por formas genéricas) no se unen y se
    informan en ``ambiguos``. Define el de mayor prioridad (libro > guía > lección)."""
    padre = list(range(len(terminos)))

    def raiz(i):
        while padre[i] != i:
            padre[i] = padre[padre[i]]
            i = padre[i]
        return i

    por_forma: dict[str, int] = {}
    for i, t in enumerate(terminos):
        for f in t["formas"]:
            k = " ".join(normalizar(f).split())
            if k not in por_forma:
                por_forma[k] = i
            elif (a := raiz(por_forma[k])) != (b := raiz(i)):
                padre[max(a, b)] = min(a, b)
    grupos: dict[int, list[int]] = defaultdict(list)
    for i in range(len(terminos)):
        grupos[raiz(i)].append(i)
    out = []
    for miembros in grupos.values():
        if len(miembros) > MAX_GRUPO_FORMA:
            if ambiguos is not None:
                ambiguos.append([terminos[i]["termino"] for i in miembros])
            out += [terminos[i] for i in miembros]
            continue
        miembros.sort(key=lambda i: (PRIORIDAD_ORIGEN.get(terminos[i]["origen"], 9), i))
        base = terminos[miembros[0]]
        for i in miembros[1:]:
            _unir(base, terminos[i])
        out.append(base)
    return sorted(out, key=lambda t: normalizar(t["termino"]))


_SYSTEM_SINONIMOS = (
    "Recibes una lista numerada de términos de un glosario de conducción con su definición. "
    "Agrupa SOLO los que nombran EXACTAMENTE el mismo concepto (sinónimos, sigla y nombre completo, "
    "variante de redacción). No agrupes conceptos relacionados pero distintos (p. ej. «freno de mano» y "
    "«freno de servicio» son distintos). Responde SOLO JSON: {\"grupos\": [[1, 4], [7, 9]]} "
    "(lista vacía si no hay)."
)


def agrupar_sinonimos(terminos: list[dict[str, Any]], *, client: LLMClient | None = None,
                      lote: int = 120) -> list[dict[str, Any]]:
    """IA: une términos que son el mismo concepto (por letra inicial y lotes). Solo agrupa."""
    cli = client or LLMClient(model=draft_model())
    por_letra: dict[str, list[int]] = defaultdict(list)
    for i, t in enumerate(terminos):
        por_letra[normalizar(t["termino"])[:1]].append(i)
    absorbido: dict[int, int] = {}
    for idxs in por_letra.values():
        for ini in range(0, len(idxs), lote):
            grupo = idxs[ini:ini + lote]
            if len(grupo) < 2:
                continue
            lista = "\n".join(f"{n}. {terminos[i]['termino']}: {terminos[i]['significado'][:160]}"
                              for n, i in enumerate(grupo, start=1))
            try:
                grupos = parse_json_object(cli.complete(system=_SYSTEM_SINONIMOS, user=lista,
                                                        max_tokens=2000, temperature=0.0)).get("grupos") or []
            except Exception:
                continue
            for g in grupos:
                miembros = [grupo[n - 1] for n in g if isinstance(n, int) and 1 <= n <= len(grupo)]
                miembros = sorted(set(miembros), key=lambda i: (PRIORIDAD_ORIGEN.get(terminos[i]["origen"], 9), i))
                for m in miembros[1:]:
                    absorbido.setdefault(m, miembros[0])
    for m, base in absorbido.items():
        while base in absorbido:
            base = absorbido[base]
        _unir(terminos[base], terminos[m])
        terminos[base]["formas"] = _unicas([*terminos[base]["formas"], *_formas_de(terminos[m]["termino"])])
    return [t for i, t in enumerate(terminos) if i not in absorbido]


# ---------------------------------------------------------------------------
# 5. Categoría y cursos donde aparece
# ---------------------------------------------------------------------------

def apariciones(terminos: list[dict[str, Any]], cursos: list[dict[str, Any]]) -> dict[str, Counter]:
    """``{clave del término: Counter(categoría de las lecciones donde aparece)}`` y
    cursos (``__cursos__`` aparte)."""
    indice = construir_indice({"slug": clave(t["termino"]), "formas": t["formas"]} for t in terminos)
    cats: dict[str, Counter] = defaultdict(Counter)
    for curso in cursos:
        for lec in curso.get("lessons") or []:
            if (lec.get("tipo") or "texto") != "texto":
                continue
            for k in terminos_en_texto_plano(lec.get("contenido") or "", indice):
                cats[k][taxonomy.resolve(lec.get("categoria"))] += 1
                cats[k]["__curso__:" + _codigo(curso)] += 1
    return cats


_SYSTEM_CATEGORIAS = (
    "Clasifica cada término de un glosario de conducción (Chile) en UNA categoría de esta lista cerrada "
    "(texto exacto):\n" + "\n".join(f"- {c}" for c in taxonomy.CATEGORY_NAMES) + f"\n- {taxonomy.FALLBACK}\n"
    "Usa «" + taxonomy.FALLBACK + "» solo si ninguna encaja (p. ej. definiciones generales de la vía). "
    'Responde SOLO JSON: {"1": "categoría", "2": "categoría", ...}'
)


def clasificar_categorias(terminos: list[dict[str, Any]], *, client: LLMClient | None = None,
                          lote: int = 40) -> None:
    """IA: categoría de los términos que no la traen (los de libros y guías)."""
    cli = client or LLMClient(model=draft_model())
    pendientes = [t for t in terminos if not t.get("categoria")]
    for ini in range(0, len(pendientes), lote):
        grupo = pendientes[ini:ini + lote]
        lista = "\n".join(f"{n}. {t['termino']}: {t['significado'][:160]}" for n, t in enumerate(grupo, start=1))
        try:
            res =parse_json_object(cli.complete(system=_SYSTEM_CATEGORIAS, user=lista, max_tokens=2000,
                                                 temperature=0.0))
        except Exception:
            continue
        for n, t in enumerate(grupo, start=1):
            if cat := res.get(str(n)):
                t["categoria"] = taxonomy.resolve(cat)


def asignar_categorias(terminos: list[dict[str, Any]], cursos: list[dict[str, Any]]) -> None:
    """Categoría (si falta) = la de las lecciones donde más aparece; y ``cursos`` (códigos)."""
    cats = apariciones(terminos, cursos)
    for t in terminos:
        c = cats.get(clave(t["termino"]), Counter())
        t["cursos"] = sorted(k.split(":", 1)[1] for k in c if k.startswith("__curso__:"))
        if not t.get("categoria"):
            reales = [(k, n) for k, n in c.most_common() if not k.startswith("__curso__:") and k != taxonomy.FALLBACK]
            t["categoria"] = reales[0][0] if reales else taxonomy.FALLBACK


# ---------------------------------------------------------------------------
# 6. Imágenes
# ---------------------------------------------------------------------------

def figuras_de(cursos: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Figuras publicadas (con URL y pie/alt) de los cursos, sin repetir URL."""
    out, vistas = [], set()
    for curso in cursos:
        for lec in curso.get("lessons") or []:
            for r in lec.get("recursos") or []:
                meta = r.get("meta") or {}
                url = r.get("url") or ""
                if r.get("tipo") != "imagen" or not url.startswith("http") or url in vistas:
                    continue
                if meta.get("calidad") == "baja":        # se queda en la lección, no ilustra el glosario
                    continue
                pie = str(meta.get("pie") or r.get("titulo") or "").strip()
                alt = str(meta.get("alt") or "").strip()
                if not pie and not alt:
                    continue
                vistas.add(url)
                out.append({"url": url, "pie": pie, "alt": alt, "curso": _codigo(curso),
                            "leccion": lec.get("nombre"), "clave": r.get("clave"),
                            "anexo": bool(lec.get("anexo")), "tokens": _tokens(pie) | _tokens(alt),
                            "tokens_pie": _tokens(pie or alt)})
    return out


# Pie de una prohibición («No peatones», «Prohibido adelantar»): muestra lo contrario
# del concepto, salvo que el término mismo la nombre.
_NEGACION = re.compile(r"(?:^|[\s(«\"'])(?:no|prohibid[oa]s?|prohibicion)\s", re.I)


def candidatas_imagen(termino: dict[str, Any], figuras: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Figuras cuyo PIE contiene todas las palabras de alguna forma del término (el
    texto alternativo describe detalles y da falsos positivos); primero las de pie más
    corto (la figura ES el término) y las del anexo de señales."""
    formas = [_tokens(f) for f in termino["formas"]]
    formas = [f for f in formas if f]
    if not formas:
        return []
    negado = bool(_NEGACION.search(normalizar(termino["termino"])))
    cands = [fig for fig in figuras if any(f <= fig["tokens_pie"] for f in formas)
             and (negado or not _NEGACION.search(normalizar(fig["pie"] or fig["alt"])))]
    cands.sort(key=lambda fig: (len(fig["tokens_pie"]), not fig["anexo"]))
    return cands[:CANDIDATAS_IMAGEN]


_SYSTEM_IMAGENES = (
    "Para cada término de un glosario de conducción recibes figuras candidatas (descritas por su pie y texto "
    "alternativo). Elige la figura que mejor MUESTRA el concepto de forma reconocible, para usarla como imagen "
    "de ejemplo en su ficha. Vale que la figura muestre también otros elementos si el concepto se ve con "
    "claridad (p. ej. «Semáforo» → «Semáforo en rojo: detención obligatoria»; «Embrague» → un diagrama de la "
    "transmisión que lo rotula; «Luz baja» → el símbolo de luces bajas del tablero). Responde null si el "
    "concepto no se ve en la figura o solo la nombra como parte de otro concepto distinto (p. ej. «Camino» con "
    "una señal de «cruce de caminos»; «Detención» con «distancia de detención»; «Vía» con «trabajos en la "
    "vía»). Responde SOLO JSON: {\"1\": 2, \"2\": null, ...} (número de término → número de figura)."
)


def asignar_imagenes(terminos: list[dict[str, Any]], figuras: list[dict[str, Any]], *,
                     client: LLMClient | None = None, usar_ia: bool = True,
                     cache: dict | None = None) -> dict[str, int]:
    """Pone ``imagen {url, pie, curso, leccion, clave}`` en los términos con figura.

    Con IA: confirma entre las candidatas (respuesta cacheada por término + candidatas
    en ``cache``). Sin IA: solo si el pie coincide exacto con alguna forma (p. ej. «Ceda el paso»)."""
    import hashlib

    pendientes = []
    stats = Counter()
    for t in terminos:
        t.pop("imagen", None)
        cands = candidatas_imagen(t, figuras)
        if not cands:
            stats["sin_candidatas"] += 1
            continue
        exacta = next((c for c in cands if c["tokens_pie"] and any(_tokens(f) == c["tokens_pie"] for f in t["formas"])), None)
        if exacta is not None or not usar_ia:
            if exacta is not None:
                t["imagen"] = _imagen(exacta, "exacta")
                stats["exacta"] += 1
            else:
                stats["sin_confirmar"] += 1
            continue
        pendientes.append((t, cands))
    if not pendientes:
        return dict(stats)
    cli = client or LLMClient(model=draft_model())

    def huella(t, cands):
        txt = "|".join([str(cli.model), _SYSTEM_IMAGENES, t["termino"], t["significado"][:200],
                        *(c["url"] + c["pie"] for c in cands)])
        return "img:" + hashlib.sha1(txt.encode("utf-8")).hexdigest()[:20]

    cache = cache if cache is not None else {}
    nuevos = [(t, cands) for t, cands in pendientes if huella(t, cands) not in cache]
    for ini in range(0, len(nuevos), LOTE_IMAGENES):
        lote = nuevos[ini:ini + LOTE_IMAGENES]
        partes = []
        for n, (t, cands) in enumerate(lote, start=1):
            figs = "\n".join(f"   {k}) {c['pie']}" + (f" — {c['alt']}" if c["alt"] and c["alt"] != c["pie"] else "")
                             for k, c in enumerate(cands, start=1))
            partes.append(f"Término {n}: {t['termino']} — {t['significado'][:200]}\n{figs}")
        try:
            elegidas = parse_json_object(cli.complete(system=_SYSTEM_IMAGENES, user="\n\n".join(partes),
                                                      max_tokens=1500, temperature=0.0))
        except Exception:
            continue                                  # sin respuesta: no se cachea, se reintenta otra vez
        for n, (t, cands) in enumerate(lote, start=1):
            k = elegidas.get(str(n))
            cache[huella(t, cands)] = k if isinstance(k, int) and 1 <= k <= len(cands) else None
    for t, cands in pendientes:
        k = cache.get(huella(t, cands))
        if isinstance(k, int):
            t["imagen"] = _imagen(cands[k - 1], "ia")
            stats["ia"] += 1
        else:
            stats["ia_ninguna"] += 1
    return dict(stats)


def _imagen(fig: dict[str, Any], mapeo: str) -> dict[str, Any]:
    return {"url": fig["url"], "pie": fig["pie"] or fig["alt"], "curso": fig["curso"],
            "leccion": fig["leccion"], "clave": fig["clave"], "mapeo": mapeo}


# ---------------------------------------------------------------------------
# Reporte
# ---------------------------------------------------------------------------

def quitar_sin_aparicion(terminos: list[dict[str, Any]], descartes: list | None = None) -> list[dict[str, Any]]:
    """Un término extraído de una lección que no calza con el texto de ningún curso (la
    IA normalizó el nombre) nunca se enlaza: se descarta. Libro y guía se conservan."""
    out = []
    for t in terminos:
        if t["origen"] == "leccion" and not t.get("cursos"):
            if descartes is not None:
                f0 = t["fuentes"][0]
                descartes.append({"curso": f0.get("curso"), "leccion": f0.get("leccion"),
                                  "termino": t["termino"], "motivo": "sin_aparicion"})
            continue
        out.append(t)
    return out


def aplicar_revision(terminos: list[dict[str, Any]], revision: dict[str, Any],
                     descartes: list | None = None) -> dict[str, int]:
    """Decisiones humanas (``content_pipeline/glosario_revision.json``), por término (clave
    de fusión): ``quitar`` lo descarta, ``sin_imagen`` le saca la imagen. Modifica la lista."""
    quitar = {clave(x) for x in revision.get("quitar") or []}
    sin_imagen = {clave(x) for x in revision.get("sin_imagen") or []}
    stats = Counter()
    for t in list(terminos):
        k = clave(t["termino"])
        if k in quitar:
            terminos.remove(t)
            stats["quitados"] += 1
            if descartes is not None:
                descartes.append({"termino": t["termino"], "motivo": "revision"})
        elif k in sin_imagen and t.pop("imagen", None):
            stats["sin_imagen"] += 1
    return dict(stats)


def reporte(terminos: list[dict[str, Any]], descartes: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "terminos": len(terminos),
        "por_origen": dict(Counter(t["origen"] for t in terminos)),
        "por_categoria": dict(Counter(t.get("categoria") for t in terminos).most_common()),
        "con_imagen": sum(1 for t in terminos if t.get("imagen")),
        "sin_curso": [t["termino"] for t in terminos if not t.get("cursos")],
        "descartados": dict(Counter(d["motivo"] for d in descartes)),
    }

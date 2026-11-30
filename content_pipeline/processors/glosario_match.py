"""Qué términos del glosario aparecen en una lección (algoritmo puro, sin BD).

Contrato compartido con los clientes (ver «Términos del glosario» en
``docs/contenido_lecciones.md``). El port en JS es ``content_pipeline/review/glosario_md.js``
y ambos se comprueban contra ``content_pipeline/review/fixtures_glosario.json``.

Reglas:
- Comparación sin tildes ni mayúsculas, carácter a carácter (las posiciones del
  texto original se conservan).
- Una forma calza solo en límites de palabra (antes y después, un carácter que no
  sea letra ni dígito, o el borde del texto).
- En cada inicio de palabra se prueba primero la forma más larga; lo calzado se
  consume (una forma corta no se enlaza dentro de una larga ya calzada).
- Cada término se enlaza **una vez por lección** (su 1.ª aparición); las
  siguientes apariciones se consumen sin enlazar.
- Se recorren, en orden de documento, los tokens ``text``, ``strong`` y ``em`` de
  párrafos, listas, celdas de tabla (encabezado y filas) y el cuerpo de recuadros
  y citas. No se enlazan títulos (``heading``), títulos de recuadro o tabla,
  ``code`` ni ``link``, ni nada dentro de la sección ``## Fuente``.
- Formas de menos de 3 caracteres (normalizadas) no se enlazan.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable

from .content_blocks import parse_blocks, parse_inline

MIN_FORMA = 3
_TOKENS_ENLAZABLES = ("text", "strong", "em")


def _norm_char(c: str) -> str:
    n = "".join(x for x in unicodedata.normalize("NFD", c) if not unicodedata.combining(x)).lower()
    if len(n) == 1:
        return n
    low = c.lower()
    return low if len(low) == 1 else c


def normalizar(texto: str) -> str:
    """Sin tildes y en minúsculas, con el MISMO largo que el original."""
    return "".join(_norm_char(c) for c in str(texto or ""))


MAX_PALABRAS_FORMA = 6


def _raices(texto: str) -> set[str]:
    return {re.sub(r"(es|s)$", "", w) or w for w in re.findall(r"[^\W_]+", normalizar(texto))}


def forma_valida(termino: str, forma: str) -> bool:
    """¿Sirve `forma` para enlazar `termino`? (calidad de datos, no es parte del contrato JS).

    Descarta paráfrasis largas (más de ``MAX_PALABRAS_FORMA`` palabras) y los
    **fragmentos** del término: una forma cuyas palabras son un subconjunto estricto
    de las del término («seguro» de «Seguro del extintor», «señales» de «Falta de
    señales antes de virar») enlazaría la palabra común en todo el curso. Se aceptan
    siglas de hasta 6 letras («ABS»), el término sin su paréntesis («Sistema antibloqueo» de
    «Sistema antibloqueo (ABS)») y las alternativas de «A/B» o «A o B» de una palabra. Un término compuesto no admite alias de una sola palabra («preferencia»
    para «Derecho preferente de paso»)."""
    f = " ".join(str(forma or "").split())
    if not f or len(f.split()) > MAX_PALABRAS_FORMA:
        return False
    if " " not in f and f.replace(".", "").isupper() and 2 <= len(f) <= 6:
        return True
    base = re.sub(r"\([^)]*\)", " ", termino or "")
    if " " not in f and len(base.split()) > 1 and not any(_raices(f) == _raices(p) for p in re.split(r"/| o ", base)):
        return False          # alias de una palabra para un término compuesto: «preferencia», «estacionar»
    alternativas = [base]
    if "/" in base:
        alternativas += base.split("/")
    if re.fullmatch(r"\s*\S+ o \S+\s*", base):
        alternativas += base.split(" o ")
    rf = _raices(f)
    if any(rf == _raices(a) for a in alternativas):
        return True
    return not rf < _raices(base)


def _es_palabra(c: str) -> bool:
    return c.isalnum()


def _primera_palabra(norm: str, i: int = 0) -> str:
    j = i
    while j < len(norm) and _es_palabra(norm[j]):
        j += 1
    return norm[i:j]


def construir_indice(terminos: Iterable[dict[str, Any]]) -> dict[str, list[tuple[str, Any]]]:
    """``[{slug, formas}]`` → ``{primera palabra: [(forma normalizada, slug)]}``,
    cada lista de la forma más larga a la más corta (empate: alfabético, luego slug)."""
    indice: dict[str, list[tuple[str, Any]]] = {}
    vistos: set[tuple[str, Any]] = set()
    for t in terminos:
        clave = t["slug"]
        for forma in t.get("formas") or []:
            f = " ".join(normalizar(forma).split())
            if len(f) < MIN_FORMA or not _es_palabra(f[0]) or not _es_palabra(f[-1]):
                continue
            if (f, clave) in vistos:
                continue
            vistos.add((f, clave))
            indice.setdefault(_primera_palabra(f), []).append((f, clave))
    for lista in indice.values():
        lista.sort(key=lambda x: (-len(x[0]), x[0], str(x[1])))
    return indice


def segmentar(texto: str, indice: dict, enlazados: set) -> list[dict[str, Any]]:
    """Parte ``texto`` en ``[{v}]`` y ``[{v, termino: slug}]`` (1.ª aparición).

    ``enlazados`` (slugs ya enlazados en la lección) se actualiza en el lugar.
    """
    s = str(texto or "")
    norm = normalizar(s)
    out: list[dict[str, Any]] = []
    pos = i = 0
    n = len(norm)
    while i < n:
        if not _es_palabra(norm[i]) or (i > 0 and _es_palabra(norm[i - 1])):
            i += 1
            continue
        calzo = None
        for forma, clave in indice.get(_primera_palabra(norm, i), ()):
            fin = i + len(forma)
            if norm[i:fin] == forma and (fin >= n or not _es_palabra(norm[fin])):
                calzo = (fin, clave)
                break
        if calzo is None:
            i += 1
            continue
        fin, clave = calzo
        if clave not in enlazados:
            enlazados.add(clave)
            if i > pos:
                out.append({"v": s[pos:i]})
            out.append({"v": s[i:fin], "termino": clave})
            pos = fin
        i = fin
    if pos < n:
        out.append({"v": s[pos:]})
    return out


def _es_fuente(heading: dict) -> bool:
    return heading["level"] <= 2 and normalizar(heading["text"]).strip().startswith("fuente")


def _textos_enlazables(blocks: list[dict], estado: dict) -> Iterable[str]:
    for b in blocks:
        t = b["t"]
        if t == "heading":
            if b["level"] <= 2:
                estado["fuente"] = _es_fuente(b)
            continue
        if estado["fuente"]:
            continue
        if t == "paragraph":
            yield b["text"]
        elif t == "list":
            yield from b["items"]
        elif t == "table":
            yield from b["header"]
            for row in b["rows"]:
                yield from row
        elif t in ("callout", "quote"):
            yield from _textos_enlazables(b["blocks"], {"fuente": False})


def marcar_contenido(contenido: str, terminos: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recorre la lección como los clientes y devuelve los segmentos enlazados
    ``[{v, termino}]`` en orden (para fixtures y depuración)."""
    indice = construir_indice(terminos)
    enlazados: set = set()
    out = []
    for texto in _textos_enlazables(parse_blocks(contenido), {"fuente": False}):
        for tok in parse_inline(texto):
            if tok["t"] not in _TOKENS_ENLAZABLES:
                continue
            out.extend(seg for seg in segmentar(tok["v"], indice, enlazados) if "termino" in seg)
    return out


def terminos_en_contenido(contenido: str, terminos: Iterable[dict[str, Any]]) -> list[Any]:
    """Slugs de los términos que aparecen en la lección, en orden de 1.ª aparición."""
    return [seg["termino"] for seg in marcar_contenido(contenido, terminos)]


def terminos_en_texto_plano(texto: str, indice: dict) -> set:
    """Todos los términos de un texto plano (para indexar cursos; sin reglas de sección)."""
    enlazados: set = set()
    segmentar(texto, indice, enlazados)
    return enlazados

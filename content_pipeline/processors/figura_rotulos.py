"""Figuras con rótulos: imagen sin texto + capa de rótulos que dibuja el cliente.

Contrato en docs/contenido_lecciones.md («Figuras con rótulos»). Implementación de
referencia; el port 1:1 para los clientes es ``content_pipeline/review/figura_rotulos.js``
y ambos deben dar exactamente los casos de ``content_pipeline/review/fixtures_rotulos.json``
(regenerar con ``python -m content_pipeline.review.fixtures_rotulos``).

``LeccionRecurso.meta`` de una figura puede traer:

- ``base_sin_texto``: URL de la misma imagen sin los rótulos.
- ``rotulos``: ``[{t, x, y, w, h, size, color?, peso?, anchor?}]``. ``x, y`` = esquina
  superior izquierda de la caja del texto; ``w, h`` = su tamaño; ``size`` = tamaño de
  fuente. Todo en **fracción de la imagen** (x, w, size del ancho; y, h del alto), así
  escala con cualquier ancho. ``anchor`` = alineación del texto en su caja
  (``start|middle|end``, def. ``start``), ``peso`` = ``normal|bold`` (def. ``normal``),
  ``color`` = ``#rgb`` o ``#rrggbb`` (def. ``#000000``), ``g`` = grupo (entero >= 0): las
  líneas de un mismo rótulo de varias líneas, que en el modo leyenda llevan un solo número.

``url`` sigue siendo la imagen completa (con texto) para clientes sin soporte.
"""
from __future__ import annotations

import math
import re

MIN_PX = 11                 # bajo esto en pantalla, la figura pasa a modo leyenda
TOLERANCIA = 0.01           # margen para cajas que rozan el borde (redondeo del extractor)
BANDA_FILA = 25             # orden de lectura: filas de 1/25 del alto, luego de izquierda a derecha
ANCHORS = ("start", "middle", "end")
PESOS = ("normal", "bold")
_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
_CAMPOS_NUM = ("x", "y", "w", "h", "size")
_POSITIVOS = ("w", "h", "size")


def _es_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _r(v: float, dec: int = 2) -> float:
    """Redondeo half-up idéntico en JS (``Math.floor(v * f + 0.5) / f``)."""
    f = 10 ** dec
    return math.floor(v * f + 0.5) / f


def _errores_rotulo(r, n: int) -> list[str]:
    p = f"rótulo {n}"
    if not isinstance(r, dict):
        return [f"{p}: no es un objeto"]
    err = []
    t = r.get("t")
    if not isinstance(t, str) or not t.strip():
        err.append(f"{p}: falta el texto (t)")
    nums_ok = True
    for k in _CAMPOS_NUM:
        v = r.get(k)
        if not _es_num(v):
            err.append(f"{p}: {k} debe ser un número")
            nums_ok = False
        elif v < 0 or v > 1:
            err.append(f"{p}: {k} fuera de 0–1")
            nums_ok = False
        elif k in _POSITIVOS and v <= 0:
            err.append(f"{p}: {k} debe ser mayor que 0")
            nums_ok = False
    if nums_ok:
        if r["x"] + r["w"] > 1 + TOLERANCIA:
            err.append(f"{p}: se sale por la derecha")
        if r["y"] + r["h"] > 1 + TOLERANCIA:
            err.append(f"{p}: se sale por abajo")
    color = r.get("color")
    if color is not None and (not isinstance(color, str) or not _COLOR.match(color)):
        err.append(f"{p}: color inválido (#rgb o #rrggbb)")
    peso = r.get("peso")
    if peso is not None and peso not in PESOS:
        err.append(f"{p}: peso inválido (normal|bold)")
    anchor = r.get("anchor")
    if anchor is not None and anchor not in ANCHORS:
        err.append(f"{p}: anchor inválido (start|middle|end)")
    g = r.get("g")
    if g is not None and (not isinstance(g, int) or isinstance(g, bool) or g < 0):
        err.append(f"{p}: g inválido (entero >= 0)")
    return err


def validar(rotulos) -> list[str]:
    """Errores del arreglo de rótulos (vacío = válido). Numeración desde 1."""
    if not isinstance(rotulos, list):
        return ["rotulos debe ser una lista"]
    err = []
    for i, r in enumerate(rotulos):
        err.extend(_errores_rotulo(r, i + 1))
    return err


def _validos(rotulos) -> list[tuple[int, dict]]:
    if not isinstance(rotulos, list):
        return []
    return [(i, r) for i, r in enumerate(rotulos) if not _errores_rotulo(r, i + 1)]


def modo(rotulos, ancho_px, min_px=MIN_PX) -> str:
    """``capa`` si todos los rótulos válidos se ven a ≥ ``min_px`` con la figura a
    ``ancho_px`` de ancho; si alguno queda más chico, ``leyenda``."""
    for _i, r in _validos(rotulos):
        if r["size"] * ancho_px < min_px:
            return "leyenda"
    return "capa"


_CIFRA = re.compile(
    r"\d[\d.,\s]*\s*(?:m|metros|km/h|km|cm|mm|s|seg|segundos|%|kg|t)?|metros|km/h|segundos|[A-Za-z]{1,2}|.{1,3}",
    re.I)


def es_cifra(texto: str) -> bool:
    """Texto que es parte del dibujo y **no** va a la capa: un número o una medida («50»,
    «4 cm», «90 km/h», «1001»), la unidad de una escala («metros») o una letra suelta
    («S», «PE»). En la leyenda quedaría absurdo («0 · 0 · 100…»); en la imagen se entiende."""
    return bool(_CIFRA.fullmatch(texto.strip()))


def unir_lineas(lineas: list[str]) -> str:
    """Texto de un grupo para la leyenda. Una oración partida en líneas se une con espacio: la
    siguiente empieza en minúscula, la anterior termina en «:», o la anterior tiene 3 palabras o
    más y no cierra con «.», «!» o «?»; una palabra cortada con guion («ne-» + «cesario») se
    une sin guion. Líneas que son rótulos distintos («Verde» / «Paso», «… SRI.» / «XX: …») se
    unen con « · »."""
    out = ""
    for k, t in enumerate(lineas):
        if k == 0:
            out = t
            continue
        prev = lineas[k - 1].rstrip()
        c = t[:1]
        minuscula = c.isalpha() and c == c.lower() and c != c.upper()
        if prev.endswith("-") and minuscula:
            out = out.rstrip()[:-1] + t
            continue
        sigue = prev.endswith(":") or minuscula or (len(prev.split()) >= 3 and prev[-1:] not in ".!?")
        out += (" " if sigue else " · ") + t
    return out


def posiciones(rotulos, ancho_px, alto_px, min_px=MIN_PX) -> dict:
    """Dónde dibujar cada rótulo con la figura a ``ancho_px × alto_px``.

    Devuelve ``{modo, min_px, rotulos: [...]}``; los rótulos inválidos se omiten y los
    demás van en orden de lectura (filas de arriba abajo, luego de izquierda a derecha),
    numerados ``n`` desde 1 (los marcadores y la lista del modo leyenda; las líneas con el
    mismo ``g`` comparten número, ``marcador`` solo en la primera, y ``leyenda`` = ``[{n, t}]``
    con sus textos unidos por « · »). ``i`` = índice
    en el arreglo original. Px y % redondeados a 2 decimales; ``font_px`` = ``size ×
    ancho_px``; ``centro_*_px`` = posición del marcador numerado.
    """
    validos = _validos(rotulos)
    orden = sorted(validos, key=lambda p: (math.floor(p[1]["y"] * BANDA_FILA), p[1]["x"], p[0]))
    # Grupo = las líneas de un mismo rótulo (``g``): un solo número en la leyenda, con el
    # marcador en el centro de la unión de sus cajas; sin ``g``, cada rótulo es su grupo.
    clave = {i: ("g", r["g"]) if r.get("g") is not None else ("i", i) for i, r in orden}
    num: dict = {}
    for i, _r_ in orden:
        num.setdefault(clave[i], len(num) + 1)
    union: dict = {}
    for i, r in orden:
        n = num[clave[i]]
        x0, y0, x1, y1 = union.get(n, (r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"]))
        union[n] = (min(x0, r["x"]), min(y0, r["y"]), max(x1, r["x"] + r["w"]), max(y1, r["y"] + r["h"]))
    out, vistos, textos = [], set(), {}
    for i, r in orden:
        n = num[clave[i]]
        x, y, w, h = r["x"], r["y"], r["w"], r["h"]
        ux0, uy0, ux1, uy1 = union[n]
        textos.setdefault(n, []).append(r["t"])
        out.append({
            "n": n,
            "i": i,
            "t": r["t"],
            "marcador": n not in vistos,
            "left_pct": _r(x * 100),
            "top_pct": _r(y * 100),
            "width_pct": _r(w * 100),
            "height_pct": _r(h * 100),
            "x_px": _r(x * ancho_px),
            "y_px": _r(y * alto_px),
            "w_px": _r(w * ancho_px),
            "h_px": _r(h * alto_px),
            "centro_x_px": _r((ux0 + ux1) / 2 * ancho_px),
            "centro_y_px": _r((uy0 + uy1) / 2 * alto_px),
            "font_px": _r(r["size"] * ancho_px),
            "anchor": r.get("anchor") or "start",
            "peso": r.get("peso") or "normal",
            "color": r.get("color") or "#000000",
        })
        vistos.add(n)
    leyenda = [{"n": n, "t": unir_lineas(ts)} for n, ts in sorted(textos.items())]
    return {"modo": modo(rotulos, ancho_px, min_px), "min_px": min_px, "rotulos": out, "leyenda": leyenda}

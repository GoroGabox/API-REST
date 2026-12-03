"""Señales de tránsito: nombres y descripciones oficiales, tarjetas del libro B y fichas en PDF.

- ``entradas_libro``: «NOMBRE. descripción» del anexo de señales de ``libro_pro.pdf`` (p. 297-335).
- ``tarjetas``: las figuras del anexo del curso B son tarjetas del libro (señal arriba, línea
  divisoria, nombre abajo); ``separar_tarjetas`` corta las que vienen varias en una figura y
  ``quitar_rotulo`` deja solo la señal (el nombre pasa al texto).
- ``catalogo_fichas``: señales de un PDF de fichas (imagen con transparencia + nombre).
- ``buscar``: empareja nombres de forma estricta (una descripción equivocada es peor que ninguna).
"""
from __future__ import annotations

import re
import unicodedata

PAGINAS_LIBRO_PRO = (297, 335)
FUENTE_LIBRO_PRO = "Libro del Nuevo Conductor Profesional (CONASET), anexo «Señales de tránsito»"
SIM_MIN = 0.8                 # Jaccard mínimo entre nombres (además de la igualdad normalizada)
# «con»/«sin» no son vacías: CRUCE FERROVIARIO CON BARRERAS ≠ SIN BARRERAS
_VACIAS = {"de", "la", "el", "los", "las", "en", "a", "y", "o", "del", "al", "senal", "se", "por"}
_NOMBRE_RE = re.compile(r"^([A-ZÁÉÍÓÚÑÜ0-9][A-ZÁÉÍÓÚÑÜ0-9 ,“”\"()/\-–]{2,}?)\.(?:\s+|$)(.*)$")


# ---------------------------------------------------------------------------
# Nombres
# ---------------------------------------------------------------------------
def _sin_tildes(t: str) -> str:
    t = unicodedata.normalize("NFKD", t.lower())
    return "".join(c for c in t if not unicodedata.combining(c))


def palabras(t: str) -> list[str]:
    t = re.sub(r"[^a-z0-9 ]", " ", _sin_tildes(t))
    return [w for w in t.split() if w not in _VACIAS]


def clave_nombre(t: str) -> str:
    return " ".join(palabras(t))


def similitud(a: str, b: str) -> float:
    A, B = set(palabras(a)), set(palabras(b))
    return len(A & B) / len(A | B) if A and B else 0.0


_LADOS = re.compile(r"^(.*?)\s*\bA (LA )?DERECHA O (A )?(LA )?IZQUIERDA$")


def variantes(nombre: str) -> list[str]:
    """Nombres que cubre una entrada del libro: «CURVA A LA DERECHA O A LA IZQUIERDA» →
    «CURVA A LA DERECHA», «CURVA A LA IZQUIERDA»; «TELEFÉRICO/ ANDARIVEL» → cada parte;
    «INICIO Y FIN DE CICLOVÍA» → «INICIO DE CICLOVÍA», «FIN DE CICLOVÍA»; sin «SEÑAL» inicial."""
    n = nombre_visible(nombre)
    out = [n]
    m = _LADOS.match(n)
    if m:
        out += [f"{m.group(1)} A LA DERECHA".strip(), f"{m.group(1)} A LA IZQUIERDA".strip(),
                f"{m.group(1)} A DERECHA".strip(), f"{m.group(1)} A IZQUIERDA".strip()]
    if "/" in n:
        out += [p.strip() for p in n.split("/") if p.strip()]
    m = re.match(r"^(?:SEÑAL )?INICIO (?:DE )?(.+?) Y (?:SEÑAL )?FIN (?:DE )?(.+)$", n)
    if m:
        out += [f"INICIO DE {m.group(1)}", f"FIN DE {m.group(2)}"]
    m = re.match(r"^INICIO Y FIN (?:DE )?(.+)$", n)
    if m:
        out += [f"INICIO DE {m.group(1)}", f"FIN DE {m.group(1)}"]
    out += [re.sub(r"^SEÑAL ", "", x) for x in out if x.startswith("SEÑAL ")]
    return list(dict.fromkeys(out))


def buscar(nombre: str, candidatos: list[dict], campo: str = "nombre", minimo: float = SIM_MIN,
           alias: dict | None = None, familia: str | None = None):
    """El candidato con el mismo nombre (normalizado, contando las ``variantes`` del candidato y
    los ``alias`` revisados a mano) o, si no hay, el más parecido sobre ``minimo``.
    Devuelve ``(candidato | None, similitud)``."""
    if alias:
        nombre = alias.get(nombre_visible(nombre), nombre)
    k = clave_nombre(re.sub(r"^SEÑAL ", "", nombre_visible(nombre)))
    if not k:
        return None, 0.0
    iguales = [c for c in candidatos if any(clave_nombre(v) == k for v in variantes(c[campo]))]
    if iguales:
        # mismo nombre en dos familias (ALTURA MÁXIMA reglamentaria y de advertencia): la de la señal
        return next((c for c in iguales if familia and c.get("familia") == familia), iguales[0]), 1.0
    mejor, s = None, 0.0
    for c in candidatos:
        v = max(similitud(nombre, x) for x in variantes(c[campo]))
        if v > s:
            mejor, s = c, v
    return (mejor, s) if s >= minimo else (None, s)


def nombre_visible(t: str) -> str:
    """«CEDA EL PASO» como en el libro (mayúsculas, sin punto final ni espacios de más)."""
    return re.sub(r"\s+", " ", t).strip().rstrip(".").upper()


# ---------------------------------------------------------------------------
# libro_pro: «NOMBRE. descripción»
# ---------------------------------------------------------------------------
def _limpiar(t: str) -> str:
    t = t.replace("­", "").replace("‐", "-").replace("\t", " ")
    return re.sub(r"\s+", " ", t).strip()


def entradas_libro(doc, paginas: tuple[int, int] = PAGINAS_LIBRO_PRO) -> list[dict]:
    """Entradas del anexo de señales: una por línea que empieza con un NOMBRE en mayúsculas
    terminado en punto (cuerpo de 12 pt, junto a la imagen); las líneas siguientes de la misma
    columna son su descripción. ``doc`` es un ``fitz.Document``."""
    out: list[dict] = []
    seccion = ""
    for n in range(paginas[0], paginas[1] + 1):
        p = doc[n - 1]
        lineas = []
        for b in p.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                spans = [s for s in l["spans"] if s["text"].strip()]
                if spans:
                    lineas.append((l["bbox"], spans))
        lineas.sort(key=lambda t: (round(t[0][1]), t[0][0]))
        actual = None
        pendiente = ""                # nombre en mayúsculas que sigue en la línea siguiente
        for bbox, spans in lineas:
            crudo = "".join(s["text"] for s in spans)
            # «circu­» + «lar»: palabra partida (guion blando, o guion común si sigue minúscula)
            corta = crudo.rstrip().endswith(("­", "-"))
            texto = _limpiar(crudo)
            tam = max(s["size"] for s in spans)
            if pendiente:
                texto = pendiente + " " + texto
                pendiente = ""
            if tam < 13 and re.fullmatch(r"[A-ZÁÉÍÓÚÑÜ ,“”\"/\-–]+ (O|Y|DE|A|EN|LA|DEL)", texto):
                pendiente = texto      # «CURVA Y CONTRACURVA CERRADA A LA DERECHA O» + «A LA IZQUIERDA.»
                continue
            if tam >= 15:                      # subtítulo («Señales de prioridad», «Anexo»…)
                if tam < 30 and not re.match(r"^(Anexo|Señales de tránsito)$", texto):
                    seccion = texto
                actual = None
                continue
            m = _NOMBRE_RE.match(texto) if tam < 13 else None
            if m is None and tam < 13 and re.fullmatch(r"[A-ZÁÉÍÓÚÑÜ]{4,}( [A-ZÁÉÍÓÚÑÜ]+){0,3}", texto):
                m = _NOMBRE_RE.match(texto + ".")          # «BADÉN» sin punto
            if m and m.group(1) in ("IZQUIERDA", "DERECHA"):
                m = None
            if m and len(palabras(m.group(1))) >= 1 and m.group(1).upper() == m.group(1):
                actual = {"nombre": nombre_visible(m.group(1)), "texto": m.group(2).strip(), "pagina": n,
                          "seccion": seccion, "x": round(bbox[0])}
                out.append(actual)
            elif actual is not None and abs(bbox[0] - actual["x"]) < 40 and bbox[1] - _y_fin(actual) < 20:
                previo = actual["texto"]
                if actual.get("_corta") and texto[:1].islower():
                    previo, sep = previo.rstrip().rstrip("-"), ""
                else:
                    sep = " "
                actual["texto"] = (previo + sep + texto).strip()
            else:
                actual = None
            if actual is not None:
                actual["_y"] = bbox[3]
                actual["_corta"] = corta
    for e in out:
        e.pop("_y", None)
        e.pop("_corta", None)
        e.pop("x", None)
        e["familia"] = familia_de_pagina(e["pagina"])
    return out


def familia_de_pagina(n: int) -> str:
    """Familia de una entrada del anexo de libro_pro por su página (orden del libro)."""
    return "reglamentaria" if n <= 303 else "advertencia" if n <= 310 else "informativa"


def familia_por_color(img) -> str | None:
    """«advertencia» si la señal es mayormente amarilla o naranja (rombos, trabajos en la vía);
    si no, ``None`` (sin preferencia)."""
    import numpy as np

    from content_pipeline.media.mejora_raster import _plano

    a = np.asarray(_plano(img).convert("RGB")).astype(int)
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    amarillo = (r > 200) & (g > 90) & (b < 90)
    return "advertencia" if amarillo.mean() > 0.12 else None


def _y_fin(e: dict) -> float:
    return e.get("_y", 0)


# ---------------------------------------------------------------------------
# Tarjetas del libro B
# ---------------------------------------------------------------------------
def _gris(img):
    import numpy as np

    from content_pipeline.media.mejora_raster import _plano

    return np.asarray(_plano(img).convert("L")).astype(int)


def separar_tarjetas(img, min_hueco: int = 6) -> list[tuple[int, int]]:
    """Tramos horizontales ``(x0, x1)`` de cada tarjeta: las columnas completamente blancas
    de al menos ``min_hueco`` px separan una tarjeta de la siguiente."""
    a = _gris(img)
    blanca = (a > 235).all(axis=0)
    tramos, x0 = [], None
    for x, b in enumerate(blanca):
        if not b and x0 is None:
            x0 = x
        elif b and x0 is not None:
            tramos.append([x0, x])
            x0 = None
    if x0 is not None:
        tramos.append([x0, len(blanca)])
    # une tramos separados por huecos chicos (blancos dentro de una misma tarjeta)
    unidos: list[list[int]] = []
    for t in tramos:
        if unidos and t[0] - unidos[-1][1] < min_hueco:
            unidos[-1][1] = t[1]
        else:
            unidos.append(t)
    ancho = a.shape[1]
    unidos = [t for t in unidos if t[1] - t[0] >= ancho * 0.12]
    return [tuple(t) for t in unidos] or [(0, ancho)]


def linea_divisoria(img) -> int | None:
    """Fila de la línea que separa la señal del nombre (oscura en ≥ 80 % del ancho, en la mitad
    inferior); ``None`` si la tarjeta no la tiene."""
    a = _gris(img)
    h = a.shape[0]
    filas = (a < 140).mean(axis=1)
    for y in range(int(h * 0.45), int(h * 0.95)):
        if filas[y] >= 0.8:
            return y
    return None


def _recortar_blanco(img, margen: float = 0.04):
    import numpy as np

    a = _gris(img)
    ys, xs = np.where(a < 235)
    if len(xs) == 0:
        return img
    from PIL import Image

    m = round(max(xs.max() - xs.min(), ys.max() - ys.min()) * margen)
    rec = img.convert("RGB").crop((xs.min(), ys.min(), xs.max() + 1, ys.max() + 1))
    out = Image.new("RGB", (rec.width + 2 * m, rec.height + 2 * m), "white")   # margen blanco parejo
    out.paste(rec, (m, m))
    return out


def quitar_rotulo(img):
    """Solo la señal de una tarjeta: corta sobre la línea divisoria, quita el marco gris y el
    blanco sobrante (con un margen). Devuelve ``(imagen, tenia_rotulo)``."""
    import numpy as np

    y = linea_divisoria(img)
    if y is None:
        return _recortar_blanco(img), False
    a = _gris(img)
    # marco: columnas/filas oscuras casi completas cerca de los bordes
    sup = a[:y]
    cols = (sup < 140).mean(axis=0)
    x0 = next((x + 1 for x in range(min(12, len(cols))) if cols[x] >= 0.8), 0)
    while x0 < len(cols) and cols[x0] >= 0.8:
        x0 += 1
    x1 = len(cols)
    for x in range(len(cols) - 1, max(len(cols) - 13, 0), -1):
        if cols[x] >= 0.8:
            x1 = x
    filas = (sup < 140).mean(axis=1)
    y0 = 0
    for yy in range(min(12, len(filas))):
        if filas[yy] >= 0.8:
            y0 = yy + 1
    # el hueco blanco bajo el marco, para no dejar restos de la línea
    interior = img.crop((x0 + 2, y0 + 2, x1 - 2, y - 2))
    rec = _recortar_blanco(interior)
    if np.asarray(rec).size == 0:
        return _recortar_blanco(img), False
    return rec, True


def texto_tarjeta(page, bbox, x_frac: tuple[float, float] = (0.0, 1.0)) -> str:
    """Nombre impreso en la tarjeta (texto del PDF dentro del recorte; ``x_frac`` acota a una
    tarjeta cuando la figura trae varias)."""
    import fitz

    r = fitz.Rect(bbox)
    r = fitz.Rect(r.x0 + r.width * x_frac[0], r.y0, r.x0 + r.width * x_frac[1], r.y1)
    return nombre_visible(page.get_text("text", clip=r).replace("\n", " "))


# ---------------------------------------------------------------------------
# PDF de fichas
# ---------------------------------------------------------------------------
def catalogo_fichas(doc) -> list[dict]:
    """Cada ficha: imagen (``fitz.Pixmap`` RGBA convertida a PNG) + nombre (título de ≥ 14 pt a la
    derecha de la imagen) + sección (página divisoria «Señales de tránsito / <sección>»)."""
    import fitz

    seccion = ""
    out: list[dict] = []
    for i, p in enumerate(doc):
        txt = p.get_text()
        if "Señales de tránsito" in txt and len(txt) < 80:
            seccion = " ".join(l.strip() for l in txt.splitlines()[1:] if l.strip() and "Señales de" not in l)
            continue
        spans = []
        for b in p.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                for s in l["spans"]:
                    if s["text"].strip():
                        spans.append((fitz.Rect(s["bbox"]), s["text"], s["size"]))
        for info in p.get_image_info(xrefs=True):
            r = fitz.Rect(info["bbox"])
            if not info["xref"] or not 80 <= r.width <= 200:
                continue                          # nº de página, fondos de tarjeta, portada
            fila = [s for s in spans if s[0].x0 > r.x1 and s[0].y0 >= r.y0 - 15 and s[0].y1 <= r.y1 + 15]
            nombre = " ".join(s[1].strip() for s in fila if s[2] >= 14)
            if not nombre:
                continue
            pix = fitz.Pixmap(doc, info["xref"])
            sm = doc.xref_get_key(info["xref"], "SMask")
            if sm[0] == "xref":
                pix = fitz.Pixmap(pix, fitz.Pixmap(doc, int(sm[1].split()[0])))
            if pix.n - pix.alpha > 3:
                pix = fitz.Pixmap(fitz.csRGB, pix)
            out.append({"nombre": re.sub(r"\s+", " ", nombre).strip(), "seccion": seccion, "pagina": i + 1,
                        "png": pix.tobytes("png"), "ancho": pix.width, "alto": pix.height})
    return out

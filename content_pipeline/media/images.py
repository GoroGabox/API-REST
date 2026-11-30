"""Figuras del libro (PDF / Word) → mapeo a las lecciones del plan.

El pipeline de texto pierde lo que el libro enseña con imágenes (señales, tableros,
maniobras). Este módulo:

1. **Extrae figuras**:
   - PDF (PyMuPDF): por página, imágenes con área relevante; descarta logos/cabeceras
     (mismo xref en muchas páginas), divisorias de capítulo (imagen a página completa
     sin cuerpo) y duplicados; une imágenes contiguas (mosaicos, señal + rótulo) en
     UNA figura y la **renderiza recortada** (``get_pixmap(clip=…)``), lo que cubre
     igual imágenes inline, CMYK, con máscara o recortadas.
   - Word: recorre el documento en orden; cada ``a:blip`` (o ``v:imagedata``) se
     resuelve a ``word/media/*`` y queda ubicada EXACTAMENTE entre dos párrafos.
2. **Anclas**: texto vecino antes/después de la figura (y un pie corto si el libro
   lo trae) → sirven para ubicarla en la lección cuyo ``texto`` fuente las contiene.
3. **Mapeo** (``map_figures_to_plan``): por ancla de texto; respaldo por página (PDF)
   o por unidad del archivo (Word); si no hay evidencia queda ``sin_leccion``.
4. **Descripción opcional con IA** (``describe_figures_llm``, visión): pie + alt-text
   y descarte de imágenes decorativas. Best-effort.
"""
from __future__ import annotations

import base64
import hashlib
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from content_pipeline.processors.outline import _norm
from content_pipeline.processors.visual_pages import _IMG_MIN_AREA, _MIN_BODY_CHARS

# Un xref presente en más de esta fracción de páginas es logo / cabecera / fondo.
_REPEATED_RATIO = 0.3
# Distancia (pt) bajo la cual dos imágenes de la misma página son UNA figura.
_MERGE_GAP = 8.0
# Una figura que cubre esta fracción de la página en una página sin cuerpo = divisoria.
_DIVIDER_AREA = 0.7
_DPI = 170
_MAX_PNG_BYTES = 250_000
# Pie del libro: bloque corto pegado a la figura.
_CAPTION_MAX_WORDS = 25
_CAPTION_GAP = 20.0
# Anclas: bloques de cuerpo (no rótulos) y cuántos tomar a cada lado de la figura.
_ANCHOR_MIN_WORDS = 6
_ANCHOR_BLOCKS = 3
# Rótulo de una anotación (callout) que se incluye dentro de la figura.
_LABEL_MAX_WORDS = 12
# Word: imágenes más chicas que esto (px) son viñetas / íconos de formato.
_DOCX_MIN_PX = 40
_EMU_PER_PX = 9525
_WEB_EXT = {"png", "jpg", "jpeg", "gif", "webp"}
# Ventanas de palabras para buscar un ancla en el texto de la lección.
_NEEDLE_WORDS = 8

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
_V = "{urn:schemas-microsoft-com:vml}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_PKG_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


@dataclass
class Figura:
    data: bytes
    ext: str
    ancho: int
    alto: int
    orden: int                       # posición global en el libro
    origen: str                      # pdf | docx
    pagina: int | None = None
    bbox: tuple[float, float, float, float] | None = None
    archivo: int = 0                 # índice de archivo (carpeta de capítulos)
    ancla_antes: str = ""
    ancla_despues: str = ""
    pie_libro: str = ""
    hash: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.hash:
            self.hash = hashlib.sha1(self.data).hexdigest()

    @property
    def media_type(self) -> str:
        return "image/jpeg" if self.ext in ("jpg", "jpeg") else f"image/{self.ext}"


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------
def _merge_rects(rects: list, gap: float = _MERGE_GAP) -> list:
    """Une rectángulos que se solapan o quedan a menos de ``gap`` pt."""
    import fitz

    out = [fitz.Rect(r) for r in rects]
    merged = True
    while merged:
        merged = False
        for i in range(len(out)):
            grown = fitz.Rect(out[i].x0 - gap, out[i].y0 - gap, out[i].x1 + gap, out[i].y1 + gap)
            for j in range(i + 1, len(out)):
                if grown.intersects(out[j]):
                    out[i] = out[i] | out[j]
                    del out[j]
                    merged = True
                    break
            if merged:
                break
    return sorted(out, key=lambda r: (round(r.y0), r.x0))


def _expand_with_annotations(rect, drawings: list, blocks: list[tuple], page_rect):
    """Amplía la figura con sus anotaciones vectoriales: trazos (flechas, líneas guía)
    que tocan la imagen y rótulos cortos (≤ ``_LABEL_MAX_WORDS``) pegados a ESOS trazos
    (callouts). Un texto pegado a la imagen sin trazo es el pie, y queda fuera. Sin
    esto, un tablero con rótulos queda recortado sin sus explicaciones."""
    import fitz

    region = fitz.Rect(rect)
    page_area = page_rect.width * page_rect.height or 1.0
    trazos: list = []
    for _ in range(2):                                   # trazo → rótulo → trazo encadenado
        grown = fitz.Rect(region.x0 - 4, region.y0 - 4, region.x1 + 4, region.y1 + 4)
        for d in drawings:
            if d.get_area() < page_area * 0.4 and grown.intersects(d) and not region.contains(d):
                region |= d
                trazos.append(d)
        for b in blocks:
            br = fitz.Rect(b[:4])
            cerca = fitz.Rect(br.x0 - 6, br.y0 - 6, br.x1 + 6, br.y1 + 6)
            if (len(b[4].split()) <= _LABEL_MAX_WORDS and not region.contains(br)
                    and any(cerca.intersects(t) for t in trazos)):
                region |= br
    return region & page_rect


def _ruido_key(text: str) -> str:
    """Clave de cabecera/pie de página: sin dígitos ("16 Libro del…" = "18 Libro del…")."""
    return re.sub(r"\d+", "#", _norm(text))


def _es_pie(text: str) -> bool:
    t = text.strip()
    # Un pie no es un número suelto, una viñeta ni una frase que introduce otra ("…:").
    return bool(t) and not t.isdigit() and not t.endswith(":") and not re.match(r"^([•·●▪◦\-–—*]|\d{1,2}[.)])\s", t)


def _pos_key(bbox) -> tuple:
    """Posición/tamaño redondeados: la misma banda o logo en muchas páginas."""
    return tuple(round(v / 4) for v in bbox)


def _inner_label(blocks: list[tuple], region, img_rects: list, ruido: set[str]) -> str:
    """Nombre dentro de la figura ampliada (p. ej. la tarjeta de una señal con su
    rótulo): 1-2 bloques cortos dentro de la región y fuera de las imágenes."""
    import fitz

    labels = []
    for b in blocks:
        br = fitz.Rect(b[:4])
        if not br.get_area() or (br & region).get_area() / br.get_area() < 0.5:
            continue
        if any(br.intersects(r) for r in img_rects) or _ruido_key(b[4]) in ruido or not _es_pie(b[4]):
            continue
        labels.append((br.y0, br.x0, _clean_block(b[4])))
    texto = " ".join(t for *_k, t in sorted(labels))
    return texto if 0 < len(labels) <= 2 and len(texto.split()) <= _CAPTION_MAX_WORDS else ""


def _clean_block(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("­", "")).strip()


def _pdf_anchors(blocks: list[tuple], rect, ruido: set[str]) -> tuple[str, str, str]:
    """(antes, después, pie) desde los bloques de texto de la página.

    Las anclas usan solo bloques de CUERPO (≥ ``_ANCHOR_MIN_WORDS`` palabras, no repetidos
    entre páginas como cabeceras/pies): hasta ``_ANCHOR_BLOCKS`` a cada lado, del más
    lejano al más cercano (antes) y del más cercano al más lejano (después). El pie es el
    bloque corto pegado bajo la figura, aunque no sea cuerpo.
    """
    import fitz

    fuera = []
    for b in blocks:
        br = fitz.Rect(b[:4])
        inter = (br & rect).get_area() if br.intersects(rect) else 0.0
        if br.get_area() and inter / br.get_area() > 0.5:
            continue                         # texto dentro de la figura (rótulos del dibujo)
        fuera.append((br, _clean_block(b[4])))
    arriba = sorted([(br, t) for br, t in fuera if br.y1 <= rect.y0 + 2 and t], key=lambda x: -x[0].y1)
    abajo = sorted([(br, t) for br, t in fuera if br.y0 >= rect.y1 - 2 and t], key=lambda x: x[0].y0)

    def cuerpo(t: str) -> bool:
        return len(t.split()) >= _ANCHOR_MIN_WORDS and _ruido_key(t) not in ruido

    antes = [t for _br, t in arriba if cuerpo(t)][:_ANCHOR_BLOCKS]
    despues = [t for _br, t in abajo if cuerpo(t)][:_ANCHOR_BLOCKS]
    pie = ""
    if abajo:
        br, t = abajo[0]
        if (br.y0 - rect.y1 <= _CAPTION_GAP and len(t.split()) <= _CAPTION_MAX_WORDS
                and _ruido_key(t) not in ruido and _es_pie(t)):
            pie = t
    return " ".join(reversed(antes)), " ".join(despues), pie


def extract_pdf_figures(path: str | Path, *, dpi: int = _DPI) -> tuple[list[Figura], Counter]:
    """Figuras relevantes del PDF (renderizadas) + conteo de descartes por motivo."""
    import fitz

    descartes: Counter = Counter()
    figs: list[Figura] = []
    seen: set[str] = set()
    with fitz.open(str(path)) as doc:
        n = len(doc)
        infos = {}
        xref_pages: dict[int, set[int]] = defaultdict(set)
        pos_pages: dict[tuple, set[int]] = defaultdict(set)   # inline (sin xref): por posición
        for pno, page in enumerate(doc, start=1):
            infos[pno] = page.get_image_info(xrefs=True)
            for i in infos[pno]:
                if i.get("xref"):
                    xref_pages[i["xref"]].add(pno)
                pos_pages[_pos_key(i["bbox"])].add(pno)
        umbral = max(3, _REPEATED_RATIO * n)
        repeated = {x for x, pgs in xref_pages.items() if n >= 4 and len(pgs) > umbral}
        repeated_pos = {k for k, pgs in pos_pages.items() if n >= 4 and len(pgs) > umbral}
        # Bloques de texto repetidos en ≥3 páginas = cabeceras / pies (no sirven de ancla).
        texto_pags: dict[str, set[int]] = defaultdict(set)
        for pno, page in enumerate(doc, start=1):
            if infos[pno]:
                for b in page.get_text("blocks"):
                    if len(b) > 6 and b[6] == 0 and b[4].strip():
                        texto_pags[_ruido_key(b[4])].add(pno)
        ruido = {t for t, pgs in texto_pags.items() if len(pgs) >= 3}

        for pno, page in enumerate(doc, start=1):
            area = page.rect.width * page.rect.height or 1.0
            rects = []
            for i in infos[pno]:
                r = fitz.Rect(i["bbox"]) & page.rect
                if r.is_empty or r.get_area() < area * _IMG_MIN_AREA:
                    descartes["pequena"] += 1
                    continue
                if i.get("xref") in repeated or _pos_key(i["bbox"]) in repeated_pos:
                    descartes["repetida"] += 1
                    continue
                rects.append(r)
            if not rects:
                continue
            chars = len(page.get_text("text").strip())
            blocks = [b for b in page.get_text("blocks") if len(b) > 6 and b[6] == 0 and b[4].strip()]
            drawings = [fitz.Rect(d["rect"]) for d in page.get_drawings() if d.get("rect")]
            regiones = []
            for rect in _merge_rects(rects):
                if rect.get_area() >= area * _DIVIDER_AREA and chars < _MIN_BODY_CHARS:
                    descartes["divisoria"] += 1
                    continue
                regiones.append(_expand_with_annotations(rect, drawings, blocks, page.rect))
            # Imágenes de una misma infografía terminan en la misma región: se unen.
            for rect in _merge_rects(regiones, gap=0):
                pix = page.get_pixmap(clip=rect, dpi=dpi)
                data, ext = pix.tobytes("png"), "png"
                if len(data) > _MAX_PNG_BYTES:
                    data, ext = pix.tobytes("jpg", jpg_quality=85), "jpg"
                h = hashlib.sha1(data).hexdigest()
                if h in seen:
                    descartes["duplicada"] += 1
                    continue
                seen.add(h)
                antes, despues, pie = _pdf_anchors(blocks, rect, ruido)
                pie = pie or _inner_label(blocks, rect, rects, ruido)
                figs.append(Figura(data=data, ext=ext, ancho=pix.width, alto=pix.height,
                                   orden=len(figs) + 1, origen="pdf", pagina=pno,
                                   bbox=tuple(round(v, 1) for v in rect), hash=h,
                                   ancla_antes=antes, ancla_despues=despues, pie_libro=pie))
    return figs, descartes


# ---------------------------------------------------------------------------
# Rótulos (capa de texto) de una figura del PDF
# ---------------------------------------------------------------------------
_ROTULO_VISIBLE = 0.6     # fracción mínima del alto de una línea dentro del recorte
_VERSALITAS = re.compile(r"[-_]SC\d*$|SmallCap|Caps", re.I)   # el PDF guarda minúsculas; se ven mayúsculas


def _lineas_rotulo(page, bbox) -> list[dict]:
    """Líneas horizontales de texto dentro del recorte: ``{t, rect, size, color, bold}``.

    Une los spans de una línea (texto concatenado, caja unida, tamaño y color del span
    más largo). Las líneas giradas se omiten: el contrato de rótulos no tiene rotación,
    así que quedan en la imagen."""
    import fitz

    clip = fitz.Rect(bbox)
    out = []
    for nb, b in enumerate(page.get_text("dict", clip=clip).get("blocks", [])):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            dx, dy = ln.get("dir", (1, 0))
            if abs(dy) > 0.01 or dx <= 0:
                continue
            spans = [s for s in ln.get("spans", []) if s.get("text", "").strip()]
            if not spans:
                continue
            texto = re.sub(r"\s+", " ", "".join(
                s["text"].upper() if _VERSALITAS.search(s.get("font", "")) else s["text"]
                for s in ln["spans"])).strip()
            texto = re.sub(r"­$", "-", texto).replace("­", "")   # guion blando: visible solo al cortar
            completo = fitz.Rect()
            for s in spans:
                completo |= fitz.Rect(s["bbox"])
            rect = completo & clip
            if rect.is_empty or not texto:
                continue
            # Línea cortada por el borde del recorte (ya se ve cortada en la figura): queda en
            # la imagen; como rótulo se superpondría con la línea vecina.
            if rect.height < completo.height * _ROTULO_VISIBLE:
                continue
            mayor = max(spans, key=lambda s: len(s["text"].strip()))
            bold = bool(mayor.get("flags", 0) & 16) or "bold" in mayor.get("font", "").lower()
            out.append({"t": texto, "rect": rect, "size": float(mayor["size"]), "bloque": nb,
                        "color": f"#{int(mayor.get('color', 0)) & 0xFFFFFF:06x}", "bold": bold,
                        "spans": [fitz.Rect(s["bbox"]) for s in spans]})
    return out


def rotulos_pdf(page, bbox, lineas: list[dict] | None = None) -> list[dict]:
    """Rótulos de la figura ``bbox`` de ``page`` según ``figura_rotulos`` (fracción del recorte).

    ``x, w, size`` en fracción del ancho; ``y, h`` del alto. Una línea de texto = un rótulo.
    ``lineas`` (de ``clasificar_textos``) limita la capa a esas líneas; por defecto, todas."""
    import fitz

    from content_pipeline.processors.figura_rotulos import _r

    clip = fitz.Rect(bbox)
    W, H = clip.width or 1.0, clip.height or 1.0
    rot = []
    if lineas is None:
        lineas = _lineas_rotulo(page, clip)
    for ln in lineas:
        r = ln["rect"]
        x, y = max(0.0, (r.x0 - clip.x0) / W), max(0.0, (r.y0 - clip.y0) / H)
        w, h = min(r.width / W, 1 - x), min(r.height / H, 1 - y)
        item = {"t": ln["t"], "x": _r(x, 4), "y": _r(y, 4), "w": max(_r(w, 4), 0.0001),
                "h": max(_r(h, 4), 0.0001), "size": max(_r(ln["size"] / W, 4), 0.0001)}
        if ln["color"] != "#000000":
            item["color"] = ln["color"]
        if ln["bold"]:
            item["peso"] = "bold"
        rot.append(item)
    _grupos_por_bloque(rot, lineas)
    return rot


def _grupos_por_bloque(rot: list[dict], lineas: list[dict]) -> None:
    """``g`` = las líneas de un mismo rótulo: mismo bloque de texto del PDF, una debajo de
    la otra (hueco menor que media línea). En el modo leyenda llevan un solo número."""
    grupo = list(range(len(rot)))
    for i in range(1, len(rot)):
        a, b = lineas[i - 1], lineas[i]
        hueco = b["rect"].y0 - a["rect"].y1
        if a["bloque"] == b["bloque"] and -a["rect"].height * 0.5 < hueco < a["rect"].height * 0.5:
            grupo[i] = grupo[i - 1]
    tam: dict[int, int] = {}
    for g in grupo:
        tam[g] = tam.get(g, 0) + 1
    ids: dict[int, int] = {}
    for i, g in enumerate(grupo):
        if tam[g] > 1:
            rot[i]["g"] = ids.setdefault(g, len(ids))


AMPLIAR_MAX = 0.15     # cuánto puede crecer el recorte por lado para no cortar un rótulo


def ampliar_por_texto_cortado(page, bbox, max_frac: float = AMPLIAR_MAX):
    """Recorte ampliado para que entren completas las líneas de texto que el recorte corta
    en su borde (rótulos de la figura que el extractor dejó a medias). Cada lado crece a lo
    sumo ``max_frac`` de la medida del recorte; una línea que exigiría más se ignora (es
    texto del cuerpo de la página, no de la figura). Devuelve el mismo bbox si no hay nada."""
    import fitz

    clip = fitz.Rect(bbox)
    lim = fitz.Rect(clip.x0 - clip.width * max_frac, clip.y0 - clip.height * max_frac,
                    clip.x1 + clip.width * max_frac, clip.y1 + clip.height * max_frac) & page.rect
    nuevo = fitz.Rect(clip)
    for b in page.get_text("dict").get("blocks", []):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            dx, dy = ln.get("dir", (1, 0))
            spans = [sp for sp in ln.get("spans", []) if sp.get("text", "").strip()]
            if abs(dy) > 0.01 or dx <= 0 or not spans:
                continue
            r = fitz.Rect()
            for sp in spans:
                r |= fitz.Rect(sp["bbox"])
            dentro = r & clip
            if dentro.is_empty or clip.contains(r) or dentro.get_area() < r.get_area() * 0.15:
                continue
            if lim.contains(r):
                nuevo |= r
    return nuevo if nuevo != clip else clip


# ---------------------------------------------------------------------------
# Qué texto de la figura va a la capa
# ---------------------------------------------------------------------------
# El recorte de una figura del libro suele traer, además de los rótulos del dibujo, el cuadro
# de texto en que está (prosa del libro), el título de la infografía y las cifras de una escala.
# Solo los rótulos van a la capa; la prosa y el título se recortan fuera; las cifras se quedan.
CLASES_TEXTO = ("rotulo", "cifra", "titulo", "prosa")
ZONA_MAX = 0.85            # si el dibujo ocupa más que esto del recorte, el recorte no cambia
ZONA_PIERDE_MAX = 0.15     # lo más que se puede perder del dibujo al dejar fuera la prosa


def _mayusculas(t: str) -> bool:
    letras = [c for c in t if c.isalpha()]
    return len(letras) >= 3 and sum(c.isupper() for c in letras) / len(letras) >= 0.7


def _grupos_texto(lineas: list[dict]) -> list[dict]:
    """Párrafos o rótulos de varias líneas: líneas seguidas, una bajo otra, que se solapan en
    x, del mismo tamaño y caja (el PDF a veces deja cada línea en su propio bloque). Una línea
    que termina en «.», «:»… y cambia de bloque cierra el grupo."""
    import fitz

    gs: list[dict] = []
    for ln in lineas:
        if gs:
            a = gs[-1]["lineas"][-1]
            ra, rb = a["rect"], ln["rect"]
            hueco = rb.y0 - ra.y1
            solape = min(ra.x1, rb.x1) - max(ra.x0, rb.x0)
            mismo = abs(a["size"] - ln["size"]) <= 0.15 * a["size"] and _mayusculas(a["t"]) == _mayusculas(ln["t"])
            corte = a["bloque"] != ln["bloque"] and re.search(r"[.:!?]$", a["t"])
            if mismo and not corte and solape >= 0.5 * min(ra.width, rb.width) \
                    and -ra.height * 0.5 < hueco < ra.height * 0.5:
                gs[-1]["lineas"].append(ln)
                gs[-1]["rect"] |= rb
                continue
        gs.append({"lineas": [ln], "rect": fitz.Rect(ln["rect"])})
    for g in gs:
        g["t"] = " ".join(x["t"] for x in g["lineas"])
    return gs


def _tiene_guia(g: dict, segmentos, clip) -> bool:
    """El grupo tiene una línea guía: un trazo corto que nace junto al texto y se aleja.
    Las horizontales/verticales largas son marcos o divisorias, no guías."""
    import fitz

    lh = max(x["rect"].height for x in g["lineas"])
    r = g["rect"]
    zona = fitz.Rect(r.x0 - lh, r.y0 - lh, r.x1 + lh, r.y1 + lh)
    for p, q in segmentos:
        largo = abs(p - q)
        if largo < 2 or largo > 0.5 * max(clip.width, clip.height):
            continue
        if (abs(p.y - q.y) < 1 and largo >= 0.25 * clip.width) or (abs(p.x - q.x) < 1 and largo >= 0.25 * clip.height):
            continue
        if (p in zona) != (q in zona):
            return True
    return False


def _es_vineta(d) -> bool:
    r = d["rect"]
    return bool(d.get("fill")) and all(it[0] in ("re", "qu") for it in d["items"]) \
        and r.width < 7 and r.height < 7 and 0.6 < r.width / max(r.height, 0.1) < 1.6


def _palabras(t: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", _norm(t)) if len(w) > 2]


def clasificar_textos(page, bbox, pie: str = "", forzar: dict | None = None) -> list[dict]:
    """Grupos de texto del recorte (``{t, rect, lineas, clase}``). ``clase``: ``cifra`` (número,
    medida o letra suelta: parte del dibujo), ``titulo`` (mayúsculas de la infografía o el mismo
    nombre del pie), ``prosa`` (párrafo o ítem con viñeta del cuadro de texto, sin línea guía)
    o ``rotulo`` (lo único que va a la capa).

    ``forzar`` = ``{clase: [inicio del texto, …]}`` (decisión humana de ``figuras_revision.json``)."""
    import fitz

    from content_pipeline.processors.figura_rotulos import es_cifra

    clip = fitz.Rect(bbox)
    W, H = clip.width or 1.0, clip.height or 1.0
    gs = _grupos_texto(_lineas_rotulo(page, clip))
    dibujos = [d for d in page.get_drawings() if d["rect"].intersects(clip)]
    segmentos = [(fitz.Point(it[1]), fitz.Point(it[2])) for d in dibujos for it in d["items"] if it[0] == "l"]
    vinetas = [d["rect"] for d in dibujos if _es_vineta(d)]
    pie_p = set(_palabras(pie))
    for g in gs:
        r, t = g["rect"], g["t"]
        nl, npal = len(g["lineas"]), len(t.split())
        l0 = g["lineas"][0]["rect"]
        vineta = any(l0.x0 - 18 <= v.x1 <= l0.x0 + 1 and l0.y0 <= (v.y0 + v.y1) / 2 <= l0.y1 for v in vinetas)
        pw = _palabras(t)
        en_pie = len(pw) >= 3 and bool(pie_p) and sum(w in pie_p for w in pw) >= 0.8 * len(pw) \
            and len(pie_p & set(pw)) >= 0.5 * len(pie_p)
        en_borde = r.y0 - clip.y0 < 0.15 * H or clip.y1 - r.y1 < 0.15 * H
        if es_cifra(t):
            g["clase"] = "cifra"
        elif _mayusculas(t) and r.width >= 0.2 * W and npal >= 3:
            g["clase"] = "titulo"
        elif en_pie and nl <= 2 and en_borde:
            g["clase"] = "titulo"                      # el nombre de la imagen: ya es el pie
        elif vineta:
            g["clase"] = "prosa"                       # ítem de una lista con viñetas
        elif ((nl >= 3 or npal >= 8) and r.width >= 0.3 * W or nl >= 5) and not _tiene_guia(g, segmentos, clip):
            g["clase"] = "prosa"
        else:
            g["clase"] = "rotulo"
        for clase, inicios in (forzar or {}).items():
            if clase in CLASES_TEXTO and any(_norm(t).startswith(_norm(i)) for i in inicios):
                g["clase"] = clase
    return gs


def _graficos(page, clip, gs: list[dict]) -> tuple[list, list]:
    """Cajas de lo dibujado en el recorte (imágenes y trazos) y, aparte, lo descartado por ser
    marco, banda de título, subrayado o divisoria (el margen del recorte nuevo no debe tocarlo)."""
    import fitz

    A = clip.get_area()
    texto = [g["rect"] for g in gs if g["clase"] in ("prosa", "titulo")]
    titulos = [g["rect"] for g in gs if g["clase"] == "titulo"]
    out, fuera = [], []
    dibujos = [d for d in page.get_drawings() if d["rect"].intersects(clip)]
    # Cuadros de texto del libro: fondo relleno que contiene prosa o título.
    cajas = [d["rect"] for d in dibujos if d.get("fill") and any(d["rect"].contains(t) for t in texto)]
    for info in page.get_image_info():
        r = fitz.Rect(info["bbox"]) & clip
        if not r.is_empty and r.get_area() < 0.6 * A:
            out.append(r)
    for d in dibujos:
        r = d["rect"] & clip
        if r.is_empty or r.get_area() >= 0.6 * A or _es_vineta(d):
            continue
        if (any(d["rect"] != c and d["rect"].intersects(c) and not d["rect"].contains(c) for c in cajas)
                or any(fitz.Rect(t.x0 - 6, t.y0 - 6, t.x1 + 6, t.y1 + 6).contains(r) or r.contains(t) for t in texto)
                or (r.width >= 0.6 * clip.width and r.height < 0.2 * clip.height)
                or (r.height < 0.25 * clip.height and any(r.intersects(t) for t in titulos))
                or (r.width < 3 and r.height >= 0.6 * clip.height) or (r.height < 3 and r.width >= 0.6 * clip.width)):
            fuera.append(r)                            # adorno del cuadro de texto, subrayado, banda o divisoria
            continue
        out.append(r)
    return out, fuera


def _area_en(rects, z) -> float:
    return sum((r & z).get_area() for r in rects if r.intersects(z))


def zona_grafica(page, bbox, grupos: list[dict]):
    """Recorte con solo el dibujo y sus rótulos, sin la prosa ni el título del cuadro de texto
    en que está la figura. Corre el lado que menos dibujo pierde hasta dejar fuera cada línea de
    prosa/título; la que no se puede dejar fuera sin perder más de ``ZONA_PIERDE_MAX`` del dibujo
    queda adentro (texto que rodea el dibujo: quien renderiza la borra, ver ``render_sin_texto``).
    ``None`` si no hay nada que quitar o si el dibujo ocupa casi todo el recorte."""
    import fitz

    clip = fitz.Rect(bbox)
    fuera = [ln["rect"] for g in grupos if g["clase"] in ("prosa", "titulo") for ln in g["lineas"]]
    if not fuera:
        return None
    graf, descartes = _graficos(page, clip, grupos)
    z = fitz.Rect()
    for r in graf:
        z |= r
    if z.is_empty:
        return None
    for g in grupos:
        if g["clase"] in ("rotulo", "cifra"):
            z |= g["rect"]                             # los rótulos son parte de la figura
    total = _area_en(graf, z)
    quedan: list = []
    for _ in range(60):
        tapadas = [r for r in fuera if (r & z).get_area() > 0.02 * r.get_area() and r not in quedan]
        if not tapadas:
            break
        t = tapadas[0]
        cand = [fitz.Rect(z.x0, max(z.y0, t.y1 + 1), z.x1, z.y1), fitz.Rect(z.x0, z.y0, z.x1, min(z.y1, t.y0 - 1)),
                fitz.Rect(max(z.x0, t.x1 + 1), z.y0, z.x1, z.y1), fitz.Rect(z.x0, z.y0, min(z.x1, t.x0 - 1), z.y1)]
        cand = [c for c in cand if not c.is_empty and c.width > 10 and c.height > 10]
        mejor = max(cand, key=lambda c: (_area_en(graf, c), c.get_area()), default=None)
        if mejor is None or _area_en(graf, mejor) < (1 - ZONA_PIERDE_MAX) * total:
            quedan.append(t)                           # rodea el dibujo: se borra al renderizar
            continue
        z = mejor
    # Margen del 2 % por lado, salvo que el lado toque prosa, una banda o una divisoria.
    m = 0.02 * max(z.width, z.height)
    estorbos = fuera + descartes
    x0, y0, x1, y1 = z.x0, z.y0, z.x1, z.y1
    for lado, franja in (("x0", fitz.Rect(z.x0 - m, z.y0, z.x0, z.y1)), ("y0", fitz.Rect(z.x0, z.y0 - m, z.x1, z.y0)),
                         ("x1", fitz.Rect(z.x1, z.y0, z.x1 + m, z.y1)), ("y1", fitz.Rect(z.x0, z.y1, z.x1, z.y1 + m))):
        if any(franja.intersects(e) and not z.contains(e) for e in estorbos):
            continue
        x0, y0, x1, y1 = (x0 - m if lado == "x0" else x0, y0 - m if lado == "y0" else y0,
                          x1 + m if lado == "x1" else x1, y1 + m if lado == "y1" else y1)
    z = fitz.Rect(x0, y0, x1, y1) & clip
    if z.get_area() >= ZONA_MAX * clip.get_area():
        return None
    return fitz.Rect([round(v, 1) for v in z])


def render_sin_texto(doc, pagina: int, bbox, dpi: int, lineas: list[dict] | None = None):
    """Pixmap del recorte ``bbox`` de la página ``pagina`` (1-based) **sin** su texto.

    Trabaja sobre una copia de la página (el documento no cambia): redacta cada span de
    las líneas que ``rotulos_pdf`` exporta (o solo ``lineas``: las que van a la capa; cifras,
    títulos y prosa quedan en la imagen), sin tocar imágenes ni trazos, y renderiza el mismo
    recorte al mismo dpi → mismo tamaño que la figura con texto."""
    import fitz

    clip = fitz.Rect(bbox)
    copia = fitz.open()
    try:
        copia.insert_pdf(doc, from_page=pagina - 1, to_page=pagina - 1)
        page = copia[0]
        for ln in (_lineas_rotulo(page, clip) if lineas is None else lineas):
            for s in ln["spans"]:
                page.add_redact_annot(s, fill=False)
        page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE,
                              text=fitz.PDF_REDACT_TEXT_REMOVE)
        return page.get_pixmap(clip=clip, dpi=dpi)
    finally:
        copia.close()


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------
def extract_docx_figures(path: str | Path, *, archivo: int = 0, orden_inicial: int = 0) -> tuple[list[Figura], Counter]:
    """Figuras del .docx en orden de lectura, ancladas entre párrafos."""
    descartes: Counter = Counter()
    figs: list[Figura] = []
    seen: set[str] = set()
    with zipfile.ZipFile(str(path)) as z:
        rels: dict[str, str] = {}
        try:
            for rel in ET.fromstring(z.read("word/_rels/document.xml.rels")).iter(_PKG_REL + "Relationship"):
                rels[rel.get("Id", "")] = rel.get("Target", "")
        except KeyError:
            return figs, descartes
        root = ET.fromstring(z.read("word/document.xml"))
        ultimo_texto = ""
        pendientes: list[Figura] = []          # esperan el próximo párrafo con texto
        for p in root.iter(_W + "p"):
            text = re.sub(r"\s+", " ", "".join(t.text or "" for t in p.iter(_W + "t"))).strip()
            embeds = []
            for drawing in p.iter(_W + "drawing"):
                ext_el = next(drawing.iter(_WP + "extent"), None)
                size = ((int(ext_el.get("cx", 0)) // _EMU_PER_PX, int(ext_el.get("cy", 0)) // _EMU_PER_PX)
                        if ext_el is not None else (0, 0))
                for blip in drawing.iter(_A + "blip"):
                    embeds.append((blip.get(_R + "embed"), size))
            for im in p.iter(_V + "imagedata"):
                embeds.append((im.get(_R + "id"), (0, 0)))
            for rid, (w, h) in embeds:
                target = rels.get(rid or "", "")
                if not target:
                    continue
                name = target.lstrip("/")
                name = name if name.startswith("word/") else "word/" + name
                ext = Path(name).suffix.lower().lstrip(".")
                if ext not in _WEB_EXT:
                    descartes["formato"] += 1          # emf/wmf: no se ven en web
                    continue
                if w and h and (w < _DOCX_MIN_PX or h < _DOCX_MIN_PX):
                    descartes["pequena"] += 1
                    continue
                try:
                    data = z.read(name)
                except KeyError:
                    descartes["sin_archivo"] += 1
                    continue
                hsh = hashlib.sha1(data).hexdigest()
                if hsh in seen:
                    descartes["duplicada"] += 1
                    continue
                seen.add(hsh)
                fig = Figura(data=data, ext="jpg" if ext == "jpeg" else ext, ancho=w, alto=h,
                             orden=orden_inicial + len(figs) + 1, origen="docx", archivo=archivo,
                             ancla_antes=ultimo_texto, hash=hsh)
                figs.append(fig)
                pendientes.append(fig)
            if text:
                for fig in pendientes:
                    fig.ancla_despues = text
                    if len(text.split()) <= _CAPTION_MAX_WORDS and re.match(r"(figura|imagen|fig\.|foto)", text, re.I):
                        fig.pie_libro = text
                pendientes = []
                ultimo_texto = text
    return figs, descartes


def extract_figures(source: str | Path | list[str | Path]) -> tuple[list[Figura], Counter]:
    """Figuras de un PDF/DOCX o de una lista de archivos de capítulo (``archivo`` = índice)."""
    files = [Path(p) for p in source] if isinstance(source, (list, tuple)) else [Path(source)]
    figs: list[Figura] = []
    descartes: Counter = Counter()
    for idx, f in enumerate(files):
        if f.suffix.lower() == ".pdf":
            got, d = extract_pdf_figures(f)
            for g in got:
                g.archivo = idx
                g.orden = len(figs) + g.orden
        else:
            got, d = extract_docx_figures(f, archivo=idx, orden_inicial=len(figs))
        figs.extend(got)
        descartes.update(d)
    return figs, descartes


# ---------------------------------------------------------------------------
# Mapeo a lecciones del plan
# ---------------------------------------------------------------------------
def _needles(text: str, *, desde_final: bool) -> list[str]:
    """Ventanas de ~8 palabras normalizadas (las más cercanas a la figura primero)."""
    words = _norm(text).split()
    if len(words) < 4:
        return []
    if len(words) <= _NEEDLE_WORDS:
        return [" ".join(words)]
    step = max(2, _NEEDLE_WORDS // 2)
    starts = list(range(0, len(words) - _NEEDLE_WORDS + 1, step))
    if desde_final:
        starts = [len(words) - _NEEDLE_WORDS] + starts[::-1]
    else:
        starts = [0] + starts
    out, seen = [], set()
    for s in starts[:8]:
        nd = " ".join(words[s:s + _NEEDLE_WORDS])
        if nd not in seen:
            seen.add(nd)
            out.append(nd)
    return out


def _flat_lessons(plan: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for ui, u in enumerate(plan.get("unidades") or []):
        for lec in u.get("lecciones") or []:
            paras = [_norm(p) for p in str(lec.get("texto", "")).split("\n\n")]
            # " p0 p1 p2 " con el inicio de cada párrafo (para ubicar la figura entre párrafos).
            norm, starts = " ", []
            for para in paras:
                starts.append(len(norm))
                norm += (para + " ") if para else ""
            out.append({"unidad": ui, "leccion": lec, "norm": norm, "starts": starts,
                        "paginas": lec.get("paginas") or [0, 0]})
    return out


def _parrafo(lesson: dict[str, Any], needle: str, *, despues_de_ancla: bool) -> int | None:
    """Índice del párrafo TRAS el cual va la figura (-1 = antes del primero).

    Ancla previa (texto antes de la figura) → tras el párrafo donde TERMINA el ancla;
    ancla posterior → antes del párrafo donde EMPIEZA.
    """
    from bisect import bisect_right

    pos = lesson["norm"].find(f" {needle} ")
    if pos < 0:
        return None
    if despues_de_ancla:
        return bisect_right(lesson["starts"], pos + len(needle)) - 1
    return bisect_right(lesson["starts"], pos + 1) - 2


def _pick(cands: list[dict[str, Any]], fig: Figura) -> dict[str, Any]:
    if len(cands) == 1:
        return cands[0]
    if fig.pagina:
        en_pag = [c for c in cands if c["paginas"][0] <= fig.pagina <= c["paginas"][1]]
        if en_pag:
            return en_pag[0]
    mismo = [c for c in cands if c["unidad"] == fig.archivo]
    return (mismo or cands)[0]


def map_figures_to_plan(figs: list[Figura], plan: dict[str, Any], *, por_archivo: bool = False
                        ) -> tuple[dict[str, list[tuple[Figura, str, int | None]]], list[Figura]]:
    """``({lesson_id: [(figura, mapeo, parrafo)]}, sin_leccion)``.

    ``mapeo`` = texto | pagina | unidad. ``parrafo`` = índice del párrafo del ``texto`` de
    la lección (separado por líneas en blanco) tras el cual aparece la figura en el libro
    (-1 = antes del primero; ``None`` si se ubicó solo por página/unidad).
    ``por_archivo``: las figuras vienen de una carpeta de capítulos (``archivo`` = índice
    de unidad) → se busca primero en esa unidad y el respaldo es su primera lección.
    """
    lessons = _flat_lessons(plan)
    # Páginas informativas: los planes desde Word traen [1, 1] en todas las lecciones.
    paginas_utiles = len({tuple(l["paginas"]) for l in lessons}) > 1
    asignadas: dict[str, list[tuple[Figura, str, int | None]]] = defaultdict(list)
    sin: list[Figura] = []
    for fig in figs:
        pool = [l for l in lessons if l["unidad"] == fig.archivo] if por_archivo else lessons
        elegido, mapeo, parrafo = None, "", None
        for texto, desde_final in ((fig.ancla_antes, True), (fig.ancla_despues, False)):
            for nd in _needles(texto, desde_final=desde_final):
                cands = [l for l in pool if f" {nd} " in l["norm"]]
                if not cands and por_archivo:
                    cands = [l for l in lessons if f" {nd} " in l["norm"]]
                if cands:
                    elegido, mapeo = _pick(cands, fig), "texto"
                    parrafo = _parrafo(elegido, nd, despues_de_ancla=desde_final)
                    break
            if elegido:
                break
        if elegido is None and fig.pagina and paginas_utiles:
            cands = [l for l in pool if l["paginas"][0] <= fig.pagina <= l["paginas"][1]]
            if 0 < len(cands) <= 3:
                elegido, mapeo = cands[0], "pagina"
        if elegido is None and por_archivo and pool:
            elegido, mapeo = pool[0], "unidad"
        if elegido is None:
            sin.append(fig)
            continue
        asignadas[elegido["leccion"].get("id", "")].append((fig, mapeo, parrafo))
    for lst in asignadas.values():
        lst.sort(key=lambda x: x[0].orden)
    return dict(asignadas), sin


def save_figures(asignadas: dict[str, list[tuple[Figura, str, int | None]]], out_dir: str | Path, *,
                 rel_to: str | Path | None = None, descripciones: dict[str, dict[str, Any]] | None = None,
                 ) -> tuple[dict[str, list[dict[str, Any]]], Counter]:
    """Escribe las figuras en ``out_dir`` y arma sus entradas por lección.

    Entrada: ``{id, archivo, pagina, parrafo, pie, alt, ancho, alto, mapeo, hash, ext}``.
    ``archivo`` queda relativo a ``rel_to`` (la carpeta del JSON que lo referencia).
    Las figuras que la IA marcó como decorativas (``relevante: false``) se omiten.
    """
    import os

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    descripciones = descripciones or {}
    motivos: Counter = Counter()
    por_leccion: dict[str, list[dict[str, Any]]] = {}
    for lid, lst in asignadas.items():
        entradas = []
        for fig, mapeo, parrafo in lst:
            desc = descripciones.get(fig.hash) or {}
            if desc and not desc.get("relevante", True):
                motivos["decorativa_ia"] += 1
                continue
            target = out_dir / f"{fig.hash[:16]}.{fig.ext}"
            if not target.exists():
                target.write_bytes(fig.data)
            try:
                archivo = os.path.relpath(target, rel_to) if rel_to else str(target)
            except ValueError:            # otra unidad de disco (Windows): ruta absoluta
                archivo = str(target.resolve())
            pie = desc.get("pie") or fig.pie_libro
            entradas.append({
                "id": f"F-{fig.hash[:10]}", "archivo": Path(archivo).as_posix(), "pagina": fig.pagina,
                "parrafo": parrafo, "pie": pie, "alt": desc.get("alt") or pie,
                "ancho": fig.ancho, "alto": fig.alto, "origen": fig.origen, "mapeo": mapeo,
                "hash": fig.hash, "ext": fig.ext,
            })
        if entradas:
            por_leccion[lid] = entradas
    return por_leccion, motivos


# ---------------------------------------------------------------------------
# Descripción con IA (visión) — opcional
# ---------------------------------------------------------------------------
_DESC_SYSTEM = (
    "Eres editor de un curso e-learning de conducción (español de Chile). Recibes una "
    "figura extraída del libro del curso, el título de la lección y el texto que la "
    "rodea en el libro. Decide si la figura aporta al aprendizaje (señales, tableros, "
    "maniobras, esquemas, tablas, fotos explicativas) o es decorativa (adorno, logo, "
    "fondo, foto genérica sin información). Describe SOLO lo que se ve: no inventes "
    "normas, cifras ni datos que no estén en la imagen.\n"
    'Responde SOLO un objeto JSON: {"relevante": true, "pie": "pie de figura de 4 a 15 '
    'palabras", "alt": "descripción breve para lectores de pantalla", "motivo": "por qué"}'
)


def describe_figures_llm(items: list[tuple[Figura, str]], *, client: Any, model: str,
                         ) -> dict[str, dict[str, Any]]:
    """{hash: {relevante, pie, alt, motivo}} por figura. Figuras que fallan no aparecen."""
    from content_pipeline.llm.client import LLMError, parse_json_object

    out: dict[str, dict[str, Any]] = {}
    fallos = 0
    for fig, leccion in items:
        contexto = " · ".join(t for t in (fig.ancla_antes[-300:], fig.pie_libro, fig.ancla_despues[:300]) if t)
        user = [
            {"type": "image", "source": {"type": "base64", "media_type": fig.media_type,
                                         "data": base64.b64encode(fig.data).decode("ascii")}},
            {"type": "text", "text": f"Lección: {leccion}\nTexto cercano en el libro: {contexto or '(sin texto)'}"},
        ]
        try:
            raw = client.complete(system=_DESC_SYSTEM, user=user, max_tokens=1500, model=model,
                                  temperature=0.0)
        except Exception as exc:  # noqa: BLE001
            # Sin ninguna respuesta todavía y varios fallos seguidos: la IA no está disponible
            # (clave inválida, cuota, red). Se corta en vez de "describir" 300 figuras en vacío.
            fallos += 1
            if not out and fallos >= 3:
                raise LLMError(f"la IA de visión no responde: {exc}") from exc
            continue
        try:
            data = parse_json_object(raw)
        except Exception:  # noqa: BLE001 — best-effort: la figura se conserva sin descripción IA
            continue
        out[fig.hash] = {
            "relevante": data.get("relevante") is not False,
            "pie": " ".join(str(data.get("pie") or "").split())[:200],
            "alt": " ".join(str(data.get("alt") or "").split())[:300],
            "motivo": " ".join(str(data.get("motivo") or "").split())[:200],
        }
    return out

"""Curso ya redactado como HTML interactivo (Cursos-Licencias-C-y-D) → JSON de curso + ejercicios.

Conversión FIEL, como ``guia_docx``: el texto no se reescribe. El HTML guarda todo
en su ``<script>``: ``MODULES`` (``{id, group: intro|core|extra, title, html}``),
``SVG`` (láminas, insertadas con ``fig(k, pie)``), ``SIGNS`` (señales en webp) y el
banco ``Q`` (propias + oficiales CONASET). ``curso_html_extract.js`` (node, contexto
vm vacío) evalúa solo esa parte de datos y la entrega en JSON.

- Cada módulo ``core`` es una unidad; los ``extra`` se juntan en una unidad final.
  El módulo ``intro`` (requisitos y exámenes) no se convierte aquí: lo cubre la
  presentación de ``content_pipeline/presentaciones`` (comando ``presentacion_curso``).
- Lecciones = secciones ``h3`` consecutivas hasta ~``LARGO_LECCION`` caracteres
  (módulo corto = una lección). ``## Desarrollo`` con ``### sección``.
- ``fig(k, pie)`` → PNG rasterizado con PyMuPDF + marcador ``{{figura:F-…}}``;
  las señales del banco (webp) también van como figuras en la lección de señales.
- ``div.key`` → recuadro; ``table`` → tabla GFM; ``h4`` → negrita.
- Objetivo, Puntos clave y Resumen no vienen: los agrega
  ``guia_docx.completar_secciones`` (IA auditada por cifras).
- Banco → ejercicios para ``import_ejercicios --curso`` (unidad por ``mod``).
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from content_pipeline.processors.guia_docx import _recursos
from content_pipeline.review.ids import lesson_id

LARGO_LECCION = 4000          # caracteres de Desarrollo por lección (objetivo)
MODULO_CORTO = 5000           # un módulo bajo este largo queda en una sola lección
PREGUNTAS_QUIZ = 10
_EXTRACTOR = Path(__file__).with_name("curso_html_extract.js")

# Colores del tema claro del HTML (las láminas usan var(--…)).
_VARS = {"--surface": "#ffffff", "--fg": "#1d1f22", "--muted": "#5d6168", "--line": "#d9d7cf",
         "--accent": "#e8a400", "--accent-ink": "#1d1f22", "--steel": "#3b4450", "--tint": "#fbf3dc",
         "--bg": "#f3f2ee", "--ok": "#1f7a3f", "--ok-bg": "#e3f2e8", "--bad": "#b3261e", "--bad-bg": "#fbe5e3"}


def extraer(html_path: str | Path) -> dict[str, Any]:
    """Datos del ``<script>`` del curso: ``{modules, svg, signs, q}`` (vía node)."""
    r = subprocess.run(["node", str(_EXTRACTOR), str(html_path)], capture_output=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"No se pudo leer el script del HTML: {r.stderr.decode('utf-8', 'replace')[:500]}")
    return json.loads(r.stdout.decode("utf-8"))


MARGEN_LAMINA = 0.02          # fracción del viewBox agregada a cada lado (rótulos pegados al borde)
NAVEGADORES = (
    r"C:/Program Files/Google/Chrome/Application/chrome.exe",
    r"C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
    r"C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
    r"C:/Program Files/Microsoft/Edge/Application/msedge.exe",
    "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def navegador() -> str | None:
    """Ruta de Chrome (o Edge como respaldo) instalado; ``None`` si no hay."""
    import os

    env = os.environ.get("LAMINAS_NAVEGADOR")
    for p in ([env] if env else []) + list(NAVEGADORES):
        if p and Path(p).is_file():
            return p
    return None


def motor_lamina(motor: str = "auto") -> str:
    """Motor efectivo: ``chrome`` si se pide (o en ``auto``) y hay navegador; si no ``pymupdf``."""
    if motor not in ("auto", "chrome", "pymupdf"):
        raise ValueError(f"motor desconocido: {motor}")
    if motor == "pymupdf":
        return "pymupdf"
    return "chrome" if navegador() else "pymupdf"


def _svg_tema(svg: str) -> str:
    s = re.sub(r"var\((--[\w-]+)\)", lambda m: _VARS.get(m.group(1), "#1d1f22"), svg)
    if "xmlns=" not in s[:200]:
        s = s.replace("<svg", '<svg xmlns="http://www.w3.org/2000/svg"', 1)
    return s


def viewbox(svg: str) -> tuple[float, float, float, float] | None:
    m = re.search(r'<svg\b[^>]*\bviewBox\s*=\s*["\']([^"\']+)["\']', svg)
    if not m:
        return None
    try:
        x, y, w, h = (float(v) for v in re.split(r"[\s,]+", m.group(1).strip()))
    except ValueError:
        return None
    return x, y, w, h


def con_margen(svg: str, margen: float = MARGEN_LAMINA) -> tuple[str, tuple[float, float, float, float] | None]:
    """Amplía el ``viewBox`` ``margen`` (fracción) a cada lado; devuelve (svg, viewBox nuevo)."""
    vb = viewbox(svg)
    if vb is None:
        return svg, None
    x, y, w, h = vb
    nuevo = (x - w * margen, y - h * margen, w * (1 + 2 * margen), h * (1 + 2 * margen))
    txt = " ".join(f"{v:g}" for v in nuevo)
    s = re.sub(r'(<svg\b[^>]*\bviewBox\s*=\s*["\'])[^"\']+(["\'])', lambda m: m.group(1) + txt + m.group(2),
               svg, count=1)
    # El tamaño de la raíz pasa a ser el del viewBox nuevo (un width/height previos
    # deformarían la proporción; PyMuPDF lo necesita para no inventar uno).
    m = re.search(r"<svg\b[^>]*>", s)
    raiz = re.sub(r'\s(?:width|height)\s*=\s*["\'][^"\']*["\']', "", m.group(0))
    raiz = raiz.replace("<svg", f'<svg width="{nuevo[2]:g}" height="{nuevo[3]:g}"', 1)
    s = s[:m.start()] + raiz + s[m.end():]
    return s, nuevo


def _rasterizar_pymupdf(s: str, escala: float) -> bytes:
    import pymupdf

    doc = pymupdf.open(stream=s.encode("utf-8"), filetype="svg")
    pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(escala, escala), alpha=False)
    return pix.tobytes("png")


# Fuentes del HTML (Google Fonts en el original) resueltas SIN red: «Source Sans 3» →
# la instalada (o su versión anterior «Source Sans Pro», mismo diseño y métricas);
# «Barlow Condensed» se resuelve por nombre si está instalada. Lo que falte cae en Arial
# (la cadena de respaldo del propio SVG).
_FUENTES_LOCALES = "".join(
    "@font-face{font-family:'Source Sans 3';font-weight:%s;src:%s}" % (
        peso, ",".join(f"local('{n}')" for n in nombres))
    for peso, nombres in (
        ("400", ("Source Sans 3", "SourceSans3-Regular", "Source Sans Pro", "SourceSansPro-Regular")),
        ("600", ("Source Sans 3 SemiBold", "SourceSans3-SemiBold", "Source Sans Pro SemiBold",
                 "SourceSansPro-SemiBold")),
        ("700", ("Source Sans 3 Bold", "SourceSans3-Bold", "Source Sans Pro Bold", "SourceSansPro-Bold")),
    ))


def _html_lamina(s: str, vb: tuple[float, float, float, float] | None, script: str = "") -> tuple[str, int, int]:
    """HTML mínimo (fondo blanco, fuentes del curso o Arial) con la lámina a ``viewBox`` px."""
    import math

    w, h = (vb[2], vb[3]) if vb else (640.0, 360.0)
    cw, ch = math.ceil(w), math.ceil(h)
    html = ("<!DOCTYPE html><html><head><meta charset='utf-8'><style>" + _FUENTES_LOCALES +
            "html,body{margin:0;padding:0;background:#fff;overflow:hidden}"
            f"body{{width:{cw}px;height:{ch}px;color:{_VARS['--fg']};"
            "font-family:'Source Sans 3',Arial,Helvetica,sans-serif}"
            f"svg{{display:block;width:{cw}px;height:{ch}px}}"
            "</style></head><body>" + s + script + "</body></html>")
    return html, cw, ch


def _rasterizar_chrome(s: str, escala: float, vb: tuple[float, float, float, float] | None,
                       exe: str) -> bytes:
    """Captura headless de un HTML mínimo (fondo blanco, fuentes del curso o Arial) a ``viewBox × escala``."""
    import tempfile

    html, cw, ch = _html_lamina(s, vb)
    with tempfile.TemporaryDirectory(prefix="lamina_") as tmp:
        src, png = Path(tmp) / "l.html", Path(tmp) / "l.png"
        src.write_text(html, encoding="utf-8")
        cmd = [exe, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
               "--no-default-browser-check", "--disable-extensions", "--mute-audio", "--virtual-time-budget=3000",
               f"--user-data-dir={Path(tmp) / 'perfil'}", f"--force-device-scale-factor={escala:g}",
               f"--window-size={cw},{ch}", "--default-background-color=FFFFFFFF",
               f"--screenshot={png}", src.as_uri()]
        r = subprocess.run(cmd, capture_output=True, timeout=90)
        if not png.is_file():
            raise RuntimeError(f"el navegador no generó la captura (código {r.returncode}): "
                               f"{r.stderr.decode('utf-8', 'replace')[-400:]}")
        return png.read_bytes()


def rasterizar_svg(svg: str, escala: float = 2.0, motor: str = "auto",
                   margen: float = MARGEN_LAMINA) -> bytes:
    """SVG de una lámina → PNG, resolviendo las variables CSS del tema claro.

    ``motor``: ``chrome`` (Chrome/Edge headless: tipografía Arial real y texto completo),
    ``pymupdf`` (respaldo; usa una fuente serif de reemplazo y rompe algunas láminas) o
    ``auto`` (chrome si hay navegador). ``margen`` amplía el ``viewBox`` a cada lado.
    """
    efectivo = motor_lamina(motor)
    s, vb = con_margen(_svg_tema(svg), margen) if margen else (_svg_tema(svg), viewbox(svg))
    if efectivo == "chrome":
        return _rasterizar_chrome(s, escala, vb, navegador())
    return _rasterizar_pymupdf(s, escala)


# ---------------------------------------------------------------------------
# Rótulos de una lámina (capa interactiva, ver figura_rotulos.py)
# ---------------------------------------------------------------------------

# Corre en el navegador sobre la lámina ya dibujada (con el mismo margen que el PNG):
# por cada <text> (o cada <tspan> posicionado), su caja en fracción del SVG, tamaño de
# fuente efectivo, color, peso y alineación; y si está DENTRO DE UNA SEÑAL (bajo el
# centro del texto hay una forma con relleno o borde de color saturado: rojo, amarillo,
# azul…), en cuyo caso el texto es parte de la señal y se queda en la imagen.
_JS_MEDIR = r"""<script>
(async () => {
  await document.fonts.ready;
  const svg = document.querySelector('svg'), R = svg.getBoundingClientRect();
  const hex = c => { const m = (c || '').match(/\d+(\.\d+)?/g); if (!m) return null;
    return '#' + m.slice(0, 3).map(v => (+v | 0).toString(16).padStart(2, '0')).join(''); };
  const sat = c => { const m = (c || '').match(/\d+(\.\d+)?/g); if (!m || (m[3] !== undefined && +m[3] === 0)) return false;
    const [r, g, b] = m.slice(0, 3).map(Number), mx = Math.max(r, g, b), mn = Math.min(r, g, b);
    return mx > 90 && (mx - mn) / mx > 0.45; };
  const textos = [...svg.querySelectorAll('text')];
  textos.forEach(t => t.style.visibility = 'hidden');
  const out = [];
  textos.forEach((t, i) => {
    const posic = [...t.querySelectorAll('tspan')].filter(s => s.hasAttribute('x') || s.hasAttribute('y') || s.hasAttribute('dy'));
    const partes = posic.length ? posic : [t];
    partes.forEach(p => {
      const txt = (p.textContent || '').replace(/\s+/g, ' ').trim();
      if (!txt) return;
      const b = p.getBoundingClientRect(), cs = getComputedStyle(p);
      const cx = b.left + b.width / 2, cy = b.top + b.height / 2;
      const senal = document.elementsFromPoint(cx, cy).some(el => el !== svg && el.closest('svg') === svg &&
        !['text', 'tspan', 'g'].includes(el.tagName) &&
        (sat(getComputedStyle(el).fill) || (sat(getComputedStyle(el).stroke) && +getComputedStyle(el).strokeWidth.replace('px','') >= 2)));
      const m = (p.getScreenCTM && p.getScreenCTM()) || t.getScreenCTM(), esc = m ? Math.hypot(m.a, m.b) : 1;
      out.push({i, t: txt, x: (b.left - R.left) / R.width, y: (b.top - R.top) / R.height,
        w: b.width / R.width, h: b.height / R.height, size: parseFloat(cs.fontSize) * esc / R.width,
        color: hex(cs.fill), peso: (+cs.fontWeight >= 600 || cs.fontWeight === 'bold') ? 'bold' : 'normal',
        anchor: cs.textAnchor || 'start', senal});
    });
  });
  const pre = document.createElement('pre'); pre.id = 'medidas'; pre.textContent = JSON.stringify(out);
  document.body.appendChild(pre);
})();
</script>"""


def medir_textos(svg: str, margen: float = MARGEN_LAMINA) -> list[dict[str, Any]]:
    """Textos de una lámina medidos en Chrome sobre el mismo encuadre del PNG
    (``con_margen``): ``[{i, t, x, y, w, h, size, color, peso, anchor, senal}]`` en fracción."""
    import tempfile
    from html import unescape

    exe = navegador()
    if not exe:
        raise RuntimeError("medir_textos necesita Chrome o Edge (o LAMINAS_NAVEGADOR).")
    s, vb = con_margen(_svg_tema(svg), margen) if margen else (_svg_tema(svg), viewbox(svg))
    html, cw, ch = _html_lamina(s, vb, _JS_MEDIR)
    with tempfile.TemporaryDirectory(prefix="lamina_") as tmp:
        src = Path(tmp) / "m.html"
        src.write_text(html, encoding="utf-8")
        cmd = [exe, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
               "--disable-extensions", "--mute-audio", "--virtual-time-budget=5000",
               f"--user-data-dir={Path(tmp) / 'perfil'}", f"--window-size={cw},{ch}", "--dump-dom", src.as_uri()]
        r = subprocess.run(cmd, capture_output=True, timeout=90)
    m = re.search(r'<pre id="medidas">(.*?)</pre>', r.stdout.decode("utf-8", "replace"), re.S)
    if not m:
        raise RuntimeError("el navegador no devolvió las medidas de los textos")
    return json.loads(unescape(m.group(1)))


def rotulos_svg(svg: str, margen: float = MARGEN_LAMINA) -> tuple[list[dict[str, Any]], set[int]]:
    """Rótulos de la capa (los textos que NO son parte de una señal) y los índices de
    ``<text>`` que hay que quitar del SVG para la base. Un ``<text>`` con alguna parte
    dentro de una señal se queda entero en la imagen."""
    from .figura_rotulos import es_cifra, validar

    medidas = medir_textos(svg, margen)
    # Dentro de una señal, o una cifra (la «P» del ícono de freno, un número de pista, «131»,
    # «50 m»): es parte del dibujo y se queda en la imagen.
    en_senal = {d["i"] for d in medidas if d["senal"] or es_cifra(d["t"])}
    rot, quitar = [], set()
    for d in medidas:
        if d["i"] in en_senal:
            continue
        quitar.add(d["i"])
        r = {"t": d["t"], **{k: round(min(1.0, max(0.0, d[k])), 4) for k in ("x", "y", "w", "h")},
             "size": round(max(0.0001, d["size"]), 4)}
        if d.get("color") and d["color"] != "#000000":
            r["color"] = d["color"]
        if d.get("peso") == "bold":
            r["peso"] = "bold"
        if d.get("anchor") in ("middle", "end"):
            r["anchor"] = d["anchor"]
        rot.append(r)
    agrupar_lineas(rot)
    errores = validar(rot)
    if errores:
        raise ValueError("; ".join(errores[:5]))
    return rot, quitar


def agrupar_lineas(rot: list[dict[str, Any]]) -> None:
    """Pone ``g`` a las líneas de un mismo rótulo (una debajo de otra, misma alineación y
    eje, separación menor que media línea): en el modo leyenda llevan un solo número."""
    def eje(r):
        a = r.get("anchor", "start")
        return r["x"] + (r["w"] / 2 if a == "middle" else r["w"] if a == "end" else 0)

    grupo = list(range(len(rot)))
    orden = sorted(range(len(rot)), key=lambda i: (rot[i]["y"], rot[i]["x"]))
    for a_pos, i in enumerate(orden):
        for j in orden[a_pos + 1:]:
            ri, rj = rot[i], rot[j]
            hueco = rj["y"] - (ri["y"] + ri["h"])
            if hueco > ri["h"] * 0.5:
                break
            if (ri.get("anchor", "start") == rj.get("anchor", "start") and abs(eje(ri) - eje(rj)) < 0.02
                    and hueco > -ri["h"] * 0.5 and grupo[j] == j):
                grupo[j] = grupo[i]
                break
    tamanos: dict[int, int] = {}
    for g in grupo:
        tamanos[g] = tamanos.get(g, 0) + 1
    ids: dict[int, int] = {}
    for i, g in enumerate(grupo):
        if tamanos[g] > 1:
            rot[i]["g"] = ids.setdefault(g, len(ids))


def svg_sin_textos(svg: str, quitar: set[int]) -> str:
    """El SVG sin los ``<text>`` de índice (orden del documento) en ``quitar``."""
    n = -1

    def repl(m):
        nonlocal n
        n += 1
        return "" if n in quitar else m.group(0)

    return re.sub(r"<text\b.*?</text>", repl, svg, flags=re.S)


# ---------------------------------------------------------------------------
# HTML del módulo → bloques Markdown
# ---------------------------------------------------------------------------

@dataclass
class Bloque:
    tipo: str                 # h3 | md | fig
    texto: str = ""
    fig: dict[str, Any] | None = None


def _limpio(t: str) -> str:
    return re.sub(r"\s+", " ", t).strip()


class _Conversor(HTMLParser):
    """HTML acotado del curso (h3/h4/p/ul/ol/li/table/div.key/figure/b) → bloques."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.bloques: list[Bloque] = []
        self.inline: list[str] | None = None     # buffer del elemento de texto abierto
        self.destino = ""                        # h3 | h4 | p | li | td | th | cap | key_t
        self.lista: list[str] = []               # ol | ul anidadas
        self.items: list[str] = []
        self.tabla: list[list[tuple[str, bool]]] | None = None
        self.key: dict[str, Any] | None = None   # recuadro abierto
        self.figura: dict[str, Any] | None = None
        self.ignorar = 0

    # -- utilidades ---------------------------------------------------------
    def _abrir(self, destino: str):
        self.inline, self.destino = [], destino

    def _texto(self) -> str:
        t = _limpio("".join(self.inline or []))
        t = re.sub(r"\*\*(\s*)\*\*", r"\1", t)          # negritas vacías o pegadas
        self.inline, self.destino = None, ""
        return t

    def _md(self, texto: str):
        if not texto:
            return
        if self.key is not None:
            self.key["partes"].append(texto)
        else:
            self.bloques.append(Bloque("md", texto))

    # -- parser -------------------------------------------------------------
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if self.ignorar:
            if tag in ("div", "svg"):
                self.ignorar += 1
            return
        cls = a.get("class") or ""
        if tag in ("h3", "h4", "p") and self.inline is None:
            self._abrir(tag)
        elif tag in ("ul", "ol"):
            self.lista.append(tag)
            if len(self.lista) == 1:
                self.items = []
        elif tag == "li":
            self._abrir("li")
        elif tag == "table":
            self.tabla = []
        elif tag == "tr" and self.tabla is not None:
            self.tabla.append([])
        elif tag in ("td", "th") and self.tabla is not None:
            self._abrir(tag)
        elif tag == "div" and "key" in cls.split():
            self.key = {"titulo": "", "partes": []}
        elif tag == "strong" and self.key is not None and not self.key["titulo"] and self.inline is None:
            self._abrir("key_t")
        elif tag == "figure":
            self.figura = {"svg": a.get("data-svg"), "src": None, "pie": ""}
        elif tag == "img" and self.figura is not None:
            self.figura["src"] = a.get("src")
            self.figura["alt"] = a.get("alt") or ""
        elif tag == "figcaption":
            self._abrir("cap")
        elif tag in ("b", "strong") and self.inline is not None:
            self.inline.append("**")
        elif tag == "br" and self.inline is not None:
            self.inline.append(" ")
        elif tag == "svg":
            self.ignorar = 1

    def handle_endtag(self, tag):
        if self.ignorar:
            if tag in ("div", "svg"):
                self.ignorar -= 1
            return
        if tag in ("b", "strong") and self.inline is not None and self.destino != "key_t":
            self.inline.append("**")
        elif tag == "strong" and self.destino == "key_t":
            self.key["titulo"] = self._texto()
        elif tag in ("h3", "h4", "p") and self.destino == tag:
            t = self._texto()
            if tag == "h3":
                self.bloques.append(Bloque("h3", t.replace("**", "")))
            elif tag == "h4":
                self._md(f"**{t.replace('**', '')}**")
            else:
                self._md(t)
        elif tag == "li" and self.destino == "li":
            t = self._texto()
            marca = "1." if self.lista and self.lista[-1] == "ol" else "-"
            sangria = "  " * (len(self.lista) - 1)
            self.items.append(f"{sangria}{marca} {t}")
        elif tag in ("ul", "ol") and self.lista:
            self.lista.pop()
            if not self.lista:
                self._md("\n".join(self.items))
                self.items = []
        elif tag in ("td", "th") and self.destino == tag:
            self.tabla[-1].append((self._texto().replace("|", "/"), tag == "th"))
        elif tag == "table" and self.tabla is not None:
            filas = [f for f in self.tabla if f]
            self.tabla = None
            if filas:
                n = max(len(f) for f in filas)
                filas = [f + [("", False)] * (n - len(f)) for f in filas]
                cab, cuerpo = filas[0], filas[1:]
                if not cuerpo:          # tabla de una fila (pasos o datos sueltos) → lista
                    self._md("\n".join(f"- {c}" for c, _ in cab if c))
                    return
                lineas = ["| " + " | ".join(c for c, _ in cab) + " |", "|" + " --- |" * n]
                lineas += ["| " + " | ".join(c for c, _ in f) + " |" for f in cuerpo]
                self._md("\n".join(lineas))
        elif tag == "div" and self.key is not None and self.inline is None and not self.lista \
                and self.tabla is None and self.figura is None:
            k, self.key = self.key, None
            titulo = k["titulo"]
            tipo = "CONSEJO" if titulo.lower().startswith("consejo") else "DEBES_SABER"
            cuerpo = "\n>\n".join("> " + p.replace("\n", "\n> ") for p in k["partes"])
            self.bloques.append(Bloque("md", f"> [!{tipo}] {titulo}".rstrip() + ("\n" + cuerpo if cuerpo else "")))
        elif tag == "figcaption" and self.destino == "cap":
            self.figura["pie"] = self._texto().replace("**", "")
        elif tag == "figure" and self.figura is not None:
            f, self.figura = self.figura, None
            self.bloques.append(Bloque("fig", fig=f))

    def handle_data(self, data):
        if self.ignorar:
            return
        if self.inline is not None:
            self.inline.append(data)


def html_a_bloques(html: str) -> list[Bloque]:
    c = _Conversor()
    c.feed(html)
    c.close()
    return c.bloques


# ---------------------------------------------------------------------------
# Estructura del curso
# ---------------------------------------------------------------------------

@dataclass
class Seccion:
    titulo: str
    bloques: list[Bloque] = field(default_factory=list)

    def largo(self) -> int:
        return sum(len(b.texto) for b in self.bloques)


def secciones(bloques: list[Bloque]) -> list[Seccion]:
    out = [Seccion("")]
    for b in bloques:
        if b.tipo == "h3":
            out.append(Seccion(b.texto))
        else:
            out[-1].bloques.append(b)
    if not out[0].bloques:
        out.pop(0)
    elif len(out) > 1:
        # Texto introductorio del módulo: va al inicio de la primera sección.
        out[1].bloques = out[0].bloques + out[1].bloques
        out[1].intro = True
        out.pop(0)
    return out


def agrupar(secs: list[Seccion], titulo_modulo: str) -> list[tuple[str, list[Seccion]]]:
    """Secciones consecutivas → lecciones de ~LARGO_LECCION caracteres."""
    total = sum(s.largo() for s in secs)
    if total < MODULO_CORTO or len(secs) <= 1:
        return [(titulo_modulo, secs)]
    grupos: list[list[Seccion]] = [[]]
    for s in secs:
        actual = sum(x.largo() for x in grupos[-1])
        if grupos[-1] and actual + s.largo() > LARGO_LECCION and actual >= LARGO_LECCION * 0.4:
            grupos.append([])
        grupos[-1].append(s)
    # Un último grupo muy corto se une al anterior.
    if len(grupos) > 1 and sum(x.largo() for x in grupos[-1]) < LARGO_LECCION * 0.3:
        grupos[-2] += grupos.pop()
    out = []
    for k, g in enumerate(grupos, start=1):
        titulos = [_nombre_corto(s.titulo, "") for s in g if s.titulo]
        if len(titulos) == 1:
            nombre = titulos[0]
        else:
            nombre = ", ".join(titulos[:-1]) + " y " + titulos[-1] if titulos else ""
            if not nombre or len(nombre) > 90:
                nombre = f"{titulo_modulo} (parte {k})"
        out.append((_nombre_corto(nombre, titulo_modulo), g))
    return out


def _nombre_corto(nombre: str, respaldo: str) -> str:
    nombre = re.sub(r"^\d+(\.\d+)*\s+", "", nombre).strip() or respaldo
    if len(nombre) > 95:
        nombre = nombre[:92].rsplit(" ", 1)[0] + "…"
    return nombre


@dataclass
class Unidad:
    orden: int
    titulo: str
    modulos: list[dict[str, Any]]
    paginas: tuple[int, int] | None = None


def armar_curso(datos: dict[str, Any], *, nombre: str, codigo: str, precio: int, profesional: bool,
                fuente: str, libro: str = "", paginas_unidad: dict[int, tuple[int, int]] | None = None,
                titulo_extras: str = "Otras maquinarias", fuente_banco: str = "",
                fuente_oficial: str = "Cuestionario oficial CONASET (clases A1, A2, D y E)",
                ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[str, int]]:
    """(curso_json, ejercicios, figuras, mod→unidad) desde los datos de ``extraer``."""
    paginas_unidad = paginas_unidad or {}
    core = [m for m in datos["modules"] if m["group"] == "core"]
    extra = [m for m in datos["modules"] if m["group"] == "extra"]
    unidades = [Unidad(i, m["title"], [m]) for i, m in enumerate(core, start=1)]
    if extra:
        unidades.append(Unidad(len(core) + 1, titulo_extras, extra))
    mod_unidad = {m["id"]: u.orden for u in unidades for m in u.modulos}

    lessons, figuras, manifest_u = [], [], []
    por_svg: dict[str, dict[str, Any]] = {}

    def figura_de(b: Bloque) -> dict[str, Any] | None:
        f = b.fig or {}
        if f.get("svg"):
            svg = datos["svg"].get(f["svg"])
            if not svg:
                return None
            if f["svg"] not in por_svg:
                data, ext = rasterizar_svg(svg), "png"
                h = hashlib.sha1(data).hexdigest()
                por_svg[f["svg"]] = {"hash": h, "ext": ext, "data": data,
                                     "archivo": f"figuras_{codigo}/{h[:16]}.{ext}"}
            base = por_svg[f["svg"]]
        elif (f.get("src") or "").startswith("data:image/"):
            cab, b64 = f["src"].split(",", 1)
            ext = cab.split("/")[1].split(";")[0]
            data = base64.b64decode(b64)
            h = hashlib.sha1(data).hexdigest()
            base = {"hash": h, "ext": ext, "data": data, "archivo": f"figuras_{codigo}/{h[:16]}.{ext}"}
        else:
            return None
        pie = f.get("pie") or ""
        return {**base, "id": f"F-{base['hash'][:10]}", "pie": pie, "alt": f.get("alt") or pie}

    for u in unidades:
        pos = 0
        pags = paginas_unidad.get(u.orden)
        fuentes_u = ([{"fuente_nombre": libro, "pagina_inicio": pags[0], "pagina_fin": pags[1],
                       "tema_regulatorio": u.titulo, "fragmento_resumen": ""}] if pags and libro else
                     [{"fuente_nombre": fuente, "pagina_inicio": 1, "pagina_fin": 1,
                       "tema_regulatorio": u.titulo, "fragmento_resumen": ""}])
        temas = []
        for m in u.modulos:
            secs = secciones(html_a_bloques(m["html"]))
            grupos = agrupar(secs, m["title"]) if len(u.modulos) == 1 else [(m["title"], secs)]
            for nombre_l, grupo in grupos:
                pos += 1
                partes, figs = [], []
                for s in grupo:
                    if s.titulo and not (len(grupo) == 1 and _nombre_corto(s.titulo, "") == nombre_l
                                         and not getattr(s, "intro", False)):
                        partes.append(f"### {s.titulo}")
                    for b in s.bloques:
                        if b.tipo == "fig":
                            fg = figura_de(b)
                            if fg is None:
                                continue
                            if fg["id"] not in {x["id"] for x in figs}:
                                figs.append(fg)
                                partes.append(f"{{{{figura:{fg['id']}}}}}")
                        elif b.texto:
                            partes.append(b.texto)
                desarrollo = "\n\n".join(partes)
                fuente_txt = f"{fuente}, módulo «{m['title']}»."
                if pags and libro:
                    fuente_txt += f"\n{libro}, páginas {pags[0]}-{pags[1]}."
                contenido = f"# {nombre_l}\n\n## Desarrollo\n\n{desarrollo}\n\n## Fuente\n{fuente_txt}\n"
                figuras += [f for f in figs if f["archivo"] not in {x["archivo"] for x in figuras}]
                temas.append(nombre_l)
                palabras = len(re.sub(r"[#>*|{}\-]", " ", desarrollo).split())
                lessons.append({
                    "unidad_orden": u.orden, "unidad_nombre": u.titulo, "categoria": "General",
                    "tema_regulatorio": nombre_l, "nombre": nombre_l, "posicion": pos, "tipo": "texto",
                    "descripcion": f"{nombre_l} — dentro de {u.titulo}."[:255],
                    "duracion_min": max(5, round(palabras / 180)), "contenido": contenido,
                    "transcripcion": "",
                    "fuentes": [dict(f, tema_regulatorio=nombre_l) for f in fuentes_u],
                    "fuente_debil": False, "plan_id": lesson_id(contenido), "revision_visual": None,
                    "anexo": False, "recursos": _recursos_html(figs),
                    "html": {"modulo": m["id"]},
                })
        manifest_u.append({"orden": u.orden, "nombre": u.titulo, "categoria": "General",
                           "horas_elearning": round(sum(l["duracion_min"] for l in lessons
                                                        if l["unidad_orden"] == u.orden) / 60, 1),
                           "temas": temas})

    ejercicios = banco(datos, codigo=codigo, mod_unidad=mod_unidad, figuras=figuras,
                       fuente_banco=fuente_banco or f"Curso {codigo} AutoTest", fuente_oficial=fuente_oficial)

    # Quiz por unidad (preguntas embebidas: respaldo offline / unidad sin banco suficiente).
    for u in unidades:
        validas = [e for e in ejercicios if e["unidad_orden"] == u.orden and not e.get("imagen_archivo")]
        paso = max(1, len(validas) // PREGUNTAS_QUIZ)
        muestra = validas[::paso][:PREGUNTAS_QUIZ]
        pos = max((l["posicion"] for l in lessons if l["unidad_orden"] == u.orden), default=0) + 1
        pags = paginas_unidad.get(u.orden)
        lessons.append({
            "unidad_orden": u.orden, "unidad_nombre": u.titulo, "categoria": "General",
            "tema_regulatorio": f"Evaluación unidad {u.orden}", "nombre": f"Evaluación de la unidad {u.orden}",
            "posicion": pos, "tipo": "quiz", "descripcion": f"Evaluación de cierre de {u.titulo}."[:255],
            "duracion_min": 10,
            "contenido": {"questions": [{
                "question": e["pregunta"], "options": list(e["opciones"].values()),
                "correct_index": list(e["opciones"]).index(e["respuestas"][0]),
                "explanation": e["explicacion"],
            } for e in muestra]},
            "transcripcion": "",
            "fuentes": [{"fuente_nombre": libro if pags and libro else fuente,
                         "pagina_inicio": pags[0] if pags and libro else 1,
                         "pagina_fin": pags[1] if pags and libro else 1,
                         "tema_regulatorio": f"Evaluación unidad {u.orden}", "fragmento_resumen": ""}],
            "fuente_debil": False, "anexo": False,
        })

    lessons.sort(key=lambda l: (l["unidad_orden"], l["posicion"]))
    curso = {
        "manifest": {
            "curso": {"nombre": nombre, "codigo": codigo, "is_profesional": profesional, "costo": precio,
                      "descripcion": f"{nombre}: " + "; ".join(u.titulo for u in unidades) + "."},
            "unidades": manifest_u,
        },
        "lessons": lessons,
        "auditoria": {},
        "revision_humana": [],
    }
    return curso, ejercicios, figuras, mod_unidad


def _recursos_html(figs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = _recursos(figs)
    for r, f in zip(out, figs):
        r["meta"].update({"origen": "html", "alt": f.get("alt") or f.get("pie") or ""})
    return out


def banco(datos: dict[str, Any], *, codigo: str, mod_unidad: dict[str, int], figuras: list[dict[str, Any]],
          fuente_banco: str, fuente_oficial: str) -> list[dict[str, Any]]:
    """Preguntas del HTML → ítems de ``import_ejercicios`` (una por grupo, sin variantes)."""
    out = []
    for q in datos["q"]:
        letras = "abcdef"[: len(q["o"])]
        opciones = {letras[i]: str(o).strip() for i, o in enumerate(q["o"])}
        oficial = bool(q.get("off"))
        ident = f"o{q['n']}" if oficial else f"p{q['id'] if not str(q['id']).startswith('p') else q['id'][1:]}"
        unidad = mod_unidad.get(q["mod"])
        item = {
            "numero": ident, "pregunta": q["q"].strip(), "opciones": opciones,
            "respuestas": [letras[int(q["a"])]], "multi": False, "explicacion": (q.get("e") or "").strip(),
            "tiene_imagen": bool(q.get("img")), "diferir": unidad is None,
            "motivo": None if unidad is not None else f"módulo «{q['mod']}» sin unidad",
            "unidad_orden": unidad, "grupo": f"{codigo.lower()}-{ident}",
            "fuente": fuente_oficial if oficial else fuente_banco,
        }
        if q.get("img"):
            src = datos["signs"].get(str(q["img"]))
            if not src:
                item.update(diferir=True, motivo=f"imagen {q['img']} no está en SIGNS")
            else:
                cab, b64 = src.split(",", 1)
                ext = cab.split("/")[1].split(";")[0]
                data = base64.b64decode(b64)
                h = hashlib.sha1(data).hexdigest()
                archivo = f"figuras_{codigo}/{h[:16]}.{ext}"
                if archivo not in {f["archivo"] for f in figuras}:
                    figuras.append({"hash": h, "ext": ext, "data": data, "archivo": archivo,
                                    "id": f"F-{h[:10]}", "pie": "", "alt": ""})
                item["imagen_archivo"] = archivo
        out.append(item)
    return out

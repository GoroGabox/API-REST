"""Mejora de imágenes raster chicas (A2–A5, Word) según su tipo de ``rotulos_raster.clasificar``.

Fidelidad primero: ninguna etapa inventa contenido. El escalado (RealESRGAN vía ComfyUI) solo
se aplica a imágenes **sin texto** o con el texto ya borrado, porque deforma las letras chicas;
el texto se vuelve a escribir con una tipografía real (Overpass), con el texto confirmado por
una persona en ``clasificacion.json`` y en la caja donde estaba.

- ``pictograma`` · ``demarcacion`` · ``foto``: escalar ×2 (modelo ×4 y reducción LANCZOS).
- ``senal_texto`` · ``mercancia_peligrosa``: borrar el texto (relleno con el color del fondo
  junto a cada caja), escalar el fondo limpio y escribir el texto encima, en una sola imagen.
- ``diagrama_rotulos``: igual, pero el texto además va a la capa (``rotulos``) y la base sin
  texto queda aparte (``base``), como las figuras del PDF.

Las palabras con un símbolo que la tipografía no tiene (♿) no se borran ni se escriben: quedan
las de la imagen original (escaladas).
"""
from __future__ import annotations

from pathlib import Path

ESCALA = 2
FUENTE = Path(__file__).with_name("fuentes") / "Overpass[wght].ttf"
TIPOS_SOLO_ESCALAR = ("pictograma", "demarcacion", "foto")
TIPOS_TEXTO = ("senal_texto", "mercancia_peligrosa", "diagrama_rotulos")
UMBRAL_TEXTO = 70           # distancia de color al fondo para considerar un píxel «tinta»
TEXTO_GRANDE_PX = 12        # alto mínimo (px del original) del texto que el modelo escala sin deformar


def glifo_ok(c: str) -> bool:
    """Caracteres que Overpass dibuja (latín, cifras y puntuación habitual)."""
    return c.isspace() or ord(c) < 0x250 or c in "–—‘’“”·•…"


OCR_SIMILITUD_MIN = 0.6     # texto confirmado vs. el que leyó el OCR en esa caja


def _similitud(a: str, b: str) -> float:
    import difflib

    return difflib.SequenceMatcher(None, (a or "").upper(), (b or "").upper()).ratio()


def redibujable(item: dict) -> bool:
    """Las cajas del OCR sirven para borrar y reescribir: todas las líneas tienen caja y el
    texto confirmado se parece al leído (si no, la caja puede ser de otro texto o no cubrirlo)."""
    lineas = [ln for ln in item.get("lineas") or [] if (ln.get("texto") or "").strip()]
    return bool(lineas) and not item.get("cajas_pendientes") and all(
        ln.get("w", 0) > 0 and ln.get("h", 0) > 0
        and _similitud(ln.get("texto_ocr"), ln.get("texto")) >= OCR_SIMILITUD_MIN for ln in lineas)


def cajas_de(item: dict) -> list[dict]:
    """Textos a reescribir: ``{t, ocr, x, y, w, h}`` en fracción de la imagen. Una por línea; si
    la línea trae un símbolo sin glifo (♿), una por palabra (las palabras del texto confirmado
    se emparejan por orden con las del OCR) y sin esa palabra, que queda la de la imagen. Vacío
    si el ítem no es ``redibujable``."""
    if not redibujable(item):
        return []
    out = []
    for ln in item.get("lineas") or []:
        t = (ln.get("texto") or "").strip()
        if not t:
            continue
        if all(glifo_ok(c) for c in t):
            out.append({"t": t, "ocr": ln.get("texto_ocr") or "", **{k: ln[k] for k in ("x", "y", "w", "h")}})
            continue
        palabras, ocr = t.split(), ln.get("palabras") or []
        if len(palabras) != len(ocr):
            continue
        for w, p in zip(palabras, ocr):
            if all(glifo_ok(c) for c in w):
                out.append({"t": w, "ocr": p.get("t") or "", **{k: p[k] for k in ("x", "y", "w", "h")}})
    return out


# ---------------------------------------------------------------------------
# Color, máscara y borrado
# ---------------------------------------------------------------------------
def _px(c: dict, W: int, H: int) -> tuple[int, int, int, int]:
    return (max(0, int(c["x"] * W)), max(0, int(c["y"] * H)),
            min(W, int(round((c["x"] + c["w"]) * W))), min(H, int(round((c["y"] + c["h"]) * H))))


def _anillo(arr, caja, grosor: int):
    import numpy as np

    H, W = arr.shape[:2]
    x0, y0, x1, y1 = caja
    X0, Y0, X1, Y1 = max(0, x0 - grosor), max(0, y0 - grosor), min(W, x1 + grosor), min(H, y1 + grosor)
    m = np.zeros((H, W), bool)
    m[Y0:Y1, X0:X1] = True
    m[y0:y1, x0:x1] = False
    return arr[m]


def fondo_de(arr, caja) -> tuple:
    """Color del fondo junto a la caja: la mediana del anillo que la rodea."""
    import numpy as np

    g = max(2, (caja[3] - caja[1]) // 4)
    pix = _anillo(arr, caja, g)
    if not len(pix):
        pix = arr.reshape(-1, arr.shape[-1])
    return tuple(int(v) for v in np.median(pix, axis=0))


def _distancia(arr, color):
    import numpy as np

    return np.sqrt(((arr[..., :3].astype(float) - np.array(color[:3], float)) ** 2).sum(-1))


def color_texto(arr, caja, fondo) -> tuple:
    """Color de la tinta en la caja: mediana de los píxeles más lejanos al fondo."""
    import numpy as np

    x0, y0, x1, y1 = caja
    sub = arr[y0:y1, x0:x1, :3]
    if not sub.size:
        return (0, 0, 0)
    d = _distancia(sub, fondo)
    sel = sub[d >= max(UMBRAL_TEXTO, d.max() * 0.6)]
    if not len(sel):
        return (0, 0, 0) if sum(fondo[:3]) > 380 else (255, 255, 255)
    return tuple(int(v) for v in np.median(sel, axis=0))


def _tinta(sub, color, fondo, desde: float = 0.2):
    """Píxeles de tinta: los que se alejan del fondo hacia el color del texto al menos ``desde``
    del camino (proyección sobre fondo→texto). Incluye el antialias de los bordes de las letras."""
    import numpy as np

    f = np.array(fondo[:3], float)
    v = np.array(color[:3], float) - f
    n2 = float((v ** 2).sum()) or 1.0
    d = sub[..., :3].astype(float) - f
    t = (d @ v) / n2
    # Solo colores en el camino fondo→tinta (el antialias gris de una letra negra sobre blanco),
    # no los de otra figura que cruza la caja (el mapa amarillo bajo «VÍA PANAM»).
    perp = np.sqrt(np.maximum((d ** 2).sum(-1) - (t ** 2) * n2, 0))
    return (t >= desde) & (perp <= 0.3 * np.sqrt(n2))


def preparar_cajas(img, cajas: list[dict]) -> list[dict]:
    """Agrega a cada caja ``color`` (tinta) y ``fondo`` (medido dentro de la caja, sin la tinta)
    y, si el texto confirmado es más largo que el leído por el OCR («XPLOSIVO» → «EXPLOSIVOS»,
    «LA DISCAPACIDAD» → «DE LA DISCAPACIDAD»), la amplía a lo ancho mientras siga habiendo
    tinta del mismo color en esa franja (huecos de hasta una letra, o de una palabra si faltan
    palabras). Coordenadas en fracción de la imagen."""
    import numpy as np

    arr = np.array(img.convert("RGBA"))[..., :3]
    H, W = arr.shape[:2]
    out = []
    for c in cajas:
        x0, y0, x1, y1 = _px(c, W, H)
        if x1 <= x0 or y1 <= y0:
            continue
        fondo = fondo_de(arr, (x0, y0, x1, y1))
        color = color_texto(arr, (x0, y0, x1, y1), fondo)
        sub = arr[y0:y1, x0:x1]
        # Fondo dentro de la caja, sin la tinta ni su antialias (cerca del fondo medido alrededor):
        # en texto chico el antialias gris es mayoría y oscurecía el fondo (parches grises).
        lejos = (_distancia(sub, color) > UMBRAL_TEXTO) & (_distancia(sub, fondo) < 40)
        if lejos.sum() >= 4:
            fondo = tuple(int(v) for v in np.median(sub[lejos], axis=0))
        faltan = len(c["t"]) - len(c.get("ocr") or c["t"])
        # Solo si el OCR leyó menos letras: ampliar siempre se come flechas y bordes del mismo
        # color pegados al texto (DESVÍO, el anillo de «10 TON»).
        if faltan > 0 and c.get("ocr"):
            h = y1 - y0
            ancho_letra = (x1 - x0) / max(1, len(c["ocr"]))
            hueco_max = int(h * (1.0 if len(c["t"].split()) > len(c["ocr"].split()) else 0.5))
            tope = int(ancho_letra * faltan * 1.3)       # entre los dos lados
            banda = _tinta(arr[y0:y1], color, fondo, 0.5).any(axis=0)
            for paso in (-1, 1):
                x = x0 if paso < 0 else x1 - 1
                borde, hueco, avance = x, 0, 0
                while 0 < x < W - 1 and avance < tope + hueco_max:
                    x += paso
                    avance += 1
                    if banda[x]:
                        borde, hueco = x, 0
                    else:
                        hueco += 1
                        if hueco > hueco_max:
                            break
                if paso < 0:
                    tope -= x0 - min(x0, borde)
                    x0 = min(x0, borde)
                else:
                    x1 = max(x1, min(borde + 1, x1 + max(0, tope)))
        borrar = {"x": x0 / W, "y": y0 / H, "w": (x1 - x0) / W, "h": (y1 - y0) / H}
        x0, x1 = _acotar_a_placa(arr, (x0, y0, x1, y1), fondo)
        out.append({**c, "x": x0 / W, "y": y0 / H, "w": (x1 - x0) / W, "h": (y1 - y0) / H,
                    "color": color, "fondo": fondo, "borrar": borrar})
    return out


def _parece_fondo(sub, fondo, tol: float = 60):
    return _distancia(sub, fondo) < tol


def _acotar_a_placa(arr, caja, fondo) -> tuple[int, int]:
    """Bordes x de la caja dentro de la placa: las columnas donde, justo encima y debajo del
    texto, hay fondo de la señal. Así el texto nuevo no se dibuja sobre el borde de un rombo
    ni fuera de la señal (EXPLOSIVOS, SALIDA). Las columnas de letras también tienen fondo
    arriba y abajo; las del borde o de afuera, no."""
    import numpy as np

    H, W = arr.shape[:2]
    x0, y0, x1, y1 = caja
    h = max(1, y1 - y0)
    m = max(1, int(h * 0.5))
    filas = np.r_[max(0, y0 - m):y0, y1:min(H, y1 + m)]
    if not len(filas):
        return x0, x1
    franja = arr[filas][:, :, :3]
    ok = _parece_fondo(franja, fondo).mean(axis=0) >= 0.6
    cx = (x0 + x1) // 2
    if not ok[cx]:
        return x0, x1
    a = b = cx
    while a > 0 and (ok[a - 1] or (a > 2 and ok[a - 3:a - 1].any())):
        a -= 1
    while b < W - 1 and (ok[b + 1] or (b < W - 3 and ok[b + 2:b + 4].any())):
        b += 1
    return max(x0, a), min(x1, b + 1)


def permitido(img, cajas: list[dict]):
    """Máscara (L, tamaño de la imagen) de dónde se puede escribir: alrededor de cada caja,
    los píxeles de fondo de la señal o de tinta. El texto nuevo nunca pinta encima de otro
    color (bordes, pictogramas, el exterior de la señal)."""
    import numpy as np
    from PIL import Image

    arr = np.array(img.convert("RGBA"))[..., :3]
    H, W = arr.shape[:2]
    out = np.zeros((H, W), bool)
    for c in cajas:
        x0, y0, x1, y1 = _px(c, W, H)
        m = max(1, (y1 - y0) // 4)
        X0, Y0, X1, Y1 = max(0, x0 - m), max(0, y0 - m), min(W, x1 + m), min(H, y1 + m)
        sub = arr[Y0:Y1, X0:X1]
        out[Y0:Y1, X0:X1] |= _parece_fondo(sub, c["fondo"]) | _tinta(sub, c["color"], c["fondo"], 0.0)
    return Image.fromarray((out * 255).astype("uint8"), "L")


def restos(img_borrada, cajas: list[dict]) -> float:
    """Fracción de tinta que queda tras borrar, en la caja ampliada un tercio de la altura de la
    letra por lado (restos de letras que la caja del OCR no cubría). Es una señal para la
    revisión, no un veredicto: también cuenta flechas o bordes del mismo color pegados al texto."""
    import numpy as np

    arr = np.array(img_borrada.convert("RGBA"))[..., :3]
    H, W = arr.shape[:2]
    quedan = total = 0
    for c in cajas:
        x0, y0, x1, y1 = _px(c, W, H)
        h = y1 - y0
        X0, X1 = max(0, x0 - h // 3), min(W, x1 + h // 3)
        sub = arr[y0:y1, X0:X1]
        if not sub.size:
            continue
        quedan += int(_tinta(sub, c["color"], c["fondo"], 0.5).sum())
        total += (y1 - y0) * (x1 - x0)
    return quedan / total if total else 0.0


def borrar_texto(img, cajas: list[dict]):
    """La imagen con la tinta de cada caja (``preparar_cajas``) pintada con el color del fondo.
    Solo se tocan los píxeles del color del texto (y un borde de 1 px por el antialias): el resto
    de la caja y lo que está fuera queda igual."""
    import numpy as np
    from PIL import Image, ImageFilter

    rgba = img.convert("RGBA")
    arr = np.array(rgba)
    H, W = arr.shape[:2]
    for c in cajas:
        x0, y0, x1, y1 = _px(c.get("borrar") or c, W, H)     # la caja completa, no la acotada a la placa
        m = max(1, (y1 - y0) // 10)
        x0, y0, x1, y1 = max(0, x0 - m), max(0, y0 - m), min(W, x1 + m), min(H, y1 + m)
        if x1 <= x0 or y1 <= y0:
            continue
        sub = arr[y0:y1, x0:x1]
        tinta = _tinta(sub[..., :3], c["color"], c["fondo"])
        fondo_px = sub[..., :3][~tinta & _parece_fondo(sub[..., :3], c["fondo"])]
        if len(fondo_px) and float(fondo_px.astype(float).std(axis=0).max()) < 18:
            # Fondo plano (placa de una señal): se pinta todo lo que es fondo o tinta, incluido el
            # antialias tenue que, escalado, se veía como una sombra alrededor del texto nuevo.
            masc = _parece_fondo(sub[..., :3], c["fondo"]) | _tinta(sub[..., :3], c["color"], c["fondo"], 0.0)
        else:
            masc = np.array(Image.fromarray((tinta * 255).astype("uint8")).filter(ImageFilter.MaxFilter(5))) > 0
            masc &= _tinta(sub[..., :3], c["color"], c["fondo"], 0.03)   # el borde ampliado, solo si no es fondo puro
        sub[masc, :3] = c["fondo"][:3]
        arr[y0:y1, x0:x1] = sub
    return Image.fromarray(arr, "RGBA")


# ---------------------------------------------------------------------------
# Escalado y texto
# ---------------------------------------------------------------------------
def escalar_x2(img, escalador):
    """×2 con el modelo (``escalador(img) → ×4``) y reducción LANCZOS. El alfa se escala aparte."""
    from PIL import Image

    rgba = img.convert("RGBA")
    W, H = rgba.size
    fondo = Image.new("RGB", rgba.size, "white")
    fondo.paste(rgba, mask=rgba.getchannel("A"))
    grande = escalador(fondo).resize((W * ESCALA, H * ESCALA), Image.LANCZOS).convert("RGBA")
    alfa = rgba.getchannel("A")
    if alfa.getextrema() != (255, 255):
        grande.putalpha(alfa.resize(grande.size, Image.LANCZOS))
    return grande


def _fuente(tam: int, peso: str):
    from PIL import ImageFont

    f = ImageFont.truetype(str(FUENTE), max(4, tam))
    try:
        f.set_variation_by_name(peso)
    except (OSError, ValueError):
        pass
    return f


def escribir(img, cajas: list[dict], colores: list[tuple], peso: str = "Bold", zona=None):
    """Escribe cada texto en su caja (fracción de la imagen): la tinta ocupa el alto de la
    caja y se ajusta al ancho (si la proporción es razonable) para calzar con el original."""
    from PIL import Image, ImageDraw

    out = img.convert("RGBA")
    W, H = out.size
    for c, color in zip(cajas, colores):
        x0, y0, x1, y1 = _px(c, W, H)
        bw, bh = x1 - x0, y1 - y0
        if bw < 2 or bh < 2:
            continue
        f = _fuente(int(bh * 1.4), peso)
        l, t, r, b = f.getbbox(c["t"])
        f = _fuente(max(4, int(bh * 1.4 * bh / max(1, b - t))), peso)
        l, t, r, b = f.getbbox(c["t"])
        tinta = Image.new("L", (r - l + 2, b - t + 2), 0)
        ImageDraw.Draw(tinta).text((-l + 1, -t + 1), c["t"], font=f, fill=255)
        iw, ih = tinta.size
        if 0.7 <= bw / iw <= 1.35:
            tinta = tinta.resize((bw, bh), Image.LANCZOS)
            pos = (x0, y0)
        else:
            k = min(bh / ih, bw / iw)
            tinta = tinta.resize((max(1, int(iw * k)), max(1, int(ih * k))), Image.LANCZOS)
            pos = (x0 + (bw - tinta.width) // 2, y0 + (bh - tinta.height) // 2)
        if zona is not None:
            from PIL import ImageChops

            z = zona.resize((W, H), Image.NEAREST).crop((pos[0], pos[1], pos[0] + tinta.width, pos[1] + tinta.height))
            tinta = ImageChops.multiply(tinta, z)
        capa = Image.new("RGBA", tinta.size, tuple(color[:3]) + (255,))
        out.paste(capa, pos, tinta)
    return out


def _hex(c) -> str:
    return "#%02x%02x%02x" % tuple(c[:3])


def mejorar(item: dict, img, escalador, modo: str = "auto") -> dict:
    """``{figura, base, rotulos, pasos}`` para un ítem de ``clasificacion.json`` y su imagen.
    ``base`` y ``rotulos`` solo en ``diagrama_rotulos`` (capa interactiva). ``modo="planos"``
    (señales: texto, números y formas simples) escala y deja colores uniformes (``aplanar``),
    sin borrar ni reescribir el texto."""
    tipo = item["tipo"]
    if modo == "planos":
        colores = paleta(img)
        return {"figura": aplanar(img, escalador, colores), "base": None, "rotulos": None,
                "pasos": ["escalar_x4", "colores_planos", "reducir_x2"], "paleta": ["#%02x%02x%02x" % c for c in colores]}
    cajas = cajas_de(item) if tipo in TIPOS_TEXTO else []
    if not cajas and tipo in TIPOS_TEXTO:
        # Sin cajas fiables no se puede reescribir el texto. Si es grande, el modelo lo escala
        # bien («2,4 m»); si es chico lo deforma, así que la imagen queda como está.
        altos = [ln["h"] * img.size[1] for ln in item.get("lineas") or [] if ln.get("h", 0) > 0]
        if altos and min(altos) >= TEXTO_GRANDE_PX:
            return {"figura": escalar_x2(img, escalador), "base": None, "rotulos": None,
                    "pasos": ["escalar_x2", "texto_grande_sin_cajas_fiables"]}
        return {"figura": None, "base": None, "rotulos": None, "pasos": ["sin_cambios", "texto_chico_sin_cajas_fiables"]}
    if not cajas:
        return {"figura": escalar_x2(img, escalador), "base": None, "rotulos": None, "pasos": ["escalar_x2"]}
    W, H = img.size
    cajas = preparar_cajas(img, cajas)
    colores = [c["color"] for c in cajas]
    borrada = borrar_texto(img, cajas)
    resto = round(restos(borrada, cajas), 4)
    limpia = escalar_x2(borrada, escalador)
    peso = "Regular" if tipo == "diagrama_rotulos" else "Bold"
    figura = escribir(limpia, cajas, colores, peso, zona=permitido(img, cajas))
    if tipo != "diagrama_rotulos":
        return {"figura": figura, "base": None, "rotulos": None, "restos": resto,
                "pasos": ["borrar_texto", "escalar_x2", f"escribir_overpass_{peso.lower()}"]}
    rot = []
    for c, col in zip(cajas, colores):
        r = {"t": c["t"], "x": round(c["x"], 4), "y": round(c["y"], 4), "w": round(c["w"], 4),
             "h": round(c["h"], 4), "size": round(c["h"] * H * 0.9 / W, 4)}
        if _hex(col) != "#000000":
            r["color"] = _hex(col)
        rot.append(r)
    return {"figura": figura, "base": limpia, "rotulos": rot, "restos": resto,
            "pasos": ["borrar_texto", "escalar_x2", "escribir_overpass_regular", "capa_rotulos"]}


def ssim(a, b) -> float:
    """SSIM global en gris (ventanas de 8×8) entre dos imágenes del mismo tamaño."""
    import numpy as np

    x = np.asarray(a.convert("L"), float)
    y = np.asarray(b.convert("L"), float)
    h, w = (min(x.shape[0], y.shape[0]) // 8) * 8, (min(x.shape[1], y.shape[1]) // 8) * 8
    if not h or not w:
        return 1.0
    x = x[:h, :w].reshape(h // 8, 8, w // 8, 8)
    y = y[:h, :w].reshape(h // 8, 8, w // 8, 8)
    mx, my = x.mean((1, 3)), y.mean((1, 3))
    vx, vy = x.var((1, 3)), y.var((1, 3))
    cxy = ((x - mx[:, None, :, None]) * (y - my[:, None, :, None])).mean((1, 3))
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    s = ((2 * mx * my + c1) * (2 * cxy + c2)) / ((mx ** 2 + my ** 2 + c1) * (vx + vy + c2))
    return float(s.mean())


def ssim_contra_original(nueva, original) -> float:
    """SSIM de la imagen mejorada reducida al tamaño original contra el original (fondo blanco)."""
    from PIL import Image

    def plano(im):
        im = im.convert("RGBA")
        f = Image.new("RGB", im.size, "white")
        f.paste(im, mask=im.getchannel("A"))
        return f

    return ssim(plano(nueva).resize(original.size, Image.LANCZOS), plano(original))


# ---------------------------------------------------------------------------
# Colores planos (señales: texto, números y formas simples sobre colores uniformes)
# ---------------------------------------------------------------------------
def paleta(img, max_colores: int = 8, min_frac: float = 0.006, fusion: float = 48) -> list[tuple]:
    """Colores de la señal: cuantización a pocos colores, fusionando los parecidos (los tonos
    intermedios del antialias y de la compresión) y descartando los que casi no aparecen."""
    import numpy as np

    from PIL import Image

    q = _plano(img).quantize(colors=16, method=Image.Quantize.MEDIANCUT)
    pal = np.array(q.getpalette()[:48], float).reshape(-1, 3)
    cuenta = np.bincount(np.array(q).ravel(), minlength=16).astype(float)
    orden = np.argsort(-cuenta)
    colores: list[list] = []          # [rgb, peso]
    for i in orden:
        if cuenta[i] <= 0:
            continue
        c = pal[i]
        for e in colores:
            if np.sqrt(((e[0] - c) ** 2).sum()) < fusion:
                e[0] = (e[0] * e[1] + c * cuenta[i]) / (e[1] + cuenta[i])
                e[1] += cuenta[i]
                break
        else:
            colores.append([c, cuenta[i]])
    total = cuenta.sum()
    out = []
    for e in colores:
        if e[1] / total < min_frac:
            continue
        c = tuple(int(round(v)) for v in e[0])
        if min(c) >= 215 and max(c) - min(c) <= 20:
            c = (255, 255, 255)                    # blanco del papel / de la señal: blanco puro
        if c not in out:
            out.append(c)
    return out[:max_colores]


def _plano(img):
    from PIL import Image

    rgba = img.convert("RGBA")
    f = Image.new("RGB", rgba.size, "white")
    f.paste(rgba, mask=rgba.getchannel("A"))
    return f


def aplanar(img, escalador, colores: list[tuple] | None = None):
    """La señal escalada ×2 con colores uniformes: el modelo la escala ×4, cada píxel toma el
    color de la paleta más cercano (sin degradados, halos ni sombras), un filtro de moda limpia
    los puntos sueltos y la reducción a ×2 suaviza los bordes. Nada se dibuja ni se inventa:
    las formas (también las letras) son las del original escalado."""
    import numpy as np
    from PIL import Image, ImageFilter

    colores = colores or paleta(img)
    pal = np.array(colores, float)
    base = _plano(img)
    W, H = base.size
    g = np.asarray(escalador(base).convert("RGB"), float)
    d = ((g[:, :, None, :] - pal[None, None, :, :]) ** 2).sum(-1)
    etiquetas = Image.fromarray(d.argmin(-1).astype("uint8"), "L").filter(ImageFilter.ModeFilter(5))
    plano = Image.fromarray(pal.astype("uint8")[np.asarray(etiquetas)], "RGB")
    out = plano.resize((W * ESCALA, H * ESCALA), Image.LANCZOS).convert("RGBA")
    alfa = img.convert("RGBA").getchannel("A")
    if alfa.getextrema() != (255, 255):
        out.putalpha(alfa.resize(out.size, Image.LANCZOS))
    return out

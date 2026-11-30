"""Texto dentro de imágenes raster: OCR local de Windows y clasificación de figuras.

`ocr_windows(img)` amplía la imagen (bicúbico, ×4 por defecto) y la pasa al OCR de
Windows (`Windows.Media.Ocr.OcrEngine`, idioma es-ES) en un subproceso PowerShell.
Devuelve líneas con palabras y cajas en **fracción de la imagen original**:

    [{"texto": "CEDA EL PASO", "x": .1, "y": .4, "w": .8, "h": .12,
      "palabras": [{"t": "CEDA", "x": .., "y": .., "w": .., "h": ..}, ...]}]

`clasificar(img, pie, lineas)` propone el tipo de la figura (heurística, la confirma
una persona): `pictograma | senal_texto | diagrama_rotulos | demarcacion | foto |
mercancia_peligrosa`. Solo lee: no modifica imágenes.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

TIPOS = ("pictograma", "senal_texto", "diagrama_rotulos", "demarcacion", "foto", "mercancia_peligrosa")


class OcrNoDisponible(RuntimeError):
    """El OCR de Windows no está (otro SO, sin PowerShell o sin el idioma)."""


# Lee una lista de PNG (un archivo por línea en $env:OCR_LISTA) y escribe un JSON por
# archivo: {"archivo", "ancho", "alto", "lineas": [{texto, palabras: [{t,x,y,w,h}]}]}
# o {"archivo", "error"}. Un solo proceso para el lote (arrancar WinRT cuesta ~1 s).
_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Esperar($op, $tipo) {
  $t = $asTask.MakeGenericMethod($tipo).Invoke($null, @($op)); $null = $t.Wait(-1); $t.Result
}
$lang = [Windows.Globalization.Language]::new($env:OCR_IDIOMA)
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
if ($engine -eq $null) { Write-Output '{"error_global": "sin_idioma"}'; exit 0 }
foreach ($ruta in (Get-Content -LiteralPath $env:OCR_LISTA -Encoding UTF8)) {
  if (-not $ruta) { continue }
  try {
    $f = Esperar ([Windows.Storage.StorageFile]::GetFileFromPathAsync($ruta)) ([Windows.Storage.StorageFile])
    $s = Esperar ($f.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
    $dec = Esperar ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($s)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bmp = Esperar ($dec.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    $res = Esperar ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult])
    $lineas = @()
    foreach ($l in $res.Lines) {
      $ps = @()
      foreach ($w in $l.Words) {
        $r = $w.BoundingRect
        $ps += [ordered]@{ t = $w.Text; x = $r.X; y = $r.Y; w = $r.Width; h = $r.Height }
      }
      $lineas += [ordered]@{ texto = $l.Text; palabras = $ps }
    }
    $o = [ordered]@{ archivo = [string]$ruta; ancho = $bmp.PixelWidth; alto = $bmp.PixelHeight; lineas = $lineas }
    $s.Dispose()
  } catch {
    $o = [ordered]@{ archivo = [string]$ruta; error = $_.Exception.Message }
  }
  Write-Output (ConvertTo-Json $o -Depth 6 -Compress)
}
"""

_MAX_DIM = 4000  # OcrEngine.MaxImageDimension es 10.000; más grande no ayuda


def _abrir(img):
    from PIL import Image

    if isinstance(img, (str, os.PathLike)):
        img = Image.open(img)
        img.load()
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        fondo = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(fondo, img)
    return img.convert("RGB")


def _ampliar(img, escala: float):
    from PIL import Image

    w, h = img.size
    f = min(escala, _MAX_DIM / max(w, h)) if max(w, h) * escala > _MAX_DIM else escala
    if f <= 1:
        return img, 1.0
    return img.resize((round(w * f), round(h * f)), Image.BICUBIC), f


def ocr_disponible() -> bool:
    if os.name != "nt":
        return False
    try:
        return ocr_windows_lote([_imagen_vacia()]) is not None
    except OcrNoDisponible:
        return False


def _imagen_vacia():
    from PIL import Image

    return Image.new("RGB", (40, 20), "white")


def ocr_windows(img, escala: float = 4, idioma: str = "es-ES") -> list[dict]:
    """OCR de una imagen (ruta o PIL). Ver `ocr_windows_lote`."""
    return ocr_windows_lote([img], escala=escala, idioma=idioma)[0]


def ocr_windows_lote(imgs, escala: float = 4, idioma: str = "es-ES", timeout: int = 900) -> list[list[dict]]:
    """OCR de varias imágenes en un solo subproceso. Devuelve, por imagen, sus líneas
    con cajas en fracción de la imagen original. Error de una imagen → `[]` para ella
    (y `OcrNoDisponible` si el OCR mismo no está)."""
    if os.name != "nt":
        raise OcrNoDisponible("el OCR de Windows solo existe en Windows")
    with tempfile.TemporaryDirectory() as tmp:
        from PIL import Image

        rutas, marcos = [], []
        for i, img in enumerate(imgs):
            grande, _ = _ampliar(_abrir(img), escala)
            # margen blanco: el OCR pierde letras pegadas al borde («PASO» → «PASC»)
            m = max(16, round(0.08 * max(grande.size)))
            lienzo = Image.new("RGB", (grande.width + 2 * m, grande.height + 2 * m), "white")
            lienzo.paste(grande, (m, m))
            p = Path(tmp) / f"ocr_{i:04d}.png"
            lienzo.save(p)
            rutas.append(str(p))
            marcos.append((grande.width, grande.height, m))
        lista = Path(tmp) / "lista.txt"
        lista.write_text("\n".join(rutas), encoding="utf-8")
        script = Path(tmp) / "ocr.ps1"
        script.write_text(_PS, encoding="utf-8-sig")
        env = dict(os.environ, OCR_LISTA=str(lista), OCR_IDIOMA=idioma)
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                capture_output=True, timeout=timeout, env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise OcrNoDisponible(f"no se pudo correr PowerShell: {e}") from e
        salida = proc.stdout.decode("utf-8", errors="replace")
        por_archivo = {}
        for linea in salida.splitlines():
            linea = linea.strip().lstrip("﻿")
            if not linea.startswith("{"):
                continue
            o = json.loads(linea)
            if "error_global" in o:
                raise OcrNoDisponible(f"OCR sin idioma {idioma}")
            por_archivo[o.get("archivo")] = o
        if not por_archivo and rutas:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise OcrNoDisponible(f"el OCR no respondió: {err[:300]}")
        return [_normalizar(por_archivo.get(r), *mc) for r, mc in zip(rutas, marcos)]


def _normalizar(o: dict | None, W: float, H: float, m: float = 0) -> list[dict]:
    """Cajas del lienzo con margen `m` (px) → fracción de la imagen ampliada W×H
    (= fracción de la original), recortadas a [0, 1]."""
    if not o or o.get("error") or not o.get("ancho"):
        return []
    W, H = float(W), float(H)

    def caja(p):
        x0 = min(max((p["x"] - m) / W, 0.0), 1.0)
        y0 = min(max((p["y"] - m) / H, 0.0), 1.0)
        x1 = min(max((p["x"] + p["w"] - m) / W, 0.0), 1.0)
        y1 = min(max((p["y"] + p["h"] - m) / H, 0.0), 1.0)
        return {"t": p["t"], "x": round(x0, 4), "y": round(y0, 4), "w": round(x1 - x0, 4), "h": round(y1 - y0, 4)}

    lineas = []
    for l in o.get("lineas") or []:
        ps = [caja(p) for p in (l.get("palabras") or [])]
        if not ps:
            continue
        x0 = min(p["x"] for p in ps)
        y0 = min(p["y"] for p in ps)
        x1 = max(p["x"] + p["w"] for p in ps)
        y1 = max(p["y"] + p["h"] for p in ps)
        lineas.append({"texto": l.get("texto") or " ".join(p["t"] for p in ps),
                       "x": round(x0, 4), "y": round(y0, 4), "w": round(x1 - x0, 4), "h": round(y1 - y0, 4),
                       "palabras": ps})
    return lineas


def texto_de(lineas: list[dict]) -> str:
    return "\n".join(l["texto"] for l in lineas)


def lineas_utiles(lineas: list[dict]) -> list[dict]:
    """Descarta el ruido típico del OCR sobre pictogramas (1 carácter suelto, símbolos)."""
    out = []
    for l in lineas:
        letras = re.sub(r"[^0-9A-Za-zÁÉÍÓÚÜÑáéíóúüñ]", "", l["texto"])
        if letras.isdigit():
            out.append(l)
        elif len(letras) >= 2 and len(set(letras.lower())) >= 2:  # «aaaa», «II» = trazos leídos como letras
            out.append(l)
    return out


def _binarizar(img, umbral: int = 110):
    from PIL import ImageOps

    return ImageOps.grayscale(img).point(lambda v: 255 if v > umbral else 0).convert("RGB")


# (nombre, transformación, escala). La primera es la de `ocr_windows`; las demás rescatan
# señales de fondo amarillo/naranja que el OCR no lee en color a ×4.
VARIANTES = (
    ("color_x4", None, 4),
    ("binaria_x4", _binarizar, 4),
    ("color_x2", None, 2),
    ("color_x6", None, 6),
)


def _puntaje(lineas: list[dict]) -> int:
    return sum(len(re.sub(r"[^0-9A-Za-zÁÉÍÓÚÜÑáéíóúüñ]", "", l["texto"])) for l in lineas_utiles(lineas))


def ocr_variantes(imgs, idioma: str = "es-ES", variantes=VARIANTES) -> list[dict]:
    """OCR de cada imagen con varias preparaciones; elige la lectura con más caracteres
    útiles (empate → la primera variante). Devuelve por imagen
    `{"lineas", "variante", "alternativas": {variante: texto}}`. Las alternativas quedan para
    que la persona compare: el OCR sobre texto chico se equivoca distinto en cada una."""
    base = [_abrir(i) for i in imgs]
    lecturas = {}
    for nombre, fn, escala in variantes:
        prep = [fn(b) if fn else b for b in base]
        lecturas[nombre] = ocr_windows_lote(prep, escala=escala, idioma=idioma)
    out = []
    for k in range(len(base)):
        mejor, mejor_p = variantes[0][0], -1
        for nombre, _, _ in variantes:
            pts = _puntaje(lecturas[nombre][k])
            if pts > mejor_p:
                mejor, mejor_p = nombre, pts
        out.append({"lineas": lecturas[mejor][k], "variante": mejor,
                    "alternativas": {n: texto_de(lineas_utiles(lecturas[n][k])) for n, _, _ in variantes}})
    return out


# ------------------------------------------------------------------ clasificación

_RE_MERCANCIA = re.compile(r"^\s*\d+(\.\d+)?\s*·")
_RE_DEMARCACION = re.compile(
    r"demarcaci|l[ií]nea|flecha|paso (de )?peatones|paso cebra|cruce peatonal|marca|pavimento|achurad|"
    r"zona de detenci|ciclov[ií]a|estacionamiento|bordillo|chevr", re.I)

# Colores plenos de las señales (HSV de PIL: 0-255). Rojo da la vuelta.
_COLORES = {
    "rojo": ((0, 12), (235, 255)),
    "naranja": ((13, 26), None),
    "amarillo": ((27, 45), None),
    "verde": ((60, 130), None),
    "azul": ((131, 185), None),
}


def _color_de(h: int) -> str | None:
    for nombre, (r1, r2) in _COLORES.items():
        if r1[0] <= h <= r1[1] or (r2 and r2[0] <= h <= r2[1]):
            return nombre
    return None


def _dominante(hsv, mascara):
    """(color pleno más frecuente, fracción de la máscara que cubre)."""
    s, v, h = hsv[..., 1][mascara], hsv[..., 2][mascara], hsv[..., 0][mascara]
    cuenta = {}
    for hh in h[(s > 110) & (v > 90)]:
        c = _color_de(int(hh))
        if c:
            cuenta[c] = cuenta.get(c, 0) + 1
    if not cuenta:
        return None, 0.0
    c = max(cuenta, key=cuenta.get)
    return c, cuenta[c] / float(mascara.sum())


def analizar(img) -> dict:
    """Medidas de la imagen para la heurística: forma exterior, color dominante del
    borde de la forma, número de colores."""
    import numpy as np
    from PIL import Image, ImageDraw

    rgb = _abrir(img)
    W, H = rgb.size
    a = np.asarray(rgb).astype(np.int16)
    # fondo = lo que se alcanza desde el borde con color casi blanco (o el del borde)
    marca = rgb.copy()
    for x, y in ((0, 0), (W - 1, 0), (0, H - 1), (W - 1, H - 1)):
        px = marca.getpixel((x, y))
        if px != (255, 0, 255) and min(px) > 200:
            ImageDraw.floodfill(marca, (x, y), (255, 0, 255), thresh=40)
    m = np.asarray(marca)
    fondo = (m[..., 0] == 255) & (m[..., 1] == 0) & (m[..., 2] == 255)
    objeto = ~fondo
    area = objeto.mean()
    # componentes del objeto: una figura compuesta (dos señales lado a lado) se mide por sus
    # partes grandes (≥ 15 % del objeto), no por la caja que las junta.
    from scipy import ndimage

    etiquetas, n = ndimage.label(objeto)
    forma = None
    relleno = caja = 0.0
    partes = 0
    if n:
        tam = ndimage.sum(objeto, etiquetas, range(1, n + 1))
        grandes = [k + 1 for k, t in enumerate(tam) if t >= 0.15 * tam.max()]
        partes = len(grandes)
        rellenos, cajas, union = [], 0.0, [W, H, 0, 0]
        for k in grandes:
            ys, xs = np.nonzero(etiquetas == k)
            bw, bh = xs.max() - xs.min() + 1, ys.max() - ys.min() + 1
            rellenos.append((tam[k - 1] / float(bw * bh), bw / float(bh)))
            cajas += bw * bh  # la caja de la forma: un rombo lleno ocupa ~50 % de ella
            union = [min(union[0], xs.min()), min(union[1], ys.min()), max(union[2], xs.max() + 1), max(union[3], ys.max() + 1)]
        area_union = float((union[2] - union[0]) * (union[3] - union[1]))
        # caja = cuánto de la imagen ocupan las formas: con varias partes, relativo al recuadro
        # que las junta (los huecos entre señales no cuentan), y ese recuadro sobre la imagen.
        caja = min(cajas / area_union, 1.0) * min(1.0, area_union / (W * H) / 0.85) if len(grandes) > 1             else cajas / float(W * H)
        relleno, prop = max(rellenos, key=lambda r: r[0])  # prop = ancho / alto de esa parte
        if relleno > 0.9:
            forma = "rectangulo"
        elif relleno > 0.7:
            forma = "circulo" if 0.8 < prop < 1.25 else "ovalo"
        elif relleno > 0.4:
            forma = "rombo" if 0.8 < prop < 1.25 else "triangulo"
    # banda exterior de la forma: píxeles del objeto a ≤ 6 % del borde del fondo
    hsv = np.asarray(rgb.convert("HSV")).astype(np.int16)
    banda = np.zeros_like(objeto)
    if objeto.any():
        r = max(2, round(min(W, H) * 0.06))
        f = fondo.copy()
        dil = f.copy()
        for _ in range(r):
            d = dil.copy()
            d[1:, :] |= dil[:-1, :]
            d[:-1, :] |= dil[1:, :]
            d[:, 1:] |= dil[:, :-1]
            d[:, :-1] |= dil[:, 1:]
            dil = d
        banda = dil & objeto
    color_borde, frac_borde, borde_oscuro = None, 0.0, 0.0
    if banda.sum() > 20:
        borde_oscuro = float((hsv[..., 2][banda] < 90).mean())
        color_borde, frac_borde = _dominante(hsv, banda)
    # color pleno dominante de todo el objeto (fondo azul/verde con marco blanco)
    color_obj, frac_obj = _dominante(hsv, objeto) if objeto.sum() > 20 else (None, 0.0)
    # colores: cubeta de 4 bits por canal, cuántas cubetas hacen el 90 % de los píxeles
    q = (a >> 4)
    clave = (q[..., 0] << 8) | (q[..., 1] << 4) | q[..., 2]
    _, n = np.unique(clave, return_counts=True)
    n = np.sort(n)[::-1]
    acum = np.cumsum(n) / n.sum()
    colores90 = int(np.searchsorted(acum, 0.9) + 1)
    # foto: muchos bordes suaves (degradados, texturas); un dibujo plano tiene saltos netos
    gr = np.abs(np.diff(a.mean(axis=2), axis=1))
    suave = float(((gr > 2) & (gr < 25)).mean())
    gris = float((hsv[..., 1] < 40).mean())
    oscuro = float((hsv[..., 2] < 110).mean())
    return {"ancho": W, "alto": H, "area_objeto": round(float(area), 3), "area_caja": round(float(caja), 3),
            "relleno": round(float(relleno), 3), "forma": forma, "partes": partes,
            "color_borde": color_borde, "frac_borde": round(frac_borde, 3), "borde_oscuro": round(borde_oscuro, 3),
            "color": color_obj, "frac_color": round(frac_obj, 3),
            "colores90": colores90, "suave": round(suave, 3), "gris": round(gris, 3), "oscuro": round(oscuro, 3)}


def clasificar(img, pie: str = "", lineas: list[dict] | None = None, medidas: dict | None = None) -> dict:
    """Tipo propuesto + motivo. `lineas` = salida de `ocr_windows` (útil)."""
    m = medidas or analizar(img)
    utiles = lineas_utiles(lineas or [])
    con_texto = bool(utiles)
    # señal: contorno exterior (rombo, círculo, rectángulo…) que abarca > 60 % de la imagen,
    # de color pleno (en el borde o en el fondo de la señal) o, si es rectangular, blanca con
    # marco oscuro (reglamentarias con leyenda).
    forma_ok = m["forma"] in ("rectangulo", "circulo", "rombo", "triangulo", "ovalo") and m["area_caja"] > 0.6
    color_pleno = (m["color_borde"] and m["frac_borde"] > 0.35) or (m["color"] and m["frac_color"] > 0.25)
    blanca_marco = m["forma"] == "rectangulo" and m["borde_oscuro"] > 0.25 and m["gris"] > 0.7 and m["oscuro"] < 0.5
    senal = forma_ok and (color_pleno or (blanca_marco and con_texto))
    if _RE_MERCANCIA.match(pie or ""):
        tipo, motivo = "mercancia_peligrosa", "pie «N.N ·»"
    elif m["suave"] > 0.2 or m["colores90"] > 180:
        tipo, motivo = "foto", f"degradados {m['suave']:.0%}, {m['colores90']} colores"
    elif m["gris"] > 0.75 and m["oscuro"] > 0.25:
        tipo, motivo = "demarcacion", "pavimento (gris oscuro)"
    elif senal:
        desc = f"{m['forma']} {m['color_borde'] or m['color'] or 'blanca'} ({m['area_caja']:.0%} del área)"
        tipo, motivo = ("senal_texto", f"señal {desc} con texto") if con_texto else ("pictograma", f"señal {desc} sin texto")
    elif _RE_DEMARCACION.search(pie or ""):
        tipo, motivo = "demarcacion", "pie de demarcación"
    elif con_texto:
        tipo, motivo = "diagrama_rotulos", f"{len(utiles)} líneas de texto"
    else:
        tipo, motivo = "pictograma", "sin texto"
    return {"tipo": tipo, "motivo": motivo, "medidas": m}

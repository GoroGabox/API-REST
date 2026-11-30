"""rotulos_raster: OCR de Windows (se salta si no está) y heurística de clasificación."""
from __future__ import annotations

import unittest

from django.test import SimpleTestCase


def _fuente(tam):
    from PIL import ImageFont

    for nombre in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(nombre, tam)
        except OSError:
            continue
    return ImageFont.load_default()


def _con_texto(texto="CEDA EL PASO", tam=(420, 120), fondo="white", tinta="black"):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", tam, fondo)
    d = ImageDraw.Draw(img)
    f = _fuente(40)
    x0, y0, x1, y1 = d.textbbox((0, 0), texto, font=f)
    d.text(((tam[0] - (x1 - x0)) / 2 - x0, (tam[1] - (y1 - y0)) / 2 - y0), texto, fill=tinta, font=f)
    return img


class OcrWindowsTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from content_pipeline.media.rotulos_raster import ocr_disponible

        if not ocr_disponible():
            raise unittest.SkipTest("OCR de Windows no disponible")

    def test_lee_texto_grande_con_cajas_en_fraccion(self):
        from content_pipeline.media.rotulos_raster import ocr_windows, texto_de

        lineas = ocr_windows(_con_texto())
        self.assertEqual(texto_de(lineas).replace(" ", "").upper(), "CEDAELPASO")
        l = lineas[0]
        self.assertEqual([p["t"] for p in l["palabras"]], ["CEDA", "EL", "PASO"])
        # la caja de la línea queda centrada en la imagen original (fracciones 0-1)
        for k in ("x", "y", "w", "h"):
            self.assertTrue(0 <= l[k] <= 1, (k, l[k]))
        self.assertAlmostEqual(l["x"] + l["w"] / 2, 0.5, delta=0.05)
        self.assertAlmostEqual(l["y"] + l["h"] / 2, 0.5, delta=0.08)

    def test_lote_y_imagen_sin_texto(self):
        from PIL import Image

        from content_pipeline.media.rotulos_raster import ocr_windows_lote

        vacia = Image.new("RGB", (200, 200), "white")
        res = ocr_windows_lote([vacia, _con_texto("PARE", tinta="white", fondo=(200, 0, 0))])
        self.assertEqual(res[0], [])
        self.assertEqual(res[1][0]["texto"].upper(), "PARE")


class ClasificarTests(SimpleTestCase):
    def _senal_circular(self):
        from PIL import Image, ImageDraw

        img = Image.new("RGB", (200, 200), "white")
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 196, 196), fill=(220, 0, 0))
        d.ellipse((30, 30, 170, 170), fill="white")
        d.rectangle((60, 90, 140, 110), fill="black")
        return img

    def test_senal_sin_y_con_texto(self):
        from content_pipeline.media.rotulos_raster import clasificar

        img = self._senal_circular()
        c = clasificar(img, "No virar", [])
        self.assertEqual(c["tipo"], "pictograma")
        self.assertEqual(c["medidas"]["forma"], "circulo")
        self.assertEqual(c["medidas"]["color_borde"], "rojo")
        linea = [{"texto": "50", "x": .4, "y": .4, "w": .2, "h": .2, "palabras": []}]
        self.assertEqual(clasificar(img, "Velocidad máxima", linea)["tipo"], "senal_texto")

    def test_mercancia_por_pie_y_diagrama_por_texto(self):
        from content_pipeline.media.rotulos_raster import clasificar

        img = _con_texto("Calzada")
        self.assertEqual(clasificar(img, "5.1 · Sustancias comburentes.", [])["tipo"], "mercancia_peligrosa")
        linea = [{"texto": "Calzada", "x": .2, "y": .3, "w": .6, "h": .3, "palabras": []}]
        self.assertEqual(clasificar(img, "Partes de la vía", linea)["tipo"], "diagrama_rotulos")

    def test_foto_por_numero_de_colores(self):
        import numpy as np
        from PIL import Image

        from content_pipeline.media.rotulos_raster import clasificar

        # degradado con algo de ruido (como un cielo o el asfalto de una foto)
        rng = np.random.default_rng(0)
        y, x = np.mgrid[0:120, 0:160]
        base = np.stack([x * 1.2, y * 1.5, (x + y) * 0.6], axis=-1) + rng.normal(0, 3, (120, 160, 3))
        img = Image.fromarray(np.clip(base, 0, 255).astype(np.uint8))
        self.assertEqual(clasificar(img, "Camión", [])["tipo"], "foto")

    def test_ruido_de_un_caracter_no_cuenta_como_texto(self):
        from content_pipeline.media.rotulos_raster import lineas_utiles

        self.assertEqual(lineas_utiles([{"texto": "—"}, {"texto": "l"}, {"texto": "PARE"}, {"texto": "5"},
                                        {"texto": "aaaaaa"}, {"texto": "II"}, {"texto": "88"}]),
                         [{"texto": "PARE"}, {"texto": "5"}, {"texto": "88"}])

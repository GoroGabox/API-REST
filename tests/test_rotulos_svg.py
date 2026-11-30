"""Rótulos de las láminas SVG (capa interactiva): medición en Chrome, señales, grupos y base sin texto."""
from __future__ import annotations

from django.test import SimpleTestCase

from content_pipeline.processors import curso_html as H
from content_pipeline.processors.figura_rotulos import validar

SVG = """<svg viewBox="0 0 400 200">
 <g font-family="Arial,sans-serif" font-weight="700" text-anchor="middle">
  <polygon points="40,20 80,20 108,48 108,88 80,116 40,116 12,88 12,48" fill="#c8102e"/>
  <text x="60" y="76" font-size="26" fill="#fff">PARE</text>
 </g>
 <text x="60" y="150" font-size="12" text-anchor="middle" fill="#1d1f22">Pare (detención total)</text>
 <g transform="translate(200,40) scale(2)">
  <text x="10" y="10" font-size="8" fill="#1d1f22">Escalado</text>
 </g>
 <text x="200" y="190" font-size="9" text-anchor="middle">131</text>
 <text x="300" y="150" font-size="10" text-anchor="middle">Verde</text>
 <text x="300" y="163" font-size="10" text-anchor="middle" font-weight="700">Paso</text>
</svg>"""


class AgruparLineasTests(SimpleTestCase):
    def test_lineas_alineadas_comparten_grupo(self):
        rot = [
            {"t": "Verde", "x": 0.70, "y": 0.70, "w": 0.10, "h": 0.06, "size": 0.025, "anchor": "middle"},
            {"t": "Paso", "x": 0.71, "y": 0.765, "w": 0.08, "h": 0.06, "size": 0.025, "anchor": "middle"},
            {"t": "Lejos", "x": 0.10, "y": 0.10, "w": 0.10, "h": 0.06, "size": 0.025},
        ]
        H.agrupar_lineas(rot)
        self.assertEqual(rot[0].get("g"), rot[1].get("g"))
        self.assertIsNotNone(rot[0].get("g"))
        self.assertNotIn("g", rot[2])
        self.assertEqual(validar(rot), [])


class SinTextosTests(SimpleTestCase):
    def test_quita_solo_los_indices_pedidos(self):
        s = H.svg_sin_textos(SVG, {1, 2})
        self.assertIn(">PARE<", s)
        self.assertNotIn("Pare (detención total)", s)
        self.assertNotIn("Escalado", s)
        self.assertIn(">Verde<", s)


class RotulosSvgTests(SimpleTestCase):
    def setUp(self):
        if not H.navegador():
            self.skipTest("Sin Chrome/Edge para medir los textos")

    def test_senal_se_queda_y_el_resto_va_a_la_capa(self):
        rot, quitar = H.rotulos_svg(SVG)
        textos = [r["t"] for r in rot]
        self.assertNotIn("PARE", textos)                       # dentro del octógono rojo
        self.assertNotIn(0, quitar)
        self.assertNotIn("131", textos)                         # cifra: parte del dibujo
        self.assertIn("Pare (detención total)", textos)
        self.assertEqual(validar(rot), [])
        esc = next(r for r in rot if r["t"] == "Escalado")
        pie = next(r for r in rot if r["t"].startswith("Pare ("))
        # 8 px × scale(2) = 16 px > 12 px del pie: el tamaño incluye el transform
        self.assertGreater(esc["size"], pie["size"])
        verde = next(r for r in rot if r["t"] == "Verde")
        paso = next(r for r in rot if r["t"] == "Paso")
        self.assertEqual(verde.get("g"), paso.get("g"))
        self.assertEqual(paso.get("peso"), "bold")
        # Coordenadas en el encuadre con margen: el pie centrado en x=60 de 400 (+ 2 % de margen)
        cx = pie["x"] + pie["w"] / 2
        self.assertAlmostEqual(cx, (60 + 400 * H.MARGEN_LAMINA) / (400 * (1 + 2 * H.MARGEN_LAMINA)), delta=0.01)

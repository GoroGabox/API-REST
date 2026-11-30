"""Mejora de imágenes raster (A2–A5): cajas fiables, borrado del texto, reescritura y aplicar al curso."""
from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import SimpleTestCase

from content_pipeline.media import mejora_raster as M


def x4(im):
    from PIL import Image

    return im.resize((im.width * 4, im.height * 4), Image.BICUBIC)


def _senal(texto="PARE"):
    """Señal sintética: fondo rojo, texto blanco; devuelve (imagen, ítem de clasificación)."""
    from PIL import Image, ImageDraw

    im = Image.new("RGB", (160, 100), (200, 20, 30))
    d = ImageDraw.Draw(im)
    f = M._fuente(30, "Bold")
    l, t, r, b = f.getbbox(texto)
    x, y = 30, 35
    d.text((x - l, y - t), texto, font=f, fill=(255, 255, 255))
    linea = {"texto": texto, "texto_ocr": texto, "x": x / 160, "y": y / 100, "w": (r - l) / 160, "h": (b - t) / 100,
             "palabras": [{"t": texto, "x": x / 160, "y": y / 100, "w": (r - l) / 160, "h": (b - t) / 100}]}
    return im, {"sha": "a" * 40, "tipo": "senal_texto", "pie": "Pare", "texto": texto, "lineas": [linea]}


class CajasTests(SimpleTestCase):
    def test_redibujable_exige_cajas_y_texto_parecido(self):
        _, it = _senal()
        self.assertTrue(M.redibujable(it))
        it["lineas"][0]["texto_ocr"] = "044"
        self.assertFalse(M.redibujable(it))
        _, it = _senal()
        it["lineas"].append({"texto": "m", "texto_ocr": "", "x": 0, "y": 0, "w": 0, "h": 0})
        self.assertFalse(M.redibujable(it))
        _, it = _senal()
        it["cajas_pendientes"] = True
        self.assertEqual(M.cajas_de(it), [])

    def test_simbolo_sin_glifo_queda_en_la_imagen(self):
        _, it = _senal()
        it["lineas"][0].update({"texto": "EXCEPTO ♿", "texto_ocr": "EXCEPTO &", "palabras": [
            {"t": "EXCEPTO", "x": 0.1, "y": 0.3, "w": 0.4, "h": 0.1}, {"t": "&", "x": 0.6, "y": 0.3, "w": 0.1, "h": 0.1}]})
        self.assertEqual([c["t"] for c in M.cajas_de(it)], ["EXCEPTO"])


class MejorarTests(SimpleTestCase):
    def test_borrar_texto_deja_el_fondo(self):
        import numpy as np

        im, it = _senal()
        cajas = M.preparar_cajas(im, M.cajas_de(it))
        self.assertEqual(cajas[0]["color"][:3], (255, 255, 255))
        limpia = np.array(M.borrar_texto(im, cajas).convert("RGB")).astype(int)
        blancos = ((limpia > 200).all(-1)).sum()
        self.assertEqual(blancos, 0)                       # no queda tinta blanca

    def test_amplia_la_caja_si_el_ocr_leyo_menos_letras(self):
        im, it = _senal("EXPLOSIVO")
        ln = it["lineas"][0]
        ln["texto_ocr"] = "XPLOSIVO"
        ancho = ln["w"]
        ln["x"], ln["w"] = ln["x"] + ancho / 9, ancho * 8 / 9    # el OCR no vio la «E»
        cajas = M.preparar_cajas(im, M.cajas_de(it))
        self.assertLess(cajas[0]["x"], ln["x"] - 0.02)

    def test_senal_se_escala_y_se_reescribe(self):
        im, it = _senal()
        r = M.mejorar(it, im, x4)
        self.assertEqual(r["figura"].size, (320, 200))
        self.assertIn("escribir_overpass_bold", r["pasos"])
        self.assertIsNone(r["base"])
        self.assertGreater(M.ssim_contra_original(r["figura"], im), 0.7)

    def test_texto_chico_sin_cajas_no_se_toca(self):
        im, it = _senal()
        it["lineas"][0].update({"texto_ocr": "x", "h": 0.05})
        r = M.mejorar(it, im, x4)
        self.assertIsNone(r["figura"])
        self.assertIn("sin_cambios", r["pasos"])

    def test_diagrama_lleva_capa_y_base(self):
        im, it = _senal("Tachas")
        it["tipo"] = "diagrama_rotulos"
        r = M.mejorar(it, im, x4)
        self.assertEqual([x["t"] for x in r["rotulos"]], ["Tachas"])
        self.assertEqual(r["base"].size, r["figura"].size)
        from content_pipeline.processors.figura_rotulos import validar

        self.assertEqual(validar(r["rotulos"]), [])


class AplicarTests(SimpleTestCase):
    def test_aplica_solo_lo_aprobado_y_el_pie_revisado(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            sal = tmp / "resultado"
            sal.mkdir()
            (sal / "aaaa.png").write_bytes(b"png")
            a, b = "a" * 40, "b" * 40
            (sal / "resultado.json").write_text(json.dumps({
                a: {"tipo": "pictograma", "pasos": ["escalar_x2"], "archivo": "aaaa.png", "ancho": 20, "alto": 10, "ssim": 0.97},
                b: {"tipo": "pictograma", "pasos": ["escalar_x2"], "archivo": "aaaa.png", "ancho": 20, "alto": 10, "ssim": 0.97},
            }), encoding="utf-8")
            clas = tmp / "clas.json"
            clas.write_text(json.dumps({"estado": "revisada", "items": [
                {"sha": a, "tipo": "pictograma", "pie": "x"}, {"sha": b, "tipo": "pictograma", "pie": "y", "pie_revisado": "Pie nuevo"}]}),
                encoding="utf-8")
            aprob = tmp / "aprob.json"
            aprob.write_text(json.dumps({"items": [{"sha": a, "aprobada": True}, {"sha": b, "aprobada": False}]}), encoding="utf-8")

            def rec(h):
                return {"tipo": "imagen", "url": f"https://m/{h[:16]}.png", "archivo_local": f"figs/{h[:16]}.png",
                        "meta": {"hash": h, "pie": "viejo", "alt": "viejo"}}

            src = tmp / "curso.json"
            src.write_text(json.dumps({"lessons": [{"recursos": [rec(a), rec(b)]}]}), encoding="utf-8")
            out = tmp / "curso_mej.json"
            call_command("mejorar_imagenes", aplicar=True, clasificacion=str(clas), salida=str(sal), aprobacion=str(aprob),
                         course=str(src), out=str(out), stdout=io.StringIO())
            ra, rb = json.loads(out.read_text(encoding="utf-8"))["lessons"][0]["recursos"]
            self.assertEqual(ra["archivo_local"], "resultado/aaaa.png")
            self.assertNotIn("url", ra)
            self.assertEqual(ra["meta"]["url_anterior"], f"https://m/{a[:16]}.png")
            self.assertEqual(ra["meta"]["mejora"]["pasos"], ["escalar_x2"])
            self.assertIn("url", rb)                              # no aprobada: igual
            self.assertEqual(rb["meta"]["pie"], "Pie nuevo")      # pero el pie corregido sí
            self.assertEqual(rb["meta"]["pie_anterior"], "viejo")


class PlanosTests(SimpleTestCase):
    def test_colores_uniformes_y_blanco_puro(self):
        import numpy as np

        im, it = _senal()
        from PIL import ImageDraw

        ImageDraw.Draw(im).rectangle((0, 0, 159, 8), fill=(247, 246, 244))   # «blanco» del papel
        pal = M.paleta(im)
        self.assertIn((255, 255, 255), pal)
        r = M.mejorar(it, im, x4, modo="planos")
        self.assertEqual(r["figura"].size, (320, 200))
        self.assertIn("colores_planos", r["pasos"])
        arr = np.asarray(r["figura"].convert("RGB"))[40:160, 10:50].reshape(-1, 3)   # zona de fondo rojo
        self.assertLessEqual(len({tuple(p) for p in arr}), 3)

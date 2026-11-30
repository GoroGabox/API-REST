"""Rótulos de figuras del PDF: capa de texto (rotulos_pdf) + base sin texto (render_sin_texto)."""
from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import SimpleTestCase

from content_pipeline.processors import figura_rotulos

BBOX = (100.0, 100.0, 500.0, 400.0)


def _imagen() -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (800, 600), "white")
    d = ImageDraw.Draw(img)
    d.rectangle((40, 40, 760, 560), fill=(30, 90, 200))
    d.ellipse((200, 150, 600, 450), fill=(240, 200, 20))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _pdf(doc=None):
    import fitz

    doc = doc or fitz.open()
    page = doc.new_page()
    page.insert_image(fitz.Rect(BBOX), stream=_imagen())
    page.insert_text((120, 140), "Freno de mano", fontsize=8, color=(1, 0, 0))
    page.insert_text((300, 380), "Pedal", fontsize=6, fontname="hebo")
    page.insert_text((72, 60), "Texto del cuerpo fuera de la figura", fontsize=10)
    return doc


class RotulosPdfTests(SimpleTestCase):
    def test_rotulos_validos_y_normalizados(self):
        from content_pipeline.media.images import rotulos_pdf

        doc = _pdf()
        rot = rotulos_pdf(doc[0], BBOX)
        self.assertEqual(figura_rotulos.validar(rot), [])
        textos = {r["t"]: r for r in rot}
        self.assertEqual(set(textos), {"Freno de mano", "Pedal"})       # el cuerpo queda fuera
        freno, pedal = textos["Freno de mano"], textos["Pedal"]
        self.assertAlmostEqual(freno["x"], 20 / 400, delta=0.01)
        self.assertAlmostEqual(freno["size"], 8 / 400, places=3)
        self.assertEqual(freno["color"], "#ff0000")
        self.assertNotIn("peso", freno)
        self.assertEqual(pedal["peso"], "bold")
        self.assertNotIn("color", pedal)
        self.assertGreater(pedal["y"], 0.8)

    def test_linea_cortada_por_el_recorte_no_es_rotulo(self):
        from content_pipeline.media.images import rotulos_pdf

        doc = _pdf()
        doc[0].insert_text((300, 103), "Cortado arriba", fontsize=8)   # más de la mitad sobre el recorte
        self.assertNotIn("Cortado arriba", {r["t"] for r in rotulos_pdf(doc[0], BBOX)})

    def test_versalitas(self):
        from content_pipeline.media.images import _VERSALITAS

        self.assertTrue(_VERSALITAS.search("gobCL-Bold-SC700"))
        self.assertFalse(_VERSALITAS.search("gobCL-Bold"))

    def test_base_sin_texto_conserva_la_imagen(self):
        import fitz
        from PIL import Image

        from content_pipeline.media.images import render_sin_texto

        doc = _pdf()
        con = doc[0].get_pixmap(clip=fitz.Rect(BBOX), dpi=150)
        sin = render_sin_texto(doc, 1, BBOX, 150)
        self.assertEqual((sin.width, sin.height), (con.width, con.height))
        # el documento original no cambia
        self.assertIn("Freno de mano", doc[0].get_text("text", clip=fitz.Rect(BBOX)))

        # mismos píxeles salvo donde estaba el texto
        im_con = Image.frombytes("RGB", (con.width, con.height), con.samples)
        im_sin = Image.frombytes("RGB", (sin.width, sin.height), sin.samples)
        diff = sum(1 for a, b in zip(im_con.getdata(), im_sin.getdata()) if a != b)
        self.assertGreater(diff, 0)                                   # se borró algo (el texto)
        self.assertLess(diff, con.width * con.height * 0.05)          # y solo eso
        # un punto de la imagen lejos del texto conserva su color
        self.assertEqual(im_sin.getpixel((sin.width // 2, sin.height // 2)),
                         im_con.getpixel((con.width // 2, con.height // 2)))
        # donde estaba el texto rojo ahora se ve la imagen (azul), no rojo ni blanco
        x = int((125 - BBOX[0]) / 400 * sin.width)
        y = int((137 - BBOX[1]) / 300 * sin.height)
        r, g, b = im_sin.getpixel((x, y))
        self.assertGreater(b, 150)
        self.assertLess(r, 100)

    def test_base_sin_texto_no_tiene_texto(self):
        import fitz

        from content_pipeline.media import images

        doc = _pdf()
        capturado = {}
        original = fitz.Page.get_pixmap

        def espia(page, *a, **kw):
            capturado["texto"] = page.get_text("text", clip=fitz.Rect(BBOX))
            capturado["imagenes"] = len(page.get_images())
            return original(page, *a, **kw)

        fitz.Page.get_pixmap = espia
        try:
            images.render_sin_texto(doc, 1, BBOX, 72)
        finally:
            fitz.Page.get_pixmap = original
        self.assertEqual(capturado["texto"].strip(), "")
        self.assertEqual(capturado["imagenes"], 1)


class RerenderRotulosTests(SimpleTestCase):
    def test_comando_agrega_capa_y_omite_senales(self):
        import fitz

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            pdf = tmp / "libro.pdf"
            _pdf().save(str(pdf))
            with fitz.open(str(pdf)) as d:
                pix = d[0].get_pixmap(clip=fitz.Rect(BBOX), dpi=150)

            def rec(clave, pie, h):
                return {"tipo": "imagen", "rol": "figura", "clave": clave, "archivo_local": f"figs/{clave}.png",
                        "meta": {"pie": pie, "hash": h, "pagina": 1, "bbox": list(BBOX), "dpi": 150,
                                 "ancho": pix.width, "alto": pix.height, "origen": "pdf"}}

            curso = {"lessons": [
                {"nombre": "Frenos", "recursos": [rec("F-1", "Mandos del vehículo", "a" * 40),
                                                  rec("F-2", "Señal de PARE", "b" * 40)]},
                {"nombre": "Anexo", "anexo": True, "recursos": [rec("F-3", "Mandos (anexo)", "c" * 40)]},
            ]}
            src = tmp / "curso.json"
            src.write_text(json.dumps(curso), encoding="utf-8")
            out = tmp / "curso_rotulos.json"
            call_command("rerender_figuras", rotulos=True, course=str(src), contenido=str(pdf), out=str(out),
                         stdout=io.StringIO())

            lecs = json.loads(out.read_text(encoding="utf-8"))["lessons"]
            r1, r2 = lecs[0]["recursos"]
            self.assertEqual(figura_rotulos.validar(r1["meta"]["rotulos"]), [])
            base = out.parent / r1["archivo_base_sin_texto"]
            self.assertTrue(base.exists())
            self.assertEqual(r1["archivo_local"], "figs/F-1.png")
            from PIL import Image

            self.assertEqual(Image.open(base).size, (pix.width, pix.height))
            self.assertNotIn("rotulos", r2["meta"])                         # señal
            self.assertNotIn("rotulos", lecs[1]["recursos"][0]["meta"])     # anexo

            # con un umbral bajo, la figura ya es legible y no se toca
            out2 = tmp / "curso_rotulos2.json"
            call_command("rerender_figuras", rotulos=True, min_px=1, course=str(src), contenido=str(pdf),
                         out=str(out2), stdout=io.StringIO())
            self.assertNotIn("rotulos", json.loads(out2.read_text(encoding="utf-8"))["lessons"][0]["recursos"][0]["meta"])


class GruposYRecorteTests(SimpleTestCase):
    def test_lineas_de_un_parrafo_comparten_grupo(self):
        import fitz

        from content_pipeline.media.images import rotulos_pdf

        doc = fitz.open()
        page = doc.new_page()
        page.insert_image(fitz.Rect(BBOX), stream=_imagen())
        page.insert_textbox(fitz.Rect(120, 120, 260, 170), "Tacómetro: velocidad del motor en revoluciones",
                            fontsize=8)
        page.insert_text((380, 380), "Pedal", fontsize=8)
        rot = rotulos_pdf(page, BBOX)
        varias = [r for r in rot if r["t"] != "Pedal"]
        self.assertGreater(len(varias), 1)
        self.assertEqual(len({r.get("g") for r in varias}), 1)
        self.assertIsNotNone(varias[0].get("g"))
        self.assertNotIn("g", next(r for r in rot if r["t"] == "Pedal"))
        ley = figura_rotulos.posiciones(rot, 360, 270)["leyenda"]
        self.assertEqual(len(ley), 2)
        self.assertNotIn(" · ", next(x["t"] for x in ley if x["t"] != "Pedal"))   # oración: une con espacio

    def test_amplia_el_recorte_para_no_cortar_un_rotulo(self):
        import fitz

        from content_pipeline.media.images import ampliar_por_texto_cortado

        doc = fitz.open()
        page = doc.new_page()
        page.insert_image(fitz.Rect(BBOX), stream=_imagen())
        page.insert_text((150, 104), "Rótulo cortado arriba", fontsize=10)     # sobresale por arriba
        page.insert_text((72, 40), "Cuerpo de la página lejos", fontsize=10)   # no se toca
        nuevo = ampliar_por_texto_cortado(page, BBOX)
        self.assertLess(nuevo.y0, BBOX[1])
        self.assertGreater(nuevo.y0, BBOX[1] - 300 * 0.15 - 0.1)
        self.assertEqual((nuevo.x0, nuevo.x1, nuevo.y1), (BBOX[0], BBOX[2], BBOX[3]))
        self.assertEqual(ampliar_por_texto_cortado(page, (100, 200, 500, 400)), fitz.Rect(100, 200, 500, 400))


PROSA = ("Luz verde: indica paso. Los vehículos que la enfrentan pueden continuar en el mismo sentido "
         "o virar, a menos que en el lugar haya una señal de tránsito que prohíba algún viraje.")


def _cuadro_de_texto():
    """Página como las del libro: título en mayúsculas, dibujo a la izquierda con un rótulo con
    línea guía y una escala, y un párrafo de prosa a la derecha, todo dentro del recorte."""
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.draw_rect(fitz.Rect(100, 100, 500, 125), color=None, fill=(0.06, 0.41, 0.71))       # banda
    page.insert_text((180, 117), "SIGNIFICADO DE LAS LUCES", fontsize=11, color=(1, 1, 1))
    page.insert_image(fitz.Rect(110, 140, 250, 300), stream=_imagen())
    page.draw_line(fitz.Point(200, 300), fitz.Point(230, 330), color=(0, 0.5, 0.8))        # línea guía
    page.insert_text((232, 338), "Freno de mano", fontsize=6)
    page.insert_text((130, 360), "50 m", fontsize=6)
    page.insert_textbox(fitz.Rect(270, 140, 495, 300), PROSA, fontsize=9)
    return doc


class ClasificacionTextosTests(SimpleTestCase):
    def test_es_cifra(self):
        for t in ("50", "4 cm", "90 km/h", "1001", "metros", "S", "PE", "131", "0,3"):
            self.assertTrue(figura_rotulos.es_cifra(t), t)
        for t in ("Pedal", "Freno de mano", "Luz de freno", "Motor"):
            self.assertFalse(figura_rotulos.es_cifra(t), t)

    def test_clases_y_zona_grafica(self):
        from content_pipeline.media.images import clasificar_textos, zona_grafica

        page = _cuadro_de_texto()[0]
        gs = clasificar_textos(page, BBOX, pie="Semáforo en luz verde")
        clase = {g["t"][:20]: g["clase"] for g in gs}
        self.assertEqual(clase["SIGNIFICADO DE LAS L"], "titulo")
        self.assertEqual(clase["Freno de mano"], "rotulo")
        self.assertEqual(clase["50 m"], "cifra")
        self.assertEqual({g["clase"] for g in gs if g["t"].startswith(("Luz verde", "o virar"))}, {"prosa"})
        z = zona_grafica(page, BBOX, gs)
        self.assertIsNotNone(z)
        self.assertLess(z.x1, 270)                 # la prosa queda fuera
        self.assertGreater(z.y0, 120)              # el título y su banda también
        self.assertGreaterEqual(z.y1, 338)         # el rótulo y la escala siguen adentro

    def test_revision_humana_fuerza_la_clase(self):
        from content_pipeline.media.images import clasificar_textos

        page = _cuadro_de_texto()[0]
        gs = clasificar_textos(page, BBOX, forzar={"rotulo": ["Luz verde: indica"]})
        self.assertEqual(next(g for g in gs if g["t"].startswith("Luz verde"))["clase"], "rotulo")

    def test_comando_recorta_al_dibujo_y_deja_la_cifra_en_la_imagen(self):
        import fitz

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            pdf = tmp / "libro.pdf"
            _cuadro_de_texto().save(str(pdf))
            with fitz.open(str(pdf)) as d:
                pix = d[0].get_pixmap(clip=fitz.Rect(BBOX), dpi=150)
            rec = {"tipo": "imagen", "rol": "figura", "clave": "F-9", "archivo_local": "figs/F-9.png",
                   "meta": {"pie": "Semáforo en luz verde", "hash": "d" * 40, "pagina": 1, "bbox": list(BBOX),
                            "dpi": 150, "ancho": pix.width, "alto": pix.height, "origen": "pdf"}}
            src = tmp / "curso.json"
            src.write_text(json.dumps({"lessons": [{"nombre": "Semáforos", "recursos": [rec]}]}), encoding="utf-8")
            out = tmp / "out.json"
            call_command("rerender_figuras", rotulos=True, course=str(src), contenido=str(pdf), out=str(out),
                         revision=str(tmp / "no_existe.json"), stdout=io.StringIO())
            r = json.loads(out.read_text(encoding="utf-8"))["lessons"][0]["recursos"][0]
            meta = r["meta"]
            self.assertEqual(meta["bbox_original"], list(BBOX))
            self.assertLess(meta["bbox"][2], 270)
            self.assertEqual({t["clase"] for t in meta["texto_libro"]}, {"titulo", "prosa"})
            textos = [x["t"] for x in meta.get("rotulos") or []]
            self.assertNotIn("50 m", textos)
            self.assertTrue((out.parent / r["archivo_local"]).exists())
            if meta.get("rotulos"):
                self.assertEqual(textos, ["Freno de mano"])
                from PIL import Image

                self.assertEqual(Image.open(out.parent / r["archivo_base_sin_texto"]).size,
                                 (meta["ancho"], meta["alto"]))

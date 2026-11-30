"""reemplazar_imagenes: reemplaza por URL, simple y compuesta, sin tocar el resto (PDF sintético)."""
from __future__ import annotations

import io
import json
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import SimpleTestCase


def _pdf(path: Path) -> None:
    import fitz
    from PIL import Image, ImageDraw

    doc = fitz.open()
    page = doc.new_page()
    for k, (color, rect) in enumerate((("red", (50, 50, 150, 150)), ("blue", (200, 50, 300, 150)))):
        img = Image.new("RGB", (300, 300), "white")
        ImageDraw.Draw(img).ellipse((20, 20, 280, 280), fill=color)
        buf = io.BytesIO()
        img.save(buf, "PNG")
        page.insert_image(fitz.Rect(*rect), stream=buf.getvalue())
    doc.save(str(path))


class ReemplazarImagenesTests(SimpleTestCase):
    def test_simple_y_compuesta(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _pdf(tmp / "libro.pdf")
            parte = lambda x0: {"libro": "libro.pdf", "pagina": 1, "bbox": [x0, 50, x0 + 100, 150], "dpi": 216}
            prop = {"reemplazos": [
                {"sha": "a", "urls": ["https://x/A2/uno.png"], "actual": [50, 50], "partes": [parte(50)]},
                {"sha": "b", "urls": ["https://x/A2/dos.png"], "actual": [110, 50],
                 "partes": [parte(50), parte(200)], "huecos": [[0, 50], [60, 110]]},
            ]}
            (tmp / "prop.json").write_text(json.dumps(prop), encoding="utf-8")
            rec = lambda url, clave: {"tipo": "imagen", "rol": "figura", "clave": clave, "url": url,
                                      "meta": {"pie": clave, "origen": "docx"}}
            curso = {"manifest": {"curso": {"codigo": "A2"}}, "lessons": [{"nombre": "L", "recursos": [
                rec("https://x/A2/uno.png", "F-1"), rec("https://x/A2/dos.png", "F-2"), rec("https://x/A2/otra.png", "F-3")]}]}
            (tmp / "curso.json").write_text(json.dumps(curso), encoding="utf-8")
            out = tmp / "A2" / "a2_img.json"
            out.parent.mkdir()
            call_command("reemplazar_imagenes", propuesta=str(tmp / "prop.json"), course=str(tmp / "curso.json"),
                         out=str(out), pdf_dir=str(tmp), stdout=io.StringIO())

            r1, r2, r3 = json.loads(out.read_text(encoding="utf-8"))["lessons"][0]["recursos"]
            self.assertEqual(r1["meta"]["url_anterior"], "https://x/A2/uno.png")
            self.assertNotIn("url", r1)
            self.assertEqual(r1["meta"]["ancho"], 300)                    # 100 pt a 216 dpi
            self.assertEqual(len(r2["meta"]["reemplazo"]["partes"]), 2)
            ancho2 = Image.open(out.parent / r2["archivo_local"]).width
            self.assertGreater(ancho2, 600)                                # dos partes + hueco
            self.assertEqual(r3["url"], "https://x/A2/otra.png")          # no estaba en la propuesta
            self.assertNotIn("archivo_local", r3)

"""rerender_figuras: empareja por hash y re-renderiza a más dpi (PDF sintético)."""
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

    img = Image.new("RGB", (600, 400), "white")
    d = ImageDraw.Draw(img)
    d.ellipse((100, 50, 500, 350), fill="red", outline="black", width=12)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Texto del cuerpo de la página " * 6, fontsize=9)
    page.insert_image(fitz.Rect(150, 200, 450, 400), stream=buf.getvalue())
    doc.save(str(path))


class RerenderFigurasTests(SimpleTestCase):
    def test_empareja_por_hash_y_sube_dpi(self):
        from content_pipeline.media.images import extract_pdf_figures

        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            pdf = tmp / "libro.pdf"
            _pdf(pdf)
            figs, _ = extract_pdf_figures(pdf)
            self.assertEqual(len(figs), 1)
            f = figs[0]
            curso = {"manifest": {"curso": {"codigo": "T"}}, "lessons": [{"nombre": "L", "recursos": [
                {"tipo": "imagen", "rol": "figura", "clave": "F-1", "url": "https://x/T/a.png",
                 "meta": {"origen": "pdf", "hash": f.hash, "ancho": f.ancho, "alto": f.alto}},
                {"tipo": "imagen", "rol": "figura", "clave": "F-2", "url": "https://x/T/b.png",
                 "meta": {"origen": "pdf", "hash": "0" * 40}},          # sin pareja: queda igual
            ]}]}
            src = tmp / "curso.json"
            src.write_text(json.dumps(curso), encoding="utf-8")
            out = tmp / "salida" / "curso_300.json"
            out.parent.mkdir()
            call_command("rerender_figuras", course=str(src), contenido=str(pdf), out=str(out), stdout=io.StringIO())

            r1, r2 = json.loads(out.read_text(encoding="utf-8"))["lessons"][0]["recursos"]
            self.assertNotIn("url", r1)
            self.assertEqual(r1["meta"]["url_anterior"], "https://x/T/a.png")
            self.assertEqual(r1["meta"]["hash_origen"], f.hash)
            self.assertEqual(r1["meta"]["dpi"], 300)
            self.assertGreater(r1["meta"]["ancho"], f.ancho * 1.6)
            self.assertTrue((out.parent / r1["archivo_local"]).exists())
            self.assertEqual(r2["url"], "https://x/T/b.png")
            self.assertNotIn("archivo_local", r2)

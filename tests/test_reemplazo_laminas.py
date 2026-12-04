"""Reemplazo de las láminas dibujadas con IA (C, D) por figuras de los libros y tríos de señales por tarjetas de B."""
import io
import json
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import SimpleTestCase
from PIL import Image, ImageDraw

from schools.management.commands import reemplazo_laminas as R


def png(color, ancho=300, alto=200) -> bytes:
    im = Image.new("RGB", (ancho, alto), "white")
    ImageDraw.Draw(im).rectangle((20, 20, ancho - 20, alto - 20), fill=color)
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


def libro(ruta: Path):
    """PDF de 4 páginas: figura de la moto (p1), figura del semáforo (p2) y relleno."""
    import fitz

    doc = fitz.open()
    textos = [("Partes de la motocicleta: chasis, horquilla, brazo basculante y estanque de combustible.", (20, 120, 200)),
              ("El semáforo regula el tránsito: luz roja detención, luz verde avance, luz amarilla prevención.", (200, 30, 30)),
              ("Recomendaciones generales para el conductor en la vía.", None),
              ("Otras normas de circulación.", None)]
    for texto, color in textos:
        p = doc.new_page()
        p.insert_text((60, 80), texto, fontsize=10)
        if color:
            p.insert_image(fitz.Rect(150, 200, 450, 400), stream=png(color))
    doc.save(str(ruta))


def curso(tmp: Path) -> Path:
    lam = {"tipo": "imagen", "rol": "figura", "clave": "F-moto", "url": "https://x/moto.png", "orden": 1, "titulo": "",
           "meta": {"pie": "Partes principales de una motocicleta.", "origen": "html", "ext": "png", "hash": "a" * 40,
                    "lamina": "motoparts", "rotulos": [{"t": "Horquilla delantera"}, {"t": "Brazo basculante"}],
                    "base_sin_texto": "https://x/base.png"}}
    otra = {"tipo": "imagen", "rol": "figura", "clave": "F-quitar", "url": "https://x/q.png", "orden": 2, "titulo": "",
            "meta": {"pie": "Esquema sin fuente.", "origen": "html", "ext": "png", "hash": "b" * 40}}
    trio_img = Image.new("RGB", (300, 100), "white")
    d = ImageDraw.Draw(trio_img)
    for x in (10, 110, 210):
        d.ellipse((x, 10, x + 80, 90), fill=(200, 0, 0))
    trio_img.save(tmp / "trio.png")
    trio = {"tipo": "imagen", "rol": "figura", "clave": "F-trio", "archivo_local": "trio.png", "orden": 3, "titulo": "",
            "meta": {"pie": "Pare · Ceda el paso · Señal rara", "origen": "html", "ext": "webp", "hash": "c" * 40}}
    lec = {"nombre": "Lección 1", "unidad_orden": 1, "tipo": "texto",
           "fuentes": [{"fuente_nombre": "Libro moto", "pagina_inicio": 1, "pagina_fin": 2}],
           "contenido": ("## Desarrollo\n\nEl chasis sostiene la horquilla.\n\n{{figura:F-moto}}\n\nTexto.\n\n"
                         "{{figura:F-quitar}}\n\nMás texto.\n\n{{figura:F-trio}}\n\nFin."),
           "recursos": [lam, otra, trio]}
    ruta = tmp / "c.json"
    ruta.write_text(json.dumps({"manifest": {"curso": {"codigo": "C"}}, "lessons": [lec]}, ensure_ascii=False), encoding="utf-8")
    return ruta


def curso_b(tmp: Path) -> Path:
    rec = [{"tipo": "imagen", "clave": f"F-b{i}", "url": f"https://media/b{i}.webp", "meta": {"senal": {"nombre": n}}}
           for i, n in enumerate(["PARE", "CEDA EL PASO"])]
    anexo = {"nombre": "Señales de tránsito", "anexo": True, "recursos": rec,
             "contenido": ("{{figura:F-b0}}\n\n**PARE.** Ordena detenerse.\n\n"
                           "{{figura:F-b1}}\n\n**CEDA EL PASO.** Ceder el paso.\n\n## Fuente\n")}
    ruta = tmp / "b.json"
    ruta.write_text(json.dumps({"lessons": [anexo]}, ensure_ascii=False), encoding="utf-8")
    return ruta


class PuntajeTests(SimpleTestCase):
    def test_raices_sin_tildes_ni_plurales(self):
        self.assertEqual(R.raices("Neumáticos neumático de la vía"), ["neumat", "neumat"])

    def test_partes_trio(self):
        self.assertEqual(R.partes_trio("Pare · Ceda el paso · Resalto."), ["Pare", "Ceda el paso", "Resalto"])


class ReemplazoTests(SimpleTestCase):
    def test_propone_aplica_y_separa_trio(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            libro(tmp / "moto.pdf")
            c, b, sal = curso(tmp), curso_b(tmp), tmp / "sal"
            call_command("reemplazo_laminas", proponer=True, course=[str(c)], libro=[f"{tmp / 'moto.pdf'}=Libro moto"],
                         b=str(b), salida=str(sal), stdout=io.StringIO())
            prop = json.loads((sal / "propuesta.json").read_text(encoding="utf-8"))
            moto = next(x for x in prop["laminas"] if x["clave"] == "F-moto")
            self.assertEqual(moto["candidatos"][0]["pagina"], 1)           # la figura de la moto, no la del semáforo
            trio = prop["trios"][0]
            self.assertEqual([s["b"] for s in trio["senales"]], ["F-b0", "F-b1", None])
            self.assertTrue((sal / "aprobacion.html").exists())

            apr = tmp / "apr.json"
            apr.write_text(json.dumps({"laminas": {
                "C:F-moto": {"accion": "libro", "candidatos": [moto["candidatos"][0]["id"], moto["candidatos"][1]["id"]],
                             "pie": "Partes de la moto."},
                "C:F-quitar": {"accion": "quitar"}}, "trios": ["C:F-trio"]}), encoding="utf-8")
            out = tmp / "c_out.json"
            call_command("reemplazo_laminas", aplicar=True, course=[str(c)], aprobacion=str(apr), salida=str(sal),
                         out=str(out), stdout=io.StringIO())
            lec = json.loads(out.read_text(encoding="utf-8"))["lessons"][0]
            rs = {r["clave"]: r for r in lec["recursos"]}
            m = rs["F-moto"]["meta"]                                        # misma clave: el marcador no cambia
            self.assertEqual(m["url_anterior"], "https://x/moto.png")
            self.assertNotIn("url", rs["F-moto"])
            self.assertTrue((tmp / rs["F-moto"]["archivo_local"]).exists())
            for k in ("lamina", "rotulos", "base_sin_texto"):
                self.assertNotIn(k, m)
            self.assertEqual((m["reemplazo"]["pagina"], m["pie"], m["pie_anterior"]), (1, "Partes de la moto.", "Partes principales de una motocicleta."))
            self.assertIn("{{figura:F-moto}}\n\n{{figura:F-moto-2}}", lec["contenido"])   # la segunda figura, a continuación
            self.assertNotIn("F-quitar", lec["contenido"])
            self.assertNotIn("F-quitar", rs)
            self.assertNotIn("F-trio", rs)
            self.assertEqual(rs["S-F-b0"]["url"], "https://media/b0.webp")
            self.assertIn("{{figura:S-F-b0}}\n\n**PARE.** Ordena detenerse.", lec["contenido"])
            self.assertIn("{{figura:S-F-b1}}\n\n**CEDA EL PASO.** Ceder el paso.", lec["contenido"])
            self.assertIn("{{figura:F-trio-3}}\n\n**SEÑAL RARA.**", lec["contenido"])  # sin tarjeta en B: recorte del trío
            self.assertTrue((tmp / rs["F-trio-3"]["archivo_local"]).exists())


class RedibujarTests(SimpleTestCase):
    def test_svg_nuevo_y_division_en_figuras(self):
        from schools.management.commands.rerender_laminas import redibujar

        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            svgs = tmp / "laminas"
            svgs.mkdir()
            caja = '<svg viewBox="0 0 100 50"><rect x="10" y="10" width="80" height="30" fill="#e8a400"/></svg>'
            for n in ("grua", "parte_a", "parte_b"):
                (svgs / f"{n}.svg").write_text(caja, encoding="utf-8")
            (svgs / "divisiones.json").write_text(json.dumps({"tablero": {"texto": "Si se enciende, detente.", "partes": [
                {"svg": "parte_a", "nombre": "Presión de aceite"}, {"svg": "parte_b", "nombre": "Batería"}]}}), encoding="utf-8")
            curso = {"lessons": [{"nombre": "L", "contenido": "A\n\n{{figura:F-g}}\n\nB\n\n{{figura:F-t}}\n\nC\n\n{{figura:F-x}}",
                                  "recursos": [
                {"tipo": "imagen", "clave": "F-g", "url": "https://x/g.png", "meta": {"lamina": "grua", "rotulos": [{"t": "viejo"}]}},
                {"tipo": "imagen", "clave": "F-t", "url": "https://x/t.png", "meta": {"lamina": "tablero"}},
                {"tipo": "imagen", "clave": "F-x", "url": "https://x/x.png", "meta": {"lamina": "sin_svg"}}]}]}
            info = redibujar(curso, svgs, motor="pymupdf", carpeta=tmp / "out", prefijo="out", rotulos=False)
            lec = curso["lessons"][0]
            rs = {r["clave"]: r for r in lec["recursos"]}
            self.assertEqual(len(info["redibujadas"]), 1)
            self.assertEqual(rs["F-g"]["meta"]["url_anterior"], "https://x/g.png")
            self.assertNotIn("rotulos", rs["F-g"]["meta"])                  # la capa vieja no se arrastra
            self.assertTrue((tmp / rs["F-g"]["archivo_local"]).exists())
            self.assertEqual(rs["F-x"]["url"], "https://x/x.png")           # sin SVG nuevo: intacta
            self.assertNotIn("F-t", rs)
            self.assertIn("Si se enciende, detente.\n\n{{figura:F-t-1}}\n\n**PRESIÓN DE ACEITE.**\n\n{{figura:F-t-2}}\n\n**BATERÍA.**",
                          lec["contenido"])

"""Señales: nombres y descripciones de libro_pro, tarjetas del libro B y corrección de las líneas amarillas."""
import io
import json
import tempfile
from pathlib import Path

from django.test import SimpleTestCase
from PIL import Image, ImageDraw

from content_pipeline.processors import senales as S


def tarjeta(ancho=200, alto=260, color=(230, 30, 40)):
    """Tarjeta como las del libro B: marco gris, señal arriba, línea divisoria y nombre abajo."""
    im = Image.new("RGB", (ancho, alto), "white")
    d = ImageDraw.Draw(im)
    d.rectangle((0, 0, ancho - 1, alto - 1), outline=(80, 80, 80), width=3)
    d.ellipse((40, 30, ancho - 40, 170), fill=color)
    y = round(alto * 0.75)
    d.line((0, y, ancho, y), fill=(80, 80, 80), width=3)
    d.rectangle((60, y + 15, ancho - 60, y + 35), fill=(20, 90, 180))     # «texto» del nombre
    return im


class NombresTests(SimpleTestCase):
    def setUp(self):
        self.lp = [
            {"nombre": "CURVA A LA DERECHA O A LA IZQUIERDA", "texto": "", "familia": "advertencia"},
            {"nombre": "CRUCE FERROVIARIO A NIVEL SIN BARRERAS", "texto": "", "familia": "advertencia"},
            {"nombre": "ALTURA MÁXIMA", "texto": "Indica la altura…", "familia": "reglamentaria"},
            {"nombre": "ALTURA MÁXIMA", "texto": "Advierte que…", "familia": "advertencia"},
            {"nombre": "TELEFÉRICO/ ANDARIVEL", "texto": "", "familia": "informativa"},
            {"nombre": "INICIO Y FIN DE CICLOVÍA", "texto": "Informa…", "familia": "informativa"},
        ]

    def test_variantes_de_lado_barra_e_inicio_fin(self):
        self.assertEqual(S.buscar("CURVA A LA IZQUIERDA", self.lp)[0], self.lp[0])
        self.assertEqual(S.buscar("Andarivel", self.lp)[0], self.lp[4])
        self.assertEqual(S.buscar("FIN CICLOVÍA", self.lp)[0], self.lp[5])

    def test_con_y_sin_no_se_confunden(self):
        self.assertIsNone(S.buscar("Cruce ferroviario a nivel con barreras", self.lp)[0])

    def test_familia_elige_entre_nombres_repetidos(self):
        self.assertEqual(S.buscar("Altura máxima", self.lp, familia="advertencia")[0]["texto"], "Advierte que…")
        self.assertEqual(S.buscar("Altura máxima", self.lp)[0]["texto"], "Indica la altura…")

    def test_alias(self):
        lp = [{"nombre": "TRÁNSITO EN UN SENTIDO", "texto": "x"}]
        self.assertIsNone(S.buscar("TRÁNSITO EN UN SOLO SENTIDO", lp, minimo=0.9)[0])
        self.assertIsNotNone(S.buscar("TRÁNSITO EN UN SOLO SENTIDO", lp,
                                      alias={"TRÁNSITO EN UN SOLO SENTIDO": "TRÁNSITO EN UN SENTIDO"})[0])

    def test_familia_por_color(self):
        self.assertEqual(S.familia_por_color(tarjeta(color=(250, 210, 20))), "advertencia")
        self.assertIsNone(S.familia_por_color(tarjeta()))


class EntradasLibroTests(SimpleTestCase):
    def test_nombre_descripcion_y_palabra_partida(self):
        import fitz

        doc = fitz.open()
        p = doc.new_page()
        p.insert_text((130, 100), "CEDA EL PASO. Los conductores deben ceder el paso a los vehícu­", fontsize=12)
        p.insert_text((130, 114), "los que circulan por la vía.", fontsize=12)
        p.insert_text((130, 160), "NO ENTRAR.", fontsize=12)
        p.insert_text((130, 200), "CURVA Y CONTRACURVA CERRADA A LA DERECHA O", fontsize=12)
        p.insert_text((130, 214), "A LA IZQUIERDA.", fontsize=12)
        p.insert_text((130, 260), "BADÉN", fontsize=12)
        e = S.entradas_libro(doc, (1, 1))
        nombres = [x["nombre"] for x in e]
        self.assertEqual(nombres, ["CEDA EL PASO", "NO ENTRAR", "CURVA Y CONTRACURVA CERRADA A LA DERECHA O A LA IZQUIERDA", "BADÉN"])
        self.assertEqual(e[0]["texto"], "Los conductores deben ceder el paso a los vehículos que circulan por la vía.")
        self.assertEqual(e[1]["texto"], "")


class TarjetasTests(SimpleTestCase):
    def test_separa_tarjetas_y_quita_el_nombre(self):
        a, b = tarjeta(), tarjeta(color=(20, 90, 180))
        doble = Image.new("RGB", (a.width * 2 + 40, a.height), "white")
        doble.paste(a, (0, 0))
        doble.paste(b, (a.width + 40, 0))
        tramos = S.separar_tarjetas(doble)
        self.assertEqual(len(tramos), 2)
        senal, tenia = S.quitar_rotulo(doble.crop((tramos[0][0], 0, tramos[0][1], doble.height)))
        self.assertTrue(tenia)
        # solo el círculo (más un margen): sin la franja del nombre ni el marco
        self.assertLess(senal.height, 170)
        px = senal.convert("RGB").getpixel((senal.width // 2, senal.height // 2))
        self.assertGreater(px[0], 200)

    def test_tarjeta_sin_divisoria_queda_entera(self):
        im = Image.new("RGB", (100, 100), "white")
        ImageDraw.Draw(im).ellipse((20, 20, 80, 80), fill=(230, 30, 40))
        _, tenia = S.quitar_rotulo(im)
        self.assertFalse(tenia)


class LineasEstacionarTests(SimpleTestCase):
    def test_mueve_la_figura_e_inserta_la_senal(self):
        from schools.management.commands import senales_fichas as F

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            img = Image.new("RGB", (200, 100), "white")
            ImageDraw.Draw(img).rectangle((0, 40, 100, 99), fill=(150, 150, 150))
            ImageDraw.Draw(img).rectangle((150, 5, 195, 20), fill=(0, 0, 0))       # trozo de texto
            img.save(base / "lineas.png")
            lec = {"contenido": ("**Líneas de prohibición de estacionamiento**\n\n"
                                 "Estas líneas son continuas, de color amarillo y se ubican junto al borde de la calzada "
                                 "o en la solera cuando ésta existe.\n\nSuelen emplearse junto con esta señal vertical.\n\n"
                                 f"{{{{figura:{F.LINEAS_CLAVE}}}}}\n\nCuando la señal vertical establezca un horario…"),
                   "recursos": [{"tipo": "imagen", "clave": F.LINEAS_CLAVE, "orden": 1, "archivo_local": "lineas.png", "meta": {}}]}
            senal = {"tipo": "imagen", "clave": F.SENAL_E_CLAVE, "url": "https://x/e.webp", "meta": {"pie": "Prohibido estacionar"}}
            self.assertTrue(F.corregir_lineas_estacionar(lec, {F.SENAL_E_CLAVE: senal}, base, base / "out", base))
            t = lec["contenido"]
            self.assertLess(t.index(F.LINEAS_CLAVE), t.index("Suelen emplearse"))
            self.assertLess(t.index("Suelen emplearse"), t.index(F.SENAL_E_CLAVE))
            self.assertEqual(t.count(F.LINEAS_CLAVE), 1)
            nueva = Image.open(base / lec["recursos"][0]["archivo_local"]).convert("L")
            self.assertGreater(min(nueva.getdata()), 100)            # el texto negro ya no está
            self.assertFalse(F.corregir_lineas_estacionar(lec, {F.SENAL_E_CLAVE: senal}, base, base / "out", base))

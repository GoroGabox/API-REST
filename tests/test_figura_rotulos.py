"""Figuras con rótulos: contrato Python/JS compartido con los clientes (fixtures_rotulos.json)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

from django.test import SimpleTestCase, TestCase

from content_pipeline.exporters.django_importer import import_generated_course
from content_pipeline.processors.figura_rotulos import MIN_PX, modo, posiciones, validar
from schools.models import LeccionRecurso

REVIEW = Path(__file__).resolve().parent.parent / "content_pipeline" / "review"
FIXTURES = REVIEW / "fixtures_rotulos.json"
JS = REVIEW / "figura_rotulos.js"


class ContratoTests(SimpleTestCase):
    def setUp(self):
        self.fx = json.loads(FIXTURES.read_text(encoding="utf-8"))

    def test_fixtures_cubren_celular_y_escritorio(self):
        self.assertEqual(self.fx["anchos"], [360, 1024])
        for caso in self.fx["posiciones"]:
            self.assertEqual(sorted(caso["esperado"]), ["1024", "360"])
        modos = {(c["nombre"], a): e["resultado"]["modo"] for c in self.fx["posiciones"] for a, e in c["esperado"].items()}
        # al menos un caso cambia de modo según el ancho
        self.assertEqual(modos[("tablero_leyenda_en_celular", "360")], "leyenda")
        self.assertEqual(modos[("tablero_leyenda_en_celular", "1024")], "capa")

    def test_fixtures_python(self):
        for caso in self.fx["validar"]:
            with self.subTest(caso["nombre"]):
                self.assertEqual(validar(caso["rotulos"]), caso["esperado"])
        for caso in self.fx["posiciones"]:
            for ancho, esp in caso["esperado"].items():
                with self.subTest(f"{caso['nombre']}@{ancho}"):
                    self.assertEqual(posiciones(caso["rotulos"], int(ancho), esp["alto"]), esp["resultado"])
                    self.assertEqual(modo(caso["rotulos"], int(ancho)), esp["resultado"]["modo"])

    def test_fixtures_js(self):
        if not shutil.which("node"):
            self.skipTest("node no está instalado")
        script = (
            "const M=require(process.argv[1]),d=require(process.argv[2]),bad=[];"
            "const eq=(a,b)=>JSON.stringify(a)===JSON.stringify(b);"
            "for(const c of d.validar)if(!eq(M.validar(c.rotulos),c.esperado))bad.push(c.nombre);"
            "for(const c of d.posiciones)for(const a of Object.keys(c.esperado)){const e=c.esperado[a];"
            "if(!eq(M.posiciones(c.rotulos,+a,e.alto),e.resultado))bad.push(c.nombre+'@'+a);"
            "if(M.modo(c.rotulos,+a)!==e.resultado.modo)bad.push(c.nombre+'@'+a+':modo');}"
            "if(M.MIN_PX!==" + str(MIN_PX) + ")bad.push('MIN_PX');"
            "console.log(JSON.stringify(bad));"
        )
        out = subprocess.run(["node", "-e", script, str(JS), str(FIXTURES)], capture_output=True, text=True,
                             encoding="utf-8", check=True)
        self.assertEqual(json.loads(out.stdout), [])


class ReglasTests(SimpleTestCase):
    R = {"t": "Berma", "x": 0.1, "y": 0.1, "w": 0.2, "h": 0.05, "size": 0.03}

    def test_modo_por_umbral(self):
        self.assertEqual(modo([self.R], 360), "leyenda")     # 10,8 px
        self.assertEqual(modo([self.R], 400), "capa")        # 12 px
        self.assertEqual(modo([self.R], 400, min_px=13), "leyenda")
        self.assertEqual(modo([], 100), "capa")

    def test_posiciones_en_px_y_porcentaje(self):
        p = posiciones([self.R], 1000, 500)
        r = p["rotulos"][0]
        self.assertEqual((r["left_pct"], r["top_pct"], r["width_pct"]), (10.0, 10.0, 20.0))
        self.assertEqual((r["x_px"], r["y_px"], r["w_px"], r["h_px"]), (100.0, 50.0, 200.0, 25.0))
        self.assertEqual((r["centro_x_px"], r["centro_y_px"], r["font_px"]), (200.0, 62.5, 30.0))
        self.assertEqual((r["anchor"], r["peso"], r["color"], r["n"], r["i"]), ("start", "normal", "#000000", 1, 0))


class ImportCourseRotulosTests(TestCase):
    """``import_course`` conserva ``base_sin_texto`` y ``rotulos`` en ``LeccionRecurso.meta``."""

    MANIFEST = {"curso": {"codigo": "ROT", "nombre": "Curso Rótulos", "descripcion": "d"},
                "unidades": [{"orden": 1, "nombre": "U1", "categoria": "General"}]}
    ROTULOS = [{"t": "Tacómetro", "x": 0.6, "y": 0.2, "w": 0.2, "h": 0.05, "size": 0.02, "peso": "bold"}]

    def _fig(self, url="http://cdn/f1.png", **meta):
        return {"tipo": "imagen", "rol": "figura", "clave": "F-aaa", "url": url, "orden": 1,
                "meta": {"pie": "Tablero", **meta}}

    def _importar(self, *recursos):
        import_generated_course(self.MANIFEST, [{
            "unidad_orden": 1, "nombre": "Tablero", "posicion": 1, "tipo": "texto", "categoria": "General",
            "contenido": "Texto.", "fuentes": [], "recursos": list(recursos)}])
        return LeccionRecurso.objects.get(clave="F-aaa").meta

    def test_guarda_los_campos(self):
        meta = self._importar(self._fig(base_sin_texto="http://cdn/f1_base.png", rotulos=self.ROTULOS))
        self.assertEqual(meta["base_sin_texto"], "http://cdn/f1_base.png")
        self.assertEqual(meta["rotulos"], self.ROTULOS)
        self.assertEqual(meta["pie"], "Tablero")

    def test_reimportar_sin_ellos_los_conserva_si_es_la_misma_imagen(self):
        self._importar(self._fig(base_sin_texto="http://cdn/f1_base.png", rotulos=self.ROTULOS))
        meta = self._importar(self._fig(pie2="nuevo"))
        self.assertEqual(meta["rotulos"], self.ROTULOS)
        self.assertEqual(meta["pie2"], "nuevo")
        # otra imagen → la capa vieja ya no corresponde
        meta = self._importar(self._fig(url="http://cdn/f2.png"))
        self.assertNotIn("rotulos", meta)
        self.assertNotIn("base_sin_texto", meta)

    def test_rotulos_invalidos_se_descartan(self):
        meta = self._importar(self._fig(base_sin_texto="http://cdn/b.png", rotulos=[{"t": "x", "x": 3}]))
        self.assertNotIn("rotulos", meta)
        self.assertNotIn("base_sin_texto", meta)

    def test_json_legacy_imagenes_los_conserva(self):
        import_generated_course(self.MANIFEST, [{
            "unidad_orden": 1, "nombre": "Tablero", "posicion": 1, "tipo": "texto", "categoria": "General",
            "contenido": "Texto.", "fuentes": [],
            "imagenes": [{"clave": "F-aaa", "url": "http://cdn/f1.png", "pie": "Tablero",
                          "base_sin_texto": "http://cdn/f1_base.png", "rotulos": self.ROTULOS}]}])
        meta = LeccionRecurso.objects.get(clave="F-aaa").meta
        self.assertEqual((meta["base_sin_texto"], meta["rotulos"]), ("http://cdn/f1_base.png", self.ROTULOS))

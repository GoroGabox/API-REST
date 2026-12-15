"""Tests de la revisión previa a la narración (texto de lecciones y guiones).

Sin red: el LLM se reemplaza por un stub que devuelve JSON fijo.
"""
from __future__ import annotations

import json
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from content_pipeline.llm.client import LLMResponse
from content_pipeline.media import revision_audio as ra
from schools.models import Curso, Leccion, Unidad


def _reglas(hallazgos, regla):
    return [h for h in hallazgos if h["regla"] == regla]


class StubLLM:
    def __init__(self, respuesta: dict | str, stop_reason: str = "end_turn"):
        self.respuesta = respuesta if isinstance(respuesta, str) else json.dumps(respuesta, ensure_ascii=False)
        self.stop_reason = stop_reason
        self.llamadas = 0

    def complete_meta(self, **kwargs):
        self.llamadas += 1
        return LLMResponse(text=self.respuesta, stop_reason=self.stop_reason)


LECCION_OK = """# Velocidad

## Desarrollo

La velocidad máxima en zona urbana es de 50 kilómetros por hora. Respeta siempre las señales.

{{figura:F-abc123}}

{{modelo:motor:admision}}

## Resumen

Conduce con prudencia.
"""


class ReglasTextoTests(SimpleTestCase):
    def test_leccion_limpia_sin_hallazgos(self):
        self.assertEqual(ra.revisar_texto(LECCION_OK, "tu"), [])

    def test_componentes(self):
        mal = "## Desarrollo\n\n> [!RARO]\n> texto\n"
        self.assertTrue(_reglas(ra.regla_componentes(mal), "componente"))
        self.assertFalse(ra.regla_componentes("## Desarrollo\n\n> [!DATO]\n> texto\n"))

    def test_marcadores(self):
        self.assertTrue(ra.regla_marcadores("Hola {{video:x}} chao"))
        self.assertTrue(ra.regla_marcadores("Hola {{figura: chao"))
        self.assertFalse(ra.regla_marcadores("{{figura:F-1}} y {{modelo:motor:fase}}"))

    def test_negrita_sin_cerrar(self):
        self.assertTrue(ra.regla_negrita("Esto es **importante y sigue"))
        self.assertFalse(ra.regla_negrita("Esto es **importante** y sigue"))

    def test_barra_suelta(self):
        self.assertTrue(ra.regla_barras("Elige A | B según el caso."))
        tabla = "| Vehículo | Velocidad |\n|---|---|\n| Auto | 50 |\n"
        self.assertFalse(ra.regla_barras(tabla))
        recuadro_tabla = "> | A | B |\n> |---|---|\n> | 1 | 2 |"
        self.assertFalse(ra.regla_barras(recuadro_tabla))

    def test_numeracion_duplicada_con_correccion(self):
        txt = "Pasos:\n1. 1. Mira el espejo\n2. **2.** Señaliza\n"
        hs = ra.regla_numeracion(txt)
        self.assertEqual(len(hs), 2)
        for h in hs:
            self.assertEqual(txt.count(h["cita"]), 1)
        nuevo = txt
        for h in hs:
            nuevo = nuevo.replace(h["cita"], h["correccion"], 1)
        self.assertIn("1. Mira el espejo", nuevo)
        self.assertNotIn("1. 1.", nuevo)
        self.assertIn("2. Señaliza", nuevo)
        self.assertFalse(ra.regla_numeracion("1. Mira el espejo\n2. Señaliza"))

    def test_palabra_cortada(self):
        txt = "La conduc- ción segura exige atención."
        hs = ra.regla_palabra_cortada(txt)
        self.assertEqual(len(hs), 1)
        self.assertEqual(txt.replace(hs[0]["cita"], hs[0]["correccion"]), "La conducción segura exige atención.")
        self.assertFalse(ra.regla_palabra_cortada("Vehículos pre- y post- 1990; Santiago-Valparaíso"))

    def test_mojibake(self):
        txt = "La conducciÃ³n segura."
        hs = ra.regla_mojibake(txt)
        self.assertEqual(len(hs), 1)
        self.assertIn("conducción", txt.replace(hs[0]["cita"], hs[0]["correccion"]))
        self.assertFalse(ra.regla_mojibake("La conducción segura."))

    def test_parrafo_repetido(self):
        p = "Antes de partir revisa los espejos, el cinturón y el asiento."
        self.assertTrue(ra.regla_parrafos_repetidos(f"{p}\n\nOtro párrafo.\n\n{p}"))
        self.assertFalse(ra.regla_parrafos_repetidos(f"{p}\n\nOtro párrafo distinto."))

    def test_seccion_vacia(self):
        self.assertTrue(ra.regla_secciones_vacias("## Desarrollo\n\n## Resumen\n\nAlgo."))
        self.assertTrue(ra.regla_secciones_vacias("## Desarrollo\n\nAlgo.\n\n## Resumen\n"))
        self.assertFalse(ra.regla_secciones_vacias("## Desarrollo\n\n### Sub\n\nAlgo.\n\n## Resumen\n\nFin."))

    def test_frase_larga(self):
        larga = " ".join(["palabra"] * 70) + "."
        self.assertTrue(ra.regla_frases_largas(larga, 60))
        self.assertFalse(ra.regla_frases_largas(" ".join(["palabra"] * 30) + ".", 60))

    def test_romanos(self):
        self.assertTrue(ra.regla_romanos("Según el capítulo IV de la ley."))
        self.assertFalse(ra.regla_romanos("Según el capítulo 4 de la ley CIVIL y la UTM."))

    def test_abreviaturas_son_aviso(self):
        hs = ra.regla_abreviaturas("Máximo 50 km/h según el art. 145 y el N° 3.")
        self.assertEqual({h["nivel"] for h in hs}, {"aviso"})
        self.assertGreaterEqual(len(hs), 3)
        self.assertFalse(ra.regla_abreviaturas("Máximo 50 kilómetros por hora según el artículo 145."))

    def test_tratamiento_usted(self):
        self.assertTrue(ra.regla_tratamiento("Usted tienes que revisar tu vehículo.", "usted"))
        self.assertFalse(ra.regla_tratamiento("Usted debe revisar su vehículo antes de salir.", "usted"))

    def test_tratamiento_tu(self):
        self.assertTrue(ra.regla_tratamiento("Usted debe frenar. Asegúrese de mirar.", "tu"))
        # «su vehículo» puede ser de un tercero, «ustedes» es plural: no se marcan.
        self.assertFalse(ra.regla_tratamiento("Debes frenar. El conductor revisa su vehículo. Ustedes pasan.", "tu"))

    def test_voseo_con_correccion_en_tu(self):
        txt = "Si tenés dudas, preguntá."
        hs = _reglas(ra.regla_tratamiento(txt, "tu"), "tratamiento")
        self.assertEqual(len(hs), 1)
        self.assertEqual(txt.replace(hs[0]["cita"], hs[0]["correccion"]), "Si tienes dudas, preguntá.")
        self.assertFalse(ra.regla_tratamiento("Pide ayuda al SOS si tienes dudas.", "tu"))

    def test_cita_unica_se_amplia(self):
        txt = "la conduc- ción y otra vez la conduc- ción final"
        hs = ra.regla_palabra_cortada(txt)
        self.assertEqual(len(hs), 2)
        for h in hs:
            self.assertEqual(txt.count(h["cita"]), 1)
            self.assertIn("conducción", h["correccion"])


class TextoLLMTests(SimpleTestCase):
    def test_descarta_citas_inventadas(self):
        contenido = "Los conductores debe respetar la señal."
        llm = StubLLM({"hallazgos": [
            {"cita": "Los conductores debe", "problema": "Concordancia", "correccion": "Los conductores deben"},
            {"cita": "texto que no existe", "problema": "x", "correccion": "y"},
        ]})
        hs = ra.revisar_texto_llm(contenido, llm)
        self.assertEqual(len(hs), 1)
        self.assertEqual(hs[0]["cita"], "Los conductores debe")
        self.assertEqual(hs[0]["correccion"], "Los conductores deben")

    def test_respuesta_truncada_avisa(self):
        hs = ra.revisar_texto_llm("Hola.", StubLLM({"hallazgos": []}, stop_reason="max_tokens"))
        self.assertEqual([h["nivel"] for h in hs], ["aviso"])

    def test_estimar_no_llama(self):
        est = ra.estimar_costo(["a" * 3000, "b" * 3000], "claude-haiku-4-5", system="s")
        self.assertEqual(est["llamadas"], 2)
        self.assertGreater(est["costo_usd"], 0)


class ReglasGuionTests(SimpleTestCase):
    CONT = "## Desarrollo\n\nEn zona urbana el máximo es 50 km/h y en carretera 100 km/h.\n\n## Fuente\n\nLibro, páginas 45-60."

    def test_guion_limpio(self):
        guion = "En zona urbana el máximo es de 50 kilómetros por hora, y en carretera, de 100."
        self.assertEqual(ra.revisar_guion(guion, self.CONT, "tu"), [])

    def test_cifra_faltante_ignora_fuente(self):
        hs = _reglas(ra.revisar_guion("En zona urbana el máximo es 50 kilómetros por hora.", self.CONT, "tu"),
                     "cifra_faltante")
        self.assertEqual(len(hs), 1)
        self.assertIn("100", hs[0]["cita"])
        self.assertNotIn("45", hs[0]["cita"])

    def test_cifra_nueva(self):
        hs = ra.revisar_guion("Máximo 50 y 100, o a veces 120 kilómetros por hora.", self.CONT, "tu")
        self.assertTrue(_reglas(hs, "cifra_nueva"))

    def test_markdown_en_guion(self):
        base = "Máximo 50 y 100 kilómetros por hora."
        self.assertTrue(_reglas(ra.revisar_guion("## Título\n" + base, self.CONT), "markdown_en_guion"))
        self.assertTrue(_reglas(ra.revisar_guion(base + " {{figura:F-1}}", self.CONT), "markdown_en_guion"))
        self.assertFalse(_reglas(ra.revisar_guion(base, self.CONT), "markdown_en_guion"))

    def test_abreviatura_en_guion_es_error(self):
        hs = _reglas(ra.revisar_guion("Máximo 50 km/h y 100 kilómetros por hora.", self.CONT), "abreviatura_guion")
        self.assertEqual(hs[0]["nivel"], "error")

    def test_tratamiento_guion(self):
        base = "Máximo 50 y 100 kilómetros por hora."
        self.assertTrue(_reglas(ra.revisar_guion("Recuerde que el " + base, self.CONT, "tu"), "tratamiento"))
        self.assertTrue(_reglas(ra.revisar_guion("Recuerda que tienes " + base, self.CONT, "usted"), "tratamiento"))
        self.assertFalse(_reglas(ra.revisar_guion("Recuerde que el " + base, self.CONT, "usted"), "tratamiento"))

    def test_referencias_visuales(self):
        base = "Máximo 50 y 100 kilómetros por hora."
        self.assertTrue(_reglas(ra.revisar_guion("Como ves en la imagen, " + base, self.CONT), "referencia_visual"))
        self.assertTrue(_reglas(ra.revisar_guion(base + " Gira el modelo 3D.", self.CONT), "referencia_visual"))
        self.assertFalse(_reglas(ra.revisar_guion(base, self.CONT), "referencia_visual"))
        self.assertFalse(_reglas(ra.revisar_guion(base + " Cuide su imagen profesional.", self.CONT),
                                 "referencia_visual"))

    def test_etiquetas(self):
        base = "Máximo 50 y 100 kilómetros por hora."
        self.assertTrue(_reglas(ra.revisar_guion("[pausa] " + base, self.CONT), "etiqueta"))
        self.assertFalse(_reglas(ra.revisar_guion(base, self.CONT), "etiqueta"))

    def test_frase_larga_guion(self):
        larga = "Máximo 50 y 100 " + " ".join(["palabra"] * 50) + "."
        self.assertTrue(_reglas(ra.revisar_guion(larga, self.CONT), "frase_larga"))

    def test_velocidad(self):
        guion = "Máximo 50 y 100 kilómetros por hora."
        self.assertTrue(_reglas(ra.revisar_guion(guion, self.CONT, "tu", {"duracion_seg": 10, "chars": 300}),
                                "velocidad"))
        self.assertTrue(_reglas(ra.revisar_guion(guion, self.CONT, "tu", {"duracion_seg": 100, "chars": 300}),
                                "velocidad"))
        self.assertFalse(_reglas(ra.revisar_guion(guion, self.CONT, "tu", {"duracion_seg": 20, "chars": 300}),
                                 "velocidad"))
        self.assertFalse(_reglas(ra.revisar_guion(guion, self.CONT, "tu", {}), "velocidad"))

    def test_rubrica_marca_nota_baja(self):
        llm = StubLLM({c: {"nota": 5, "citas": [], "comentario": "ok"} for c in ra.CRITERIOS_RUBRICA}
                      | {"tono": {"nota": 3, "citas": ["Recuerde"], "comentario": "usa usted"}})
        rubrica, hs = ra.rubrica_guion_llm("Recuerde frenar.", self.CONT, "tu", llm)
        self.assertEqual(rubrica["tono"]["nota"], 3)
        self.assertEqual([h["regla"] for h in hs], ["rubrica_tono"])

    def test_rubrica_descarta_citas_inexistentes(self):
        llm = StubLLM({c: {"nota": 5, "citas": [], "comentario": "ok"} for c in ra.CRITERIOS_RUBRICA}
                      | {"fidelidad": {"nota": 2, "citas": ["frase que no existe"], "comentario": "inventa"}})
        rubrica, hs = ra.rubrica_guion_llm("Recuerde frenar.", self.CONT, "tu", llm)
        self.assertEqual(rubrica["fidelidad"]["citas"], [])
        self.assertEqual(rubrica["fidelidad"]["citas_descartadas"], 1)
        self.assertEqual([h["nivel"] for h in hs], ["aviso"])           # sin cita verificable → aviso


def _curso_json(tratamiento="tu", **leccion):
    base = {"unidad_orden": 1, "posicion": 1, "nombre": "Velocidad", "tipo": "texto", "contenido": LECCION_OK}
    base.update(leccion)
    return {"manifest": {"curso": {"codigo": "B", "tratamiento": tratamiento}},
            "lessons": [base, {"unidad_orden": 9, "posicion": 1, "nombre": "Anexo", "tipo": "texto",
                               "anexo": True, "contenido": "conduc- ción"},
                        {"unidad_orden": 1, "posicion": 2, "nombre": "Quiz", "tipo": "quiz", "contenido": "{}"}]}


class ComandosRevisionTests(SimpleTestCase):
    def test_revisar_lecciones_escribe_json_y_html(self):
        data = _curso_json(contenido=LECCION_OK + "\nLa conduc- ción.\n")
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.json"
            f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            call_command("revisar_lecciones", file=str(f), out=d, stdout=StringIO())
            rev = json.loads((Path(d) / "revision_texto.json").read_text(encoding="utf-8"))
            html = (Path(d) / "revision_texto.html").read_text(encoding="utf-8")
        self.assertEqual(rev["resumen"]["lecciones"], 1)             # sin anexo ni quiz
        self.assertEqual(rev["resumen"]["por_regla"], {"palabra_cortada": 1})
        self.assertIn("aprobacion_texto.json", html)
        self.assertIn('"buscar"', html)

    def test_solo_estimar_no_escribe(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.json"
            f.write_text(json.dumps(_curso_json()), encoding="utf-8")
            out = StringIO()
            call_command("revisar_lecciones", file=str(f), out=d + "/r", llm=True, solo_estimar=True, stdout=out)
            self.assertFalse((Path(d) / "r").exists())
        self.assertIn("US$", out.getvalue())

    def test_revisar_guiones_con_audio(self):
        data = _curso_json(transcripcion="La velocidad máxima urbana es de 50 kilómetros por hora. Conduce con prudencia.",
                           recursos=[{"tipo": "audio", "rol": "narracion", "url": "https://m.x/a.mp3"}])
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "c.json"
            f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            call_command("revisar_guiones", file=str(f), out=d, stdout=StringIO())
            rev = json.loads((Path(d) / "revision_guiones.json").read_text(encoding="utf-8"))
            html = (Path(d) / "revision_guiones.html").read_text(encoding="utf-8")
        self.assertEqual(rev["resumen"]["lecciones"], 1)
        self.assertIn('<audio controls', html)
        self.assertIn("https://m.x/a.mp3", html)


class CorregirLeccionesTests(TestCase):
    def setUp(self):
        curso = Curso.objects.create(nombre="Curso B", codigo="B", descripcion="")
        unidad = Unidad.objects.create(curso=curso, nombre="U1", orden=1)
        self.leccion = Leccion.objects.create(curso=curso, unidad=unidad, nombre="Velocidad", posicion=1,
                                              tipo="texto", contenido="La conduc- ción y el freno y el freno.")
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def _run(self, items, **kw):
        f = Path(self.dir.name) / "aprob.json"
        f.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
        log = Path(self.dir.name) / "log.json"
        call_command("corregir_lecciones", aprobacion=str(f), log=str(log), stdout=StringIO(), **kw)
        return json.loads(log.read_text(encoding="utf-8"))

    def _item(self, buscar, reemplazar, **kw):
        return {"curso": "B", "unidad_orden": 1, "posicion": 1, "nombre": "Velocidad",
                "buscar": buscar, "reemplazar": reemplazar, **kw}

    def test_aplica_si_es_unico(self):
        log = self._run([self._item("conduc- ción", "conducción")])
        self.assertEqual(len(log["aplicadas"]), 1)
        self.leccion.refresh_from_db()
        self.assertEqual(self.leccion.contenido, "La conducción y el freno y el freno.")

    def test_conflicto_si_no_aparece(self):
        log = self._run([self._item("no existe", "x")])
        self.assertEqual(len(log["conflictos"]), 1)
        self.assertIn("0 veces", log["conflictos"][0]["motivo"])

    def test_conflicto_si_aparece_dos_veces(self):
        log = self._run([self._item("el freno", "los frenos")])
        self.assertIn("2 veces", log["conflictos"][0]["motivo"])
        self.leccion.refresh_from_db()
        self.assertIn("el freno y el freno", self.leccion.contenido)

    def test_leccion_no_encontrada(self):
        log = self._run([self._item("conduc- ción", "conducción", nombre="Otra")])
        self.assertIn("no encontrada", log["conflictos"][0]["motivo"])

    def test_dry_run_no_escribe(self):
        log = self._run([self._item("conduc- ción", "conducción")], dry_run=True)
        self.assertEqual(len(log["aplicadas"]), 1)
        self.leccion.refresh_from_db()
        self.assertIn("conduc- ción", self.leccion.contenido)

    def test_varias_correcciones_en_la_misma_leccion(self):
        log = self._run([self._item("conduc- ción", "conducción"), self._item("y el freno.", "y los frenos.")])
        self.assertEqual(len(log["aplicadas"]), 2)
        self.leccion.refresh_from_db()
        self.assertEqual(self.leccion.contenido, "La conducción y el freno y los frenos.")

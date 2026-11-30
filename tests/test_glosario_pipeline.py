"""Glosario: enlace automático (Python = JS) y armado desde las fuentes (sin IA real)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase

from content_pipeline.processors import glosario as G
from content_pipeline.processors.glosario_match import marcar_contenido, normalizar

REVIEW = Path(__file__).resolve().parent.parent / "content_pipeline" / "review"
FIXTURES = REVIEW / "fixtures_glosario.json"
JS = REVIEW / "glosario_md.js"


class EnlaceContratoTests(SimpleTestCase):
    def setUp(self):
        self.fx = json.loads(FIXTURES.read_text(encoding="utf-8"))

    def test_fixtures_python(self):
        for nombre, caso in self.fx["casos"].items():
            with self.subTest(nombre):
                self.assertEqual(marcar_contenido(caso["contenido"], self.fx["terminos"]), caso["segmentos"])

    def test_fixtures_js(self):
        if not shutil.which("node"):
            self.skipTest("node no está instalado")
        script = (
            "const G=require(process.argv[1]),f=require(process.argv[2]),bad=[];"
            "for(const [k,c] of Object.entries(f.casos))"
            "if(JSON.stringify(G.marcarContenido(c.contenido,f.terminos))!==JSON.stringify(c.segmentos))bad.push(k);"
            "console.log(JSON.stringify(bad));"
        )
        out = subprocess.run(["node", "-e", script, str(JS), str(FIXTURES)], capture_output=True, text=True,
                             encoding="utf-8", check=True, cwd=str(REVIEW))
        self.assertEqual(json.loads(out.stdout), [])

    def test_normalizar_conserva_largo(self):
        for s in ("Vía", "ÑANDÚ", "camión", "ß"):
            self.assertEqual(len(normalizar(s)), len(s))

    def test_casos_clave(self):
        casos = {c: [s["termino"] for s in v["segmentos"]] for c, v in self.fx["casos"].items()}
        self.assertEqual(casos["mas_larga_primero"], ["distancia-de-seguridad", "seguridad-vial"])
        self.assertEqual(casos["fuente_no"], [])
        self.assertEqual(casos["titulos_no"], ["tara"])
        self.assertEqual(casos["forma_corta_ignorada"], ["abs"])


class FormasTests(SimpleTestCase):
    def test_plural(self):
        self.assertEqual(G.plural("Distancia de seguridad"), "Distancias de seguridad")
        self.assertEqual(G.plural("Zona rural"), "Zonas rurales")
        self.assertEqual(G.plural("Camión"), "Camiones")
        self.assertEqual(G.plural("Luz alta"), "Luces altas")
        self.assertIsNone(G.plural("ABS"))
        self.assertIsNone(G.plural("Estacionar"))

    def test_formas_de_barra_y_parentesis(self):
        self.assertIn("conductor", G._formas_de("Conductora/conductor"))
        formas = G._formas_de("Sistema antibloqueo (ABS)")
        self.assertIn("ABS", formas)
        self.assertIn("Sistema antibloqueo", formas)

    def test_forma_valida_descarta_fragmentos_y_alias_sueltos(self):
        from content_pipeline.processors.glosario_match import forma_valida
        malas = [("Seguro del extintor", "seguro"), ("Mojar acera o peatones", "peatones"),
                 ("Señal PEATONES", "PEATONES"), ("Derecho preferente de paso", "preferencia"),
                 ("Dirección deficiente", "Conducir con la dirección o los frenos en condiciones deficientes")]
        buenas = [("Sistema antibloqueo (ABS)", "ABS"), ("Sistema antibloqueo (ABS)", "Sistema antibloqueo"),
                  ("Conductora/conductor", "conductor"), ("Bus o autobús", "autobús"),
                  ("Freno motor", "freno de motor"), ("Distancia de seguridad", "Distancias de seguridad")]
        for t, f in malas:
            self.assertFalse(forma_valida(t, f), (t, f))
        for t, f in buenas:
            self.assertTrue(forma_valida(t, f), (t, f))
        self.assertNotIn("seguro", G._termino("Seguro del extintor", "Pasador.", "leccion", {},
                                              formas=["seguro"])["formas"])

    def test_clave_singular(self):
        self.assertEqual(G.clave("Señales de tránsito"), G.clave("señal de transito"))

    def test_clave_variantes(self):
        iguales = [("Amarre de carga", "Amarres de carga"), ("Cruce sin señalizar", "Cruces sin señalizar"),
                   ("Paso cebra", "Paso de cebra"), ("Presión de neumáticos", "Presión de los neumáticos"),
                   ("Amarilla intermitente", "Amarillo intermitente"), ("Luz alta", "Luces altas"),
                   ("Padrón o permiso de circulación", "Permiso de circulación o padrón")]
        for a, b in iguales:
            self.assertEqual(G.clave(a), G.clave(b), (a, b))
        self.assertNotEqual(G.clave("Vehículo sin carga"), G.clave("Vehículo con carga"))

    def test_plural_no_inventa(self):
        self.assertIsNone(G.plural("Visibilidad"))
        self.assertIsNone(G.plural("Sedentarismo"))
        self.assertEqual(G.plural("Señal PARE"), "Señales PARE")

    def test_no_concepto(self):
        for t in ("Conducir sin licencia", "No respetar derecho preferente de paso", "Paredes de al menos 1,70 metros",
                  "Fumar a menos de 10 metros", "Máximo de 10 °C"):
            self.assertTrue(G.es_no_concepto(t), t)
        for t in ("Licencia de conducir", "Distancia de seguridad", "NO ADELANTAR", "Manipulación de cargas"):
            self.assertFalse(G.es_no_concepto(t), t)


def _t(termino, origen="leccion", formas=None, significado="Definición de prueba larga.", **fuente):
    t = G._termino(termino, significado, origen, {"tipo": origen, **fuente}, formas=formas)
    return t


class FusionTests(SimpleTestCase):
    def test_fusiona_por_forma_compartida_con_prioridad(self):
        ts = G.fusionar([_t("RCP", formas=["RCP"]), _t("Reanimación cardiopulmonar (RCP)", origen="libro"),
                         _t("Paso cebra"), _t("Paso de cebra"), _t("Tacógrafo")])
        nombres = [t["termino"] for t in ts]
        self.assertEqual(nombres, ["Paso cebra", "Reanimación cardiopulmonar (RCP)", "Tacógrafo"])
        rcp = ts[1]
        self.assertEqual(rcp["origen"], "libro")
        self.assertEqual(len(rcp["fuentes"]), 2)

    def test_grupo_grande_no_se_fusiona(self):
        ts = [_t(f"Término {k}", formas=["comun"]) for k in "abcdef"]
        # «comun» no pasa forma_valida para términos de dos palabras: forzar la forma
        for t in ts:
            t["formas"].append("comun")
        ambiguos = []
        out = G.fusionar_por_forma(ts, ambiguos)
        self.assertEqual(len(out), 6)
        self.assertEqual(len(ambiguos), 1)


class RespaldoTests(SimpleTestCase):
    CURSO = {"manifest": {"curso": {"codigo": "B"}}, "lessons": [{
        "nombre": "Drogas", "contenido": "Los estupefacientes son sustancias que alteran la percepción y "
                                         "las reacciones del conductor, por lo que su consumo es incompatible con conducir."}]}

    def _termino(self, definicion):
        return _t("Estupefacientes", significado=definicion, curso="B", leccion="Drogas",
                  cita="Los estupefacientes son sustancias que alteran la percepción")

    def test_respaldada_se_conserva(self):
        t = self._termino("Sustancias que alteran la percepción y las reacciones del conductor.")
        self.assertEqual(len(G.respaldar_definiciones([t], [self.CURSO])), 1)

    def test_sin_respaldo_se_re_redacta_o_descarta(self):
        mala = "Drogas que producen adormecimiento o insensibilidad profunda."
        descartes = []
        self.assertEqual(G.respaldar_definiciones([self._termino(mala)], [self.CURSO], descartes=descartes), [])
        self.assertEqual(descartes[0]["motivo"], "definicion_sin_respaldo")
        cli = mock.Mock(model="m")
        cli.complete.return_value = json.dumps({"definicion": "Sustancias que alteran la percepción y las reacciones."})
        cache = {}
        out = G.respaldar_definiciones([self._termino(mala)], [self.CURSO], client=cli, cache=cache)
        self.assertTrue(out[0]["redefinido"])
        self.assertTrue(out[0]["significado"].startswith("Sustancias que alteran"))
        G.respaldar_definiciones([self._termino(mala)], [self.CURSO], client=cli, cache=cache)
        self.assertEqual(cli.complete.call_count, 1)          # segunda vez desde la caché


class FigurasCalidadTests(SimpleTestCase):
    def test_excluye_calidad_baja(self):
        curso = {"manifest": {"curso": {"codigo": "B"}}, "lessons": [{"nombre": "L", "recursos": [
            {"tipo": "imagen", "url": "http://x/1.png", "meta": {"pie": "Semáforo"}},
            {"tipo": "imagen", "url": "http://x/2.png", "meta": {"pie": "Semáforo", "calidad": "baja"}}]}]}
        self.assertEqual([f["url"] for f in G.figuras_de([curso])], ["http://x/1.png"])


class ImagenNegacionTests(SimpleTestCase):
    def test_no_usa_pie_de_prohibicion(self):
        figs = [{"url": "http://x/1", "pie": "No peatones", "alt": "", "anexo": True, "tokens_pie": G._tokens("No peatones")},
                {"url": "http://x/2", "pie": "Peatones", "alt": "", "anexo": True, "tokens_pie": G._tokens("Peatones")}]
        cands = G.candidatas_imagen(_t("Peatones"), figs)
        self.assertEqual([c["url"] for c in cands], ["http://x/2"])
        cands = G.candidatas_imagen(_t("No peatones", origen="libro"), figs[:1])
        self.assertEqual(len(cands), 1)


class LibroTests(SimpleTestCase):
    def test_parsear_definiciones(self):
        paras = [
            ("ANEXO glosario", 160),
            ("Acera: Parte de una vía destinada al uso de peatones.", 161),
            ("Berma: Faja lateral, pavimentada o no, adyacente a la calzada de un camino. Calzada: Parte de una "
             "vía destinada al uso de vehículos y animales.", 161),
            ("que continúa la definición anterior.", 162),
            ("14 Libro del Nuevo Conductor Profesional - CONASET GENERALES RELACIONADAS CON LA VÍA Cruce: La unión "
             "de una calle o camino con otros.", 162),
        ]
        defs = G.parsear_definiciones(paras)
        self.assertEqual([d[0] for d in defs], ["Acera", "Berma", "Calzada", "Cruce"])
        self.assertTrue(defs[2][1].endswith("que continúa la definición anterior."))
        self.assertEqual(defs[3][2], 162)


class GuiaTests(SimpleTestCase):
    def test_tablas_de_anexo(self):
        curso = {"manifest": {"curso": {"codigo": "A4"}}, "lessons": [
            {"nombre": "Material de referencia", "anexo": True, "unidad_orden": 3, "contenido":
                "## Desarrollo\n\n| Término | Definición aplicada al módulo |\n|---|---|\n"
                "| Tacógrafo | Dispositivo que registra variables de marcha. |\n| Tara | Peso del vehículo sin carga. |\n\n"
                "| Página | Tema |\n|---|---|\n| 12 | Frenos |"},
            {"nombre": "Otra", "anexo": False, "contenido": "| Término | Def |\n|---|---|\n| X | no cuenta aquí |"},
        ]}
        ts = G.extraer_de_tablas_guia(curso, "Guía A4")
        self.assertEqual([t["termino"] for t in ts], ["Tacógrafo", "Tara"])
        self.assertEqual(ts[0]["origen"], "guia")
        self.assertEqual(ts[0]["fuentes"][0]["documento"], "Guía A4")


LECCION = {
    "nombre": "Tablero", "tipo": "texto", "unidad_orden": 2, "posicion": 1, "categoria": "Mecánica",
    "contenido": "## Desarrollo\n\nEl tablero contiene instrumentos:\n\n- **Tacómetro**: Mide la velocidad del "
                 "motor en revoluciones por minuto.\n- **Odómetro**: Registra las distancias recorridas.\n\n" + "x " * 200,
}


class LeccionesTests(SimpleTestCase):
    def _cliente(self, respuesta):
        cli = mock.Mock()
        cli.model = "m"
        cli.complete.return_value = json.dumps(respuesta)
        return cli

    def test_valida_cita_literal_y_termino(self):
        resp = {"terminos": [
            {"termino": "Tacómetro", "formas": ["Tacómetro"], "definicion": "Mide la velocidad del motor.",
             "cita": "Tacómetro: Mide la velocidad del motor en revoluciones por minuto.", "categoria": "Mecánica"},
            {"termino": "Odómetro", "formas": [], "definicion": "Registra distancias.",
             "cita": "El odómetro registra las distancias en kilómetros.", "categoria": "x"},   # inventada
            {"termino": "Velocímetro", "formas": [], "definicion": "Indica la velocidad.",
             "cita": "Odómetro: Registra las distancias recorridas.", "categoria": "x"},        # término ausente
            {"termino": "Tacómetro rápido", "formas": ["Tacómetro"], "definicion": "Mide hasta 8.000 rpm a 120 km/h.",
             "cita": "Tacómetro: Mide la velocidad del motor en revoluciones por minuto.", "categoria": "x"},
        ]}
        descartes = []
        curso = {"manifest": {"curso": {"codigo": "B"}}, "lessons": [LECCION]}
        ts = G.extraer_de_lecciones(curso, client=self._cliente(resp), descartes=descartes, cache={})
        self.assertEqual([t["termino"] for t in ts], ["Tacómetro"])
        self.assertEqual({d["termino"]: d["motivo"] for d in descartes},
                         {"Odómetro": "cita_no_literal", "Velocímetro": "termino_ausente",
                          "Tacómetro rápido": "cifra_sin_respaldo"})

    def test_cache_evita_llamar_de_nuevo(self):
        cache = {}
        curso = {"manifest": {"curso": {"codigo": "B"}}, "lessons": [LECCION]}
        cli = self._cliente({"terminos": []})
        G.extraer_de_lecciones(curso, client=cli, cache=cache)
        G.extraer_de_lecciones(curso, client=cli, cache=cache)
        self.assertEqual(cli.complete.call_count, 1)

    def test_salta_anexos_presentacion_y_quiz(self):
        self.assertFalse(G.leccion_extraible({**LECCION, "anexo": True}))
        self.assertFalse(G.leccion_extraible({**LECCION, "unidad_orden": 0}))
        self.assertFalse(G.leccion_extraible({**LECCION, "tipo": "quiz"}))


class FusionImagenesTests(SimpleTestCase):
    def test_fusion_prioriza_libro(self):
        a = G._termino("Señal de tránsito", "Def lección.", "leccion", {"tipo": "leccion"}, categoria="Señales de Tránsito")
        b = G._termino("Señales de tránsito", "Def del libro.", "libro", {"tipo": "libro"})
        [t] = G.fusionar([a, b])
        self.assertEqual(t["significado"], "Def del libro.")
        self.assertEqual(t["origen"], "libro")
        self.assertEqual(len(t["fuentes"]), 2)
        self.assertEqual(t["categoria"], "Señales de Tránsito")

    def test_imagen_exacta_sin_ia(self):
        cursos = [{"manifest": {"curso": {"codigo": "A4"}}, "lessons": [{"nombre": "Señales", "recursos": [
            {"tipo": "imagen", "url": "https://m/1.png", "clave": "F-1", "meta": {"pie": "Ceda el paso"}},
            {"tipo": "imagen", "url": "https://m/2.png", "clave": "F-2", "meta": {"pie": "Cruce con ceda el paso a la derecha"}},
        ]}]}]
        ts = [G._termino("Ceda el paso", "Señal…", "libro", {}), G._termino("Berma", "Faja…", "libro", {})]
        stats = G.asignar_imagenes(ts, G.figuras_de(cursos), usar_ia=False)
        self.assertEqual(ts[0]["imagen"]["url"], "https://m/1.png")
        self.assertNotIn("imagen", ts[1])
        self.assertEqual(stats["exacta"], 1)

    def test_imagen_confirmada_por_ia(self):
        cursos = [{"manifest": {"curso": {"codigo": "B"}}, "lessons": [{"nombre": "L", "recursos": [
            {"tipo": "imagen", "url": "https://m/s.png", "clave": "F-s", "meta": {"pie": "Semáforo en rojo: detención"}},
        ]}]}]
        ts = [G._termino("Semáforo", "Dispositivo luminoso…", "libro", {})]
        cli = mock.Mock()
        cli.complete.return_value = '{"1": 1}'
        G.asignar_imagenes(ts, G.figuras_de(cursos), client=cli)
        self.assertEqual(ts[0]["imagen"]["mapeo"], "ia")

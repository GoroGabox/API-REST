import json
import shutil
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from schools.models import Curso, Escuela, Leccion, LeccionRecurso, Unidad


class ExportarLeccionesTests(TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.curso = Curso.objects.create(nombre="Curso Clase B", codigo="BX", descripcion="x")
        u0 = Unidad.objects.create(curso=self.curso, nombre="Antes de empezar", orden=0)
        self.u1 = Unidad.objects.create(curso=self.curso, nombre="Unidad 1", orden=1)
        u2 = Unidad.objects.create(curso=self.curso, nombre="Unidad 2", orden=2)
        escuela = Escuela.objects.create(nombre="Escuela X", direccion="Calle 1")

        Leccion.objects.create(curso=self.curso, unidad=u0, nombre="Requisitos y exámenes",
                               posicion=1, tipo="texto", contenido="presentación")
        # Creadas desordenadas para probar el orden.
        Leccion.objects.create(curso=self.curso, unidad=u2, nombre="Quiz U2", posicion=1, tipo="quiz",
                               contenido=json.dumps({"preguntas": [{"pregunta": "¿?"}]}))
        self.l12 = Leccion.objects.create(curso=self.curso, unidad=self.u1, nombre="Segunda", posicion=2,
                                          tipo="texto", contenido="# Segunda\n\nTexto nuevo.",
                                          transcripcion="guion viejo en BD")
        l11 = Leccion.objects.create(curso=self.curso, unidad=self.u1, nombre="Primera", posicion=1,
                                     tipo="texto", contenido="# Primera\n\nTexto.")
        LeccionRecurso.objects.create(leccion=l11, tipo="imagen", rol="figura", clave="F-1",
                                      url="https://media.example/f1.png", orden=1, meta={"pie": "Pie"})
        # Excluidas: lección de escuela y lección sin unidad.
        Leccion.objects.create(curso=self.curso, unidad=self.u1, nombre="Propia", posicion=3,
                               tipo="texto", contenido="propia", escuela=escuela)
        Leccion.objects.create(curso=self.curso, unidad=None, nombre="Suelta", posicion=9,
                               tipo="texto", contenido="suelta")
        # Otro curso no se mezcla.
        otro = Curso.objects.create(nombre="Otro", codigo="OT", descripcion="x")
        uo = Unidad.objects.create(curso=otro, nombre="U", orden=1)
        Leccion.objects.create(curso=otro, unidad=uo, nombre="Ajena", posicion=1, tipo="texto")

    def _exportar(self, *extra):
        out = self.tmp / "salida" / "bx.json"
        stdout = StringIO()
        call_command("exportar_lecciones", "--curso", "BX", "--out", str(out), *extra, stdout=stdout)
        return json.loads(out.read_text(encoding="utf-8")), stdout.getvalue()

    def _previo(self, data):
        ruta = self.tmp / "previo.json"
        ruta.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return str(ruta)

    def test_exporta_solo_lecciones_base_sin_unidad_0(self):
        data, salida = self._exportar()
        manifest = data["manifest"]
        self.assertEqual(manifest["curso"], {"codigo": "BX", "nombre": "Curso Clase B", "tratamiento": "tu"})
        self.assertEqual(manifest["unidades"], [{"orden": 1, "nombre": "Unidad 1"}, {"orden": 2, "nombre": "Unidad 2"}])
        ids = [(l["unidad_orden"], l["posicion"], l["nombre"]) for l in data["lessons"]]
        self.assertEqual(ids, [(1, 1, "Primera"), (1, 2, "Segunda"), (2, 1, "Quiz U2")])

        primera, segunda, quiz = data["lessons"]
        self.assertEqual(primera["contenido"], "# Primera\n\nTexto.")
        self.assertEqual(primera["recursos"], [{
            "tipo": "imagen", "rol": "figura", "clave": "F-1", "url": "https://media.example/f1.png",
            "orden": 1, "titulo": "", "meta": {"pie": "Pie"},
        }])
        self.assertEqual(quiz["tipo"], "quiz")
        self.assertEqual(quiz["contenido"], {"preguntas": [{"pregunta": "¿?"}]})
        # La transcripción de la BD no se exporta (sin audio_meta no se sabe de qué texto salió).
        self.assertNotIn("transcripcion", segunda)
        self.assertIn("lecciones: 3", salida)
        self.assertIn("quiz 1, texto 2", salida)

    def test_hereda_por_identidad(self):
        previo = self._previo({
            "manifest": {"curso": {"codigo": "BX", "tratamiento": "usted"}},
            "lessons": [
                {"unidad_orden": 1, "posicion": 1, "nombre": "Primera", "transcripcion": "guion 1",
                 "audio_meta": {"hash_contenido": "abc"}, "anexo": False, "contenido": "viejo"},
                # Mismo lugar, otro nombre: no coincide.
                {"unidad_orden": 1, "posicion": 2, "nombre": "Segunda (vieja)", "transcripcion": "x",
                 "audio_meta": {"hash_contenido": "zzz"}},
                {"unidad_orden": 3, "posicion": 1, "nombre": "Borrada", "transcripcion": "y"},
            ],
        })
        data, salida = self._exportar("--previo", previo)
        primera, segunda, quiz = data["lessons"]
        self.assertEqual(primera["transcripcion"], "guion 1")
        self.assertEqual(primera["audio_meta"], {"hash_contenido": "abc"})
        self.assertIs(primera["anexo"], False)
        # El texto es siempre el de la BD.
        self.assertEqual(primera["contenido"], "# Primera\n\nTexto.")
        for lesson in (segunda, quiz):
            for campo in ("transcripcion", "audio_meta", "anexo"):
                self.assertNotIn(campo, lesson)
        self.assertIn("1 coinciden (0 por nombre, otra posición) · 2 nuevas (solo en BD) · 2 del previo no están en la BD", salida)
        self.assertIn("«Borrada»", salida)
        # Tratamiento heredado del previo.
        self.assertEqual(data["manifest"]["curso"]["tratamiento"], "usted")

    def test_tratamiento_flag_manda_sobre_previo(self):
        previo = self._previo({"manifest": {"curso": {"tratamiento": "usted"}}, "lessons": []})
        data, _ = self._exportar("--previo", previo, "--tratamiento", "tu")
        self.assertEqual(data["manifest"]["curso"]["tratamiento"], "tu")
        data, _ = self._exportar("--tratamiento", "usted")
        self.assertEqual(data["manifest"]["curso"]["tratamiento"], "usted")

    def test_no_toca_la_bd(self):
        antes = list(Leccion.objects.values_list("id", "contenido", "transcripcion").order_by("id"))
        self._exportar("--previo", self._previo({"lessons": [
            {"unidad_orden": 1, "posicion": 2, "nombre": "Segunda", "transcripcion": "nuevo"}]}))
        despues = list(Leccion.objects.values_list("id", "contenido", "transcripcion").order_by("id"))
        self.assertEqual(antes, despues)

    def test_curso_inexistente(self):
        with self.assertRaises(CommandError):
            call_command("exportar_lecciones", "--curso", "NOPE", "--out", str(self.tmp / "x.json"))


class HeredarReubicadaTests(SimpleTestCase):
    def test_hereda_por_nombre_si_cambio_la_posicion(self):
        from schools.management.commands.exportar_lecciones import heredar

        previas = [{"unidad_orden": 5, "posicion": 7, "nombre": "Ideas clave", "anexo": True},
                   {"unidad_orden": 5, "posicion": 1, "nombre": "Uno", "transcripcion": "g"}]
        actuales = [{"unidad_orden": 5, "posicion": 1, "nombre": "Uno"},
                    {"unidad_orden": 5, "posicion": 7, "nombre": "Cómo funciona el motor"},
                    {"unidad_orden": 5, "posicion": 9, "nombre": "Ideas clave"}]
        r = heredar(actuales, previas)
        self.assertEqual((r["coinciden"], r["reubicadas"], r["solo_previo"]), (2, 1, []))
        self.assertTrue(actuales[2]["anexo"])
        self.assertNotIn("anexo", actuales[1])

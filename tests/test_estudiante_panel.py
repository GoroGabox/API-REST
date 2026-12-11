"""Panel del estudiante: `me/hoy/` (qué hacer ahora) y `me/avance/` (cómo voy)."""
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Certificado, EstudianteLeccion, Usuario
from sales.models import AccessKey, EstudianteCurso, SolicitudAcceso
from schools.models import Curso, Escuela, Leccion, Unidad


def _usuario(email, **kw):
    u = Usuario.objects.create_user(email=email, nombre=email.split("@")[0], apellido="X", password="x12345678", **kw)
    u.is_active = True
    u.save(update_fields=["is_active"])
    return u


class _Escenario(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.now = timezone.now()
        self.yo = _usuario("yo@x.cl", is_estudiante=True)
        self.otro = _usuario("otro@x.cl", is_estudiante=True)
        # Curso B: 2 unidades × 2 lecciones; hice la primera.
        self.b = Curso.objects.create(nombre="Clase B", codigo="B", descripcion="")
        self.lb = []
        for o in (1, 2):
            u = Unidad.objects.create(curso=self.b, nombre=f"Unidad {o}", orden=o)
            for p in (1, 2):
                self.lb.append(Leccion.objects.create(curso=self.b, unidad=u, nombre=f"L{o}.{p}", posicion=(o - 1) * 2 + p))
        self._inscribir(self.yo, self.b, dias=3, origen="purchase")
        EstudianteLeccion.objects.create(estudiante=self.yo, leccion=self.lb[0], curso=self.b)
        # Curso C: una lección, completa → Prueba Final disponible.
        self.c = Curso.objects.create(nombre="Clase C", codigo="C", descripcion="")
        uc = Unidad.objects.create(curso=self.c, nombre="Única", orden=1)
        self.lc = Leccion.objects.create(curso=self.c, unidad=uc, nombre="Todo C", posicion=1)
        self._inscribir(self.yo, self.c, dias=30)
        EstudianteLeccion.objects.create(estudiante=self.yo, leccion=self.lc, curso=self.c)
        # Lo del otro alumno no debe aparecer.
        self._inscribir(self.otro, self.b, dias=1, origen="purchase")

    def _inscribir(self, u, curso, dias, origen="key"):
        ak = AccessKey.objects.create(valid_until=self.now + timedelta(days=dias), origen=origen)
        EstudianteCurso.objects.create(estudiante_id=u, curso_id=curso, access_key_id=ak)


class MiHoyTests(_Escenario):
    URL = "/api/v1/accounts/me/hoy/"

    def test_continuar_hitos_y_avisos(self):
        self.client.force_authenticate(self.yo)
        r = self.client.get(self.URL)
        self.assertEqual(r.status_code, 200)
        d = r.data
        self.assertEqual(d["continuar"]["curso"]["id"], self.b.id)
        self.assertEqual(d["continuar"]["leccion"]["id"], self.lb[1].id)
        self.assertEqual((d["continuar"]["hechas"], d["continuar"]["total"]), (1, 4))
        tipos = [h["tipo"] for h in d["hitos"]]
        self.assertIn("prueba_final", tipos)
        unidad = next(h for h in d["hitos"] if h["tipo"] == "unidad")
        self.assertEqual((unidad["unidad"], unidad["faltan"]), ("Unidad 1", 1))
        vence = [a for a in d["avisos"] if a["tipo"] == "por_vencer"]
        self.assertEqual([(a["curso"]["id"], a["renovable"]) for a in vence], [(self.b.id, True)])
        self.assertTrue(d["tiene_cursos"])
        self.assertNotIn("xp", d["racha"])

    def test_vencido_renovable_solicitud_y_certificado(self):
        ec = EstudianteCurso.objects.get(estudiante_id=self.yo, curso_id=self.b)
        ec.access_key_id.valid_until = self.now - timedelta(days=1)
        ec.access_key_id.save()
        esc = Escuela.objects.create(nombre="E", direccion="x")
        SolicitudAcceso.objects.create(estudiante=self.yo, escuela=esc, curso=self.c, estado="aprobada",
                                       resolved_at=self.now)
        Certificado.objects.create(estudiante=self.yo, curso=self.c)
        self.client.force_authenticate(self.yo)
        d = self.client.get(self.URL).data
        tipos = {a["tipo"] for a in d["avisos"]}
        self.assertEqual(tipos, {"vencido", "solicitud", "certificado"})
        # Sin cursos con acceso y sin terminar: nada que continuar.
        self.assertIsNone(d["continuar"])

    def test_sin_cursos_y_sin_sesion(self):
        nuevo = _usuario("nuevo@x.cl", is_estudiante=True)
        self.client.force_authenticate(nuevo)
        d = self.client.get(self.URL).data
        self.assertEqual((d["continuar"], d["hitos"], d["avisos"], d["tiene_cursos"]), (None, [], [], False))
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(self.URL).status_code, 401)


class MiAvanceTests(_Escenario):
    URL = "/api/v1/accounts/me/avance/"

    def test_cursos_con_unidades_y_prueba_final(self):
        self.client.force_authenticate(self.yo)
        r = self.client.get(self.URL)
        self.assertEqual(r.status_code, 200)
        cursos = {c["curso"]["id"]: c for c in r.data["cursos"]}
        self.assertEqual(set(cursos), {self.b.id, self.c.id})
        b = cursos[self.b.id]
        self.assertEqual((b["hechas"], b["total"], b["unidad_actual"]), (1, 4, "Unidad 1"))
        self.assertEqual([(u["hechas"], u["total"]) for u in b["unidades"]], [(1, 2), (0, 2)])
        self.assertEqual(b["final"]["estado"], "bloqueada")
        self.assertEqual(cursos[self.c.id]["final"]["estado"], "disponible")
        self.assertIn("temas", r.data)

    def test_certificado_marca_aprobada(self):
        Certificado.objects.create(estudiante=self.yo, curso=self.c)
        self.client.force_authenticate(self.yo)
        c = next(x for x in self.client.get(self.URL).data["cursos"] if x["curso"]["id"] == self.c.id)
        self.assertEqual(c["final"]["estado"], "aprobada")
        self.assertIsNotNone(c["certificado"]["codigo"])

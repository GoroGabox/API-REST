"""Panel del director: bandeja de pendientes (solo su escuela y su sede)."""
from datetime import timedelta
from unittest import mock

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import Usuario
from sales.models import AccessKey, EstudianteCurso, MovimientoLlaves, SolicitudAcceso
from schools.models import Curso, Escuela, Sede

URL = "/api/v1/accounts/director/bandeja/"


def _usuario(email, **kw):
    u = Usuario.objects.create_user(email=email, nombre=email.split("@")[0], apellido="X", password="x12345678", **kw)
    u.is_active = True
    u.save(update_fields=["is_active"])
    return u


class _Escenario(TestCase):
    """Escuela con alumnos en distintos estados (sin tests propios)."""

    def setUp(self):
        self.client = APIClient()
        self.now = timezone.now()
        self.escuela = Escuela.objects.create(nombre="Escuela Uno", direccion="x", basic_key=3)
        self.otra = Escuela.objects.create(nombre="Escuela Dos", direccion="y", basic_key=50)
        self.director = _usuario("dir@x.cl", is_director=True)
        self.director.escuela = self.escuela
        self.director.save(update_fields=["escuela"])
        self.curso = Curso.objects.create(nombre="Clase B", codigo="B", descripcion="")

        # Alumno con acceso que vence en 3 días y no estudia hace 20.
        self.a1 = self._alumno("a1@x.cl", vence_en=3, activo_hace=20)
        # Alumno con acceso por 30 días, activo ayer.
        self.a2 = self._alumno("a2@x.cl", vence_en=30, activo_hace=1)
        # Alumno de otra escuela, por vencer: no debe aparecer.
        self._alumno("b1@x.cl", vence_en=2, activo_hace=30, escuela=self.otra)
        # Un cupo de suscripción por vencer no se ofrece para extender.
        self._alumno("a3@x.cl", vence_en=2, activo_hace=1, origen="seat")

        SolicitudAcceso.objects.create(estudiante=_usuario("sol@x.cl", is_estudiante=True),
                                       escuela=self.escuela, curso=self.curso)
        SolicitudAcceso.objects.create(estudiante=_usuario("sol2@x.cl", is_estudiante=True),
                                       escuela=self.otra, curso=self.curso)
        # Código sin canjear que vence en 3 días.
        AccessKey.objects.create(escuela=self.escuela, valid_until=self.now + timedelta(days=3), dias=7, llaves=1)
        # Consumo: 8 llaves en 8 semanas → 1/semana; saldo 3 → 3 semanas (no es bajo).
        MovimientoLlaves.objects.create(escuela=self.escuela, cantidad=-8, motivo="activacion")

    def _alumno(self, email, vence_en, activo_hace, escuela=None, origen="key"):
        u = _usuario(email, is_estudiante=True)
        u.escuela = escuela or self.escuela
        u.last_active_date = timezone.localdate() - timedelta(days=activo_hace)
        u.save(update_fields=["escuela", "last_active_date"])
        ak = AccessKey.objects.create(valid_until=self.now + timedelta(days=vence_en), origen=origen)
        EstudianteCurso.objects.create(estudiante_id=u, curso_id=self.curso, access_key_id=ak)
        return u

    def _get(self, user):
        self.client.force_authenticate(user)
        return self.client.get(URL)

class DirectorBandejaTests(_Escenario):
    def test_solo_director_con_escuela(self):
        self.assertEqual(self._get(self.a1).status_code, 403)
        sin = _usuario("dir2@x.cl", is_director=True)
        self.assertEqual(self._get(sin).status_code, 403)

    def test_pendientes_de_su_escuela(self):
        r = self._get(self.director)
        self.assertEqual(r.status_code, 200)
        d = r.data
        self.assertEqual(d["solicitudes"]["total"], 1)
        self.assertEqual(d["solicitudes"]["casos"][0]["estudiante"]["email"], "sol@x.cl")
        self.assertEqual([c["estudiante"]["id"] for c in d["por_vencer"]["casos"]], [self.a1.id])
        self.assertTrue(d["por_vencer"]["casos"][0]["access_key_id"])
        self.assertEqual([c["estudiante"]["id"] for c in d["inactivos"]["casos"]], [self.a1.id])
        self.assertEqual(d["inactivos"]["casos"][0]["cursos"], 1)
        self.assertEqual(d["codigos_por_vencer"]["total"], 1)
        self.assertEqual(d["total"], 2)
        self.assertIsNone(d["suscripcion"])
        self.assertEqual(d["saldo"], {"llaves": 3, "consumo_semanal": 1.0, "semanas": 3.0, "bajo": False})

    def test_saldo_bajo(self):
        self.escuela.basic_key = 1
        self.escuela.save(update_fields=["basic_key"])
        self.assertTrue(self._get(self.director).data["saldo"]["bajo"])

    @mock.patch("schools.equipo.tiene_funcion", return_value=True)
    def test_director_con_sede_ve_solo_su_sede(self, _):
        norte = Sede.objects.create(escuela=self.escuela, nombre="Norte")
        sur = Sede.objects.create(escuela=self.escuela, nombre="Sur")
        self.director.sede = norte
        self.director.save(update_fields=["sede"])
        self.a1.sede = sur
        self.a1.save(update_fields=["sede"])
        d = self._get(self.director).data
        self.assertEqual(d["por_vencer"]["total"], 0)
        self.assertEqual(d["inactivos"]["total"], 0)
        # La solicitud de un alumno que aún no es de la escuela sí le llega.
        self.assertEqual(d["solicitudes"]["total"], 1)


class DirectorEstudiantesTests(_Escenario):
    """Lista y ficha de alumnos del director (reusa el escenario de la bandeja)."""

    LISTA = "/api/v1/accounts/director/estudiantes/"

    def test_lista_su_escuela_con_cuentas(self):
        self.client.force_authenticate(self.director)
        r = self.client.get(self.LISTA)
        self.assertEqual(r.status_code, 200)
        emails = {f["email"] for f in r.data["results"]}
        self.assertEqual(emails, {"a1@x.cl", "a2@x.cl", "a3@x.cl"})
        self.assertEqual(r.data["cuentas"]["todos"], 3)
        self.assertEqual(r.data["cuentas"]["inactivos"], 1)
        self.assertEqual(r.data["cuentas"]["por_vencer"], 2)
        r = self.client.get(self.LISTA, {"estado": "inactivos"})
        self.assertEqual([f["id"] for f in r.data["results"]], [self.a1.id])
        fila = r.data["results"][0]
        self.assertEqual(fila["cursos_vigentes"], 1)
        self.assertFalse(fila["final_aprobado"])
        self.assertEqual(fila["avance"], None)  # el curso no tiene lecciones
        r = self.client.get(self.LISTA, {"q": "a2"})
        self.assertEqual([f["id"] for f in r.data["results"]], [self.a2.id])

    def test_lista_solo_director(self):
        self.client.force_authenticate(self.a1)
        self.assertEqual(self.client.get(self.LISTA).status_code, 403)

    def test_ficha(self):
        self.client.force_authenticate(self.director)
        r = self.client.get(f"{self.LISTA}{self.a1.id}/ficha/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["usuario"]["email"], "a1@x.cl")
        acceso = r.data["accesos"][0]
        self.assertTrue(acceso["vigente"])
        self.assertTrue(acceso["extendible"])
        self.assertEqual(r.data["escuela"]["llaves"], 3)
        self.assertIsNone(r.data["escuela"]["sedes"])

    def test_ficha_otra_escuela_404(self):
        ajeno = Usuario.objects.get(email="b1@x.cl")
        self.client.force_authenticate(self.director)
        self.assertEqual(self.client.get(f"{self.LISTA}{ajeno.id}/ficha/").status_code, 404)

    @mock.patch("schools.equipo.tiene_funcion", return_value=True)
    def test_ficha_y_progreso_respetan_sede(self, _):
        norte = Sede.objects.create(escuela=self.escuela, nombre="Norte")
        sur = Sede.objects.create(escuela=self.escuela, nombre="Sur")
        self.director.sede = norte
        self.director.save(update_fields=["sede"])
        self.a1.sede = sur
        self.a1.save(update_fields=["sede"])
        self.client.force_authenticate(self.director)
        self.assertEqual(self.client.get(f"{self.LISTA}{self.a1.id}/ficha/").status_code, 404)
        prog = f"/api/v1/schools/{self.escuela.id}/estudiantes/{self.a1.id}/progreso/"
        self.assertEqual(self.client.get(prog).status_code, 404)
        self.assertNotIn(self.a1.id, [f["id"] for f in self.client.get(self.LISTA).data["results"]])


class DirectorAprendizajeTests(_Escenario):
    URL = "/api/v1/accounts/director/aprendizaje/?dias=30"

    def setUp(self):
        super().setUp()
        from accounts.models import Prueba
        ajeno = Usuario.objects.get(email="b1@x.cl")
        for est, ok in ((self.a1, False), (ajeno, True)):
            Prueba.objects.create(estudiante=est, curso=self.curso, tipo="completa", modalidad="evaluacion",
                                  completada_en=self.now, score=60 if not ok else 90, aprobado=ok)

    def test_solo_su_escuela_y_en_riesgo(self):
        self.client.force_authenticate(self.director)
        r = self.client.get(self.URL)
        self.assertEqual(r.status_code, 200)
        fin = r.data["kpis"]["finales"]
        self.assertEqual((fin["rendidos"], fin["aprobados"]), (1, 0))
        self.assertEqual(r.data["finales_por_curso"][0]["rendidos"], 1)
        riesgo = r.data["en_riesgo"]
        self.assertEqual(riesgo["total"], 1)
        self.assertEqual(riesgo["casos"][0]["estudiante"]["id"], self.a1.id)
        self.assertEqual(set(riesgo["casos"][0]["motivos"]), {"sin_estudiar", "reprobo_final"})

    def test_solo_director(self):
        self.client.force_authenticate(self.a1)
        self.assertEqual(self.client.get(self.URL).status_code, 403)


class DirectorSedeListasTests(_Escenario):
    """Certificados y analítica respetan la sede del director (plan Pro)."""

    @mock.patch("schools.equipo.tiene_funcion", return_value=True)
    def test_certificados_y_analitica_por_sede(self, _):
        from accounts.models import Certificado, Prueba
        norte = Sede.objects.create(escuela=self.escuela, nombre="Norte")
        sur = Sede.objects.create(escuela=self.escuela, nombre="Sur")
        self.a1.sede = sur
        self.a1.save(update_fields=["sede"])
        self.a2.sede = norte
        self.a2.save(update_fields=["sede"])
        for est in (self.a1, self.a2):
            pr = Prueba.objects.create(estudiante=est, curso=self.curso, tipo="completa", modalidad="evaluacion",
                                       completada_en=self.now, score=90, aprobado=True)
            Certificado.objects.get_or_create(estudiante=est, curso=self.curso, defaults={"prueba": pr})
        self.director.sede = norte
        self.director.save(update_fields=["sede"])
        self.client.force_authenticate(self.director)
        r = self.client.get(f"/api/v1/schools/{self.escuela.id}/certificados/")
        self.assertEqual([c["estudiante"]["id"] for c in r.data["results"]], [self.a2.id])
        r = self.client.get("/api/v1/accounts/analitica/pruebas/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["count"], 1)


class DirectorLlavesYEquipoTests(_Escenario):
    def test_movimientos_une_compras_y_uso(self):
        from sales.models import Producto, Venta
        pack = Producto.objects.create(nombre="Pack 10", tipo="llave", valor_neto=10000, descripcion="", cant_basic_key=10)
        Venta.objects.create(escuela=self.escuela, producto=pack, usuario=self.director, monto_pagado=10000,
                             pay_system="webpay", payment_status="AUTHORIZED")
        Venta.objects.create(escuela=self.otra, producto=pack, usuario=self.director, monto_pagado=10000,
                             pay_system="webpay", payment_status="AUTHORIZED")
        MovimientoLlaves.objects.create(escuela=self.escuela, cantidad=1, motivo="devolucion")
        self.client.force_authenticate(self.director)
        r = self.client.get("/api/v1/accounts/director/movimientos-llaves/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["count"], 3)
        self.assertEqual(r.data["resumen"], {"compradas": 10, "usadas": 8, "devueltas": 1})
        self.assertIn("compra", {f["motivo"] for f in r.data["results"]})

    def test_actividad_solo_directores_de_su_escuela(self):
        from accounts.models import RegistroActividad
        otro = _usuario("dir3@x.cl", is_director=True)
        otro.escuela = self.otra
        otro.save(update_fields=["escuela"])
        for u in (self.director, otro):
            RegistroActividad.objects.create(usuario=u, rol="director", metodo="POST", ruta="/x/", descripcion="Activó acceso", estado=200)
        self.client.force_authenticate(self.director)
        r = self.client.get("/api/v1/accounts/director/actividad/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual([f["usuario"]["id"] for f in r.data["results"]], [self.director.id])
        self.client.force_authenticate(self.a1)
        self.assertEqual(self.client.get("/api/v1/accounts/director/actividad/").status_code, 403)


class DirectorSedeUsuariosYCuposTests(TestCase):
    """`list_user` y los cupos de suscripción respetan la sede del director Pro."""

    def setUp(self):
        from sales.models import CupoSuscripcion
        from sales.testing import dar_suscripcion
        self.escuela = Escuela.objects.create(nombre="E", direccion="x", email="e@e.com", telefono="1")
        sus = dar_suscripcion(self.escuela, cupos=25, tier="pro")
        norte = Sede.objects.create(escuela=self.escuela, nombre="Norte")
        sur = Sede.objects.create(escuela=self.escuela, nombre="Sur")
        self.director = _usuario("dn@x.cl", is_director=True)
        self.director.escuela, self.director.sede = self.escuela, norte
        self.director.save(update_fields=["escuela", "sede"])
        self.mio, self.ajeno = _usuario("n@x.cl", is_estudiante=True), _usuario("s@x.cl", is_estudiante=True)
        for u, sede in ((self.mio, norte), (self.ajeno, sur)):
            u.escuela, u.sede = self.escuela, sede
            u.save(update_fields=["escuela", "sede"])
        self.cupo_ajeno = CupoSuscripcion.objects.create(suscripcion=sus, estudiante=self.ajeno)
        CupoSuscripcion.objects.create(suscripcion=sus, estudiante=self.mio)
        self.client = APIClient()
        self.client.force_authenticate(self.director)

    def test_list_user_solo_su_sede(self):
        r = self.client.get("/api/v1/accounts/list_user/")
        ids = {u["id"] for u in (r.data["results"] if isinstance(r.data, dict) else r.data)}
        self.assertEqual(ids, {self.mio.id})

    def test_cupos_solo_su_sede(self):
        base = f"/api/v1/schools/{self.escuela.id}/subscription-seats/"
        r = self.client.get(base)
        self.assertEqual([c["estudiante"]["id"] for c in r.data["results"]], [self.mio.id])
        self.assertEqual(self.client.delete(f"{base}{self.cupo_ajeno.id}/").status_code, 404)
        self.assertEqual(self.client.post(base, {"estudiante_id": self.ajeno.id}, format="json").status_code, 404)

"""Panel de admin: resumen, estado del sistema y calidad del contenido (solo admin)."""
from unittest import mock

from django.test import TestCase
from rest_framework.test import APIClient

from accounts.models import Usuario
from sales.models import Venta
from schools.models import Categoria, Curso, Escuela, Leccion, PlanCurso


class AdminPanelTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.admin = Usuario.objects.create_user(
            email="admin@example.com", nombre="Ad", apellido="Min", password="x12345678",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=["is_staff"])
        self.est = Usuario.objects.create_user(
            email="est@example.com", nombre="Es", apellido="T", password="x12345678", is_estudiante=True,
        )
        self.escuela = Escuela.objects.create(nombre="Escuela Uno", direccion="x", email="e@x.cl", telefono="1", basic_key=2)
        self.curso_ok = Curso.objects.create(nombre="Curso Con Precio", codigo="C1", descripcion="")
        PlanCurso.objects.create(curso=self.curso_ok, dias=7, precio=7000)
        self.cat = Categoria.objects.create(nombre="Legislación")
        Leccion.objects.create(curso=self.curso_ok, categoria=self.cat, nombre="L1", posicion=1, tipo="texto")
        self.curso_sin = Curso.objects.create(nombre="Curso Sin Precio", codigo="C2", descripcion="")
        Venta.objects.create(curso=self.curso_ok, usuario=self.est, monto_pagado=7000,
                             pay_system="webpay", payment_status="AUTHORIZED")
        Venta.objects.create(curso=self.curso_ok, usuario=self.est, monto_pagado=9999,
                             pay_system="webpay", payment_status="FAILED")

    def _get(self, url, user):
        self.client.force_authenticate(user)
        return self.client.get(url)

    def test_solo_admin(self):
        for url in ("/api/v1/accounts/admin/resumen/", "/api/v1/accounts/admin/estado/",
                    "/api/v1/accounts/admin/calidad/"):
            self.assertEqual(self._get(url, self.est).status_code, 403, url)

    def test_resumen_cuenta_solo_ventas_pagadas(self):
        r = self._get("/api/v1/accounts/admin/resumen/?dias=7", self.admin)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["dias"], 7)
        self.assertEqual(r.data["ingresos"], 7000)
        self.assertEqual(r.data["ventas"], 1)
        self.assertEqual(len(r.data["serie"]), 7)
        self.assertEqual(sum(d["monto"] for d in r.data["serie"]), 7000)
        self.assertEqual(r.data["llaves_en_circulacion"], 2)
        self.assertEqual(r.data["escuelas_activas"], 1)
        self.assertEqual(r.data["usuarios_nuevos"]["d7"], 2)
        self.assertEqual([e["nombre"] for e in r.data["escuelas_saldo_bajo"]], ["Escuela Uno"])
        self.assertEqual(r.data["ultimas_ventas"][0]["item"], "Curso Con Precio")

    @mock.patch.dict("os.environ", {"RESEND_API_KEY": "re_secreto_123", "ANTHROPIC_API_KEY": "sk-secreto",
                                    "TBK_ENVIRONMENT": "live"})
    def test_estado_no_expone_secretos(self):
        r = self._get("/api/v1/accounts/admin/estado/", self.admin)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.data["api"]["db_ok"])
        self.assertEqual(r.data["pagos"]["transbank"], "LIVE")
        self.assertTrue(r.data["email"]["resend_configurado"])
        self.assertTrue(r.data["ia"]["anthropic_configurado"])
        texto = str(r.data)
        self.assertNotIn("re_secreto_123", texto)
        self.assertNotIn("sk-secreto", texto)

    def test_calidad_lista_pendientes(self):
        r = self._get("/api/v1/accounts/admin/calidad/", self.admin)
        self.assertEqual(r.status_code, 200)
        self.assertEqual([c["nombre"] for c in r.data["cursos_sin_precio"]], ["Curso Sin Precio"])
        self.assertEqual([c["nombre"] for c in r.data["cursos_sin_lecciones"]], ["Curso Sin Precio"])
        self.assertEqual(r.data["conteos"]["lecciones_sin_medios"], 1)
        self.assertEqual(r.data["lecciones_sin_medios"][0]["curso_id"], self.curso_ok.id)
        self.assertEqual(r.data["categorias_sin_tematica"][0]["nombre"], "Legislación")


class AdminBandejaTests(TestCase):
    """GET accounts/admin/bandeja/: pendientes accionables del inicio del admin."""

    URL = "/api/v1/accounts/admin/bandeja/"

    def setUp(self):
        from datetime import timedelta

        from django.utils import timezone

        from sales.models import IntentoPago, Producto, SolicitudAcceso
        from sales.testing import dar_suscripcion, plan_de

        now = timezone.now()
        self.client = APIClient()
        self.admin = Usuario.objects.create_user(
            email="admin@example.com", nombre="Ad", apellido="Min", password="x12345678",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=["is_staff"])
        self.director = Usuario.objects.create_user(
            email="dir@example.com", nombre="Di", apellido="R", password="x12345678", is_director=True,
        )
        self.est = Usuario.objects.create_user(
            email="est@example.com", nombre="Es", apellido="T", password="x12345678", is_estudiante=True,
        )
        self.curso = Curso.objects.create(nombre="Clase B", codigo="B", descripcion="")

        # Escuela que compra llaves y casi no le quedan → saldo bajo.
        self.compradora = Escuela.objects.create(nombre="Compradora", direccion="x", email="c@x.cl", telefono="1", basic_key=2)
        pack = Producto.objects.create(nombre="Pack 10", tipo="llave", valor_neto=11000, descripcion="d", cant_basic_key=10)
        Venta.objects.create(producto=pack, escuela=self.compradora, usuario=self.director, monto_pagado=11000,
                             pay_system="webpay", payment_status="AUTHORIZED")
        # Escuela sin llaves pero que nunca compró: no es "saldo bajo".
        Escuela.objects.create(nombre="Nunca compró", direccion="x", email="n@x.cl", telefono="1", basic_key=0)

        # Suscripción en gracia (venció hace 3 días) y otra ya vencida (fuera de la bandeja).
        self.en_gracia = Escuela.objects.create(nombre="En gracia", direccion="x", email="g@x.cl", telefono="1")
        dar_suscripcion(self.en_gracia, fin=now - timedelta(days=3))
        vencida = Escuela.objects.create(nombre="Vencida", direccion="x", email="v@x.cl", telefono="1")
        dar_suscripcion(vencida, cupos=10, fin=now - timedelta(days=60))

        # Transferencia por confirmar.
        self.transf = Venta.objects.create(
            escuela=self.en_gracia, usuario=self.director, monto_pagado=90000, pay_system="TRANSFERENCIA",
            payment_status="pendiente", plan_suscripcion=plan_de(5), periodo_meses=6, buy_order="sus_1_6_1",
        )
        # Solicitud de acceso pendiente y una ya resuelta.
        self.sol = SolicitudAcceso.objects.create(estudiante=self.est, escuela=self.compradora, curso=self.curso)
        SolicitudAcceso.objects.create(estudiante=self.director, escuela=self.compradora, curso=self.curso, estado="rechazada")

        # Pago rechazado reciente y uno viejo (fuera de las 24 h).
        IntentoPago.objects.create(buy_order="order_1_1_7", usuario=self.est, curso=self.curso, item_type="curso",
                                   monto=7000, pay_system="webpay", estado="rechazado", codigo_respuesta="-1")
        viejo = IntentoPago.objects.create(buy_order="order_1_1_14", usuario=self.est, curso=self.curso,
                                           item_type="curso", monto=9000, pay_system="webpay", estado="rechazado")
        IntentoPago.objects.filter(pk=viejo.pk).update(creado_en=now - timedelta(days=2))

    def test_solo_admin(self):
        for user in (self.est, self.director):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(self.URL).status_code, 403)

    def test_agrupa_pendientes(self):
        self.client.force_authenticate(self.admin)
        r = self.client.get(self.URL)
        self.assertEqual(r.status_code, 200)
        d = r.data

        self.assertEqual(d["transferencias"]["total"], 1)
        t = d["transferencias"]["casos"][0]
        self.assertEqual((t["id"], t["monto"], t["escuela"]["nombre"]), (self.transf.id, 90000, "En gracia"))

        self.assertEqual(d["solicitudes"]["total"], 1)
        s = d["solicitudes"]["casos"][0]
        self.assertEqual((s["id"], s["curso"]["nombre"], s["escuela"]["llaves"]), (self.sol.id, "Clase B", 2))
        self.assertEqual(s["estudiante"]["email"], "est@example.com")

        self.assertEqual(d["suscripciones"]["total"], 1)
        self.assertEqual(d["suscripciones"]["casos"][0]["escuela"]["nombre"], "En gracia")
        self.assertEqual(d["suscripciones"]["casos"][0]["estado"], "gracia")

        self.assertEqual(d["pagos_rechazados"]["total"], 1)
        self.assertEqual(d["pagos_rechazados"]["casos"][0]["item"], "Clase B")

        self.assertEqual([e["nombre"] for e in d["saldo_bajo"]["casos"]], ["Compradora"])
        self.assertIn("cursos_sin_precio", d["contenido"]["conteos"])

        # El total de la campana suma solo lo que espera una decisión del admin.
        self.assertEqual(d["total"], 3)

    def test_saldo_bajo_excluye_escuela_con_suscripcion_vigente(self):
        from sales.testing import dar_suscripcion

        dar_suscripcion(self.compradora, cupos=10)
        self.client.force_authenticate(self.admin)
        r = self.client.get(self.URL)
        self.assertEqual(r.data["saldo_bajo"]["total"], 0)


class AdminFichaEscuelaTests(TestCase):
    """GET sales/admin/escuelas/<id>/ficha/: ficha 360 de una escuela."""

    def setUp(self):
        from datetime import timedelta

        from django.utils import timezone

        from sales.models import AccessKey, EstudianteCurso, MovimientoLlaves, Producto
        from sales.testing import dar_cupo, dar_suscripcion

        now = timezone.now()
        self.client = APIClient()
        self.admin = Usuario.objects.create_user(
            email="admin@example.com", nombre="Ad", apellido="Min", password="x12345678",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=["is_staff"])
        self.escuela = Escuela.objects.create(nombre="Escuela Ficha", direccion="Calle 1", email="f@x.cl",
                                              telefono="22", basic_key=8, codigo="FICHA1")
        self.otra = Escuela.objects.create(nombre="Otra", direccion="x", email="o@x.cl", telefono="1")
        self.director = Usuario.objects.create_user(
            email="dir@example.com", nombre="Dora", apellido="Dir", password="x12345678",
            is_director=True, escuela=self.escuela,
        )
        self.curso = Curso.objects.create(nombre="Clase B", codigo="B", descripcion="")

        # Alumno con llave vigente, alumno con cupo, alumno sin acceso y uno de otra escuela.
        self.con_llave = Usuario.objects.create_user(email="a1@x.com", nombre="Ana", apellido="Uno", password="x",
                                                     is_estudiante=True, escuela=self.escuela)
        ak = AccessKey.objects.create(valid_until=now + timedelta(days=5), origen="key", escuela=self.escuela)
        EstudianteCurso.objects.create(estudiante_id=self.con_llave, curso_id=self.curso, access_key_id=ak)
        self.con_cupo = Usuario.objects.create_user(email="a2@x.com", nombre="Beto", apellido="Dos", password="x",
                                                    is_estudiante=True, escuela=self.escuela)
        dar_cupo(dar_suscripcion(self.escuela, cupos=5), self.con_cupo)
        Usuario.objects.create_user(email="a3@x.com", nombre="Caro", apellido="Tres", password="x",
                                    is_estudiante=True, escuela=self.escuela)
        Usuario.objects.create_user(email="a4@x.com", nombre="Otro", apellido="Lado", password="x",
                                    is_estudiante=True, escuela=self.otra)

        pack = Producto.objects.create(nombre="Pack 10", tipo="llave", valor_neto=11000, descripcion="d", cant_basic_key=10)
        Venta.objects.create(producto=pack, escuela=self.escuela, usuario=self.director, monto_pagado=11000,
                             pay_system="webpay", payment_status="AUTHORIZED")
        Venta.objects.create(producto=pack, escuela=self.escuela, usuario=self.director, monto_pagado=11000,
                             pay_system="webpay", payment_status="FAILED")
        MovimientoLlaves.objects.create(escuela=self.escuela, cantidad=-2, motivo="activacion")

    def url(self, escuela_id):
        return f"/api/v1/sales/admin/escuelas/{escuela_id}/ficha/"

    def test_solo_admin(self):
        self.client.force_authenticate(self.director)
        self.assertEqual(self.client.get(self.url(self.escuela.id)).status_code, 403)

    def test_escuela_inexistente(self):
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get(self.url(999999)).status_code, 404)

    def test_ficha_completa(self):
        self.client.force_authenticate(self.admin)
        r = self.client.get(self.url(self.escuela.id))
        self.assertEqual(r.status_code, 200)
        d = r.data

        self.assertEqual((d["escuela"]["nombre"], d["escuela"]["codigo"], d["escuela"]["basic_key"]),
                         ("Escuela Ficha", "FICHA1", 8))
        self.assertEqual(d["cartera"]["id"], self.escuela.id)
        self.assertEqual(d["cartera"]["compras"], 1)
        self.assertEqual([x["email"] for x in d["directores"]], ["dir@example.com"])

        alumnos = d["alumnos"]
        self.assertEqual((alumnos["total"], alumnos["con_acceso"]), (3, 2))
        por_email = {a["email"]: a for a in alumnos["results"]}
        self.assertNotIn("a4@x.com", por_email)
        self.assertEqual(por_email["a1@x.com"]["cursos"], ["Clase B"])
        self.assertTrue(por_email["a2@x.com"]["cupo"])
        self.assertEqual(por_email["a3@x.com"]["cursos"], [])
        # Con acceso primero.
        self.assertEqual(alumnos["results"][-1]["email"], "a3@x.com")

        # Solo la venta pagada (la fallida no aparece).
        self.assertEqual(len(d["ventas"]), 1)
        self.assertEqual(d["movimientos"][0]["cantidad"], -2)
        self.assertEqual(d["movimientos"][0]["motivo"], "Activación")


class AdminEstudiantesTests(TestCase):
    """GET accounts/admin/estudiantes/ (lista) y .../<id>/ficha/."""

    URL = "/api/v1/accounts/admin/estudiantes/"

    def setUp(self):
        from datetime import timedelta

        from django.utils import timezone

        from accounts.models import Certificado, EstudianteLeccion, Prueba
        from sales.models import AccessKey, EstudianteCurso

        now = timezone.now()
        hoy = timezone.localdate()
        self.client = APIClient()
        self.admin = Usuario.objects.create_user(
            email="admin@example.com", nombre="Ad", apellido="Min", password="x12345678",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=["is_staff"])
        self.escuela = Escuela.objects.create(nombre="Escuela E", direccion="x", email="e@x.cl", telefono="1")
        self.curso = Curso.objects.create(nombre="Clase B", codigo="B", descripcion="")
        cat = Categoria.objects.create(nombre="General")
        self.l1 = Leccion.objects.create(curso=self.curso, categoria=cat, nombre="L1", posicion=1, tipo="texto")
        Leccion.objects.create(curso=self.curso, categoria=cat, nombre="L2", posicion=2, tipo="texto")

        def est(email, nombre, **kw):
            return Usuario.objects.create_user(email=email, nombre=nombre, apellido="X", password="x",
                                               is_estudiante=True, **kw)

        def acceso(u, dias):
            ak = AccessKey.objects.create(valid_until=now + timedelta(days=dias), origen="purchase")
            EstudianteCurso.objects.create(estudiante_id=u, curso_id=self.curso, access_key_id=ak)
            return ak

        # B2C activo con 30 días, compró y avanzó.
        self.b2c = est("b2c@x.com", "Bea")
        self.ak = acceso(self.b2c, 30)
        self.b2c.last_active_date = hoy
        self.b2c.save(update_fields=["last_active_date"])
        Venta.objects.create(curso=self.curso, usuario=self.b2c, monto_pagado=7000, pay_system="webpay",
                             payment_status="AUTHORIZED", item_type="curso", dias=7)
        EstudianteLeccion.objects.create(estudiante=self.b2c, leccion=self.l1, curso=self.curso)
        Prueba.objects.create(estudiante=self.b2c, curso=self.curso, tipo="completa", modalidad="evaluacion",
                              score=85, aprobado=True, completada_en=now)
        # El certificado lo emite el backend al aprobar la Prueba Final.
        Certificado.objects.get_or_create(estudiante=self.b2c, curso=self.curso)
        # De escuela, acceso por vencer (3 días) e inactivo.
        self.por_vencer = est("pv@x.com", "Pablo", escuela=self.escuela)
        acceso(self.por_vencer, 3)
        # Sin acceso.
        self.sin = est("sin@x.com", "Sara", escuela=self.escuela)
        # Un director no aparece.
        Usuario.objects.create_user(email="dir@x.com", nombre="Dir", apellido="X", password="x",
                                    is_director=True, escuela=self.escuela)

    def get(self, url):
        self.client.force_authenticate(self.admin)
        return self.client.get(url)

    def test_solo_admin(self):
        self.client.force_authenticate(self.b2c)
        self.assertEqual(self.client.get(self.URL).status_code, 403)
        self.assertEqual(self.client.get(f"{self.URL}{self.b2c.id}/ficha/").status_code, 403)

    def test_lista_y_cuentas(self):
        r = self.get(self.URL)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["count"], 3)
        c = r.data["cuentas"]
        self.assertEqual((c["todos"], c["con_acceso"], c["sin_acceso"], c["por_vencer"], c["inactivos"]), (3, 2, 1, 1, 1))
        fila = next(f for f in r.data["results"] if f["email"] == "b2c@x.com")
        self.assertEqual((fila["gastado"], fila["lecciones"], fila["con_acceso"]), (7000, 1, True))

    def test_filtros(self):
        emails = lambda r: sorted(f["email"] for f in r.data["results"])  # noqa: E731
        self.assertEqual(emails(self.get(self.URL + "?estado=por_vencer")), ["pv@x.com"])
        self.assertEqual(emails(self.get(self.URL + "?estado=sin_acceso")), ["sin@x.com"])
        self.assertEqual(emails(self.get(self.URL + "?canal=b2c")), ["b2c@x.com"])
        self.assertEqual(emails(self.get(f"{self.URL}?escuela={self.escuela.id}")), ["pv@x.com", "sin@x.com"])
        self.assertEqual(emails(self.get(self.URL + "?q=sara")), ["sin@x.com"])
        self.assertEqual(self.get(self.URL + "?formato=csv").status_code, 200)

    def test_ficha(self):
        r = self.get(f"{self.URL}{self.b2c.id}/ficha/")
        self.assertEqual(r.status_code, 200)
        d = r.data
        self.assertEqual(d["usuario"]["email"], "b2c@x.com")
        self.assertEqual(d["accesos"][0]["access_key_id"], str(self.ak.pk))
        self.assertTrue(d["accesos"][0]["vigente"])
        self.assertEqual(d["avance"][0]["completadas"], 1)
        self.assertEqual(d["avance"][0]["total"], 2)
        self.assertEqual(len(d["compras"]), 1)
        self.assertEqual((d["pruebas"]["total"], d["pruebas"]["aprobadas"]), (1, 1))
        self.assertTrue(d["pruebas"]["ultimas"][0]["final"])
        self.assertEqual(len(d["certificados"]), 1)

    def test_ficha_no_estudiante_es_404(self):
        self.assertEqual(self.get(f"{self.URL}{self.admin.id}/ficha/").status_code, 404)


class AdminAprendizajeTests(TestCase):
    """GET accounts/admin/aprendizaje/ (+ intentos/ y certificados/)."""

    URL = "/api/v1/accounts/admin/aprendizaje/"

    def setUp(self):
        from django.utils import timezone

        from accounts.models import Certificado, EstudianteLeccion, Prueba, PruebaEjercicio
        from schools.models import Ejercicio

        now = timezone.now()
        self.client = APIClient()
        self.admin = Usuario.objects.create_user(
            email="admin@example.com", nombre="Ad", apellido="Min", password="x12345678",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=["is_staff"])
        self.curso = Curso.objects.create(nombre="Clase B", codigo="B", descripcion="")
        self.cat = Categoria.objects.create(nombre="Señales")
        leccion = Leccion.objects.create(curso=self.curso, categoria=self.cat, nombre="L1", posicion=1, tipo="texto")
        self.dificil = Ejercicio.objects.create(categoria=self.cat, curso=self.curso, pregunta="¿Difícil?")
        self.facil = Ejercicio.objects.create(categoria=self.cat, curso=self.curso, pregunta="¿Fácil?")
        self.rara = Ejercicio.objects.create(categoria=self.cat, curso=self.curso, pregunta="¿Poco respondida?")

        self.ana = Usuario.objects.create_user(email="ana@x.com", nombre="Ana", apellido="A", password="x", is_estudiante=True)
        self.beto = Usuario.objects.create_user(email="beto@x.com", nombre="Beto", apellido="B", password="x", is_estudiante=True)
        EstudianteLeccion.objects.create(estudiante=self.ana, leccion=leccion, curso=self.curso, completada_en=now)

        # 10 prácticas de Beto: la difícil la falla 8 veces, la fácil nunca, la rara se responde 1 vez.
        for i in range(10):
            pr = Prueba.objects.create(estudiante=self.beto, tipo="rapida", modalidad="practica",
                                       score=50, aprobado=False, completada_en=now)
            PruebaEjercicio.objects.create(prueba=pr, ejercicio=self.dificil, correcta=i >= 8, respuesta_estudiante="a")
            PruebaEjercicio.objects.create(prueba=pr, ejercicio=self.facil, correcta=True, respuesta_estudiante="b")
            if i == 0:
                PruebaEjercicio.objects.create(prueba=pr, ejercicio=self.rara, correcta=False, respuesta_estudiante="c")
        # Prueba Final aprobada de Ana (emite certificado) y una reprobada de Beto.
        Prueba.objects.create(estudiante=self.ana, curso=self.curso, tipo="completa", modalidad="evaluacion",
                              score=90, aprobado=True, completada_en=now)
        Prueba.objects.create(estudiante=self.beto, curso=self.curso, tipo="completa", modalidad="evaluacion",
                              score=60, aprobado=False, completada_en=now)
        self.cert, _ = Certificado.objects.get_or_create(estudiante=self.ana, curso=self.curso)

    def get(self, url):
        self.client.force_authenticate(self.admin)
        return self.client.get(url)

    def test_solo_admin(self):
        self.client.force_authenticate(self.ana)
        for sufijo in ("", "intentos/", "certificados/", "preguntas/"):
            self.assertEqual(self.client.get(self.URL + sufijo).status_code, 403, sufijo)

    def test_resumen(self):
        r = self.get(self.URL + "?dias=7")
        self.assertEqual(r.status_code, 200)
        k = r.data["kpis"]
        self.assertEqual(k["estudiantes_activos"], 2)
        self.assertEqual(k["lecciones"], 1)
        self.assertEqual(k["practicas"], 10)
        self.assertEqual((k["finales"]["rendidos"], k["finales"]["aprobados"], k["finales"]["pct_aprobacion"]), (2, 1, 50))
        self.assertEqual(k["certificados"], 1)
        self.assertEqual(len(r.data["serie"]), 7)
        self.assertEqual(sum(d["pruebas"] for d in r.data["serie"]), 12)

        curso = r.data["finales_por_curso"][0]
        self.assertEqual((curso["curso"]["nombre"], curso["rendidos"], curso["puntaje_medio"]), ("Clase B", 2, 75))

        preguntas = r.data["preguntas_dificiles"]
        # La poco respondida (1 respuesta) no entra al ranking.
        self.assertEqual([p["id"] for p in preguntas], [self.dificil.id, self.facil.id])
        self.assertEqual(preguntas[0]["pct_error"], 80)
        self.assertEqual(r.data["temas"][0]["nombre"], "Señales")

    def test_periodo_invalido(self):
        self.assertEqual(self.get(self.URL + "?desde=2026-05-10&hasta=2026-05-01").status_code, 400)

    def test_intentos_filtros(self):
        r = self.get(self.URL + "intentos/?dias=30&ambito=final")
        self.assertEqual(r.data["count"], 2)
        r = self.get(self.URL + "intentos/?dias=30&ambito=final&aprobado=1")
        self.assertEqual([x["estudiante"]["email"] for x in r.data["results"]], ["ana@x.com"])
        r = self.get(self.URL + "intentos/?dias=30&q=beto")
        self.assertEqual(r.data["count"], 11)

    def test_certificados_busqueda(self):
        r = self.get(self.URL + "certificados/?q=ana")
        self.assertEqual([c["id"] for c in r.data["results"]], [self.cert.id])
        r = self.get(self.URL + f"certificados/?q={self.cert.codigo}")
        self.assertEqual(r.data["count"], 1)
        # Un texto con forma de código pero inválido no rompe la búsqueda.
        self.assertEqual(self.get(self.URL + "certificados/?q=zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz").status_code, 200)

    def test_estadistica_por_pregunta(self):
        r = self.get(self.URL + "preguntas/")
        self.assertEqual(r.status_code, 200)
        por_id = {p["id"]: p for p in r.data["preguntas"]}
        self.assertEqual((por_id[self.dificil.id]["respuestas"], por_id[self.dificil.id]["pct_error"]), (10, 80))
        # Con una sola respuesta no hay % confiable.
        self.assertIsNone(por_id[self.rara.id]["pct_error"])


class AdminSistemaTests(TestCase):
    """Tarea diaria registrada (estado) y registro de actividad (middleware + endpoint)."""

    def setUp(self):
        self.client = APIClient()
        self.admin = Usuario.objects.create_user(
            email="admin@example.com", nombre="Ad", apellido="Min", password="x12345678",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=["is_staff"])
        self.est = Usuario.objects.create_user(
            email="est@example.com", nombre="Es", apellido="T", password="x12345678", is_estudiante=True,
        )
        self.escuela = Escuela.objects.create(nombre="Escuela S", direccion="x", email="s@x.cl", telefono="1", basic_key=3)

    def test_tarea_diaria_queda_registrada(self):
        from django.core.management import call_command

        from accounts.models import EjecucionTarea

        self.client.force_authenticate(self.admin)
        tarea = next(t for t in self.client.get("/api/v1/accounts/admin/estado/").data["tareas"] if t["nombre"] == "tareas_suscripciones")
        self.assertIsNone(tarea["ultima"])
        self.assertTrue(tarea["atrasada"])

        import io

        call_command("tareas_suscripciones", stdout=io.StringIO())
        ej = EjecucionTarea.objects.get(nombre="tareas_suscripciones")
        self.assertTrue(ej.ok)
        self.assertIn("avisos", ej.resumen)

        tarea = next(t for t in self.client.get("/api/v1/accounts/admin/estado/").data["tareas"] if t["nombre"] == "tareas_suscripciones")
        self.assertTrue(tarea["ultima"]["ok"])
        self.assertFalse(tarea["atrasada"])

    def test_tarea_con_error_queda_fallida(self):
        from accounts.models import EjecucionTarea
        from accounts.tareas import registrar_ejecucion

        with self.assertRaises(RuntimeError):
            with registrar_ejecucion("prueba"):
                raise RuntimeError("se cayó")
        ej = EjecucionTarea.objects.get(nombre="prueba")
        self.assertFalse(ej.ok)
        self.assertIn("se cayó", ej.error)

    def test_registra_cambios_de_admin_sin_secretos(self):
        from accounts.models import RegistroActividad

        self.client.force_authenticate(self.admin)
        r = self.client.patch(f"/api/v1/schools/schools/{self.escuela.id}/", {"basic_key": 10, "password": "nunca"}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        reg = RegistroActividad.objects.get()
        self.assertEqual((reg.usuario, reg.rol, reg.metodo), (self.admin, "admin", "PATCH"))
        self.assertEqual(reg.descripcion, "Editó escuela")
        self.assertEqual(reg.objeto_id, str(self.escuela.id))
        self.assertEqual(reg.datos["basic_key"], 10)
        self.assertNotIn("nunca", str(reg.datos))
        self.assertNotIn("password", str(reg.datos))

        # Lecturas y acciones de estudiantes no se registran.
        self.client.get(f"/api/v1/schools/schools/{self.escuela.id}/")
        self.client.force_authenticate(self.est)
        self.client.patch(f"/api/v1/schools/schools/{self.escuela.id}/", {"basic_key": 99}, format="json")
        self.assertEqual(RegistroActividad.objects.count(), 1)

    def test_endpoint_actividad(self):
        from accounts.middleware import describir

        self.client.force_authenticate(self.admin)
        self.client.patch(f"/api/v1/schools/schools/{self.escuela.id}/", {"basic_key": 7}, format="json")
        r = self.client.get("/api/v1/accounts/admin/actividad/?dias=7")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.data["count"], 1)
        self.assertEqual(r.data["results"][0]["usuario"]["email"], "admin@example.com")
        self.assertEqual(self.client.get("/api/v1/accounts/admin/actividad/?q=curso").data["count"], 0)
        self.client.force_authenticate(self.est)
        self.assertEqual(self.client.get("/api/v1/accounts/admin/actividad/").status_code, 403)

        self.assertEqual(describir("POST", "/api/v1/sales/admin/ventas/5/transferencia/", {"accion": "confirmar"}), "Confirmó transferencia")
        self.assertEqual(describir("POST", "/api/v1/sales/solicitudes/3/aprobar/", {}), "Aprobó solicitud de acceso")
        self.assertEqual(describir("DELETE", "/api/v1/accounts/certificados/9/", {}), "Eliminó certificado")


class AdminBuscarTests(TestCase):
    """GET accounts/admin/buscar/?q= — búsqueda global."""

    URL = "/api/v1/accounts/admin/buscar/"

    def setUp(self):
        from schools.models import Ejercicio

        self.client = APIClient()
        self.admin = Usuario.objects.create_user(
            email="admin@example.com", nombre="Ad", apellido="Min", password="x12345678",
        )
        self.admin.is_staff = True
        self.admin.save(update_fields=["is_staff"])
        self.escuela = Escuela.objects.create(nombre="Escuela Rapida", direccion="x", email="rapida@x.cl", telefono="1")
        self.ana = Usuario.objects.create_user(email="ana.rapida@x.com", nombre="Ana", apellido="Rojas", password="x",
                                               is_estudiante=True, escuela=self.escuela)
        self.curso = Curso.objects.create(nombre="Clase B Rapida", codigo="BR", descripcion="")
        self.venta = Venta.objects.create(curso=self.curso, usuario=self.ana, monto_pagado=7000, pay_system="webpay",
                                          payment_status="AUTHORIZED", buy_order="order_77_5_7")
        self.preg = Ejercicio.objects.create(curso=self.curso, pregunta="¿Velocidad máxima en zona rapida?")

    def get(self, q):
        self.client.force_authenticate(self.admin)
        return self.client.get(self.URL, {"q": q})

    def test_solo_admin(self):
        self.client.force_authenticate(self.ana)
        self.assertEqual(self.client.get(self.URL, {"q": "ana"}).status_code, 403)

    def test_busca_en_todos_los_grupos(self):
        d = self.get("rapida").data
        self.assertEqual([u["email"] for u in d["usuarios"]], ["ana.rapida@x.com"])
        self.assertEqual(d["usuarios"][0]["rol"], "estudiante")
        self.assertEqual(d["usuarios"][0]["escuela"]["nombre"], "Escuela Rapida")
        self.assertEqual([e["id"] for e in d["escuelas"]], [self.escuela.id])
        self.assertEqual([c["id"] for c in d["cursos"]], [self.curso.id])
        self.assertEqual([p["id"] for p in d["preguntas"]], [self.preg.id])

    def test_venta_por_orden_y_por_id(self):
        self.assertEqual([v["id"] for v in self.get("order_77").data["ventas"]], [self.venta.id])
        self.assertIn(self.venta.id, [v["id"] for v in self.get(str(self.venta.id)).data["ventas"]])

    def test_texto_muy_corto_no_busca(self):
        d = self.get("a").data
        self.assertEqual((d["usuarios"], d["escuelas"]), ([], []))

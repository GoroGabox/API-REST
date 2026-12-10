"""Panel del director: lo que espera una decisión suya.

- GET accounts/director/bandeja/  pendientes de su escuela (y de su sede, si
  tiene una con plan Pro), con lo necesario para resolverlos desde el inicio.

Las acciones (aprobar/rechazar solicitudes, extender llaves, comprar, renovar)
usan los endpoints que ya existen; aquí solo se lee.
"""
from datetime import timedelta

from django.db.models import Count, F, Q, Sum
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Usuario
from accounts.permissions import is_director
from sales.comercial import SEMANAS_CONSUMO, SEMANAS_SALDO_ALERTA, nombre_usuario
from sales.models import AccessKey, EstudianteCurso, MovimientoLlaves, SolicitudAcceso, Suscripcion
from schools.equipo import estudiantes_visibles

POR_VENCER_DIAS = 7
INACTIVO_DIAS = 14
CODIGOS_POR_VENCER_DIAS = 7


def _persona(u):
    return {"id": u.id, "nombre": nombre_usuario(u), "email": u.email} if u else None


def _escuela_del_director(request):
    """(escuela, estudiantes visibles) del director, o (None, Response 403)."""
    user = request.user
    if not (is_director(user) and user.escuela_id):
        return None, None, Response({"error": "Solo un director con escuela."}, status=status.HTTP_403_FORBIDDEN)
    return user.escuela, estudiantes_visibles(user, user.escuela_id), None


def _vigentes(now):
    return EstudianteCurso.objects.filter(access_key_id__status="active").filter(
        Q(access_key_id__valid_until__isnull=True) | Q(access_key_id__valid_until__gte=now)
    )


def saldo_llaves(escuela, now):
    """Saldo, consumo semanal (últimas SEMANAS_CONSUMO) y semanas que alcanza."""
    consumo = -(
        MovimientoLlaves.objects.filter(escuela=escuela, fecha__gte=now - timedelta(weeks=SEMANAS_CONSUMO))
        .aggregate(s=Sum("cantidad"))["s"] or 0
    )
    semanal = round(max(consumo, 0) / SEMANAS_CONSUMO, 1)
    semanas = round(escuela.basic_key / semanal, 1) if semanal > 0 else None
    return {
        "llaves": escuela.basic_key,
        "consumo_semanal": semanal,
        "semanas": semanas,
        "bajo": semanas is not None and semanas < SEMANAS_SALDO_ALERTA,
    }


class DirectorBandejaView(APIView):
    """GET accounts/director/bandeja/ — pendientes del director.

    Grupos (cada uno con `total` y hasta `LIMITE` casos):
    - `solicitudes`: solicitudes de acceso pendientes, más antiguas primero.
    - `por_vencer`: accesos que vencen en ≤ 7 días (no cupos), con la llave para extenderlos.
    - `inactivos`: alumnos con acceso que no estudian hace ≥ 14 días (o nunca).
    - `codigos_por_vencer`: códigos canjeables sin canjear que vencen en ≤ 7 días.
    Avisos de la escuela: `suscripcion` (solo en gracia o suspendida) y `saldo`.
    `total` = lo que espera una decisión: solicitudes + accesos por vencer.
    """

    permission_classes = [permissions.IsAuthenticated]
    LIMITE = 5

    def get(self, request):
        escuela, visibles, err = _escuela_del_director(request)
        if err is not None:
            return err
        now = timezone.now()
        hoy = timezone.localdate()
        L = self.LIMITE

        # Alumnos de la escuela que este director no ve (otra sede): sus solicitudes no le llegan.
        ocultos = Usuario.objects.filter(is_estudiante=True, escuela=escuela).exclude(pk__in=visibles.values("pk"))
        solicitudes = (
            SolicitudAcceso.objects.filter(escuela=escuela, estado="pendiente")
            .exclude(estudiante__in=ocultos)
            .select_related("estudiante", "curso").order_by("created_at", "id")
        )

        por_vencer = (
            _vigentes(now).filter(
                estudiante_id__in=visibles,
                access_key_id__valid_until__isnull=False,
                access_key_id__valid_until__lte=now + timedelta(days=POR_VENCER_DIAS),
            )
            .exclude(access_key_id__origen="seat")
            .select_related("estudiante_id", "curso_id", "access_key_id")
            .order_by("access_key_id__valid_until", "id")
        )

        con_acceso = _vigentes(now).filter(estudiante_id__in=visibles).values("estudiante_id")
        inactivos = (
            visibles.filter(pk__in=con_acceso)
            .filter(Q(last_active_date__isnull=True) | Q(last_active_date__lt=hoy - timedelta(days=INACTIVO_DIAS)))
            .annotate(cursos=Count("estudiantecurso", filter=Q(
                estudiantecurso__access_key_id__status="active",
            ) & (Q(estudiantecurso__access_key_id__valid_until__isnull=True)
                 | Q(estudiantecurso__access_key_id__valid_until__gte=now)), distinct=True))
            .order_by(F("last_active_date").asc(nulls_first=True), "nombre", "id")
        )

        codigos = (
            AccessKey.objects.filter(
                escuela=escuela, status="active", estudiantecurso__isnull=True,
                valid_until__gte=now, valid_until__lte=now + timedelta(days=CODIGOS_POR_VENCER_DIAS),
            ).order_by("valid_until")
        )

        sus = Suscripcion.objects.filter(escuela=escuela).select_related("plan").first()
        estado_sus = sus.estado(now) if sus else None
        suscripcion = (
            {"estado": estado_sus, "plan": sus.plan.nombre, "fin": sus.fin, "no_renovara": sus.no_renovara}
            if estado_sus in ("gracia", "suspendida") else None
        )

        n_sol, n_venc = solicitudes.count(), por_vencer.count()
        return Response({
            "total": n_sol + n_venc,
            "solicitudes": {
                "total": n_sol,
                "casos": [
                    {
                        "id": s.id,
                        "estudiante": _persona(s.estudiante),
                        "curso": {"id": s.curso_id, "nombre": s.curso.nombre},
                        "mensaje": s.mensaje,
                        "fecha": s.created_at,
                    }
                    for s in solicitudes[:L]
                ],
            },
            "por_vencer": {
                "total": n_venc,
                "dias": POR_VENCER_DIAS,
                "casos": [
                    {
                        "access_key_id": str(ec.access_key_id_id),
                        "estudiante": _persona(ec.estudiante_id),
                        "curso": {"id": ec.curso_id_id, "nombre": ec.curso_id.nombre},
                        "vence": ec.access_key_id.valid_until,
                        "origen": ec.access_key_id.origen,
                    }
                    for ec in por_vencer[:L]
                ],
            },
            "inactivos": {
                "total": inactivos.count(),
                "dias": INACTIVO_DIAS,
                "casos": [
                    {
                        "estudiante": _persona(u),
                        "ultimo_dia_activo": u.last_active_date.isoformat() if u.last_active_date else None,
                        "cursos": u.cursos,
                    }
                    for u in inactivos[:L]
                ],
            },
            "codigos_por_vencer": {
                "total": codigos.count(),
                "casos": [{"id": str(k.id), "codigo": k.key, "vence": k.valid_until} for k in codigos[:L]],
            },
            "suscripcion": suscripcion,
            "saldo": saldo_llaves(escuela, now),
        })


# ------------------------------------------------------------------ estudiantes

ESTADOS_LISTA = ("con_acceso", "sin_acceso", "por_vencer", "inactivos")
ORDENES_LISTA = {
    "nombre": [F("nombre").asc(), F("apellido").asc()],
    "vence": [F("vence").asc(nulls_last=True)],
    "-actividad": [F("last_active_date").desc(nulls_last=True)],
    "-lecciones": [F("lecciones").desc()],
}


def _avance_por_alumno(ids):
    """{estudiante_id: % de lecciones completadas en los cursos en que está inscrito}."""
    from accounts.models import EstudianteLeccion
    from schools.models import Leccion

    inscritos = {}
    for est, curso in EstudianteCurso.objects.filter(estudiante_id__in=ids).values_list("estudiante_id", "curso_id"):
        inscritos.setdefault(est, set()).add(curso)
    cursos = {c for cs in inscritos.values() for c in cs}
    totales = dict(
        Leccion.objects.filter(curso_id__in=cursos, escuela__isnull=True)
        .values("curso").annotate(n=Count("id")).values_list("curso", "n")
    )
    hechas = {}
    for r in (EstudianteLeccion.objects.filter(estudiante_id__in=ids, curso_id__in=cursos)
              .values("estudiante", "curso").annotate(n=Count("id"))):
        hechas[(r["estudiante"], r["curso"])] = r["n"]
    avance = {}
    for est, cs in inscritos.items():
        total = sum(totales.get(c, 0) for c in cs)
        hecho = sum(min(hechas.get((est, c), 0), totales.get(c, 0)) for c in cs)
        avance[est] = round(100 * hecho / total) if total else None
    return avance


class DirectorEstudiantesView(APIView):
    """GET accounts/director/estudiantes/ — alumnos de la escuela (y sede) del director.

    Filtros: `q` (nombre/email), `estado` (con_acceso | sin_acceso | por_vencer |
    inactivos), `orden` (nombre | vence | -actividad | -lecciones). Paginado
    (`page`, `page_size`); `cuentas` trae el total por estado con la búsqueda aplicada.
    Cada fila: acceso (vence), cursos vigentes, cupo, % de avance, Prueba Final
    aprobada y último día activo.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from django.db.models import Exists, OuterRef
        from accounts.models import Prueba
        from accounts.views_admin_estudiantes import _anotados, _filtro_estado
        from sales.models import CupoSuscripcion
        from sales.views_admin import _Paginacion

        escuela, visibles, err = _escuela_del_director(request)
        if err is not None:
            return err
        now = timezone.now()
        p = request.query_params
        qs = _anotados(now).filter(pk__in=visibles.values("pk")).select_related("sede").annotate(
            final_aprobado=Exists(Prueba.objects.examenes_finales().filter(estudiante=OuterRef("pk"), aprobado=True)),
            con_cupo=Exists(CupoSuscripcion.objects.filter(estudiante=OuterRef("pk"), liberado_en__isnull=True)),
            cursos_vigentes=Count("estudiantecurso", filter=Q(estudiantecurso__access_key_id__status="active") & (
                Q(estudiantecurso__access_key_id__valid_until__isnull=True)
                | Q(estudiantecurso__access_key_id__valid_until__gte=now)), distinct=True),
        )
        q = (p.get("q") or "").strip()
        if q:
            qs = qs.filter(Q(email__icontains=q) | Q(nombre__icontains=q) | Q(apellido__icontains=q))

        cuentas = {"todos": qs.count(), **{e: _filtro_estado(qs, e, now).count() for e in ESTADOS_LISTA}}
        estado = p.get("estado") or ""
        orden = ORDENES_LISTA.get(p.get("orden") or "nombre", ORDENES_LISTA["nombre"])
        qs = _filtro_estado(qs, estado, now).order_by(*orden, "id")

        paginador = _Paginacion()
        pagina = paginador.paginate_queryset(qs, request, view=self)
        avance = _avance_por_alumno([u.id for u in pagina])
        resp = paginador.get_paginated_response([
            {
                "id": u.id,
                "nombre": u.nombre,
                "apellido": u.apellido,
                "email": u.email,
                "activo": u.is_active,
                "sede": {"id": u.sede_id, "nombre": u.sede.nombre} if u.sede_id else None,
                "con_acceso": u.con_acceso,
                "vence": u.vence.isoformat() if u.vence else None,
                "cursos_vigentes": u.cursos_vigentes,
                "cupo": u.con_cupo,
                "lecciones": u.lecciones or 0,
                "avance": avance.get(u.id),
                "final_aprobado": u.final_aprobado,
                "ultimo_dia_activo": u.last_active_date.isoformat() if u.last_active_date else None,
            }
            for u in pagina
        ])
        resp.data["cuentas"] = cuentas
        return resp


class DirectorEstudianteFichaView(APIView):
    """GET accounts/director/estudiantes/<id>/ficha/ — ficha de un alumno de su escuela (y sede).

    Datos del alumno, accesos con lo necesario para extender/revocar/reactivar,
    cupo de suscripción, solicitudes pendientes, Prueba Final y certificados, y
    lo que la escuela tiene para dar acceso (`escuela.llaves`, `escuela.cupos_disponibles`).
    El avance lección a lección sigue en `schools/<escuela>/estudiantes/<id>/progreso/`.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, user_id):
        from accounts.models import Certificado, Prueba
        from sales.models import CupoSuscripcion
        from sales.suscripciones import resumen, tiene_funcion
        from schools.models import Sede

        escuela, visibles, err = _escuela_del_director(request)
        if err is not None:
            return err
        u = visibles.select_related("sede").filter(pk=user_id).first()
        if u is None:
            return Response({"error": "Estudiante no encontrado en tu escuela."}, status=status.HTTP_404_NOT_FOUND)
        now = timezone.now()

        def vigente(k):
            return k.status == "active" and (k.valid_until is None or k.valid_until >= now)

        inscripciones = sorted(
            EstudianteCurso.objects.filter(estudiante_id=u).select_related("curso_id", "access_key_id"),
            key=lambda ec: (not vigente(ec.access_key_id), -(ec.access_key_id.valid_until or now).timestamp()),
        )
        accesos = []
        for ec in inscripciones:
            k = ec.access_key_id
            accesos.append({
                "access_key_id": str(k.pk),
                "curso": {"id": ec.curso_id.id, "nombre": ec.curso_id.nombre, "slug": ec.curso_id.slug},
                "origen": k.origen,
                "estado": k.status,
                "vigente": vigente(k),
                "desde": k.valid_from,
                "hasta": k.valid_until,
                "abierto_en": k.usada_en,
                "devuelta_en": k.devuelta_en,
                "llaves": k.llaves or 0,
                # Llave cobrada a la escuela que se devuelve si vence sin abrirse.
                "devolvible": k.origen == "key" and not k.escuela_id and (k.llaves or 0) > 0
                and k.cobrada_a_id is not None and not k.usada_en and not k.devuelta_en,
                # Extender (o reactivar una devuelta) cobra llaves; un cupo no se extiende.
                "extendible": k.origen != "seat" and (k.status == "active" or bool(k.devuelta_en)),
            })

        cupo = CupoSuscripcion.objects.filter(estudiante=u, liberado_en__isnull=True).first()
        sus = resumen(escuela, now)
        finales = Prueba.objects.examenes_finales().filter(estudiante=u, completada_en__isnull=False).select_related("curso")
        puede_sedes = tiene_funcion(escuela, "sedes", now) and not request.user.sede_id

        return Response({
            "usuario": {
                "id": u.id,
                "nombre": u.nombre,
                "apellido": u.apellido,
                "email": u.email,
                "telefono": u.telefono or "",
                "activo": u.is_active,
                "sede": {"id": u.sede_id, "nombre": u.sede.nombre} if u.sede_id else None,
                "alta": u.date_joined,
                "ultimo_dia_activo": u.last_active_date.isoformat() if u.last_active_date else None,
                "racha": {"actual": u.streak_current, "mejor": u.streak_longest},
            },
            "accesos": accesos,
            "cupo": {"desde": cupo.asignado_en} if cupo else None,
            "solicitudes": [
                {"id": s.id, "curso": {"id": s.curso_id, "nombre": s.curso.nombre}, "fecha": s.created_at, "mensaje": s.mensaje}
                for s in SolicitudAcceso.objects.filter(estudiante=u, escuela=escuela, estado="pendiente").select_related("curso")
            ],
            "examen_final": {
                "rendidos": finales.count(),
                "aprobados": finales.filter(aprobado=True).count(),
                "ultimos": [
                    {"id": pr.id, "curso": pr.curso.nombre if pr.curso_id else None, "fecha": pr.completada_en,
                     "puntaje": float(pr.score or 0), "aprobado": pr.aprobado}
                    for pr in finales.order_by("-completada_en")[:5]
                ],
            },
            "certificados": [
                {"id": c.id, "codigo": str(c.codigo), "curso": c.curso.nombre if c.curso_id else None, "fecha": c.fecha_emision}
                for c in Certificado.objects.filter(estudiante=u).select_related("curso").order_by("-fecha_emision")
            ],
            "escuela": {
                "llaves": escuela.basic_key,
                "cupos_disponibles": sus["cupos_disponibles"] if sus and sus["estado"] in ("vigente", "gracia") else 0,
                "sedes": list(Sede.objects.filter(escuela=escuela).order_by("nombre").values("id", "nombre")) if puede_sedes else None,
            },
        })


# ------------------------------------------------------------------ rendimiento

EN_RIESGO_LIMITE = 10


def alumnos_en_riesgo(visibles, now):
    """Alumnos con acceso que necesitan un empujón: no estudian hace ≥ 14 días
    o reprobaron la Prueba Final y no la han aprobado. Devuelve (total, casos)."""
    from django.db.models import Exists, OuterRef
    from accounts.models import Prueba

    hoy = timezone.localdate()
    finales = Prueba.objects.examenes_finales().filter(estudiante=OuterRef("pk"), completada_en__isnull=False)
    qs = (
        visibles.filter(pk__in=_vigentes(now).values("estudiante_id"))
        .annotate(
            reprobo=Exists(finales.filter(aprobado=False)),
            aprobo=Exists(finales.filter(aprobado=True)),
        )
        .filter(
            Q(last_active_date__isnull=True)
            | Q(last_active_date__lt=hoy - timedelta(days=INACTIVO_DIAS))
            | Q(reprobo=True, aprobo=False)
        )
        .order_by(F("last_active_date").asc(nulls_first=True), "nombre", "id")
    )
    casos = []
    for u in qs[:EN_RIESGO_LIMITE]:
        inactivo = not u.last_active_date or u.last_active_date < hoy - timedelta(days=INACTIVO_DIAS)
        motivos = []
        if inactivo:
            motivos.append("sin_estudiar")
        if u.reprobo and not u.aprobo:
            motivos.append("reprobo_final")
        casos.append({
            "estudiante": _persona(u),
            "ultimo_dia_activo": u.last_active_date.isoformat() if u.last_active_date else None,
            "motivos": motivos,
        })
    return qs.count(), casos


class DirectorAprendizajeView(APIView):
    """GET accounts/director/aprendizaje/?dias= | ?desde&hasta — rendimiento de sus alumnos.

    Lo mismo que el resumen del admin (`resumen_aprendizaje`) acotado a la escuela
    y sede del director, más `en_riesgo`: alumnos con acceso que no estudian o
    reprobaron la Prueba Final (con enlace a su ficha en el panel).
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from accounts.views_admin_aprendizaje import _periodo, resumen_aprendizaje

        escuela, visibles, err = _escuela_del_director(request)
        if err is not None:
            return err
        periodo, error = _periodo(request)
        if error:
            return error
        data = resumen_aprendizaje(*periodo, estudiantes=visibles)
        total, casos = alumnos_en_riesgo(visibles, timezone.now())
        data["en_riesgo"] = {"total": total, "dias": INACTIVO_DIAS, "casos": casos}
        return Response(data)


# ------------------------------------------------------------------ llaves y equipo

MOVIMIENTOS_POR_PAGINA = 25


class DirectorMovimientosLlavesView(APIView):
    """GET accounts/director/movimientos-llaves/?page= — en qué se fueron las llaves.

    Une las compras de packs de llaves (`Venta` pagada de un `Producto` tipo
    llave, +N) con el uso registrado en `MovimientoLlaves` (activar, extender,
    generar o anular códigos, llaves devueltas). Más recientes primero, paginado.
    `resumen`: compradas, usadas y devueltas en los últimos 30 días.
    Los ajustes manuales del admin no quedan registrados.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from sales.constants import ESTADOS_PAGADOS
        from sales.models import Venta

        escuela, _, err = _escuela_del_director(request)
        if err is not None:
            return err
        now = timezone.now()
        motivos = dict(MovimientoLlaves.MOTIVOS)
        filas = [
            {"fecha": m.fecha, "cantidad": m.cantidad, "motivo": m.motivo, "etiqueta": motivos.get(m.motivo, m.motivo)}
            for m in MovimientoLlaves.objects.filter(escuela=escuela)
        ]
        compras = (
            Venta.objects.filter(escuela=escuela, payment_status__in=ESTADOS_PAGADOS, producto__tipo="llave")
            .select_related("producto")
        )
        filas += [
            {"fecha": v.fecha_venta, "cantidad": v.producto.cant_basic_key or 0, "motivo": "compra",
             "etiqueta": f"Compra · {v.producto.nombre}"}
            for v in compras
        ]
        filas.sort(key=lambda f: f["fecha"], reverse=True)

        hace30 = now - timedelta(days=30)
        recientes = [f for f in filas if f["fecha"] >= hace30]
        try:
            pagina = max(1, int(request.query_params.get("page") or 1))
        except ValueError:
            pagina = 1
        ini = (pagina - 1) * MOVIMIENTOS_POR_PAGINA
        return Response({
            "count": len(filas),
            "llaves": escuela.basic_key,
            "resumen": {
                "compradas": sum(f["cantidad"] for f in recientes if f["motivo"] == "compra"),
                "usadas": -sum(f["cantidad"] for f in recientes if f["cantidad"] < 0),
                "devueltas": sum(f["cantidad"] for f in recientes if f["motivo"] in ("devolucion", "anulacion")),
            },
            "results": filas[ini:ini + MOVIMIENTOS_POR_PAGINA],
        })


class DirectorActividadView(APIView):
    """GET accounts/director/actividad/ — quién del equipo hizo qué en el panel.

    `RegistroActividad` de los directores de su escuela (con sede y plan Pro,
    solo los de su sede). Período (`dias` o `desde`/`hasta`, por defecto 30
    días), `usuario` (id) y `q`. Paginado.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from accounts.models import RegistroActividad
        from sales.suscripciones import tiene_funcion
        from sales.views_admin import _Paginacion, rango

        escuela, _, err = _escuela_del_director(request)
        if err is not None:
            return err
        try:
            desde, hasta = rango(request)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        p = request.query_params
        qs = RegistroActividad.objects.filter(
            rol="director", usuario__escuela=escuela, fecha__gte=desde, fecha__lt=hasta,
        ).select_related("usuario")
        if request.user.sede_id and tiene_funcion(escuela, "sedes"):
            qs = qs.filter(usuario__sede_id=request.user.sede_id)
        if (p.get("usuario") or "").isdigit():
            qs = qs.filter(usuario_id=int(p["usuario"]))
        q = (p.get("q") or "").strip()
        if q:
            qs = qs.filter(Q(descripcion__icontains=q) | Q(usuario__email__icontains=q))

        paginador = _Paginacion()
        pagina = paginador.paginate_queryset(qs, request, view=self)
        return paginador.get_paginated_response([
            {
                "id": r.id,
                "fecha": r.fecha,
                "usuario": _persona(r.usuario) if r.usuario_id else None,
                "descripcion": r.descripcion,
                "objeto_id": r.objeto_id,
            }
            for r in pagina
        ])

"""Estudiantes en el panel de admin: lista con filtros y ficha 360.

- GET accounts/admin/estudiantes/          todos los estudiantes (B2C y de escuelas),
  con `?q`, `?estado`, `?canal`, `?escuela`, `?orden`, paginados o en CSV.
- GET accounts/admin/estudiantes/<id>/ficha/  accesos, avance, compras, pruebas y certificados.

Solo admin (`IsAdmin`). Las acciones (activar, extender, revocar, 2FA,
certificados) usan los endpoints que ya existen; aquí solo se lee.
"""
from datetime import timedelta

from django.db.models import Count, Exists, F, IntegerField, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Certificado, EstudianteLeccion, Prueba, Usuario
from accounts.permissions import IsAdmin
from sales.comercial import fila_venta, nombre_usuario
from sales.constants import ESTADOS_PAGADOS
from sales.models import CupoSuscripcion, EstudianteCurso, Venta
from sales.views_admin import _csv, _es_csv, _Paginacion
from schools.models import Leccion

POR_VENCER_DIAS = 7
INACTIVO_DIAS = 14

ESTADOS = ("con_acceso", "sin_acceso", "por_vencer", "inactivos")
ORDENES = {
    "nombre": [F("nombre").asc(), F("apellido").asc()],
    "-alta": [F("date_joined").desc(nulls_last=True)],
    "vence": [F("vence").asc(nulls_last=True)],
    "-gastado": [F("gastado").desc()],
    "-lecciones": [F("lecciones").desc()],
    "-actividad": [F("last_active_date").desc(nulls_last=True)],
}
COLUMNAS_CSV = [
    "id", "nombre", "email", "telefono", "escuela", "activo", "con_acceso", "vence",
    "gastado", "lecciones", "ultimo_dia_activo", "alta",
]


def _vigentes(now):
    """EstudianteCurso con llave activa y no vencida."""
    return EstudianteCurso.objects.filter(access_key_id__status="active").filter(
        Q(access_key_id__valid_until__isnull=True) | Q(access_key_id__valid_until__gte=now)
    )


def _anotados(now):
    vig = _vigentes(now).filter(estudiante_id=OuterRef("pk"))
    gastado = (
        Venta.objects.filter(usuario=OuterRef("pk"), payment_status__in=ESTADOS_PAGADOS, item_type="curso")
        .order_by().values("usuario").annotate(s=Sum("monto_pagado")).values("s")[:1]
    )
    lecciones = (
        EstudianteLeccion.objects.filter(estudiante=OuterRef("pk"))
        .order_by().values("estudiante").annotate(n=Count("id")).values("n")[:1]
    )
    return (
        Usuario.objects.filter(is_estudiante=True)
        .select_related("escuela")
        .annotate(
            con_acceso=Exists(vig),
            vence=Subquery(
                vig.filter(access_key_id__valid_until__isnull=False)
                .order_by("access_key_id__valid_until").values("access_key_id__valid_until")[:1]
            ),
            gastado=Coalesce(Subquery(gastado, output_field=IntegerField()), Value(0)),
            lecciones=Coalesce(Subquery(lecciones, output_field=IntegerField()), Value(0)),
            compra_b2c=Exists(
                Venta.objects.filter(usuario=OuterRef("pk"), payment_status__in=ESTADOS_PAGADOS, item_type="curso")
            ),
        )
    )


def _filtro_estado(qs, estado, now):
    hoy = timezone.localdate()
    if estado == "con_acceso":
        return qs.filter(con_acceso=True)
    if estado == "sin_acceso":
        return qs.filter(con_acceso=False)
    if estado == "por_vencer":
        return qs.filter(con_acceso=True, vence__isnull=False, vence__lte=now + timedelta(days=POR_VENCER_DIAS))
    if estado == "inactivos":
        return qs.filter(con_acceso=True).filter(
            Q(last_active_date__isnull=True) | Q(last_active_date__lt=hoy - timedelta(days=INACTIVO_DIAS))
        )
    return qs


def _fila(u):
    return {
        "id": u.id,
        "nombre": nombre_usuario(u),
        "email": u.email,
        "telefono": u.telefono or "",
        "escuela": {"id": u.escuela_id, "nombre": u.escuela.nombre} if u.escuela_id else None,
        "activo": u.is_active,
        "con_acceso": u.con_acceso,
        "vence": u.vence.isoformat() if u.vence else None,
        "gastado": int(u.gastado or 0),
        "lecciones": u.lecciones or 0,
        "ultimo_dia_activo": u.last_active_date.isoformat() if u.last_active_date else None,
        "alta": u.date_joined.isoformat() if u.date_joined else None,
    }


class AdminEstudiantesView(APIView):
    """GET accounts/admin/estudiantes/ — lista de estudiantes con su acceso y actividad.

    Filtros: `q` (nombre/email), `estado` (con_acceso | sin_acceso | por_vencer |
    inactivos), `canal` (b2c = compró un curso | escuela | sin_escuela), `escuela`.
    `orden`: nombre | -alta | vence | -gastado | -lecciones | -actividad (por defecto).
    La respuesta trae `cuentas` por estado (con los demás filtros aplicados).
    """

    permission_classes = [IsAdmin]

    def get(self, request):
        now = timezone.now()
        p = request.query_params
        qs = _anotados(now)

        q = (p.get("q") or "").strip()
        if q:
            filtro = Q(email__icontains=q) | Q(nombre__icontains=q) | Q(apellido__icontains=q)
            if q.isdigit():
                filtro |= Q(id=int(q))
            qs = qs.filter(filtro)
        canal = p.get("canal") or ""
        if canal == "b2c":
            qs = qs.filter(compra_b2c=True)
        elif canal == "escuela":
            qs = qs.filter(escuela__isnull=False)
        elif canal == "sin_escuela":
            qs = qs.filter(escuela__isnull=True)
        if (p.get("escuela") or "").isdigit():
            qs = qs.filter(escuela_id=int(p["escuela"]))

        cuentas = {"todos": qs.count(), **{e: _filtro_estado(qs, e, now).count() for e in ESTADOS}}

        estado = p.get("estado") or ""
        qs = _filtro_estado(qs, estado, now).order_by(*ORDENES.get(p.get("orden") or "-actividad", ORDENES["-actividad"]), "id")

        if _es_csv(request):
            def filas():
                for u in qs.iterator():
                    f = _fila(u)
                    yield [
                        f["id"], f["nombre"], f["email"], f["telefono"], (f["escuela"] or {}).get("nombre", ""),
                        f["activo"], f["con_acceso"], f["vence"] or "", f["gastado"], f["lecciones"],
                        f["ultimo_dia_activo"] or "", f["alta"] or "",
                    ]
            return _csv("estudiantes", COLUMNAS_CSV, filas())

        paginador = _Paginacion()
        pagina = paginador.paginate_queryset(qs, request, view=self)
        resp = paginador.get_paginated_response([_fila(u) for u in pagina])
        resp.data["cuentas"] = cuentas
        return resp


class AdminEstudianteFichaView(APIView):
    """GET accounts/admin/estudiantes/<id>/ficha/ — ficha 360 de un estudiante."""

    permission_classes = [IsAdmin]
    LIMITE = 10

    def get(self, request, user_id):
        now = timezone.now()
        u = get_object_or_404(Usuario.objects.select_related("escuela"), pk=user_id, is_estudiante=True)

        inscripciones = list(
            EstudianteCurso.objects.filter(estudiante_id=u)
            .select_related("curso_id", "access_key_id", "access_key_id__escuela")
        )

        def vigente(ec):
            k = ec.access_key_id
            return bool(k) and k.status == "active" and (k.valid_until is None or k.valid_until >= now)

        inscripciones.sort(key=lambda ec: (
            not vigente(ec),
            -(ec.access_key_id.valid_until.timestamp() if ec.access_key_id and ec.access_key_id.valid_until else 0),
        ))
        accesos = [
            {
                "access_key_id": str(ec.access_key_id.pk) if ec.access_key_id else None,
                "curso": {"id": ec.curso_id.id, "nombre": ec.curso_id.nombre, "slug": ec.curso_id.slug},
                "origen": ec.access_key_id.origen if ec.access_key_id else None,
                "estado": ec.access_key_id.status if ec.access_key_id else None,
                "desde": ec.access_key_id.valid_from.isoformat() if ec.access_key_id and ec.access_key_id.valid_from else None,
                "hasta": ec.access_key_id.valid_until.isoformat() if ec.access_key_id and ec.access_key_id.valid_until else None,
                "vigente": vigente(ec),
                "escuela": ec.access_key_id.escuela.nombre if ec.access_key_id and ec.access_key_id.escuela_id else None,
            }
            for ec in inscripciones[:30]
        ]

        # Avance por curso inscrito: lecciones completadas / total del curso.
        cursos = {ec.curso_id.id: ec.curso_id for ec in inscripciones}
        hechas = dict(
            EstudianteLeccion.objects.filter(estudiante=u, curso_id__in=cursos.keys())
            .values("curso").annotate(n=Count("id")).values_list("curso", "n")
        )
        totales = dict(
            Leccion.objects.filter(curso_id__in=cursos.keys())
            .values("curso").annotate(n=Count("id")).values_list("curso", "n")
        )
        avance = [
            {"curso": {"id": c.id, "nombre": c.nombre}, "completadas": hechas.get(cid, 0), "total": totales.get(cid, 0)}
            for cid, c in cursos.items()
        ]

        compras = (
            Venta.objects.filter(usuario=u, payment_status__in=ESTADOS_PAGADOS)
            .select_related("producto", "curso", "escuela", "usuario", "plan_suscripcion")
            .order_by("-fecha_venta", "-id")[: self.LIMITE]
        )
        pruebas = Prueba.objects.filter(estudiante=u).exclude(tipo="quiz").select_related("curso").order_by("-fecha", "-id")
        tipos = dict(Prueba.TIPO_CHOICES)
        cupo = (
            CupoSuscripcion.objects.filter(estudiante=u, liberado_en__isnull=True)
            .select_related("suscripcion__escuela", "suscripcion__plan").first()
        )

        return Response({
            "usuario": {
                "id": u.id,
                "nombre": nombre_usuario(u),
                "email": u.email,
                "telefono": u.telefono or "",
                "activo": u.is_active,
                "escuela": {"id": u.escuela_id, "nombre": u.escuela.nombre} if u.escuela_id else None,
                "alta": u.date_joined.isoformat() if u.date_joined else None,
                "ultimo_dia_activo": u.last_active_date.isoformat() if u.last_active_date else None,
                "racha": {"actual": u.streak_current, "mejor": u.streak_longest},
                "dos_pasos": u.is_2fa_enabled,
            },
            "cupo": {
                "escuela": cupo.suscripcion.escuela.nombre, "plan": cupo.suscripcion.plan.nombre,
                "desde": cupo.asignado_en.isoformat(),
            } if cupo else None,
            "accesos": accesos,
            "avance": avance,
            "compras": [fila_venta(v) for v in compras],
            "pruebas": {
                "total": pruebas.count(),
                "aprobadas": pruebas.filter(aprobado=True).count(),
                "ultimas": [
                    {
                        "id": pr.id,
                        "tipo": tipos.get(pr.tipo, pr.tipo),
                        "final": pr.es_examen_final,
                        "curso": pr.curso.nombre if pr.curso_id else None,
                        "fecha": pr.fecha.isoformat() if pr.fecha else None,
                        "puntaje": float(pr.score or 0),
                        "aprobado": pr.aprobado,
                        "completada": pr.completada_en is not None,
                    }
                    for pr in pruebas[: self.LIMITE]
                ],
            },
            "certificados": [
                {
                    "id": c.id, "codigo": str(c.codigo), "curso": c.curso.nombre if c.curso_id else None,
                    "fecha": c.fecha_emision.isoformat() if c.fecha_emision else None,
                }
                for c in Certificado.objects.filter(estudiante=u).select_related("curso").order_by("-fecha_emision")
            ],
        })

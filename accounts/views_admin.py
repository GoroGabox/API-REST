"""Vistas de solo lectura para el panel de admin (Resumen, Bandeja, Estado del sistema, Calidad).

Todas exigen admin (``IsAdmin``). Ninguna expone valores de credenciales: el
estado de cada servicio se informa como booleano ("configurado sí/no").
"""
import os
from datetime import timedelta

from django.conf import settings
from django.db import connection
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Certificado, EjecucionTarea, Prueba, RegistroActividad, Usuario
from accounts.permissions import IsAdmin
from sales.constants import ESTADOS_PAGADOS
from sales.models import GRACIA_DIAS, RETENCION_DIAS, EstudianteCurso, IntentoPago, SolicitudAcceso, Suscripcion, Venta
from sales.suscripciones import ESTADO_TRANSFERENCIA_PENDIENTE
from schools.models import (
    PREGUNTAS_SESION_TEMATICA, Categoria, Curso, Ejercicio, Escuela, Leccion, LeccionRecurso,
)

PLACEHOLDER_URL = "http://placeholder.url"
SALDO_BAJO = 5  # llaves


def _dias(request, default=30):
    try:
        d = int(request.query_params.get("dias", default))
    except (TypeError, ValueError):
        d = default
    return max(1, min(d, 365))


class AdminResumenView(APIView):
    """GET accounts/admin/resumen/?dias=30 — KPIs del negocio para el inicio del admin."""

    permission_classes = [IsAdmin]

    def get(self, request):
        dias = _dias(request)
        now = timezone.now()
        desde = now - timedelta(days=dias)

        pagadas = Venta.objects.filter(payment_status__in=ESTADOS_PAGADOS)
        periodo = pagadas.filter(fecha_venta__gte=desde)
        agg = periodo.aggregate(total=Sum("monto_pagado"), n=Count("id"))
        ingresos = int(agg["total"] or 0)
        ventas = agg["n"] or 0

        por_dia = {
            r["d"]: r
            for r in periodo.annotate(d=TruncDate("fecha_venta"))
            .values("d")
            .annotate(monto=Sum("monto_pagado"), ventas=Count("id"))
        }
        serie = []
        for i in range(dias - 1, -1, -1):
            dia = (now - timedelta(days=i)).date()
            r = por_dia.get(dia)
            serie.append({
                "fecha": dia.isoformat(),
                "monto": int(r["monto"] or 0) if r else 0,
                "ventas": r["ventas"] if r else 0,
            })

        vigentes = (
            EstudianteCurso.objects.filter(access_key_id__status="active")
            .filter(Q(access_key_id__valid_until__isnull=True) | Q(access_key_id__valid_until__gte=now))
        )
        finales = Prueba.objects.examenes_finales().filter(fecha__gte=desde.date(), completada_en__isnull=False)

        ultimas = []
        for v in pagadas.select_related("producto", "curso", "usuario", "escuela").order_by("-fecha_venta")[:10]:
            ultimas.append({
                "id": v.id,
                "fecha": v.fecha_venta.isoformat() if v.fecha_venta else None,
                "monto": int(v.monto_pagado or 0),
                "item": (v.producto.nombre if v.producto else (v.curso.nombre if v.curso else "—")),
                "comprador": (f"{v.usuario.nombre} {v.usuario.apellido}".strip() if v.usuario else ""),
                "escuela": v.escuela.nombre if v.escuela else None,
            })

        return Response({
            "dias": dias,
            "ingresos": ingresos,
            "ventas": ventas,
            "ticket_promedio": round(ingresos / ventas) if ventas else 0,
            "serie": serie,
            "usuarios_nuevos": {
                "d7": Usuario.objects.filter(date_joined__gte=now - timedelta(days=7)).count(),
                "d30": Usuario.objects.filter(date_joined__gte=now - timedelta(days=30)).count(),
            },
            "estudiantes_con_acceso": vigentes.values("estudiante_id").distinct().count(),
            # Activa = tiene llaves o una suscripción vigente.
            "escuelas_activas": Escuela.objects.filter(Q(basic_key__gt=0) | Q(basic_access=True)).count(),
            "llaves_en_circulacion": int(Escuela.objects.aggregate(s=Sum("basic_key"))["s"] or 0),
            "solicitudes_pendientes": SolicitudAcceso.objects.filter(estado="pendiente").count(),
            "examenes_finales": {
                "rendidos": finales.count(),
                "aprobados": finales.filter(aprobado=True).count(),
            },
            "certificados": Certificado.objects.filter(fecha_emision__gte=desde.date()).count(),
            "ultimas_ventas": ultimas,
            "escuelas_saldo_bajo": list(
                Escuela.objects.filter(basic_key__lte=SALDO_BAJO)
                .order_by("basic_key", "nombre")
                .values("id", "nombre", "basic_key")[:10]
            ),
        })


TAREAS_PROGRAMADAS = {"tareas_suscripciones": 26}  # nombre → horas máximas entre corridas


def _estado_tareas():
    """Última corrida de cada tarea programada y si está al día.

    `atrasada` = no corrió (bien) en las últimas N horas: el cron de Railway
    puede no estar configurado o estar fallando.
    """
    now = timezone.now()
    salida = []
    for nombre, horas in TAREAS_PROGRAMADAS.items():
        ultima = EjecucionTarea.objects.filter(nombre=nombre).first()
        ultima_ok = EjecucionTarea.objects.filter(nombre=nombre, ok=True).first()
        salida.append({
            "nombre": nombre,
            "cada_horas": horas,
            "ultima": {
                "inicio": ultima.inicio.isoformat(),
                "fin": ultima.fin.isoformat() if ultima.fin else None,
                "ok": ultima.ok,
                "resumen": ultima.resumen,
                # Solo la última línea: el detalle completo queda en el admin de Django.
                "error": (ultima.error.strip().splitlines() or [""])[-1][:300] if ultima.error else "",
            } if ultima else None,
            "atrasada": not ultima_ok or ultima_ok.inicio < now - timedelta(hours=horas),
        })
    return salida


class AdminEstadoView(APIView):
    """GET accounts/admin/estado/ — configuración de servicios, solo booleanos y nombres."""

    permission_classes = [IsAdmin]

    def get(self, request):
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            db_ok = True
        except Exception:
            db_ok = False

        commit = os.environ.get("RAILWAY_GIT_COMMIT_SHA") or os.environ.get("GIT_COMMIT") or ""
        storage = str(getattr(settings, "MEDIA_STORAGE", "local") or "local").lower()
        publico = os.environ.get("MEDIA_S3_PUBLIC_BASE_URL") or os.environ.get("AUDIO_S3_PUBLIC_BASE_URL") or None
        backend = str(getattr(settings, "EMAIL_BACKEND", "") or "")

        return Response({
            "api": {
                "db_ok": db_ok,
                "version": commit[:7] if commit else "local",
                "entorno": os.environ.get("DJANGO_ENV") or ("development" if settings.DEBUG else "production"),
            },
            "pagos": {"transbank": (os.environ.get("TBK_ENVIRONMENT") or "TEST").upper()},
            "medios": {"storage": storage, "bucket_publico": publico if storage == "s3" else None},
            "email": {
                "backend": backend.rsplit(".", 1)[-1] if backend else "",
                "resend_configurado": bool(os.environ.get("RESEND_API_KEY") or getattr(settings, "RESEND_API_KEY", "")),
            },
            "ia": {
                "anthropic_configurado": bool(os.environ.get("ANTHROPIC_API_KEY")),
                "modelo": os.environ.get("COURSE_LLM_MODEL") or getattr(settings, "COURSE_LLM_MODEL", "") or "",
            },
            "tareas": _estado_tareas(),
        })


def _consultas_calidad():
    """Pendientes de contenido: (sin_precio, sin_lecciones, sin_medios, categorias, ejercicios).

    `sin_medios` es una lista (se filtra en Python); el resto, querysets.
    Compartido por Calidad (listas) y Bandeja (solo conteos).
    """
    sin_precio = (
        Curso.objects.annotate(n=Count("planes", filter=Q(planes__activo=True, planes__precio__gt=0)))
        .filter(n=0).order_by("nombre")
    )
    sin_lecciones = Curso.objects.annotate(n=Count("leccion")).filter(n=0).order_by("nombre")

    con_medios = set(
        LeccionRecurso.objects.filter(Q(tipo="imagen") | Q(rol="narracion")).values_list("leccion_id", flat=True)
    )
    lecciones_texto = (
        Leccion.objects.filter(tipo="texto").select_related("curso").order_by("curso_id", "posicion", "id")
    )
    sin_medios = [
        l for l in lecciones_texto
        if l.id not in con_medios and (not l.url_audio or l.url_audio == PLACEHOLDER_URL)
    ]

    categorias = (
        Categoria.objects.annotate(n=Count("ejercicio")).filter(n__lt=PREGUNTAS_SESION_TEMATICA).order_by("n", "nombre")
    )
    ejercicios = (
        Ejercicio.objects.filter(categoria__nombre__icontains="señal")
        .filter(Q(imagen__isnull=True) | Q(imagen="") | Q(imagen=PLACEHOLDER_URL))
        .select_related("categoria").order_by("id")
    )
    return sin_precio, sin_lecciones, sin_medios, categorias, ejercicios


def _conteos_calidad(consultas=None):
    sin_precio, sin_lecciones, sin_medios, categorias, ejercicios = consultas or _consultas_calidad()
    return {
        "cursos_sin_precio": sin_precio.count(),
        "cursos_sin_lecciones": sin_lecciones.count(),
        "lecciones_sin_medios": len(sin_medios),
        "categorias_sin_tematica": categorias.count(),
        "ejercicios_sin_imagen": ejercicios.count(),
    }


class AdminCalidadView(APIView):
    """GET accounts/admin/calidad/ — pendientes de contenido para corregir."""

    permission_classes = [IsAdmin]
    LIMITE = 100

    def get(self, request):
        consultas = _consultas_calidad()
        sin_precio, sin_lecciones, sin_medios, categorias, ejercicios = consultas
        L = self.LIMITE
        return Response({
            "conteos": _conteos_calidad(consultas),
            "cursos_sin_precio": list(sin_precio.values("id", "nombre", "slug")[:L]),
            "cursos_sin_lecciones": list(sin_lecciones.values("id", "nombre", "slug")[:L]),
            "lecciones_sin_medios": [
                {"id": l.id, "nombre": l.nombre, "curso": l.curso.nombre if l.curso else None, "curso_id": l.curso_id}
                for l in sin_medios[:L]
            ],
            "categorias_sin_tematica": [
                {"id": c.id, "nombre": c.nombre, "preguntas": c.n} for c in categorias[:L]
            ],
            "ejercicios_sin_imagen": [
                {"id": e.id, "pregunta": (e.pregunta or "")[:140], "categoria": e.categoria.nombre if e.categoria else None}
                for e in ejercicios[:L]
            ],
        })


def _persona(u):
    if not u:
        return None
    return {"id": u.id, "nombre": f"{u.nombre} {u.apellido}".strip(), "email": u.email, "telefono": u.telefono or ""}


def _escuela(e):
    return {"id": e.id, "nombre": e.nombre} if e else None


def _item_intento(i):
    if i.plan_suscripcion_id:
        return f"Suscripción {i.plan_suscripcion.nombre}"
    if i.producto_id:
        return i.producto.nombre
    if i.curso_id:
        return i.curso.nombre
    return i.item_type or "—"


class AdminBandejaView(APIView):
    """GET accounts/admin/bandeja/ — pendientes que piden acción del admin.

    Cada grupo trae `total` y hasta `LIMITE` casos con lo necesario para
    resolverlos desde el inicio del panel. `total` (raíz) suma solo lo que
    espera una decisión del admin: transferencias, solicitudes y suscripciones
    en gracia o suspendidas. Pagos rechazados, saldo bajo y contenido son avisos.
    """

    permission_classes = [IsAdmin]
    LIMITE = 5
    RECHAZOS_HORAS = 24
    SALDO_COMPRA_DIAS = 180  # "compra llaves" = compró un paquete en este plazo

    def get(self, request):
        now = timezone.now()
        L = self.LIMITE

        # Transferencias por confirmar (suscripciones pagadas por transferencia), más antiguas primero.
        transf = (
            Venta.objects.filter(pay_system="TRANSFERENCIA", payment_status=ESTADO_TRANSFERENCIA_PENDIENTE)
            .select_related("escuela", "plan_suscripcion", "usuario").order_by("fecha_venta", "id")
        )
        # Solicitudes de acceso pendientes (de todas las escuelas), más antiguas primero.
        solicitudes = (
            SolicitudAcceso.objects.filter(estado="pendiente")
            .select_related("estudiante", "escuela", "curso").order_by("created_at", "id")
        )
        # Pagos rechazados en las últimas 24 h.
        rechazos = (
            IntentoPago.objects.filter(estado="rechazado", creado_en__gte=now - timedelta(hours=self.RECHAZOS_HORAS))
            .select_related("usuario", "escuela", "producto", "curso", "plan_suscripcion").order_by("-creado_en")
        )
        # Suscripciones vencidas aún recuperables: en gracia o suspendidas (fin pasó hace ≤ 37 días).
        suscripciones = (
            Suscripcion.objects.filter(fin__lt=now, fin__gte=now - timedelta(days=GRACIA_DIAS + RETENCION_DIAS))
            .select_related("escuela", "plan").order_by("fin")
        )
        # Saldo bajo: escuelas que compran llaves, con ≤ SALDO_BAJO y sin suscripción con acceso.
        compran = Venta.objects.filter(
            payment_status__in=ESTADOS_PAGADOS, producto__isnull=False, escuela__isnull=False,
            fecha_venta__gte=now - timedelta(days=self.SALDO_COMPRA_DIAS),
        ).values("escuela_id")
        saldo_bajo = (
            Escuela.objects.filter(id__in=compran, basic_key__lte=SALDO_BAJO)
            .exclude(suscripcion__fin__gte=now - timedelta(days=GRACIA_DIAS))
            .order_by("basic_key", "nombre")
        )

        calidad = _conteos_calidad()
        n_transf, n_sol, n_sus = transf.count(), solicitudes.count(), suscripciones.count()

        return Response({
            "total": n_transf + n_sol + n_sus,
            "transferencias": {
                "total": n_transf,
                "casos": [
                    {
                        "id": v.id,
                        "referencia": v.buy_order,
                        "escuela": _escuela(v.escuela),
                        "plan": v.plan_suscripcion.nombre if v.plan_suscripcion else None,
                        "periodo_meses": v.periodo_meses,
                        "monto": int(v.monto_pagado or 0),
                        "fecha": v.fecha_venta,
                        "solicitante": _persona(v.usuario),
                    }
                    for v in transf[:L]
                ],
            },
            "solicitudes": {
                "total": n_sol,
                "casos": [
                    {
                        "id": s.id,
                        "estudiante": _persona(s.estudiante),
                        "escuela": {**_escuela(s.escuela), "llaves": s.escuela.basic_key},
                        "curso": {"id": s.curso.id, "nombre": s.curso.nombre},
                        "mensaje": s.mensaje,
                        "fecha": s.created_at,
                    }
                    for s in solicitudes[:L]
                ],
            },
            "suscripciones": {
                "total": n_sus,
                "casos": [
                    {
                        "escuela": _escuela(s.escuela),
                        "plan": s.plan.nombre,
                        "estado": s.estado(now),
                        "fin": s.fin,
                        "no_renovara": s.no_renovara,
                    }
                    for s in suscripciones[:L]
                ],
            },
            "pagos_rechazados": {
                "total": rechazos.count(),
                "horas": self.RECHAZOS_HORAS,
                "casos": [
                    {
                        "id": i.id,
                        "fecha": i.creado_en,
                        "monto": int(i.monto or 0),
                        "item": _item_intento(i),
                        "comprador": _persona(i.usuario),
                        "escuela": _escuela(i.escuela),
                        "codigo_respuesta": i.codigo_respuesta,
                    }
                    for i in rechazos[:L]
                ],
            },
            "saldo_bajo": {
                "total": saldo_bajo.count(),
                "casos": list(saldo_bajo.values("id", "nombre", "basic_key")[:L]),
            },
            "contenido": {"total": sum(calidad.values()), "conteos": calidad},
        })


class AdminActividadView(APIView):
    """GET accounts/admin/actividad/ — quién cambió qué (admin y directores).

    Filtros: período (`dias` o `desde`/`hasta`, por defecto 30 días), `rol`
    (admin | director), `usuario` (id), `escuela` (directores de esa escuela),
    `q` (texto en la descripción, la ruta o el email). Paginado.
    """

    permission_classes = [IsAdmin]

    def get(self, request):
        from rest_framework import status as http
        from sales.views_admin import _Paginacion, rango

        try:
            desde, hasta = rango(request)
        except ValueError as e:
            return Response({"detail": str(e)}, status=http.HTTP_400_BAD_REQUEST)
        p = request.query_params
        qs = RegistroActividad.objects.filter(fecha__gte=desde, fecha__lt=hasta).select_related("usuario", "usuario__escuela")
        if p.get("rol") in ("admin", "director"):
            qs = qs.filter(rol=p["rol"])
        if (p.get("usuario") or "").isdigit():
            qs = qs.filter(usuario_id=int(p["usuario"]))
        if (p.get("escuela") or "").isdigit():
            qs = qs.filter(usuario__escuela_id=int(p["escuela"]))
        q = (p.get("q") or "").strip()
        if q:
            qs = qs.filter(Q(descripcion__icontains=q) | Q(ruta__icontains=q) | Q(usuario__email__icontains=q))

        paginador = _Paginacion()
        pagina = paginador.paginate_queryset(qs, request, view=self)
        return paginador.get_paginated_response([
            {
                "id": r.id,
                "fecha": r.fecha.isoformat(),
                "usuario": {
                    "id": r.usuario_id,
                    "nombre": f"{r.usuario.nombre} {r.usuario.apellido}".strip(),
                    "email": r.usuario.email,
                    "escuela": {"id": r.usuario.escuela_id, "nombre": r.usuario.escuela.nombre} if r.usuario.escuela_id else None,
                } if r.usuario_id else None,
                "rol": r.rol,
                "descripcion": r.descripcion,
                "metodo": r.metodo,
                "ruta": r.ruta,
                "objeto_id": r.objeto_id,
                "datos": r.datos,
            }
            for r in pagina
        ])


class AdminBuscarView(APIView):
    """GET accounts/admin/buscar/?q= — búsqueda global del panel (Ctrl+K).

    Pocos resultados por grupo (usuarios, escuelas, ventas, cursos, preguntas),
    con lo justo para mostrarlos y abrir su ficha. Un número busca también por id.
    """

    permission_classes = [IsAdmin]
    LIMITE = 5

    def get(self, request):
        from sales.comercial import item_de, nombre_usuario

        q = (request.query_params.get("q") or "").strip()
        if len(q) < 2 and not q.isdigit():
            return Response({"q": q, "usuarios": [], "escuelas": [], "ventas": [], "cursos": [], "preguntas": []})
        L = self.LIMITE
        num = int(q) if q.isdigit() else None
        por_id = lambda campo="id": Q(**{campo: num}) if num is not None else Q(pk__in=[])  # noqa: E731

        usuarios = (
            Usuario.objects.filter(
                Q(email__icontains=q) | Q(nombre__icontains=q) | Q(apellido__icontains=q) | por_id()
            ).select_related("escuela").order_by("-is_staff", "-is_director", "nombre")[: L + 1]
        )
        escuelas = Escuela.objects.filter(
            Q(nombre__icontains=q) | Q(email__icontains=q) | Q(codigo__iexact=q) | Q(telefono__icontains=q) | por_id()
        ).order_by("nombre")[:L]
        ventas = (
            Venta.objects.filter(
                Q(buy_order__icontains=q) | Q(folio_factura__icontains=q) | Q(usuario__email__iexact=q) | por_id()
            ).select_related("producto", "curso", "usuario", "escuela", "plan_suscripcion").order_by("-fecha_venta")[:L]
        )
        cursos = Curso.objects.filter(
            Q(nombre__icontains=q) | Q(codigo__icontains=q) | Q(slug__icontains=q) | por_id()
        ).order_by("nombre")[:L]
        preguntas = Ejercicio.objects.filter(Q(pregunta__icontains=q) | por_id()).select_related("categoria").order_by("id")[:L]

        def rol(u):
            return "admin" if (u.is_staff or u.is_superuser) else "director" if u.is_director else "estudiante" if u.is_estudiante else "usuario"

        return Response({
            "q": q,
            "usuarios": [
                {
                    "id": u.id, "nombre": nombre_usuario(u), "email": u.email, "rol": rol(u),
                    "escuela": {"id": u.escuela_id, "nombre": u.escuela.nombre} if u.escuela_id else None,
                }
                for u in usuarios[: L + 1]
            ],
            "escuelas": [{"id": e.id, "nombre": e.nombre, "email": e.email, "llaves": e.basic_key} for e in escuelas],
            "ventas": [
                {
                    "id": v.id, "item": item_de(v), "monto": int(v.monto_pagado or 0),
                    "fecha": v.fecha_venta.isoformat() if v.fecha_venta else None,
                    "comprador": nombre_usuario(v.usuario) if v.usuario_id else (v.escuela.nombre if v.escuela_id else None),
                    "estado": v.payment_status, "buy_order": v.buy_order,
                }
                for v in ventas
            ],
            "cursos": [{"id": c.id, "nombre": c.nombre, "codigo": c.codigo} for c in cursos],
            "preguntas": [
                {"id": e.id, "pregunta": (e.pregunta or "")[:140], "categoria": e.categoria.nombre if e.categoria_id else None}
                for e in preguntas
            ],
        })

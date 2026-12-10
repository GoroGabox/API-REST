"""Aprendizaje en el panel de admin (solo `IsAdmin`).

- GET accounts/admin/aprendizaje/               KPIs, actividad por día, Prueba Final por
  curso, preguntas con más errores y temas con menos aciertos, en un período
  (`?dias=` o `?desde&hasta`, como la sección Comercial).
- GET accounts/admin/aprendizaje/intentos/      pruebas terminadas, paginadas y filtrables.
- GET accounts/admin/aprendizaje/certificados/  certificados emitidos (todos), paginados.
- GET accounts/admin/aprendizaje/preguntas/     respuestas y % de error de cada pregunta (histórico).

Solo lectura. Revocar un certificado usa `DELETE accounts/certificados/<id>/`.
"""
import uuid
from collections import defaultdict
from datetime import timedelta

from django.db.models import Avg, Count, Q
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import Certificado, EstudianteLeccion, Prueba, PruebaEjercicio, q_examen_final
from accounts.permissions import IsAdmin
from sales.comercial import nombre_usuario
from sales.views_admin import _Paginacion, rango

MIN_RESPUESTAS = 10  # una pregunta o tema necesita al menos estas respuestas para rankear
TOP_PREGUNTAS = 20
TOP_TEMAS = 10


def _periodo(request):
    try:
        return rango(request), None
    except ValueError as e:
        return None, Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)


def _persona(u):
    return {"id": u.id, "nombre": nombre_usuario(u), "email": u.email} if u else None


def resumen_aprendizaje(desde, hasta, estudiantes=None):
    """KPIs, actividad diaria, Prueba Final por curso, preguntas y temas del período.

    `estudiantes`: QuerySet de `Usuario` para acotar (una escuela o una sede);
    None = todos (admin). Lo usan el panel admin y el del director.
    """
    pruebas = Prueba.objects.filter(completada_en__gte=desde, completada_en__lt=hasta)
    lecciones = EstudianteLeccion.objects.annotate(cuando=Coalesce("completada_en", "updated_at")).filter(
        cuando__gte=desde, cuando__lt=hasta,
    )
    respuestas = PruebaEjercicio.objects.filter(
        correcta__isnull=False, prueba__completada_en__gte=desde, prueba__completada_en__lt=hasta,
    )
    certificados = Certificado.objects.filter(
        fecha_emision__gte=timezone.localtime(desde).date(),
        fecha_emision__lte=timezone.localtime(hasta - timedelta(microseconds=1)).date(),
    )
    if estudiantes is not None:
        ids = estudiantes.values("pk")
        pruebas = pruebas.filter(estudiante__in=ids)
        lecciones = lecciones.filter(estudiante__in=ids)
        respuestas = respuestas.filter(prueba__estudiante__in=ids)
        certificados = certificados.filter(estudiante__in=ids)
    return _resumen(desde, hasta, pruebas, lecciones, respuestas, certificados)


class AdminAprendizajeView(APIView):
    """GET accounts/admin/aprendizaje/ — cómo aprenden los estudiantes en el período."""

    permission_classes = [IsAdmin]

    def get(self, request):
        periodo, error = _periodo(request)
        if error:
            return error
        return Response(resumen_aprendizaje(*periodo))


def _resumen(desde, hasta, pruebas, lecciones, respuestas, certificados):
    finales = pruebas.filter(q_examen_final())
    practicas = pruebas.exclude(q_examen_final()).exclude(tipo="quiz")

    # Serie diaria: estudiantes activos (terminaron una lección o una prueba), lecciones y pruebas.
    activos_dia = defaultdict(set)
    lecciones_dia = defaultdict(int)
    pruebas_dia = defaultdict(int)
    for est, dia in lecciones.annotate(d=TruncDate("cuando")).values_list("estudiante_id", "d"):
        activos_dia[dia].add(est)
        lecciones_dia[dia] += 1
    for est, dia in pruebas.annotate(d=TruncDate("completada_en")).values_list("estudiante_id", "d"):
        activos_dia[dia].add(est)
        pruebas_dia[dia] += 1
    serie = []
    dia = timezone.localtime(desde).date()
    fin = timezone.localtime(hasta - timedelta(microseconds=1)).date()
    while dia <= fin:
        serie.append({
            "fecha": dia.isoformat(),
            "activos": len(activos_dia.get(dia, ())),
            "lecciones": lecciones_dia.get(dia, 0),
            "pruebas": pruebas_dia.get(dia, 0),
        })
        dia += timedelta(days=1)
    activos = set().union(*activos_dia.values()) if activos_dia else set()

    f_agg = finales.aggregate(n=Count("id"), ok=Count("id", filter=Q(aprobado=True)), media=Avg("score"))
    por_curso = [
        {
            "curso": {"id": r["curso_id"], "nombre": r["curso__nombre"]},
            "rendidos": r["n"],
            "aprobados": r["ok"],
            "estudiantes": r["est"],
            "pct_aprobacion": round(100 * r["ok"] / r["n"]) if r["n"] else None,
            "puntaje_medio": round(float(r["media"] or 0)),
        }
        for r in finales.values("curso_id", "curso__nombre")
        .annotate(n=Count("id"), ok=Count("id", filter=Q(aprobado=True)),
                  est=Count("estudiante", distinct=True), media=Avg("score"))
        .order_by("-n")
    ]

    preguntas = []
    for r in (
        respuestas.values("ejercicio_id", "ejercicio__pregunta", "ejercicio__categoria__nombre")
        .annotate(n=Count("id"), mal=Count("id", filter=Q(correcta=False)))
        .filter(n__gte=MIN_RESPUESTAS)
    ):
        preguntas.append({
            "id": r["ejercicio_id"],
            "pregunta": (r["ejercicio__pregunta"] or "")[:200],
            "categoria": r["ejercicio__categoria__nombre"],
            "respuestas": r["n"],
            "errores": r["mal"],
            "pct_error": round(100 * r["mal"] / r["n"]),
        })
    preguntas.sort(key=lambda p: (-p["pct_error"], -p["respuestas"]))

    temas = []
    for r in (
        respuestas.filter(ejercicio__categoria__isnull=False)
        .values("ejercicio__categoria_id", "ejercicio__categoria__nombre")
        .annotate(n=Count("id"), bien=Count("id", filter=Q(correcta=True)))
        .filter(n__gte=MIN_RESPUESTAS)
    ):
        temas.append({
            "id": r["ejercicio__categoria_id"],
            "nombre": r["ejercicio__categoria__nombre"],
            "respuestas": r["n"],
            "pct_acierto": round(100 * r["bien"] / r["n"]),
        })
    temas.sort(key=lambda t: (t["pct_acierto"], -t["respuestas"]))

    return {
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "kpis": {
            "estudiantes_activos": len(activos),
            "lecciones": sum(lecciones_dia.values()),
            "practicas": practicas.count(),
            "finales": {
                "rendidos": f_agg["n"],
                "aprobados": f_agg["ok"],
                "pct_aprobacion": round(100 * f_agg["ok"] / f_agg["n"]) if f_agg["n"] else None,
                "puntaje_medio": round(float(f_agg["media"] or 0)) if f_agg["n"] else None,
            },
            "certificados": certificados.count(),
        },
        "serie": serie,
        "finales_por_curso": por_curso,
        "preguntas_dificiles": preguntas[:TOP_PREGUNTAS],
        "temas": temas[:TOP_TEMAS],
        "min_respuestas": MIN_RESPUESTAS,
    }


class AdminIntentosView(APIView):
    """GET accounts/admin/aprendizaje/intentos/ — pruebas terminadas en el período.

    Filtros: `ambito` = final | practica, `aprobado` = 1 | 0, `curso`, `q` (estudiante).
    """

    permission_classes = [IsAdmin]

    def get(self, request):
        periodo, error = _periodo(request)
        if error:
            return error
        desde, hasta = periodo
        p = request.query_params
        qs = (
            Prueba.objects.filter(completada_en__gte=desde, completada_en__lt=hasta)
            .exclude(tipo="quiz").select_related("estudiante", "curso", "categoria")
        )
        if p.get("ambito") == "final":
            qs = qs.filter(q_examen_final())
        elif p.get("ambito") == "practica":
            qs = qs.exclude(q_examen_final())
        if p.get("aprobado") in ("1", "0"):
            qs = qs.filter(aprobado=p["aprobado"] == "1")
        if (p.get("curso") or "").isdigit():
            qs = qs.filter(curso_id=int(p["curso"]))
        q = (p.get("q") or "").strip()
        if q:
            qs = qs.filter(
                Q(estudiante__email__icontains=q) | Q(estudiante__nombre__icontains=q) | Q(estudiante__apellido__icontains=q)
            )
        tipos = dict(Prueba.TIPO_CHOICES)
        paginador = _Paginacion()
        pagina = paginador.paginate_queryset(qs.order_by("-completada_en", "-id"), request, view=self)
        return paginador.get_paginated_response([
            {
                "id": pr.id,
                "estudiante": _persona(pr.estudiante),
                "tipo": tipos.get(pr.tipo, pr.tipo),
                "final": pr.es_examen_final,
                "curso": pr.curso.nombre if pr.curso_id else None,
                "tema": pr.categoria.nombre if pr.categoria_id else None,
                "fecha": pr.completada_en.isoformat(),
                "puntaje": float(pr.score or 0),
                "correctas": pr.total_correctas,
                "aprobado": pr.aprobado,
            }
            for pr in pagina
        ])


class AdminCertificadosView(APIView):
    """GET accounts/admin/aprendizaje/certificados/ — certificados emitidos (`q`, `curso`)."""

    permission_classes = [IsAdmin]

    def get(self, request):
        p = request.query_params
        qs = Certificado.objects.select_related("estudiante", "curso").order_by("-fecha_emision", "-id")
        if (p.get("curso") or "").isdigit():
            qs = qs.filter(curso_id=int(p["curso"]))
        q = (p.get("q") or "").strip()
        if q:
            filtro = (
                Q(estudiante__email__icontains=q) | Q(estudiante__nombre__icontains=q)
                | Q(estudiante__apellido__icontains=q) | Q(curso__nombre__icontains=q)
            )
            # Un código completo (UUID) busca ese certificado.
            try:
                filtro |= Q(codigo=uuid.UUID(q))
            except ValueError:
                pass
            qs = qs.filter(filtro)
        paginador = _Paginacion()
        pagina = paginador.paginate_queryset(qs, request, view=self)
        return paginador.get_paginated_response([
            {
                "id": c.id,
                "codigo": str(c.codigo),
                "estudiante": _persona(c.estudiante),
                "curso": c.curso.nombre if c.curso_id else None,
                "fecha": c.fecha_emision.isoformat() if c.fecha_emision else None,
            }
            for c in pagina
        ])


class AdminPreguntasStatsView(APIView):
    """GET accounts/admin/aprendizaje/preguntas/ — cuánto se falla cada pregunta (todas las pruebas).

    Solo preguntas con al menos una respuesta. `pct_error` viene `null` si la
    pregunta tiene menos de MIN_RESPUESTAS (muestra chica: no es confiable).
    """

    permission_classes = [IsAdmin]

    def get(self, request):
        filas = (
            PruebaEjercicio.objects.filter(correcta__isnull=False)
            .values("ejercicio_id")
            .annotate(n=Count("id"), mal=Count("id", filter=Q(correcta=False)))
        )
        return Response({
            "min_respuestas": MIN_RESPUESTAS,
            "preguntas": [
                {
                    "id": r["ejercicio_id"],
                    "respuestas": r["n"],
                    "errores": r["mal"],
                    "pct_error": round(100 * r["mal"] / r["n"]) if r["n"] >= MIN_RESPUESTAS else None,
                }
                for r in filas
            ],
        })

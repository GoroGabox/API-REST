"""Panel del estudiante: "Hoy" (qué hacer ahora) y "Mi avance" (cómo voy).

Todo es del propio usuario autenticado. Reutiliza la estructura del curso tal
como la ve el alumno (`schools.plan_estudio.estructura`, plan de su escuela si
tiene uno activo), la elegibilidad de la Prueba Final
(`services.elegibilidad_examen_final`) y el nivel por tema
(`services.niveles_por_tema`). Sin XP ni porcentajes por tema.
"""
from datetime import timedelta

from django.utils import timezone
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from . import services
from .models import Certificado, EstudianteLeccion, Prueba

DIAS_AVISO_VENCE = 7
DIAS_RECIENTE = 7


def _cursos_del_alumno(user, now):
    """Una entrada por curso inscrito, con su estructura y avance.

    `[{curso, acceso, unidades: [{id, nombre, lecciones: [{id, nombre, hecha}]}],
       hechas, total, siguiente, ultima_actividad, certificado}]`
    (`siguiente` = primera lección no hecha, en orden, con su unidad).
    """
    from sales.models import EstudianteCurso
    from schools.plan_estudio import estructura

    inscripciones = (
        EstudianteCurso.objects.filter(estudiante_id=user, curso_id__isnull=False)
        .select_related("curso_id", "access_key_id")
        .order_by("-id")
    )
    por_curso = {}
    for ec in inscripciones:  # la más reciente primero: es la que manda
        por_curso.setdefault(ec.curso_id_id, ec)
    if not por_curso:
        return []

    hechas = {}
    ultima = {}  # curso → id de la última EstudianteLeccion (orden de actividad)
    for el_id, leccion_id, curso_id in (
        EstudianteLeccion.objects.filter(estudiante=user).values_list("id", "leccion_id", "leccion__curso_id")
    ):
        hechas.setdefault(curso_id, set()).add(leccion_id)
        ultima[curso_id] = max(ultima.get(curso_id, 0), el_id)
    certificados = {
        c.curso_id: c for c in Certificado.objects.filter(estudiante=user, curso_id__in=por_curso.keys())
    }

    cursos = []
    for curso_id, ec in por_curso.items():
        curso = ec.curso_id
        hechas_curso = hechas.get(curso_id, set())
        unidades, siguiente, total, n_hechas = [], None, 0, 0
        for u in estructura(curso_id, user.escuela_id, sueltas=True):
            lecciones = []
            for lp in u.lecciones:
                hecha = lp.leccion.id in hechas_curso
                total += 1
                n_hechas += hecha
                lecciones.append({"id": lp.leccion.id, "nombre": lp.nombre, "hecha": hecha})
                if not hecha and siguiente is None:
                    siguiente = {"id": lp.leccion.id, "nombre": lp.nombre, "unidad": u.nombre}
            unidades.append({"id": u.id, "nombre": u.nombre, "lecciones": lecciones})

        ak = ec.access_key_id
        vence = ak.valid_until if ak else None
        vigente = bool(ak) and ak.status != "revoked" and (vence is None or vence > now)
        cert = certificados.get(curso_id)
        cursos.append({
            "_curso": curso,
            "curso": {"id": curso.id, "slug": curso.slug, "nombre": curso.nombre},
            "acceso": {
                "vigente": vigente,
                "vence": vence,
                "origen": ak.origen if ak else None,
                # Solo una compra propia se renueva pagando; la de la escuela, no.
                "renovable": bool(ak) and ak.origen == "purchase",
            },
            "unidades": unidades,
            "hechas": n_hechas,
            "total": total,
            "siguiente": siguiente,
            "ultima_actividad": ultima.get(curso_id, 0),
            "certificado": {"codigo": str(cert.codigo), "fecha": cert.fecha_emision} if cert else None,
        })
    return cursos


def _final(user, c):
    """Estado de la Prueba Final del curso en palabras + último puntaje."""
    eleg = services.elegibilidad_examen_final(user, c["_curso"])
    ultima = (
        Prueba.objects.examenes_finales()
        .filter(estudiante=user, curso_id=c["curso"]["id"], completada_en__isnull=False)
        .order_by("-completada_en").first()
    )
    if eleg["razon"] == "curso_completado":
        estado = "aprobada"
    elif eleg["razon"] == "plazo_vencido":
        estado = "vencida"
    elif eleg["razon"] == "lecciones_pendientes":
        estado = "bloqueada"
    else:
        estado = "reprobada" if ultima and not ultima.aprobado else "disponible"
    return {
        "estado": estado,
        "ultimo_puntaje": float(ultima.score) if ultima and ultima.score is not None else None,
        "ultimo_intento": ultima.completada_en if ultima else None,
        "total_preguntas": eleg["total_preguntas"],
    }


def _tema_recomendado(user):
    from schools.models import Categoria

    rec = (services.niveles_por_tema(user) or {}).get("recomendada")
    if not rec:
        return None
    cat = Categoria.objects.filter(pk=rec["categoria_id"]).first()
    return {"id": rec["categoria_id"], "nombre": cat.nombre if cat else "", "motivo": rec.get("motivo")}


def _racha(user):
    hoy = timezone.localdate()
    return {
        "actual": user.streak_current,
        "mas_larga": user.streak_longest,
        "estudio_hoy": user.last_active_date == hoy,
    }


class MiHoyView(APIView):
    """GET accounts/me/hoy/ — qué le toca al estudiante ahora.

    - `continuar`: curso con acceso, sin terminar, con la actividad más reciente,
      y su siguiente lección (o null).
    - `hitos` (máx. 3): Prueba Final disponible, lo que falta de la unidad
      actual, tema recomendado para practicar.
    - `avisos`: acceso que vence en ≤7 días, acceso vencido renovable,
      solicitudes resueltas y certificados de los últimos 7 días.
    - `racha`: actual, más larga y si ya estudió hoy.
    - `tiene_cursos`: para que el panel caiga en Cursos si no tiene ninguno.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from sales.models import SolicitudAcceso

        user = request.user
        now = timezone.now()
        cursos = _cursos_del_alumno(user, now)

        activos = [c for c in cursos if c["acceso"]["vigente"] and not c["certificado"]]
        en_curso = [c for c in activos if c["siguiente"]]
        en_curso.sort(key=lambda c: c["ultima_actividad"], reverse=True)
        cont = en_curso[0] if en_curso else None
        continuar = cont and {
            "curso": cont["curso"],
            "leccion": cont["siguiente"],
            "hechas": cont["hechas"],
            "total": cont["total"],
        }

        hitos = []
        for c in activos:
            if c["total"] and c["hechas"] >= c["total"] and _final(user, c)["estado"] in ("disponible", "reprobada"):
                hitos.append({"tipo": "prueba_final", "curso": c["curso"]})
        if cont:
            unidad = cont["siguiente"]["unidad"]
            faltan = next(
                (sum(1 for l in u["lecciones"] if not l["hecha"]) for u in cont["unidades"] if u["nombre"] == unidad), 0
            )
            if faltan:
                hitos.append({"tipo": "unidad", "curso": cont["curso"], "unidad": unidad, "faltan": faltan})
        if cursos:
            tema = _tema_recomendado(user)
            if tema:
                hitos.append({"tipo": "tema", "tema": tema})

        avisos = []
        limite = now + timedelta(days=DIAS_AVISO_VENCE)
        for c in cursos:
            a = c["acceso"]
            if c["certificado"] or a["vence"] is None or a["origen"] == "seat":
                continue
            if a["vigente"] and a["vence"] <= limite:
                avisos.append({"tipo": "por_vencer", "curso": c["curso"], "vence": a["vence"], "renovable": a["renovable"]})
            elif not a["vigente"] and a["renovable"]:
                avisos.append({"tipo": "vencido", "curso": c["curso"], "vence": a["vence"], "renovable": True})
        desde = now - timedelta(days=DIAS_RECIENTE)
        for s in (
            SolicitudAcceso.objects.filter(estudiante=user, estado__in=("aprobada", "rechazada"), resolved_at__gte=desde)
            .select_related("curso")
        ):
            avisos.append({
                "tipo": "solicitud",
                "estado": s.estado,
                "curso": {"id": s.curso_id, "slug": s.curso.slug, "nombre": s.curso.nombre},
                "motivo": s.motivo_rechazo,
                "fecha": s.resolved_at,
            })
        for c in cursos:
            cert = c["certificado"]
            if cert and cert["fecha"] >= desde.date():
                avisos.append({"tipo": "certificado", "curso": c["curso"], "fecha": cert["fecha"]})

        return Response({
            "continuar": continuar,
            "hitos": hitos[:3],
            "avisos": avisos,
            "racha": _racha(user),
            "tiene_cursos": bool(cursos),
        })


class MiAvanceView(APIView):
    """GET accounts/me/avance/ — cómo va el estudiante en cada curso.

    `cursos`: lecciones hechas/total, unidades (hechas/total por unidad, la
    actual), acceso, Prueba Final (estado en palabras + último puntaje) y
    certificado. `temas`: niveles en palabras de `me/temas/` con su nombre
    (nunca %). `racha`.
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from schools.models import Categoria

        user = request.user
        now = timezone.now()
        cursos = []
        for c in _cursos_del_alumno(user, now):
            unidades = [
                {"nombre": u["nombre"], "hechas": sum(l["hecha"] for l in u["lecciones"]), "total": len(u["lecciones"])}
                for u in c["unidades"] if u["lecciones"]
            ]
            cursos.append({
                "curso": c["curso"],
                "acceso": c["acceso"],
                "hechas": c["hechas"],
                "total": c["total"],
                "siguiente": c["siguiente"],
                "unidad_actual": c["siguiente"]["unidad"] if c["siguiente"] else None,
                "unidades": unidades,
                "final": _final(user, c),
                "certificado": c["certificado"],
            })
        cursos.sort(key=lambda x: (x["certificado"] is not None, not x["acceso"]["vigente"], x["curso"]["nombre"]))

        niveles = services.niveles_por_tema(user) or {}
        nombres = dict(Categoria.objects.filter(
            pk__in=[t["categoria_id"] for t in niveles.get("temas", [])]
        ).values_list("id", "nombre"))
        temas = [
            {"id": t["categoria_id"], "nombre": nombres.get(t["categoria_id"], ""), "nivel": t["nivel"]}
            for t in niveles.get("temas", [])
        ]
        rec = niveles.get("recomendada")
        return Response({
            "cursos": cursos,
            "temas": temas,
            "recomendada": rec and {**rec, "nombre": nombres.get(rec["categoria_id"], "")},
            "racha": _racha(user),
        })

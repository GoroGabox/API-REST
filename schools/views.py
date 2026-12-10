import io
import json
import os
import re
import tempfile
from pathlib import Path

from django.shortcuts import get_object_or_404
from rest_framework import viewsets, status, permissions as drf_permissions
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView
from django.conf import settings
from django.db import transaction as db_transaction
from django.db.models import Prefetch, Count, Q
from django.http import StreamingHttpResponse, HttpResponse
import django_filters
from django_filters.rest_framework import DjangoFilterBackend

from accounts.permissions import IsAdmin, ReadOnlyOrAdmin, PublicReadOrAdmin, is_admin, is_director, is_estudiante
from .models import Escuela, Curso, Leccion, LeccionRecurso, Ejercicio, Glosario, Categoria, Unidad, Recurso, PlanCurso
from autotestAPI.auditoria import como_usuario
from .serializers import (
    EscuelaSerializer,
    CursoSerializer,
    PlanCursoSerializer,
    LeccionSerializer,
    LeccionDetalleSerializer,
    EjercicioSerializer,
    EjercicioConRespuestaSerializer,
    GlosarioSerializer,
    CategoriaSerializer,
    UnidadSerializer,
    RecursoSerializer,
)


LECCION_ORDERING = ('curso_id', 'unidad__orden', 'unidad_id', 'posicion', 'id')


# Campos que un director puede modificar en su propia Escuela via PATCH.
# Todo lo demás (basic_key, basic_access) queda reservado a admin y procesos
# internos (pagos).
DIRECTOR_EDITABLE_ESCUELA_FIELDS = {"nombre", "email", "telefono", "direccion"}


# ---------------------------------------------------------------------------
# Carga masiva de ejercicios (EjercicioViewSet.bulk_upload / bulk_template)
# ---------------------------------------------------------------------------
# Orden canónico de columnas de la plantilla .xlsx.
BULK_COLUMNS = [
    "id", "pregunta",
    "opcion_a", "opcion_b", "opcion_c", "opcion_d", "opcion_e", "opcion_f",
    "respuesta", "categoria_id", "curso_id", "leccion_id", "imagen",
]
BULK_REQUIRED_COLUMNS = ["pregunta", "opcion_a", "opcion_b", "respuesta", "categoria_id"]
# Alias aceptados en la cabecera → nombre canónico.
BULK_ALIASES = {
    "categoria": "categoria_id", "categoria_id": "categoria_id",
    "curso": "curso_id", "curso_id": "curso_id",
    "leccion": "leccion_id", "leccion_id": "leccion_id",
    "pregunta_texto": "pregunta", "imagen_url": "imagen",
}
BULK_UPLOAD_MAX_BYTES = 10 * 1024 * 1024  # 10 MB


def _norm_header(name):
    """Normaliza un nombre de columna: minúsculas, sin espacios/acentos raros."""
    if name is None:
        return ""
    return str(name).strip().lower().replace(" ", "_")


def _clean(value):
    """Celda → str limpio o None. Trata "", "NULL", "-", "N/A" como vacío."""
    if value is None:
        return None
    s = str(value).strip()
    if s == "" or s.upper() in ("NULL", "NONE", "N/A", "-", "—"):
        return None
    return s


def _as_int(value):
    """Celda → int o None (tolera floats de Excel como 13.0 y strings)."""
    s = _clean(value)
    if s is None:
        return None
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


class _EscuelaScopedPermission(drf_permissions.BasePermission):
    """Admin: full CRUD. Director: GET + PATCH sobre su propia escuela.
    Estudiante: sin acceso.
    """
    def has_permission(self, request, view):
        if not (request.user and request.user.is_authenticated):
            return False
        if is_admin(request.user):
            return True
        if is_director(request.user):
            # POST/DELETE prohibidos para director.
            return request.method in ("GET", "HEAD", "OPTIONS", "PATCH", "PUT")
        return False

    def has_object_permission(self, request, view, obj):
        if is_admin(request.user):
            return True
        if is_director(request.user):
            return obj.pk == request.user.escuela_id
        return False


class EscuelaViewSet(viewsets.ModelViewSet):
    """Admin: full CRUD sobre todas las escuelas.

    Director: puede VER y EDITAR (campos limitados) su propia escuela.
    Estudiante: no accede aquí.
    """
    queryset = Escuela.objects.all()
    serializer_class = EscuelaSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['email', 'basic_access']
    permission_classes = [_EscuelaScopedPermission]

    def get_queryset(self):
        user = self.request.user
        if is_admin(user):
            return Escuela.objects.all()
        if is_director(user) and user.escuela_id:
            return Escuela.objects.filter(pk=user.escuela_id)
        return Escuela.objects.none()

    def update(self, request, *args, **kwargs):
        return self._perform_scoped_write(request, partial=kwargs.pop("partial", False), *args, **kwargs)

    def partial_update(self, request, *args, **kwargs):
        return self._perform_scoped_write(request, partial=True, *args, **kwargs)

    def _perform_scoped_write(self, request, partial=False, *args, **kwargs):
        """PATCH/PUT: si es director, restringe los campos editables.
        Admin puede editar cualquier campo.
        """
        instance = self.get_object()  # 404/403 aplicados por has_object_permission
        data = request.data
        if is_director(request.user) and not is_admin(request.user):
            data = {k: v for k, v in dict(data).items() if k in DIRECTOR_EDITABLE_ESCUELA_FIELDS}
            if not data:
                return Response(
                    {"detail": f"Campos editables por director: {sorted(DIRECTOR_EDITABLE_ESCUELA_FIELDS)}."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        serializer = self.get_serializer(instance, data=data, partial=partial)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class ProgresoEstudianteDetalleView(APIView):
    """GET /api/v1/schools/<school_id>/estudiantes/<user_id>/progreso/

    Devuelve el progreso detallado del estudiante en todos los cursos donde
    tiene acceso: lecciones completadas (existencia de EstudianteLeccion),
    pruebas realizadas, certificado si existe.

    Permisos:
    - admin: cualquier estudiante.
    - director: solo estudiantes de su escuela (school_id debe ser la suya).
    - estudiante: solo sobre sí mismo.
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def get(self, request, school_id, user_id):
        from accounts.models import Usuario, EstudianteLeccion, Prueba, Certificado
        from sales.models import EstudianteCurso

        try:
            school_id = int(school_id)
            user_id = int(user_id)
        except (TypeError, ValueError):
            return Response({"detail": "IDs inválidos."}, status=status.HTTP_400_BAD_REQUEST)

        if not is_admin(request.user):
            if is_director(request.user):
                if request.user.escuela_id != school_id:
                    return Response({"detail": "No autorizado para esa escuela."}, status=status.HTTP_403_FORBIDDEN)
            elif is_estudiante(request.user):
                if request.user.id != user_id:
                    return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)
            else:
                return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        try:
            estudiante = Usuario.objects.get(pk=user_id)
        except Usuario.DoesNotExist:
            return Response({"detail": "Estudiante no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        if estudiante.escuela_id != school_id and not is_admin(request.user):
            return Response({"detail": "El estudiante no pertenece a esta escuela."}, status=status.HTTP_404_NOT_FOUND)
        # Director con sede (plan Pro): solo alumnos de su sede.
        if is_director(request.user) and not is_admin(request.user):
            from .equipo import estudiantes_visibles
            if not estudiantes_visibles(request.user, school_id).filter(pk=estudiante.pk).exists():
                return Response({"detail": "El estudiante no pertenece a tu sede."}, status=status.HTTP_404_NOT_FOUND)

        inscripciones = (
            EstudianteCurso.objects
            .filter(estudiante_id=estudiante)
            .select_related("curso_id", "access_key_id")
        )
        curso_ids = [ec.curso_id_id for ec in inscripciones]

        # Lecciones de cada curso según el plan de estudio de la escuela del
        # alumno (orden, nombres y ocultas del plan; sin plan, el curso base).
        from .plan_estudio import estructura
        lecciones_por_curso = {}
        for cid in curso_ids:
            lecciones_por_curso[cid] = [
                (u, pos, lp) for u in estructura(cid, estudiante.escuela_id, sueltas=True)
                for pos, lp in enumerate(u.lecciones, start=1)
            ]
        todas = [lp.leccion.id for lecs in lecciones_por_curso.values() for (_, _, lp) in lecs]

        completadas = set(
            EstudianteLeccion.objects
            .filter(estudiante=estudiante, leccion_id__in=todas)
            .values_list("leccion_id", "updated_at")
        )
        fecha_leccion = {l: t for (l, t) in completadas}

        # Solo el examen final del curso mide progreso; la práctica del
        # Gimnasio se informa aparte (conteo) y no cuenta como avance.
        pruebas_por_curso = {}
        for p in Prueba.objects.examenes_finales().filter(estudiante=estudiante, curso_id__in=curso_ids):
            pruebas_por_curso.setdefault(p.curso_id, []).append(p)
        from django.db.models import Count, Max
        practica_por_curso = {
            r["curso_id"]: r
            for r in Prueba.objects.practica()
            .filter(estudiante=estudiante, curso_id__in=curso_ids, completada_en__isnull=False)
            .values("curso_id").annotate(total=Count("id"), ultima=Max("completada_en"))
        }

        certs_por_curso = {
            c.curso_id: c
            for c in Certificado.objects.filter(estudiante=estudiante, curso_id__in=curso_ids)
        }

        cursos_data = []
        for ec in inscripciones:
            curso = ec.curso_id
            key = ec.access_key_id
            lecs = lecciones_por_curso.get(curso.id, [])
            lecciones_detalle = [
                {
                    "id": lp.leccion.id,
                    "nombre": lp.nombre,
                    "unidad": u.id,
                    "posicion": pos,
                    "completada": lp.leccion.id in fecha_leccion,
                    "fecha_completada": fecha_leccion.get(lp.leccion.id),
                }
                for (u, pos, lp) in lecs
            ]
            lecciones_completadas = sum(1 for x in lecciones_detalle if x["completada"])
            pruebas = [
                {
                    "id": p.id,
                    "tipo": p.tipo,
                    "fecha": p.fecha,
                    "score": float(p.score) if p.score is not None else None,
                    "aprobado": p.aprobado,
                }
                for p in pruebas_por_curso.get(curso.id, [])
            ]
            cert = certs_por_curso.get(curso.id)
            certificado = None
            if cert is not None:
                certificado = {
                    "id": cert.id,
                    "codigo": str(cert.codigo),
                    "fecha_emision": cert.fecha_emision,
                }
            cursos_data.append({
                "curso_id": curso.id,
                "curso_nombre": curso.nombre,
                "acceso": {
                    "valid_from": key.valid_from if key else None,
                    "valid_until": key.valid_until if key else None,
                    "status": key.status if key else None,
                },
                "lecciones_total": len(lecs),
                "lecciones_completadas": lecciones_completadas,
                "lecciones_detalle": lecciones_detalle,
                "pruebas": pruebas,
                "practica": {
                    "total": practica_por_curso.get(curso.id, {}).get("total", 0),
                    "ultima_fecha": practica_por_curso.get(curso.id, {}).get("ultima"),
                },
                "certificado": certificado,
            })

        return Response({
            "estudiante": {
                "id": estudiante.id,
                "nombre": estudiante.nombre,
                "apellido": estudiante.apellido,
                "email": estudiante.email,
            },
            "cursos": cursos_data,
        })


class CertificadosPorEscuelaView(APIView):
    """GET /api/v1/schools/<school_id>/certificados/

    Lista los certificados emitidos a estudiantes de la escuela.
    Filtros: ?curso=<id>, ?desde=YYYY-MM-DD, ?hasta=YYYY-MM-DD

    Permisos: admin (cualquier escuela) o director (solo la suya).
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def get(self, request, school_id):
        from accounts.models import Certificado

        try:
            school_id = int(school_id)
        except (TypeError, ValueError):
            return Response({"detail": "school_id inválido."}, status=status.HTTP_400_BAD_REQUEST)

        if not is_admin(request.user):
            if not is_director(request.user) or request.user.escuela_id != school_id:
                return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        qs = (
            Certificado.objects
            .filter(estudiante__escuela_id=school_id)
            .select_related("estudiante", "curso", "prueba")
        )
        # Director con sede (plan Pro): solo los certificados de alumnos de su sede.
        if is_director(request.user) and not is_admin(request.user):
            from .equipo import estudiantes_visibles
            qs = qs.filter(estudiante__in=estudiantes_visibles(request.user, school_id))

        curso_param = request.query_params.get("curso")
        if curso_param:
            try:
                qs = qs.filter(curso_id=int(curso_param))
            except ValueError:
                return Response({"detail": "curso inválido."}, status=status.HTTP_400_BAD_REQUEST)

        desde = request.query_params.get("desde")
        hasta = request.query_params.get("hasta")
        if desde:
            qs = qs.filter(fecha_emision__gte=desde)
        if hasta:
            qs = qs.filter(fecha_emision__lte=hasta)

        qs = qs.order_by("-fecha_emision", "-id")
        results = [
            {
                "id": c.id,
                "codigo": str(c.codigo),
                "estudiante": {
                    "id": c.estudiante_id,
                    "nombre": f"{c.estudiante.nombre} {c.estudiante.apellido}".strip(),
                    "email": c.estudiante.email,
                },
                "curso": {
                    "id": c.curso_id,
                    "nombre": c.curso.nombre if c.curso else None,
                },
                "fecha_emision": c.fecha_emision,
                "prueba_id": c.prueba_id,
                "score": float(c.prueba.score) if c.prueba and c.prueba.score is not None else None,
            }
            for c in qs
        ]

        return Response({"count": len(results), "results": results})


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def vincular_o_crear_estudiante(email, nombre, apellido, escuela_id):
    """Vincula (o crea) un estudiante en `escuela_id`. Maneja su propia
    transacción y, al crear, envía por email el enlace para definir su
    contraseña (nunca una contraseña en texto plano; mismo correo que el alta
    masiva).

    Devuelve dict {status, email, user_id?, detail?} con
    status ∈ {created, linked, already_linked, error}.
    """
    from accounts.models import Usuario

    email = (email or "").strip().lower()
    if not email:
        return {"status": "error", "email": email, "detail": "email vacío."}
    if not _EMAIL_RE.match(email):
        return {"status": "error", "email": email, "detail": "email inválido."}

    nombre = (nombre or "").strip()
    apellido = (apellido or "").strip()

    with db_transaction.atomic():
        existing = Usuario.objects.filter(email__iexact=email).select_for_update().first()

        if existing is not None:
            if existing.is_staff or existing.is_superuser or existing.is_director:
                return {"status": "error", "email": email, "detail": "usuario administrativo."}
            if existing.escuela_id == escuela_id:
                return {"status": "already_linked", "email": existing.email, "user_id": existing.id}
            existing.escuela_id = escuela_id
            existing.is_estudiante = True
            existing.is_active = True
            existing.save(update_fields=["escuela", "is_estudiante", "is_active"])
            return {"status": "linked", "email": existing.email, "user_id": existing.id}

        import secrets
        random_password = secrets.token_urlsafe(12)
        new_user = Usuario.objects.create_user(
            email=email,
            nombre=nombre or "Estudiante",
            apellido=apellido or "",
            password=random_password,
            is_estudiante=True,
        )
        new_user.is_active = True
        new_user.escuela_id = escuela_id
        new_user.save(update_fields=["is_active", "escuela"])
        try:
            from accounts.services import enviar_invitacion_password
            enviar_invitacion_password(new_user)
        except Exception:
            pass  # best-effort: el director puede reenviar la invitación
        return {"status": "created", "email": new_user.email, "user_id": new_user.id}


def _resolver_escuela_objetivo(request):
    """Escuela destino para vincular/importar. Devuelve (escuela_id, error|None).

    director → su propia escuela; admin → `escuela_id` del body.
    """
    if is_director(request.user):
        if not request.user.escuela_id:
            return None, Response(
                {"detail": "El director no tiene escuela asignada."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return request.user.escuela_id, None
    escuela_id = request.data.get("escuela_id") or request.data.get("escuela")
    if not escuela_id:
        return None, Response(
            {"detail": "escuela_id requerido cuando el caller es admin."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not Escuela.objects.filter(pk=escuela_id).exists():
        return None, Response({"detail": "Escuela no existe."}, status=status.HTTP_404_NOT_FOUND)
    return escuela_id, None


class VincularEstudianteView(APIView):
    """POST /api/v1/schools/vincular-estudiante/  {email, nombre?, apellido?}

    Vincula (o crea) un estudiante a la escuela del director autenticado.

    Respuestas:
      201 { status: "created",        user_id, email }
      200 { status: "linked",         user_id, email }
      200 { status: "already_linked", user_id, email }
      403 { detail: ... }             email de admin/director/staff
      400 { detail: "email requerido." }
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request):
        if not (is_director(request.user) or is_admin(request.user)):
            return Response({"detail": "Solo director o admin."}, status=status.HTTP_403_FORBIDDEN)

        escuela_id, err = _resolver_escuela_objetivo(request)
        if err is not None:
            return err

        if not (request.data.get("email") or "").strip():
            return Response({"detail": "email requerido."}, status=status.HTTP_400_BAD_REQUEST)

        result = vincular_o_crear_estudiante(
            request.data.get("email"), request.data.get("nombre"),
            request.data.get("apellido"), escuela_id,
        )
        if result["status"] == "error":
            if "administrativo" in (result.get("detail") or ""):
                return Response(
                    {"detail": "No se puede vincular usuario administrativo."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            return Response(
                {"detail": result.get("detail") or "email inválido."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        code = status.HTTP_201_CREATED if result["status"] == "created" else status.HTTP_200_OK
        return Response(result, status=code)


class ImportarEstudiantesView(APIView):
    """POST /api/v1/schools/importar-estudiantes/
       { estudiantes: [{email, nombre?, apellido?}], escuela_id? }

    Vincula/crea estudiantes en lote (carga masiva). Cada fila se procesa de
    forma independiente; una fila con error no aborta el resto. Devuelve un
    resumen agregado + el detalle por fila.
    """
    permission_classes = [drf_permissions.IsAuthenticated]
    MAX_ROWS = 300

    def post(self, request):
        if not (is_director(request.user) or is_admin(request.user)):
            return Response({"detail": "Solo director o admin."}, status=status.HTTP_403_FORBIDDEN)

        escuela_id, err = _resolver_escuela_objetivo(request)
        if err is not None:
            return err

        rows = request.data.get("estudiantes")
        if not isinstance(rows, list) or not rows:
            return Response(
                {"detail": "Envía 'estudiantes' como una lista no vacía."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(rows) > self.MAX_ROWS:
            return Response(
                {"detail": f"Máximo {self.MAX_ROWS} estudiantes por importación."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        results = []
        summary = {"created": 0, "linked": 0, "already_linked": 0, "error": 0}
        seen = set()
        for row in rows:
            if not isinstance(row, dict):
                results.append({"status": "error", "email": "", "detail": "fila inválida."})
                summary["error"] += 1
                continue
            email_norm = (row.get("email") or "").strip().lower()
            if email_norm and email_norm in seen:
                results.append({"status": "error", "email": email_norm, "detail": "duplicado en el archivo."})
                summary["error"] += 1
                continue
            if email_norm:
                seen.add(email_norm)
            res = vincular_o_crear_estudiante(
                row.get("email"), row.get("nombre"), row.get("apellido"), escuela_id,
            )
            summary[res["status"]] = summary.get(res["status"], 0) + 1
            results.append(res)

        return Response({"summary": summary, "results": results}, status=status.HTTP_200_OK)


class DesvincularEstudianteView(APIView):
    """POST /api/v1/schools/desvincular-estudiante/ {user_id}

    Quita a un estudiante de la escuela del director: pone `escuela=None` y
    retira su acceso a los cursos otorgados por la escuela — marca las
    AccessKey como 'revoked', libera cupos de suscripción (decrementa
    *_seats_used) y borra los EstudianteCurso.

    Permisos:
    - admin: cualquier estudiante.
    - director: solo estudiantes de su escuela.
    Rechaza usuarios administrativos.
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request):
        if not (is_director(request.user) or is_admin(request.user)):
            return Response({"detail": "Solo director o admin."}, status=status.HTTP_403_FORBIDDEN)

        user_id = request.data.get("user_id")
        if not user_id:
            return Response({"detail": "user_id requerido."}, status=status.HTTP_400_BAD_REQUEST)

        from accounts.models import Usuario
        from sales.models import EstudianteCurso

        with db_transaction.atomic():
            try:
                target = Usuario.objects.select_for_update().get(pk=user_id)
            except Usuario.DoesNotExist:
                return Response({"detail": "Usuario no encontrado."}, status=status.HTTP_404_NOT_FOUND)

            if target.is_staff or target.is_superuser or target.is_director:
                return Response(
                    {"detail": "No se puede desvincular un usuario administrativo."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            if is_director(request.user) and target.escuela_id != request.user.escuela_id:
                return Response(
                    {"detail": "El estudiante no pertenece a tu escuela."},
                    status=status.HTTP_403_FORBIDDEN,
                )

            # Su cupo de suscripción (si tenía) vuelve a la escuela.
            from sales.suscripciones import liberar_cupo
            liberar_cupo(target)

            inscripciones = (
                EstudianteCurso.objects
                .select_related("curso_id", "access_key_id")
                .filter(estudiante_id=target)
            )
            for ec in inscripciones:
                ak = ec.access_key_id
                # Compra individual: el acceso es del estudiante (lo pagó), NO
                # de la escuela. Al salir de la escuela lo conserva intacto.
                if ak and ak.origen == "purchase":
                    continue
                if ak:
                    ak.status = "revoked"
                    ak.save(update_fields=["status"])
                ec.delete()

            target.escuela = None
            target.save(update_fields=["escuela"])

        return Response({"status": "unlinked", "user_id": target.id}, status=status.HTTP_200_OK)


class EditarEstudianteView(APIView):
    """PATCH /api/v1/schools/estudiantes/<user_id>/
       { nombre?, apellido?, telefono?, rut?, direccion?, email? }

    Edita datos del roster de un estudiante. NO permite tocar roles ni estado.
    Director: solo estudiantes de su escuela y no administrativos. El email
    (identidad de login) se valida en formato y unicidad.
    """
    permission_classes = [drf_permissions.IsAuthenticated]
    ALLOWED = ("nombre", "apellido", "telefono", "rut", "direccion")

    def patch(self, request, user_id):
        if not (is_director(request.user) or is_admin(request.user)):
            return Response({"detail": "Solo director o admin."}, status=status.HTTP_403_FORBIDDEN)

        from accounts.models import Usuario
        try:
            target = Usuario.objects.get(pk=user_id)
        except Usuario.DoesNotExist:
            return Response({"detail": "Usuario no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        if target.is_staff or target.is_superuser or target.is_director:
            return Response(
                {"detail": "No se puede editar un usuario administrativo."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if is_director(request.user) and target.escuela_id != request.user.escuela_id:
            return Response(
                {"detail": "El estudiante no pertenece a tu escuela."},
                status=status.HTTP_403_FORBIDDEN,
            )

        update_fields = []
        # nombre/apellido no pueden quedar vacíos si vienen en el payload.
        for f in self.ALLOWED:
            if f in request.data:
                val = (request.data.get(f) or "").strip()
                if f in ("nombre", "apellido") and not val:
                    return Response({"detail": f"El campo {f} no puede quedar vacío."},
                                    status=status.HTTP_400_BAD_REQUEST)
                setattr(target, f, val)
                update_fields.append(f)

        # Email: identidad de login → validar formato + unicidad.
        if "email" in request.data:
            new_email = (request.data.get("email") or "").strip().lower()
            if not new_email or not _EMAIL_RE.match(new_email):
                return Response({"detail": "Email inválido."}, status=status.HTTP_400_BAD_REQUEST)
            if Usuario.objects.filter(email__iexact=new_email).exclude(pk=target.pk).exists():
                return Response({"detail": "Ya existe un usuario con ese email."},
                                status=status.HTTP_409_CONFLICT)
            if new_email != (target.email or "").lower():
                target.email = new_email
                update_fields.append("email")

        if not update_fields:
            return Response({"detail": "No se enviaron cambios."}, status=status.HTTP_400_BAD_REQUEST)

        target.save(update_fields=update_fields)
        return Response(
            {
                "id": target.id,
                "nombre": target.nombre,
                "apellido": target.apellido,
                "email": target.email,
                "telefono": target.telefono,
                "rut": target.rut,
                "direccion": target.direccion,
            },
            status=status.HTTP_200_OK,
        )


class CursoViewSet(viewsets.ModelViewSet):
    # Prefetch de planes para exponer precio_unitario/planes sin N+1.
    # Anotamos cantidad_lecciones para que el catálogo público (usado por el
    # panel del estudiante B2C) pueda calcular el % de progreso; sin esto el
    # front recibía total=0 y mostraba siempre 0% "sin comenzar".
    queryset = (
        Curso.objects.all()
        .annotate(cantidad_lecciones=Count('leccion', filter=Q(leccion__escuela__isnull=True)))
        .prefetch_related('planes')
    )
    serializer_class = CursoSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['is_profesional']
    permission_classes = [PublicReadOrAdmin]

    def get_object(self):
        """Detalle por id (admin, enlaces viejos) o por slug (/explore/<slug>)."""
        valor = str(self.kwargs.get(self.lookup_url_kwarg or self.lookup_field, ""))
        if not valor.isdigit():
            self.lookup_field = "slug"
            self.kwargs["slug"] = valor
        return super().get_object()

    @action(detail=True, methods=['get'], url_path='units')
    def units(self, request, pk=None):
        """GET /api/v1/schools/courses/<id>/units/ — unidades del curso con sus lecciones.

        Contenido premium: el estudiante necesita acceso vigente al curso;
        admin/director ven todo; anónimo no (aunque el catálogo del curso sea
        público, sus lecciones no lo son).
        """
        curso = self.get_object()
        user = request.user
        if not (user and user.is_authenticated):
            return Response({"detail": "Autenticación requerida."}, status=status.HTTP_401_UNAUTHORIZED)
        if not (is_admin(user) or is_director(user)):
            from sales.services import tiene_acceso_a_curso
            if not tiene_acceso_a_curso(user, curso.id):
                return Response(
                    {"detail": "No tienes acceso a este curso."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            # Con cupo de suscripción (todos los cursos) la inscripción se crea
            # al abrir el curso, para que cuente en su avance y en "mis cursos".
            from sales.suscripciones import asegurar_inscripcion_cupo
            asegurar_inscripcion_cupo(user, curso)
            # Abrir el curso = usar la llave: ya no se devuelve al vencer.
            from sales.services import marcar_uso_llave
            marcar_uso_llave(user, curso)
        # Estructura según el plan de estudio ACTIVO de la escuela (alumno y
        # director: la suya; admin: ?escuela=<id>); sin plan, el curso base.
        from .plan_estudio import estructura, serializar_estructura
        escuela_id = user.escuela_id
        if is_admin(user):
            valor = request.query_params.get('escuela')
            escuela_id = int(valor) if valor and valor.isdigit() else None
        return Response(serializar_estructura(estructura(curso.id, escuela_id), curso.id))


class PlanCursoViewSet(viewsets.ModelViewSet):
    """CRUD de planes de precio por curso. Lectura autenticada; escritura admin.

    El público lee los planes anidados en el curso (/courses/); este endpoint es
    para que el admin gestione precios/descuentos por plan.
    """
    queryset = PlanCurso.objects.select_related('curso').all()
    serializer_class = PlanCursoSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['curso', 'dias', 'activo']
    permission_classes = [ReadOnlyOrAdmin]

    # El historial de precios (sales.CambioPrecio, por señal) registra quién cambió.
    def perform_create(self, serializer):
        with como_usuario(self.request.user):
            serializer.save()

    def perform_update(self, serializer):
        with como_usuario(self.request.user):
            serializer.save()


class CursoIdOSlugFilter(django_filters.FilterSet):
    """`?curso=` acepta el id o el slug del curso (/explore/<slug> en el front)."""
    curso = django_filters.CharFilter(method='filtrar_curso')

    def filtrar_curso(self, queryset, name, value):
        value = str(value).strip()
        if value.isdigit():
            return queryset.filter(curso_id=int(value))
        return queryset.filter(curso__slug=value)


class LeccionFilter(CursoIdOSlugFilter):
    class Meta:
        model = Leccion
        fields = ['curso', 'unidad', 'posicion', 'tipo', 'categoria']


class UnidadFilter(CursoIdOSlugFilter):
    class Meta:
        model = Unidad
        fields = ['curso']


class LeccionViewSet(viewsets.ModelViewSet):
    queryset = Leccion.objects.all()
    serializer_class = LeccionSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = LeccionFilter
    permission_classes = [ReadOnlyOrAdmin]
    pagination_class = None

    def get_queryset(self):
        qs = (
            Leccion.objects
            .select_related('curso', 'unidad', 'categoria')
            .prefetch_related('recursos')   # figuras/audio/PDF (detalle / lista por curso)
            .order_by(*LECCION_ORDERING)
        )
        # Gating de contenido premium: el estudiante solo ve lecciones de cursos
        # con acceso vigente (comprado/llave/cupo no vencido). Admin/director ven
        # todo (curación/preview). Anónimo: nada (además ReadOnlyOrAdmin exige auth).
        user = self.request.user
        if is_admin(user):
            # `?base=1`: solo el curso base, sin lecciones propias de escuelas
            # (vista "como estudiante" del admin).
            if self.request.query_params.get('base') in ('1', 'true'):
                qs = qs.filter(escuela__isnull=True)
            return qs
        # Lecciones propias de una escuela (plan de estudio): solo su escuela.
        qs = qs.filter(Q(escuela__isnull=True) | Q(escuela_id=user.escuela_id))
        if is_director(user):
            return qs
        if is_estudiante(user):
            from sales.services import cursos_con_acceso_vigente
            qs = qs.filter(curso_id__in=cursos_con_acceso_vigente(user))
            return self._segun_plan(qs, user)
        return qs.none()

    def _segun_plan(self, qs, user):
        """Con plan de estudio activo de su escuela, el alumno solo ve las
        lecciones visibles de ese plan (y las propias de su escuela)."""
        from .models import PlanEstudio
        from .plan_estudio import lecciones_visibles_ids
        if not user.escuela_id:
            return qs.filter(escuela__isnull=True)
        con_plan = list(PlanEstudio.objects.filter(escuela_id=user.escuela_id, estado='activo')
                        .values_list('curso_id', flat=True))
        if not con_plan:
            return qs.filter(escuela__isnull=True)
        visibles = [lid for cid in con_plan for lid in lecciones_visibles_ids(cid, user.escuela_id)]
        return qs.filter(
            (~Q(curso_id__in=con_plan) & Q(escuela__isnull=True)) | Q(id__in=visibles)
        )

    def get_serializer_context(self):
        ctx = super().get_serializer_context()
        user = self.request.user
        if getattr(user, 'escuela_id', None) and not is_admin(user):
            from .plan_estudio import nombres_efectivos
            ctx['nombres_plan'] = nombres_efectivos(Curso.objects.values_list('id', flat=True), user.escuela_id)
        return ctx

    def get_serializer_class(self):
        # Detalle (con contenido + transcripción) en:
        # - retrieve
        # - list?curso=<id> (el frontend del curso consume la lista completa)
        # - escrituras (create/update/partial_update): el admin edita el cuerpo
        #   generado por el pipeline para producir la lección final. Sin esto,
        #   un PATCH con `contenido`/`transcripcion` se descartaría en silencio.
        write_actions = ('create', 'update', 'partial_update')
        if (
            self.action in ('retrieve', *write_actions)
            or (self.action == 'list' and self.request.query_params.get('curso'))
        ):
            return LeccionDetalleSerializer
        return LeccionSerializer


class UnidadViewSet(viewsets.ModelViewSet):
    queryset = Unidad.objects.all()
    serializer_class = UnidadSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = UnidadFilter
    permission_classes = [ReadOnlyOrAdmin]

    def get_queryset(self):
        # UnidadSerializer anida las lecciones (con URLs de media), así que se
        # gatea igual que LeccionViewSet: estudiante solo cursos con acceso.
        qs = Unidad.objects.all()
        user = self.request.user
        if is_admin(user) or is_director(user):
            return qs
        if is_estudiante(user):
            from sales.services import cursos_con_acceso_vigente
            return qs.filter(curso_id__in=cursos_con_acceso_vigente(user))
        return qs.none()


class EjercicioViewSet(viewsets.ModelViewSet):
    queryset = Ejercicio.objects.all()
    serializer_class = EjercicioSerializer
    permission_classes = [ReadOnlyOrAdmin]
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['categoria', 'curso', 'leccion', 'unidades', 'unidades__curso', 'grupo', 'fuente']

    def get_queryset(self):
        # El banco de preguntas es contenido premium: NO se expone directamente a
        # estudiantes (reciben ejercicios solo vía tests generados en servidor, y
        # los quiz de lección van embebidos en el contenido). Solo admin/director.
        user = self.request.user
        if is_admin(user) or is_director(user):
            return Ejercicio.objects.prefetch_related('unidades').distinct()
        return Ejercicio.objects.none()

    def get_serializer_class(self):
        """Admin ve y escribe `respuesta`; el resto recibe el serializer
        público que oculta la respuesta correcta."""
        if is_admin(self.request.user):
            return EjercicioConRespuestaSerializer
        return EjercicioSerializer

    # ------------------------------------------------------------------
    # Carga masiva desde .xlsx
    # ------------------------------------------------------------------
    @action(
        detail=False,
        methods=["get"],
        url_path="bulk-template",
        permission_classes=[IsAdmin],
    )
    def bulk_template(self, request):
        """GET /api/v1/schools/exercices/bulk-template/

        Devuelve un .xlsx con la cabecera exacta que espera `bulk_upload`
        más una fila de ejemplo, para que el admin no tenga que adivinar el
        formato. Descarga como adjunto.
        """
        import openpyxl
        from openpyxl.styles import Font, PatternFill

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "ejercicios"
        ws.append(BULK_COLUMNS)
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill("solid", fgColor="4F46E5")
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = header_fill
        ws.append([
            1,
            "Su vehículo se desvía hacia un lado cuando usted frena. Usted debería:",
            "Cambiar los neumáticos de un lado hacia el otro y viceversa.",
            "Bombear el pedal al frenar.",
            "Usar su freno de mano.",
            "Consultar con su mecánico lo antes posible.",
            "NULL", "NULL", "D", 13, 1, "NULL", "http://placeholder.url",
        ])
        # Anchos legibles.
        widths = [5, 60, 30, 30, 30, 30, 12, 12, 10, 12, 10, 12, 24]
        for i, w in enumerate(widths, start=1):
            ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        resp = HttpResponse(
            buf.getvalue(),
            content_type=(
                "application/vnd.openxmlformats-officedocument."
                "spreadsheetml.sheet"
            ),
        )
        resp["Content-Disposition"] = (
            'attachment; filename="plantilla_ejercicios.xlsx"'
        )
        return resp

    @action(
        detail=False,
        methods=["post"],
        url_path="bulk-upload",
        permission_classes=[IsAdmin],
        parser_classes=[MultiPartParser, FormParser],
    )
    def bulk_upload(self, request):
        """POST /api/v1/schools/exercices/bulk-upload/

        multipart/form-data:
          - file: .xlsx con las columnas de `bulk_template`.
          - dry_run: "true"|"1" → valida y reporta sin escribir en BD.

        `respuesta` acepta la LETRA de la opción correcta (A-F) o el texto
        exacto de una opción; se persiste como el TEXTO (coherente con el
        CRUD y con la corrección del quiz en la app).

        Responde 200 con un resumen por fila; las filas inválidas se omiten
        (no abortan el lote) salvo que se pida `dry_run`.
        """
        import openpyxl

        upload = request.FILES.get("file") or request.FILES.get("archivo")
        if not upload:
            return Response(
                {"detail": "Adjunta el archivo .xlsx en el campo 'file'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not str(upload.name).lower().endswith((".xlsx", ".xlsm")):
            return Response(
                {"detail": "El archivo debe ser .xlsx."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if upload.size > BULK_UPLOAD_MAX_BYTES:
            return Response(
                {"detail": f"El archivo supera {BULK_UPLOAD_MAX_BYTES // (1024 * 1024)} MB."},
                status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            )
        dry_run = str(request.data.get("dry_run", "")).lower() in ("true", "1", "on", "yes")
        skip_duplicates = str(request.data.get("skip_duplicates", "")).lower() in ("true", "1", "on", "yes")

        try:
            wb = openpyxl.load_workbook(upload, read_only=True, data_only=True)
        except Exception:
            return Response(
                {"detail": "No pudimos leer el .xlsx (¿archivo corrupto?)."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        ws = wb.active
        rows = ws.iter_rows(values_only=True)

        try:
            header = next(rows)
        except StopIteration:
            return Response({"detail": "El archivo está vacío."}, status=status.HTTP_400_BAD_REQUEST)

        # Mapa nombre_columna -> índice, tolerante a orden / mayúsculas / alias.
        col_index = {}
        for i, name in enumerate(header):
            key = _norm_header(name)
            if key:
                col_index[BULK_ALIASES.get(key, key)] = i
        missing = [c for c in BULK_REQUIRED_COLUMNS if c not in col_index]
        if missing:
            wb.close()
            return Response(
                {"detail": f"Faltan columnas obligatorias: {', '.join(missing)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        def cell(row, name):
            idx = col_index.get(name)
            return row[idx] if idx is not None and idx < len(row) else None

        # Lookups para validar FKs sin una consulta por fila.
        valid_categorias = set(Categoria.objects.values_list("id", flat=True))
        valid_cursos = set(Curso.objects.values_list("id", flat=True))
        valid_lecciones = set(Leccion.objects.values_list("id", flat=True))

        # Preguntas ya en BD (normalizadas) para saltar duplicados. La dedupe es
        # por texto de pregunta, igual que la limpieza manual del catálogo.
        existing_preguntas = set()
        if skip_duplicates:
            existing_preguntas = {
                (p or "").strip().lower()
                for p in Ejercicio.objects.values_list("pregunta", flat=True)
            }

        results = []
        to_create = []
        skipped = 0
        seen_preguntas = set()

        for offset, row in enumerate(rows):
            excel_row = offset + 2  # +1 cabecera, +1 base-1
            if row is None or all(_clean(v) is None for v in row):
                continue  # fila totalmente vacía

            pregunta = _clean(cell(row, "pregunta"))
            opciones = {k: _clean(cell(row, f"opcion_{k}")) for k in ("a", "b", "c", "d", "e", "f")}
            errors = []

            if not pregunta:
                errors.append("pregunta vacía")
            if not opciones["a"]:
                errors.append("opcion_a obligatoria")
            if not opciones["b"]:
                errors.append("opcion_b obligatoria")

            # Categoría (obligatoria).
            categoria_id = _as_int(cell(row, "categoria_id"))
            if categoria_id is None:
                errors.append("categoria_id obligatoria")
            elif categoria_id not in valid_categorias:
                errors.append(f"categoria_id {categoria_id} no existe")

            # Curso / lección (opcionales pero validados si vienen).
            curso_id = _as_int(cell(row, "curso_id"))
            if curso_id is not None and curso_id not in valid_cursos:
                errors.append(f"curso_id {curso_id} no existe")
                curso_id = None
            leccion_id = _as_int(cell(row, "leccion_id"))
            if leccion_id is not None and leccion_id not in valid_lecciones:
                errors.append(f"leccion_id {leccion_id} no existe")
                leccion_id = None

            # Respuesta: letra A-F o texto exacto de una opción.
            respuesta_text = None
            raw_resp = _clean(cell(row, "respuesta"))
            if not raw_resp:
                errors.append("respuesta vacía")
            else:
                letter = str(raw_resp).strip().lower()
                if letter in opciones and opciones[letter]:
                    respuesta_text = opciones[letter]
                else:
                    match = next(
                        (v for v in opciones.values() if v and v.lower() == str(raw_resp).lower()),
                        None,
                    )
                    if match:
                        respuesta_text = match
                    else:
                        errors.append(f"respuesta '{raw_resp}' no coincide con ninguna opción")

            if errors:
                results.append({"row": excel_row, "status": "error", "pregunta": (pregunta or "")[:80], "errors": errors})
                continue

            # Duplicado: mismo texto de pregunta ya visto en el archivo, o —si se
            # pidió— ya presente en BD.
            key = pregunta.lower() if pregunta else None
            in_file_dup = key is not None and key in seen_preguntas
            db_dup = skip_duplicates and key is not None and key in existing_preguntas
            dup = in_file_dup or db_dup
            if key:
                seen_preguntas.add(key)

            if skip_duplicates and dup:
                skipped += 1
                results.append({
                    "row": excel_row,
                    "status": "skipped",
                    "pregunta": (pregunta or "")[:80],
                    "errors": ["duplicado en BD" if db_dup else "duplicado en el archivo"],
                })
                continue

            imagen = _clean(cell(row, "imagen")) or "http://placeholder.url"
            obj = Ejercicio(
                categoria_id=categoria_id,
                curso_id=curso_id,
                leccion_id=leccion_id,
                pregunta=pregunta,
                imagen=imagen,
                opcion_a=opciones["a"], opcion_b=opciones["b"], opcion_c=opciones["c"],
                opcion_d=opciones["d"], opcion_e=opciones["e"], opcion_f=opciones["f"],
                respuesta=respuesta_text,
            )
            to_create.append((excel_row, pregunta, dup, obj))

        wb.close()

        created = 0
        if not dry_run and to_create:
            with db_transaction.atomic():
                Ejercicio.objects.bulk_create([o for _, _, _, o in to_create])
            created = len(to_create)

        for excel_row, pregunta, dup, obj in to_create:
            results.append({
                "row": excel_row,
                "status": "duplicate" if dup else ("ready" if dry_run else "created"),
                "pregunta": pregunta[:80],
                "id": obj.pk if not dry_run else None,
            })
        results.sort(key=lambda r: r["row"])

        error_count = sum(1 for r in results if r["status"] == "error")
        return Response({
            "dry_run": dry_run,
            "skip_duplicates": skip_duplicates,
            "total_rows": len(results),
            "created": created,
            "would_create": len(to_create) if dry_run else 0,
            "skipped": skipped,
            "errors": error_count,
            "results": results,
        }, status=status.HTTP_200_OK)


class GlosarioViewSet(viewsets.ModelViewSet):
    """Glosario (`glosary/`, alias `glosario/`). Lectura: cualquier usuario autenticado;
    escritura: admin.

    - Detalle por id **o** slug (`glosary/<id|slug>/`); trae `lecciones` donde aparece.
    - Filtros: `?curso=<id|slug|código>`, `?categoria=<id>`, `?q=` (término, formas y
      significado, sin tildes), `?letra=A`. El no admin solo ve términos `activo`.
    - Sin `?page=` devuelve la lista completa (los clientes muestran el glosario
      entero con índice A–Z); con `?page=` pagina como el resto de la API.
    """
    queryset = Glosario.objects.all()
    serializer_class = GlosarioSerializer
    permission_classes = [ReadOnlyOrAdmin]

    def get_queryset(self):
        from content_pipeline.processors.glosario_match import normalizar
        qs = Glosario.objects.select_related('categoria', 'imagen_recurso').prefetch_related('cursos')
        user = self.request.user
        if not (user.is_staff or user.is_superuser):
            qs = qs.filter(activo=True)
        if self.action != 'list':
            return qs
        p = self.request.query_params
        if curso := p.get('curso'):
            qs = (qs.filter(cursos__id=curso) if str(curso).isdigit()
                  else qs.filter(Q(cursos__slug=curso) | Q(cursos__codigo__iexact=curso)).distinct())
        if (categoria := p.get('categoria')) and str(categoria).isdigit():
            qs = qs.filter(categoria_id=categoria)
        if p.get('activo') in ('0', '1'):
            qs = qs.filter(activo=p['activo'] == '1')
        terminos = list(qs.distinct())
        if letra := (p.get('letra') or '').strip():
            letra = normalizar(letra[:1])
            terminos = [t for t in terminos if normalizar((t.termino or '')[:1]) == letra]
        if q := (p.get('q') or '').strip():
            nq = normalizar(q)
            terminos = [t for t in terminos
                        if nq in normalizar(' '.join([t.termino or '', t.significado or '', *(t.formas or [])]))]
        terminos.sort(key=lambda t: (normalizar(t.termino or ''), t.id))
        return terminos

    def paginate_queryset(self, queryset):
        if 'page' not in self.request.query_params:
            return None
        return super().paginate_queryset(queryset)

    def get_object(self):
        valor = str(self.kwargs.get(self.lookup_url_kwarg or self.lookup_field, ''))
        filtro = {'pk': valor} if valor.isdigit() else {'slug': valor}
        obj = get_object_or_404(self.get_queryset(), **filtro)
        self.check_object_permissions(self.request, obj)
        return obj

    def retrieve(self, request, *args, **kwargs):
        from .glosario import lecciones_del_termino
        termino = self.get_object()
        data = self.get_serializer(termino).data
        data['lecciones'] = lecciones_del_termino(termino)
        return Response(data)


class CategoriaViewSet(viewsets.ModelViewSet):
    # `n_ejercicios` alimenta `disponible_tematica` sin una query por categoría.
    queryset = Categoria.objects.annotate(n_ejercicios=Count('ejercicio')).order_by('id')
    serializer_class = CategoriaSerializer
    permission_classes = [PublicReadOrAdmin]


class RecursoViewSet(viewsets.ModelViewSet):
    """Biblioteca: GET /api/v1/schools/library/?categoria=&curso=&tipo=&q=

    - Admin/director: ven todo (director ve catálogo global; restricción de
      lectura por escuela no aplica al catálogo).
    - Estudiante: ve recursos donde `requires_owned_course=False` o donde el
      `curso` está en sus inscripciones (EstudianteCurso).
    """
    queryset = Recurso.objects.select_related('categoria', 'curso', 'leccion')
    serializer_class = RecursoSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['categoria', 'curso', 'leccion', 'tipo', 'requires_owned_course']
    permission_classes = [ReadOnlyOrAdmin]

    def get_queryset(self):
        qs = super().get_queryset()
        # Búsqueda por título.
        q = self.request.query_params.get('q')
        if q:
            from django.db.models import Q
            qs = qs.filter(Q(titulo__icontains=q) | Q(descripcion__icontains=q))

        user = self.request.user
        if is_admin(user) or is_director(user):
            return qs

        # Estudiante: ocultar recursos con requires_owned_course=True excepto los
        # de cursos con acceso VIGENTE (compra/llave/cupo no vencido).
        if is_estudiante(user):
            from sales.services import cursos_con_acceso_vigente
            owned_cursos = cursos_con_acceso_vigente(user)
            from django.db.models import Q
            return qs.filter(
                Q(requires_owned_course=False) | Q(curso_id__in=owned_cursos)
            )

        return qs.none()

    @action(detail=False, methods=['get'], url_path='senales')
    def senales(self, request):
        """Galería de señales de tránsito para la Biblioteca.

        Son las figuras del anexo de señales ya publicadas en el bucket
        (``LeccionRecurso`` imagen/figura con ``meta.mapeo='anexo'`` en una lección o
        unidad de señales). Material público (CONASET): cualquier autenticado las ve,
        sin exigir acceso al curso. Sin duplicados por ``meta.hash``.
        """
        from django.db.models import Q
        qs = (
            LeccionRecurso.objects
            .filter(tipo='imagen', rol='figura', meta__mapeo='anexo')
            .filter(Q(leccion__nombre__icontains='señal') | Q(leccion__unidad__nombre__icontains='señal'))
            .order_by('leccion_id', 'orden', 'id')
        )
        vistos = set()
        out = []
        for r in qs:
            meta = r.meta or {}
            firma = meta.get('hash') or r.url
            if firma in vistos:
                continue
            vistos.add(firma)
            out.append({
                'clave': r.clave,
                'url': r.url,
                'titulo': meta.get('pie') or r.titulo or '',
                'alt': meta.get('alt') or meta.get('pie') or r.titulo or '',
                'ancho': meta.get('ancho'),
                'alto': meta.get('alto'),
            })
        return Response(out)

    @action(detail=False, methods=['post'], url_path='upload',
            parser_classes=[MultiPartParser, FormParser], permission_classes=[IsAdmin])
    def upload(self, request):
        """Sube un PDF de la Biblioteca al storage de documentos y crea el ``Recurso``.

        multipart: ``archivo`` (.pdf, máx. ``BIBLIOTECA_PDF_MAX_BYTES``) + campos del
        recurso (titulo, descripcion, categoria, curso, requires_owned_course).
        ``url``, ``size_bytes`` y ``paginas`` se completan aquí.
        """
        import uuid
        from content_pipeline.media.storage import StorageError, get_storage

        archivo = request.FILES.get('archivo')
        if not archivo:
            return Response({'detail': "Falta el archivo ('archivo')."}, status=status.HTTP_400_BAD_REQUEST)
        if not archivo.name.lower().endswith('.pdf'):
            return Response({'detail': 'Solo se aceptan archivos PDF.'}, status=status.HTTP_400_BAD_REQUEST)
        if archivo.size > BIBLIOTECA_PDF_MAX_BYTES:
            return Response({'detail': 'El PDF supera los 30 MB.'}, status=status.HTTP_400_BAD_REQUEST)

        data = archivo.read()
        if not data.startswith(b'%PDF'):
            return Response({'detail': 'El archivo no es un PDF válido.'}, status=status.HTTP_400_BAD_REQUEST)

        paginas = None
        try:
            import fitz
            with fitz.open(stream=data, filetype='pdf') as doc:
                paginas = doc.page_count
        except Exception:
            paginas = None  # el recurso igual sirve; solo no mostramos el conteo

        campos = {k: request.data.get(k) for k in ('titulo', 'descripcion', 'categoria', 'curso', 'requires_owned_course')
                  if request.data.get(k) not in (None, '')}
        campos.setdefault('titulo', Path(archivo.name).stem[:200])
        campos['tipo'] = 'pdf'
        campos['url'] = 'https://placeholder.invalid/pendiente.pdf'  # se reemplaza tras subir
        serializer = self.get_serializer(data=campos)
        serializer.is_valid(raise_exception=True)

        try:
            url = get_storage(kind='docs').save(f'biblioteca/{uuid.uuid4().hex}.pdf', data)
        except StorageError as exc:
            return Response({'detail': f'No se pudo subir el archivo: {exc}'}, status=status.HTTP_502_BAD_GATEWAY)

        recurso = serializer.save(url=url, size_bytes=len(data), paginas=paginas)
        return Response(self.get_serializer(recurso).data, status=status.HTTP_201_CREATED)


# Biblioteca: tope del PDF que sube el admin (el frontend valida antes).
BIBLIOTECA_PDF_MAX_BYTES = 30 * 1024 * 1024  # 30 MB


# Topes de subida (defensa del disco temporal ante llamadas directas a la API;
# el frontend valida antes). El temario es un índice pequeño; el material fuente
# suele ser un manual/libro completo y regularmente supera 25 MB.
TEMARIO_MAX_BYTES = 30 * 1024 * 1024       # 30 MB
CONTENIDO_MAX_BYTES = 300 * 1024 * 1024    # 300 MB


BOOK_EXTENSIONS = (".pdf", ".docx")


def _course_meta(data) -> tuple[dict | None, Response | None]:
    """Valida nombre/código/precio/PRO comunes a planificar, generar e importar."""
    nombre = (data.get("nombre") or "").strip()
    codigo = (data.get("codigo") or "").strip().upper()
    if not nombre or not codigo:
        return None, Response({"detail": "Se requieren 'nombre' y 'codigo'."}, status=status.HTTP_400_BAD_REQUEST)
    if len(codigo) > 10:
        return None, Response({"detail": "El código no puede superar 10 caracteres."},
                              status=status.HTTP_400_BAD_REQUEST)
    try:
        precio_unitario = int(data.get("precio_unitario"))
    except (TypeError, ValueError):
        precio_unitario = None
    is_profesional = str(data.get("is_profesional", "")).lower() in ("true", "1", "on", "yes")
    return {"nombre": nombre, "codigo": codigo, "precio_unitario": precio_unitario,
            "is_profesional": is_profesional}, None


def _save_temp_upload(uploaded, suffix: str) -> str:
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    try:
        for chunk in uploaded.chunks():
            handle.write(chunk)
    finally:
        handle.close()
    return handle.name


def _save_temp_pdf(uploaded) -> str:
    """Vuelca un archivo subido a un PDF temporal en disco y devuelve su ruta.

    PyMuPDF necesita una ruta de archivo, y el generador streamea durante un
    rato, así que persistimos la subida en vez de mantenerla en memoria.
    """
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
    try:
        for chunk in uploaded.chunks():
            handle.write(chunk)
    finally:
        handle.close()
    return handle.name


class CourseGenerateView(APIView):
    """POST /api/v1/schools/courses/generate/

    Dos modos, según el cuerpo:

    - **Desde plan (recomendado)** — JSON ``{plan, nombre, codigo, precio_unitario,
      is_profesional?, juez?, modo?, orientacion?, fuente_nombre?}`` con el plan que
      el operador revisó y aprobó (``POST courses/plan/``). Redacta cada lección
      desde su fuente exacta, audita (cifras, juez de fidelidad/cobertura, juez de
      quiz) y valida. Si hay bloqueos NO importa: el evento ``bloqueado`` entrega
      el curso para revisarlo o importarlo con ``POST courses/import/``.
      ``guardar=false`` = solo generar: no toca la BD y entrega el curso en el
      evento ``generado`` (para descargarlo e importarlo en otro entorno).
    - **Legacy** — multipart con PDFs ``temario`` + ``contenido``: la IA infiere la
      estructura (flujo antiguo, se conserva por compatibilidad).

    Responde un stream NDJSON (`application/x-ndjson`) consumido por
    `CourseGenerator.js`. Solo admin: crear cursos es una operación de back-office.
    """

    permission_classes = [IsAdmin]
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def post(self, request):
        if "plan" in request.data and not request.FILES:
            return self._post_from_plan(request)
        temario = request.FILES.get("temario")
        contenido = request.FILES.get("contenido")
        nombre = (request.data.get("nombre") or "").strip()
        codigo = (request.data.get("codigo") or "").strip().upper()

        if not temario or not contenido:
            return Response(
                {"detail": "Se requieren los PDFs 'temario' y 'contenido'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        oversized = None
        if temario.size > TEMARIO_MAX_BYTES:
            oversized = f"El temario supera el máximo de {TEMARIO_MAX_BYTES // (1024 * 1024)} MB."
        elif contenido.size > CONTENIDO_MAX_BYTES:
            oversized = f"El contenido supera el máximo de {CONTENIDO_MAX_BYTES // (1024 * 1024)} MB."
        if oversized:
            return Response({"detail": oversized}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        if not nombre or not codigo:
            return Response(
                {"detail": "Se requieren 'nombre' y 'codigo'."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if len(codigo) > 10:
            return Response(
                {"detail": "El código no puede superar 10 caracteres."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Los cursos no pueden ser gratis: el precio unitario (plan de 7 días) es
        # obligatorio y > 0. Crea el PlanCurso de 7 días al importar el curso.
        try:
            precio_unitario = int(request.data.get("precio_unitario"))
        except (TypeError, ValueError):
            precio_unitario = None
        if not precio_unitario or precio_unitario <= 0:
            return Response(
                {"detail": "El precio unitario es obligatorio y debe ser mayor a 0."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        is_profesional = str(request.data.get("is_profesional", "")).lower() in (
            "true", "1", "on", "yes",
        )
        # Sin valor => None: el pipeline auto-dimensiona el curso al tamaño del
        # libro. Con valor => techo (acotado al máximo del sistema).
        raw_max = request.data.get("max_lecciones")
        if raw_max in (None, ""):
            max_lecciones = None
        else:
            try:
                max_lecciones = max(1, min(int(raw_max), 100))
            except (TypeError, ValueError):
                max_lecciones = None
        idioma = (request.data.get("idioma") or "es").strip() or "es"
        modo = (request.data.get("modo") or "draft").strip() or "draft"
        source_name = getattr(contenido, "name", None) or f"Contenido: {nombre}"

        temario_path = _save_temp_pdf(temario)
        contenido_path = _save_temp_pdf(contenido)

        # Import diferido: mantiene los procesadores del pipeline fuera de la
        # ruta de importación del módulo de vistas.
        from content_pipeline.services.course_generator import generate_course_stream

        def stream():
            try:
                for event in generate_course_stream(
                    temario_path=temario_path,
                    contenido_path=contenido_path,
                    nombre=nombre,
                    codigo=codigo,
                    costo=precio_unitario,  # spec del pipeline → crea el plan de 7 días
                    is_profesional=is_profesional,
                    max_lecciones=max_lecciones,
                    idioma=idioma,
                    modo=modo,
                    source_name=source_name,
                    orientacion=(request.data.get("orientacion") or None),
                ):
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            finally:
                for path in (temario_path, contenido_path):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

        return _ndjson_response(stream())

    def _post_from_plan(self, request):
        from content_pipeline.services.plan_generation import generate_course_from_plan_stream, is_plan
        from content_pipeline.llm.client import default_model, draft_model

        meta, err = _course_meta(request.data)
        if err:
            return err
        if not meta["precio_unitario"] or meta["precio_unitario"] <= 0:
            return Response({"detail": "El precio unitario es obligatorio y debe ser mayor a 0."},
                            status=status.HTTP_400_BAD_REQUEST)
        plan = request.data.get("plan")
        if isinstance(plan, str):
            try:
                plan = json.loads(plan)
            except ValueError:
                plan = None
        if not is_plan(plan):
            return Response({"detail": "'plan' debe ser un plan.json con unidades y lecciones."},
                            status=status.HTTP_400_BAD_REQUEST)
        juez = str(request.data.get("juez", "true")).lower() not in ("false", "0", "off", "no")
        guardar = str(request.data.get("guardar", "true")).lower() not in ("false", "0", "off", "no")
        modo = (request.data.get("modo") or "draft").strip()
        stream = generate_course_from_plan_stream(
            plan,
            nombre=meta["nombre"],
            codigo=meta["codigo"],
            costo=meta["precio_unitario"],
            is_profesional=meta["is_profesional"],
            source_name=(request.data.get("fuente_nombre") or None),
            orientacion=(request.data.get("orientacion") or None),
            judge=juez,
            lesson_model=default_model() if modo == "final" else draft_model(),
            persist=guardar,
        )
        return _ndjson_response(json.dumps(evt, ensure_ascii=False) + "\n" for evt in stream)


def _ndjson_response(chunks):
    response = StreamingHttpResponse(chunks, content_type="application/x-ndjson")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"  # evita buffering en nginx
    return response


class CoursePlanView(APIView):
    """POST /api/v1/schools/courses/plan/ — Fase 1 del flujo recomendado (web).

    Multipart: ``contenido`` (libro PDF o DOCX), ``nombre``, ``codigo``,
    ``largo`` (corta|media|larga = granularidad), ``ia`` (true = clasifica categorías
    y nombra lecciones sin título con Haiku). Con ``ANTHROPIC_API_KEY`` los cortes
    de lección los decide la IA por tema y densidad (``plan_structure``); sin ella,
    por palabras. Devuelve ``{plan, resumen, ia, estructura}`` SIN redactar nada: el
    operador revisa/edita el plan antes de pagar la redacción (``courses/generate/``).
    """

    permission_classes = [IsAdmin]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request):
        from content_pipeline.services.course_planner import BANDAS, build_plan

        libro = request.FILES.get("contenido")
        if not libro:
            return Response({"detail": "Se requiere el libro ('contenido', PDF o DOCX)."},
                            status=status.HTTP_400_BAD_REQUEST)
        suffix = os.path.splitext(getattr(libro, "name", "") or "")[1].lower()
        if suffix not in BOOK_EXTENSIONS:
            return Response({"detail": "El libro debe ser PDF o DOCX."}, status=status.HTTP_400_BAD_REQUEST)
        if libro.size > CONTENIDO_MAX_BYTES:
            return Response({"detail": f"El libro supera el máximo de {CONTENIDO_MAX_BYTES // (1024 * 1024)} MB."},
                            status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        meta, err = _course_meta(request.data)
        if err:
            return err
        largo = (request.data.get("largo") or "media").strip()
        if largo not in BANDAS:
            return Response({"detail": f"'largo' debe ser uno de: {', '.join(BANDAS)}."},
                            status=status.HTTP_400_BAD_REQUEST)
        usar_ia = str(request.data.get("ia", "")).lower() in ("true", "1", "on", "yes")

        from content_pipeline.llm.client import LLMClient
        segmentador = None
        if LLMClient.is_available():
            from content_pipeline.services.plan_structure import LLMSegmenter
            segmentador = LLMSegmenter()

        path = _save_temp_upload(libro, suffix)
        try:
            plan = build_plan(Path(path), nombre=meta["nombre"], codigo=meta["codigo"], largo=largo,
                              is_profesional=meta["is_profesional"], segmentador=segmentador)
        except ValueError as exc:
            return Response({"detail": f"No se pudo planificar el libro: {exc}"},
                            status=status.HTTP_422_UNPROCESSABLE_ENTITY)
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass

        ia = None
        if usar_ia and LLMClient.is_available():
            from content_pipeline.llm.client import draft_model
            from content_pipeline.services.plan_enrich import enrich_plan
            client = LLMClient(model=draft_model())
            enrich_plan(plan, client=client, model=draft_model())
            ia = client.meter.as_dict()
        plan.setdefault("curso", {})["fuente_nombre"] = getattr(libro, "name", "") or ""
        # ``estructura``: costo de la IA que decidió los cortes (None = cortes por palabras).
        estructura = segmentador.client.meter.as_dict() if segmentador is not None else None
        return Response({"plan": plan, "resumen": plan.get("resumen"), "ia": ia, "estructura": estructura})


class CourseImportView(APIView):
    """POST /api/v1/schools/courses/import/ — importa un curso generado.

    JSON ``{curso: {manifest, lessons, auditoria?}, forzar?: bool}``: el curso que
    ``courses/generate/`` entregó como ``bloqueado`` (o revisado en la Brújula).
    Sin ``forzar`` aplica el mismo bloqueo que ``import_course`` (lecciones sin
    redactar, críticas del juez, claves de quiz dudosas) y responde 409 con los
    motivos. Con ``forzar`` importa igual (tras revisión humana).
    """

    permission_classes = [IsAdmin]
    parser_classes = [JSONParser]

    def post(self, request):
        from content_pipeline.exporters.django_importer import import_generated_course
        from content_pipeline.processors.validators import import_blockers

        data = request.data.get("curso")
        if not isinstance(data, dict) or not isinstance(data.get("manifest"), dict) \
                or not isinstance(data.get("lessons"), list):
            return Response({"detail": "'curso' debe ser un JSON de generate_course ({manifest, lessons})."},
                            status=status.HTTP_400_BAD_REQUEST)
        forzar = str(request.data.get("forzar", "")).lower() in ("true", "1", "on", "yes")
        bloqueos, _ = import_blockers(data)
        if bloqueos and not forzar:
            return Response({"detail": "El curso tiene bloqueos de fidelidad.", "bloqueos": bloqueos},
                            status=status.HTTP_409_CONFLICT)
        lessons = [{k: v for k, v in l.items() if k != "_source_text"} for l in data["lessons"]]
        try:
            summary, curso = import_generated_course(data["manifest"], lessons)
        except Exception as exc:  # noqa: BLE001
            return Response({"detail": f"No se pudo importar: {exc}"}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"curso": {"id": curso.id, "nombre": curso.nombre, "codigo": curso.codigo},
                         "forzado": bool(bloqueos), "bloqueos": bloqueos, "resumen": summary.as_lines()},
                        status=status.HTTP_201_CREATED)


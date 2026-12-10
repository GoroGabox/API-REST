import os
from collections import defaultdict
from django.conf import settings
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.utils.encoding import force_bytes
from django.contrib.auth.models import Group, Permission
from django.contrib.auth.password_validation import validate_password
from rest_framework import viewsets, status, permissions
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework_simplejwt.tokens import RefreshToken
from rest_framework_simplejwt.views import TokenObtainPairView
from rest_framework.generics import CreateAPIView, ListAPIView, ListCreateAPIView, RetrieveUpdateDestroyAPIView, RetrieveAPIView
from django_filters.rest_framework import DjangoFilterBackend
from .models import  Usuario, DirectorProfile, EstudianteProfile, Certificado, Prueba, PruebaEjercicio, EstudianteLeccion
from schools.models import Ejercicio, Categoria, Leccion
from sales.models import EstudianteCurso
from .serializers import  (
    UsuariorRegisterSerializer,
    UsuarioSerializer,
    AdminUsuarioCreateSerializer,
    UsuarioMeSerializer,
    LogroSerializer,
    NotificacionSerializer,
    PushTokenSerializer,
    DirectorProfileSerializer,
    EstudianteProfileSerializer,
    MyTokenObtainPairSerializer,
    CertificadoSerializer,
    CertificadoPublicoSerializer,
    PruebaSerializer,
    PruebaDetalleSerializer,
    PruebaEjercicioSerializer,
    SubmitPruebaSerializer,
    SendEmailSerializer,
    ResetPasswordSerializer,
    GroupSerializer,
    PermissionSerializer,
    EstudianteLeccionSerializer,
    EscuelaConDirectorSerializer,
)
from .permissions import (
    IsAdmin,
    IsDirector,
    IsEstudiante,
    ReadOnlyOrAdmin,
    IsAdminOrSelf,
    IsAdminOrOwnerOrDirectorOfSchool,
    is_admin,
    is_director,
    is_estudiante,
)
from .throttles import (
    LoginRateThrottle,
    PasswordResetRateThrottle,
    RegisterRateThrottle,
    TwoFAVerifyRateThrottle,
)

class UsuarioRegisterView(CreateAPIView):
    serializer_class = UsuariorRegisterSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [RegisterRateThrottle]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            user = serializer.save()
            token_serializer = MyTokenObtainPairSerializer.get_token(user)
            response_data = {
                    "refresh": str(token_serializer),
                    "access": str(token_serializer.access_token),
                }
            return Response(response_data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class UsuarioListView(ListCreateAPIView):
    """GET admin: ve todos; director: solo de su escuela; estudiante: 403.
    POST: alta de usuarios con roles/estado (solo admin)."""
    queryset = Usuario.objects.all()
    serializer_class = UsuarioSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['escuela', 'is_director', 'is_estudiante', 'is_active', 'email']

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return AdminUsuarioCreateSerializer
        return UsuarioSerializer

    def get_permissions(self):
        # Crear usuarios (con roles) queda reservado a admin.
        if self.request.method == 'POST':
            return [permissions.IsAuthenticated(), IsAdmin()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        if is_admin(user):
            return Usuario.objects.all()
        if is_director(user) and user.escuela_id:
            # Con sede (plan Pro), solo los alumnos de su sede.
            from schools.equipo import estudiantes_visibles
            return estudiantes_visibles(user, user.escuela_id)
        return Usuario.objects.none()


class UsuarioRetrieveUpdateDestroyView(RetrieveUpdateDestroyAPIView):
    queryset = Usuario.objects.all()
    serializer_class = UsuarioSerializer
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSelf]


class EscuelaConDirectorView(APIView):
    """POST /api/v1/accounts/registrar-escuela-director/ — solo admin."""
    permission_classes = [IsAdmin]

    def post(self, request):
        from . import services as _accounts_services

        serializer = EscuelaConDirectorSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()
        # Invitación "configura tu contraseña" (link, best-effort). La
        # contraseña temporal nunca viaja por correo; el admin puede
        # compartirla por otra vía si el director la necesita antes.
        _accounts_services.enviar_invitacion_password(instance['director'])
        return Response(serializer.to_representation(instance), status=status.HTTP_201_CREATED)


class BulkStudentCreateView(APIView):
    """POST /api/v1/accounts/bulk-students/ — alta masiva de estudiantes.

    Crea cuentas de estudiante ligadas a una escuela a partir de una lista de
    filas (parseadas de un CSV en el cliente). Opcionalmente envía la invitación
    "configura tu contraseña" y/o activa un curso para cada uno (consumiendo
    llaves/cupos de la escuela, salvo admin).

    Permisos:
    - director: alta en SU escuela (el campo `escuela` del body se ignora).
    - admin: debe indicar `escuela` destino; activa sin descontar saldo.
    - estudiante: 403.

    Body:
      escuela: int            (admin: requerido; director: ignorado)
      estudiantes: [{nombre, apellido, email, rut?, telefono?}, ...]
      enviar_invitacion: bool (default True)
      activar_curso: bool     (default False)
      curso_id: int           (requerido si activar_curso)
      source: 'auto'|'key'|'seat'  (default 'auto')
      days: int               (default 7)

    Respuesta 200:
      { escuela_id, resumen: {total, creados, omitidos, errores}, resultados: [...] }
    """
    permission_classes = [permissions.IsAuthenticated]
    MAX_ROWS = 500

    def post(self, request):
        import re as _re
        from django.utils.crypto import get_random_string
        from schools.models import Escuela, Curso
        from sales.services import activar_curso_para_estudiante, SinSaldoError
        from . import services as _accounts_services

        if not (is_admin(request.user) or is_director(request.user)):
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        estudiantes = request.data.get("estudiantes")
        if not isinstance(estudiantes, list) or not estudiantes:
            return Response({"detail": "estudiantes debe ser una lista no vacía."},
                            status=status.HTTP_400_BAD_REQUEST)
        if len(estudiantes) > self.MAX_ROWS:
            return Response({"detail": f"Máximo {self.MAX_ROWS} filas por carga."},
                            status=status.HTTP_400_BAD_REQUEST)

        enviar_invitacion = bool(request.data.get("enviar_invitacion", True))
        activar = bool(request.data.get("activar_curso", False))
        source = (request.data.get("source") or "auto").lower().strip()
        if source not in ("auto", "key", "seat"):
            return Response({"detail": "source debe ser 'auto', 'key' o 'seat'."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            days = int(request.data.get("days") or 7)
            if days <= 0:
                raise ValueError
        except (TypeError, ValueError):
            days = 7

        es_admin = is_admin(request.user)

        # Escuela destino.
        if es_admin:
            escuela_id = request.data.get("escuela")
            if not escuela_id:
                return Response({"detail": "Debes indicar la escuela destino."},
                                status=status.HTTP_400_BAD_REQUEST)
        else:  # director
            escuela_id = request.user.escuela_id
            if not escuela_id:
                return Response({"detail": "Tu cuenta no tiene una escuela asociada."},
                                status=status.HTTP_400_BAD_REQUEST)
        try:
            escuela = Escuela.objects.get(pk=escuela_id)
        except (Escuela.DoesNotExist, ValueError, TypeError):
            return Response({"detail": "Escuela no encontrada."}, status=status.HTTP_404_NOT_FOUND)

        # Curso a activar (opcional).
        curso = None
        if activar:
            curso_id = request.data.get("curso_id")
            if not curso_id:
                return Response({"detail": "Indica el curso a activar (curso_id)."},
                                status=status.HTTP_400_BAD_REQUEST)
            try:
                curso = Curso.objects.get(pk=curso_id)
            except (Curso.DoesNotExist, ValueError, TypeError):
                return Response({"detail": "Curso no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        email_re = _re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
        vistos = set()  # emails ya procesados en ESTE lote (evita duplicados internos)
        resultados = []
        creados = omitidos = errores = 0

        for idx, row in enumerate(estudiantes):
            fila = idx + 1
            if not isinstance(row, dict):
                errores += 1
                resultados.append({"fila": fila, "estado": "error", "detalle": "Fila con formato inválido."})
                continue

            email = (row.get("email") or "").strip().lower()
            nombre = (row.get("nombre") or "").strip()
            apellido = (row.get("apellido") or "").strip()

            if not (email and nombre and apellido):
                errores += 1
                resultados.append({"fila": fila, "email": email, "estado": "error",
                                   "detalle": "Faltan nombre, apellido o email."})
                continue
            if not email_re.match(email):
                errores += 1
                resultados.append({"fila": fila, "email": email, "estado": "error",
                                   "detalle": "Email con formato inválido."})
                continue
            if email in vistos:
                omitidos += 1
                resultados.append({"fila": fila, "email": email, "estado": "omitido",
                                   "detalle": "Email duplicado en el archivo."})
                continue
            vistos.add(email)
            if Usuario.objects.filter(email=email).exists():
                omitidos += 1
                resultados.append({"fila": fila, "email": email, "estado": "omitido",
                                   "detalle": "Ya existe una cuenta con ese email."})
                continue

            try:
                user = Usuario.objects.create_user(
                    email=email,
                    nombre=nombre,
                    apellido=apellido,
                    # Contraseña aleatoria inutilizable: el alumno define la suya
                    # vía la invitación. No se expone ni se comunica.
                    password=get_random_string(32),
                    is_estudiante=True,
                    escuela=escuela,
                    rut=(row.get("rut") or "").strip(),
                    telefono=(row.get("telefono") or "").strip(),
                )
                user.is_active = True
                user.save(update_fields=["is_active"])
            except Exception as e:  # noqa: BLE001 — se reporta por fila, no rompe el lote
                errores += 1
                resultados.append({"fila": fila, "email": email, "estado": "error",
                                   "detalle": f"No se pudo crear: {e}"})
                continue

            item = {"fila": fila, "email": email,
                    "nombre": f"{nombre} {apellido}".strip(),
                    "estado": "creado", "user_id": user.id}

            if activar and curso is not None:
                try:
                    activar_curso_para_estudiante(
                        estudiante=user, curso=curso, days=days,
                        source=source, es_admin=es_admin, escuela=escuela,
                    )
                    item["curso_activado"] = True
                except SinSaldoError as e:
                    item["curso_activado"] = False
                    item["activacion_error"] = str(e)
                except Exception as e:  # noqa: BLE001
                    item["curso_activado"] = False
                    item["activacion_error"] = str(e)

            if enviar_invitacion:
                try:
                    _accounts_services.enviar_invitacion_password(user)
                    item["invitacion"] = "enviada"
                except Exception:
                    item["invitacion"] = "error"

            creados += 1
            resultados.append(item)

        return Response({
            "escuela_id": escuela.id,
            "resumen": {"total": len(estudiantes), "creados": creados,
                        "omitidos": omitidos, "errores": errores},
            "resultados": resultados,
        }, status=status.HTTP_200_OK)


class MyTokenObtainPairView(TokenObtainPairView):
    serializer_class = MyTokenObtainPairSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [LoginRateThrottle]

class DirectorProfileViewSet(viewsets.ModelViewSet):
    queryset = DirectorProfile.objects.all()
    serializer_class = DirectorProfileSerializer
    permission_classes = [IsAdmin]


class EstudianteProfileViewSet(viewsets.ModelViewSet):
    queryset = EstudianteProfile.objects.all()
    serializer_class = EstudianteProfileSerializer
    permission_classes = [IsAdmin]

class LogOutAPIView(APIView):
    def post(self, request, format=None):
        try:
            refresh_token = request.data.get('refresh')
            token_obj = RefreshToken(refresh_token)
            token_obj.blacklist()
            return Response(status=status.HTTP_200_OK)
        except Exception:
            return Response(status=status.HTTP_400_BAD_REQUEST)

#cambiar links de retorno
class PasswordResetRequestView(APIView):
    serializer_class = SendEmailSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [PasswordResetRateThrottle]

    def post(self, request, *args, **kwargs):
        email = (request.data.get('email') or '').strip()
        if not email:
            return Response({"error": "Ingresa tu correo electrónico."}, status=status.HTTP_400_BAD_REQUEST)

        # Respuesta idéntica exista o no la cuenta: no revelar qué emails están
        # registrados (enumeración de usuarios). Fallos de envío tampoco se
        # exponen (fail_silently) para no distinguir por status.
        user = Usuario.objects.filter(email__iexact=email).first()
        if user:
            uid = urlsafe_base64_encode(force_bytes(user.id))
            token = default_token_generator.make_token(user)
            frontend_url = os.getenv('FRONTEND_URL', 'http://localhost:3000').rstrip('/')
            password_reset_link = f'{frontend_url}/change-password?uidb64={uid}&token={token}'

            send_mail(
                subject='Restablecimiento de contraseña',
                message='Sigue este enlace para restablecer tu contraseña: {}'.format(password_reset_link),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[user.email],
                fail_silently=True,
            )
        return Response(
            {"mensaje": "Si el correo está registrado, te enviamos instrucciones para restablecer tu contraseña."},
            status=status.HTTP_200_OK,
        )

class PasswordResetInviteView(APIView):
    """POST /api/v1/accounts/password-reset-invite/<user_id>/

    Genera un enlace de reset y lo envía por email al usuario indicado.
    Pensado para el flujo director/admin: tras crear/vincular un estudiante,
    disparar este endpoint para que el usuario defina su propia password
    sin exponer credenciales temporales.

    Permisos:
    - admin: cualquier usuario.
    - director: solo estudiantes de su escuela.
    - estudiante: 403.
    """
    permission_classes = [permissions.IsAuthenticated]
    COOLDOWN_SECONDS = 60

    def post(self, request, user_id):
        if not (is_admin(request.user) or is_director(request.user)):
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        try:
            target = Usuario.objects.get(pk=user_id)
        except Usuario.DoesNotExist:
            return Response({"detail": "Usuario no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        if is_director(request.user):
            if target.escuela_id != request.user.escuela_id:
                return Response({"detail": "No autorizado sobre ese usuario."}, status=status.HTTP_403_FORBIDDEN)
            if target.is_staff or target.is_superuser or target.is_director:
                return Response({"detail": "No autorizado sobre ese usuario."}, status=status.HTTP_403_FORBIDDEN)

        # Cooldown anti-spam por destinatario. Evita reenviar el mismo correo en
        # ráfaga (doble clic o abuso). Usa el framework de cache; para varios
        # workers conviene un backend compartido (Redis/Memcached).
        import time
        from django.core.cache import cache
        cache_key = f"cred_resend:{target.id}"
        last = cache.get(cache_key)
        now = time.time()
        if last is not None and (now - last) < self.COOLDOWN_SECONDS:
            retry = int(self.COOLDOWN_SECONDS - (now - last)) + 1
            return Response(
                {"detail": f"Espera {retry}s antes de reenviar las credenciales.", "retry_after": retry},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
            )
        cache.set(cache_key, now, self.COOLDOWN_SECONDS)

        from . import services as _accounts_services
        try:
            _accounts_services.enviar_invitacion_password(target)
        except Exception:
            pass

        return Response(
            {"status": "sent", "user_id": target.id, "email": target.email},
            status=status.HTTP_200_OK,
        )


class CustomPasswordResetConfirmView(APIView):
    permission_classes = [permissions.AllowAny]
    serializer_class = ResetPasswordSerializer
    throttle_classes = [PasswordResetRateThrottle]

    def post(self, request, *args, **kwargs):
        try:
            uid = urlsafe_base64_decode(request.data.get('uid')).decode()
            user = Usuario.objects.get(pk=uid)
            token = default_token_generator.check_token(user, request.data.get('token'))

            if user is not None and token:
                serializer = self.serializer_class(data=request.data, context={'user': user})
                serializer.is_valid(raise_exception=True)

                # Establecer la nueva contraseña
                new_password = serializer.validated_data['new_password']
                user.set_password(new_password)
                user.save()
                return Response({"mensaje": "La contraseña ha sido restablecida con éxito."}, status=status.HTTP_200_OK)
            else:
                return Response({"error": "El enlace de restablecimiento no es válido o ha expirado."}, status=status.HTTP_400_BAD_REQUEST)
        except (TypeError, ValueError, OverflowError, Usuario.DoesNotExist):
            return Response({"error": "Ha ocurrido un error al procesar la solicitud."}, status=status.HTTP_400_BAD_REQUEST)

def _scope_by_estudiante(qs, user, estudiante_field='estudiante'):
    """Filtra queryset según rol: admin todo; estudiante solo propios; director solo su escuela."""
    if is_admin(user):
        return qs
    if is_estudiante(user):
        return qs.filter(**{estudiante_field: user})
    if is_director(user):
        return qs.filter(**{f'{estudiante_field}__escuela_id': user.escuela_id})
    return qs.none()


class CertificadoViewSet(viewsets.ModelViewSet):
    queryset = Certificado.objects.all()
    serializer_class = CertificadoSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['estudiante', 'curso', 'fecha_emision']
    permission_classes = [permissions.IsAuthenticated, IsAdminOrOwnerOrDirectorOfSchool]

    def get_queryset(self):
        return _scope_by_estudiante(Certificado.objects.all(), self.request.user)


class PruebaViewSet(viewsets.ModelViewSet):
    queryset = Prueba.objects.all()
    serializer_class = PruebaSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['estudiante', 'fecha', 'aprobado']
    permission_classes = [permissions.IsAuthenticated, IsAdminOrOwnerOrDirectorOfSchool]

    def get_queryset(self):
        return _scope_by_estudiante(Prueba.objects.all(), self.request.user)


class PruebaEjercicioViewSet(viewsets.ModelViewSet):
    queryset = PruebaEjercicio.objects.all()
    serializer_class = PruebaEjercicioSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['prueba', 'ejercicio']
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return _scope_by_estudiante(
            PruebaEjercicio.objects.all(), self.request.user,
            estudiante_field='prueba__estudiante',
        )

class GroupViewSet(viewsets.ModelViewSet):
    """Gestión de Grupos — solo admin."""
    queryset = Group.objects.all()
    serializer_class = GroupSerializer
    permission_classes = [IsAdmin]


class PermissionViewSet(viewsets.ReadOnlyModelViewSet):
    """Lectura de permisos — solo admin."""
    queryset = Permission.objects.all()
    serializer_class = PermissionSerializer
    permission_classes = [IsAdmin]


class EstudianteLeccionViewSet(viewsets.ModelViewSet):
    queryset = EstudianteLeccion.objects.all()
    serializer_class = EstudianteLeccionSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["estudiante", "curso", "leccion"]
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = EstudianteLeccion.objects.select_related("estudiante", "curso", "leccion")
        return _scope_by_estudiante(qs, self.request.user)

    def create(self, request, *args, **kwargs):
        """POST idempotente.

        Si el estudiante ya tiene un registro para la lección, devolvemos
        el existente con HTTP 200 (no duplicamos). Sólo la primera vez se
        crea uno nuevo (HTTP 201). La DB también lo enforce vía
        `UniqueConstraint(estudiante, leccion)`.

        Implementación: el lookup de existencia se hace ANTES de pasar
        por `serializer.is_valid()` porque el `UniqueTogetherValidator`
        del serializer rechazaría duplicados con 400 antes de poder
        decidir si responder idempotentemente.
        """
        data = request.data
        leccion_id = data.get("leccion")

        # Estudiante: ignora `estudiante` del body y usa request.user.
        if is_estudiante(request.user):
            estudiante_id = request.user.id
        else:
            estudiante_id = data.get("estudiante")

        if not leccion_id or not estudiante_id:
            return Response(
                {"detail": "estudiante y leccion son requeridos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing = EstudianteLeccion.objects.filter(
            estudiante_id=estudiante_id, leccion_id=leccion_id,
        ).first()
        if existing is not None:
            return Response(
                self.get_serializer(existing).data,
                status=status.HTTP_200_OK,
            )

        # No existe: validar con serializer (sin disparar uniqueness, porque ya
        # confirmamos que no hay duplicado) y crear.
        payload = dict(data)
        payload["estudiante"] = estudiante_id
        serializer = self.get_serializer(data=payload)
        serializer.is_valid(raise_exception=True)
        instance = serializer.save()

        return Response(
            self.get_serializer(instance).data,
            status=status.HTTP_201_CREATED,
        )

from . import services as accounts_services


def _categoria_de_prueba(tipo, categoria_id):
    """Categoría de la Sesión Temática para registrarla en la Prueba (analítica)."""
    if tipo != 'categoria' or not categoria_id:
        return None
    from schools.models import Categoria as _Categoria
    try:
        return _Categoria.objects.filter(pk=int(categoria_id)).first()
    except (TypeError, ValueError):
        return None


class GenerarPruebaView(APIView):
    """
    POST /api/pruebas/generar
    Body:
    {
      "tipo": "completa" | "rapida" | "categoria",
      "categoria_id": 123  # requerido solo si tipo="categoria"
    }

    Respuesta:
    {
      "prueba_id": int,
      "tipo": str,
      "preguntas": [
        {
          "id": int,
          "pregunta": str,
          "imagen": str,
          "opciones": {
            "a": str | null,
            "b": str | null,
            "c": str | null,
            "d": str | null,
            "e": str | null,
            "f": str | null
          },
          "categoria_id": int,
          "curso_id": int | null,
          "leccion_id": int | null
        }, ...
      ],
      "total": int
    }
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        tipo = request.data.get('tipo')
        categoria_id = request.data.get('categoria_id')
        modalidad = (request.data.get('modalidad') or 'practica').lower().strip()
        if modalidad not in ('practica', 'evaluacion'):
            return Response({"detail": "modalidad debe ser 'practica' o 'evaluacion'."}, status=status.HTTP_400_BAD_REQUEST)

        curso = None
        curso_id = request.data.get('curso_id')
        if curso_id:
            from schools.models import Curso as _Curso
            try:
                curso = _Curso.objects.get(pk=curso_id)
            except _Curso.DoesNotExist:
                return Response({"detail": "Curso no existe."}, status=status.HTTP_404_NOT_FOUND)

        tipo_norm = (tipo or '').lower().strip()
        es_examen_final = tipo_norm == 'completa' and modalidad == 'evaluacion' and curso is not None

        # Examen Final del curso: valida elegibilidad antes de generar (curso ya
        # completado, plazo vencido o lecciones pendientes). No hay espera
        # entre intentos.
        if es_examen_final:
            elig = accounts_services.elegibilidad_examen_final(request.user, curso)
            if not elig['puede']:
                mensajes = {
                    'curso_completado': 'Ya aprobaste y completaste este curso.',
                    'plazo_vencido': 'El plazo para rendir el examen de este curso ya venció.',
                    'lecciones_pendientes': 'Completa todas las lecciones del curso para rendir el examen final.',
                }
                return Response({
                    'detail': mensajes.get(elig['razon'], 'No puedes rendir el examen ahora.'),
                    'razon': elig['razon'],
                    'expira_en': elig['expira_en'],
                }, status=status.HTTP_403_FORBIDDEN)

        # Selección de preguntas: el examen final SOLO usa preguntas del curso;
        # el resto usa el banco general (round-robin / por categoría).
        if es_examen_final:
            ejercicios, error = accounts_services.seleccionar_ejercicios_de_curso(
                curso, escuela_id=request.user.escuela_id)
        else:
            ejercicios, error = accounts_services.seleccionar_ejercicios(tipo, categoria_id)
        if error:
            return Response({"detail": error.detail}, status=error.status)

        # Iniciar pruebas no consume recursos: los clientes pagan por acceso
        # al generador y la energía como recurso limitado fue eliminada.
        prueba = accounts_services.crear_prueba_con_ejercicios(
            request.user, ejercicios,
            tipo=tipo.lower().strip(),
            modalidad=modalidad,
            curso=curso,
            categoria=_categoria_de_prueba(tipo_norm, categoria_id),
        )

        return Response({
            "prueba_id": prueba.id,
            "tipo": prueba.tipo,
            "modalidad": prueba.modalidad,
            "curso_id": prueba.curso_id,
            "preguntas": accounts_services.serializar_preguntas_publicas(ejercicios),
            "total": len(ejercicios),
        }, status=status.HTTP_201_CREATED)


class SubmitPruebaView(APIView):
    """POST /api/v1/accounts/tests/<prueba_id>/submit/

    Body: { "respuestas": { pregunta_id: opcion_key ('a'..'f') } }

    Devuelve: aprobado, score, total_correctas, detalles[].
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, prueba_id):
        try:
            prueba = Prueba.objects.select_related('estudiante', 'curso').get(pk=prueba_id)
        except Prueba.DoesNotExist:
            return Response({"detail": "Prueba no encontrada."}, status=status.HTTP_404_NOT_FOUND)

        # Solo el dueño o admin pueden enviar.
        if not is_admin(request.user) and prueba.estudiante_id != request.user.id:
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        serializer = SubmitPruebaSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        respuestas_raw = serializer.validated_data['respuestas']
        respuestas = {int(k): v for k, v in respuestas_raw.items()}

        try:
            resultado = accounts_services.submit_prueba(prueba, respuestas)
        except ValueError as e:
            return Response({"detail": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        # Si el signal emitió un certificado, exponerlo.
        prueba.refresh_from_db()
        cert = Certificado.objects.filter(prueba=prueba).first()
        if cert:
            resultado['certificado'] = {
                'id': cert.id, 'codigo': str(cert.codigo),
                'fecha_emision': cert.fecha_emision,
            }
        resultado['prueba'] = PruebaDetalleSerializer(prueba).data
        return Response(resultado, status=status.HTTP_200_OK)


class QuizLeccionView(APIView):
    """POST /api/v1/accounts/lessons/<leccion_id>/quiz/[?categoria=<id>]

    Arma el quiz de una lección tipo quiz desde el banco de ejercicios de su
    unidad (`PREGUNTAS_QUIZ_UNIDAD` al azar, uno por grupo de variantes).
    - 201 {fuente: "banco", prueba_id, preguntas (sin clave), total, aprobacion}
      → se entrega con `tests/<prueba_id>/submit/`; si aprueba, la lección
      queda completada en el servidor.
    - 200 {fuente: "embebido"} si la unidad no tiene banco suficiente: el
      cliente usa las preguntas de `Leccion.contenido`, como antes.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, leccion_id):
        from schools.models import Leccion as _Leccion
        from sales.services import tiene_acceso_a_curso
        leccion = (_Leccion.objects.select_related('unidad', 'curso')
                   .filter(pk=leccion_id).first())
        if leccion is None:
            return Response({"detail": "Lección no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        if leccion.tipo != 'quiz':
            return Response({"detail": "La lección no es un quiz."}, status=status.HTTP_400_BAD_REQUEST)
        if not is_admin(request.user) and not tiene_acceso_a_curso(request.user, leccion.curso_id):
            return Response({"detail": "No tienes acceso a este curso.", "razon": "sin_acceso"},
                            status=status.HTTP_403_FORBIDDEN)
        categoria_id = request.query_params.get('categoria') or request.data.get('categoria_id')
        try:
            categoria_id = int(categoria_id) if categoria_id else None
        except (TypeError, ValueError):
            return Response({"detail": "categoria inválida."}, status=status.HTTP_400_BAD_REQUEST)

        prueba, ejercicios = accounts_services.generar_quiz_unidad(request.user, leccion, categoria_id)
        if prueba is None:
            return Response({"fuente": "embebido"}, status=status.HTTP_200_OK)
        return Response({
            "fuente": "banco",
            "prueba_id": prueba.id,
            "leccion_id": leccion.id,
            "preguntas": accounts_services.serializar_preguntas_publicas(ejercicios),
            "total": len(ejercicios),
            "aprobacion": float(accounts_services.APROBACION_QUIZ_PCT),
        }, status=status.HTTP_201_CREATED)


class MisPruebasView(ListAPIView):
    """GET /api/v1/accounts/me/tests/ — historial del estudiante (sin quizzes de unidad)."""
    serializer_class = PruebaDetalleSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return (Prueba.objects.filter(estudiante=self.request.user)
                .exclude(tipo='quiz').order_by('-fecha', '-id'))


class MisPruebasDetalleView(APIView):
    """GET /api/v1/accounts/me/tests/<prueba_id>/ — detalle con respuestas."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, prueba_id):
        try:
            prueba = (
                Prueba.objects
                .prefetch_related('items__ejercicio')
                .get(pk=prueba_id)
            )
        except Prueba.DoesNotExist:
            return Response({"detail": "Prueba no encontrada."}, status=status.HTTP_404_NOT_FOUND)

        if not is_admin(request.user) and prueba.estudiante_id != request.user.id:
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        detalles = []
        for item in prueba.items.all():
            correctas_ord = sorted(accounts_services._claves_correctas(item.ejercicio))
            detalles.append({
                "pregunta_id": item.ejercicio_id,
                "pregunta": item.ejercicio.pregunta,
                "respuesta_estudiante": item.respuesta_estudiante,
                "correcta": item.correcta,
                # Back-compat: key única (None si multi) + lista completa.
                "opcion_correcta": correctas_ord[0] if len(correctas_ord) == 1 else None,
                "opciones_correctas": correctas_ord,
                "multiple": bool(getattr(item.ejercicio, 'multiple', False)),
                "explicacion": item.ejercicio.explicacion or "",
            })
        return Response({
            "prueba": PruebaDetalleSerializer(prueba).data,
            "respuestas": detalles,
        })


class SocialLoginGoogleView(APIView):
    """POST /api/v1/accounts/social/google/  Body: { id_token }"""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from . import social
        id_token = (request.data.get('id_token') or '').strip()
        if not id_token:
            return Response({"detail": "id_token requerido."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            payload = social.verify_google_id_token(id_token)
        except social.SocialAuthError as e:
            return Response({"detail": str(e)}, status=status.HTTP_401_UNAUTHORIZED)
        user, _created = social.obtener_o_crear_usuario_social(payload)
        return Response(social.emitir_jwt_para_usuario(user), status=status.HTTP_200_OK)


class SocialLoginAppleView(APIView):
    """POST /api/v1/accounts/social/apple/  Body: { identity_token }"""
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        from . import social
        token = (request.data.get('identity_token') or '').strip()
        if not token:
            return Response({"detail": "identity_token requerido."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            payload = social.verify_apple_identity_token(token)
        except social.SocialAuthError as e:
            return Response({"detail": str(e)}, status=status.HTTP_401_UNAUTHORIZED)
        user, _created = social.obtener_o_crear_usuario_social(payload)
        return Response(social.emitir_jwt_para_usuario(user), status=status.HTTP_200_OK)


class MeView(APIView):
    """GET /api/v1/accounts/me/ — perfil + stats. PATCH para actualizar perfil."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(UsuarioMeSerializer(request.user).data)

    def patch(self, request):
        serializer = UsuarioSerializer(request.user, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(UsuarioMeSerializer(request.user).data)


class MeStatsView(APIView):
    """GET /api/v1/accounts/me/stats/ — solo el bloque de gamificación."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from . import gamification
        u = request.user
        u.refresh_from_db()
        nivel = gamification.nivel_para_xp(u.xp)
        return Response({
            'xp': u.xp,
            **nivel,
            'streak_current': u.streak_current,
            'streak_longest': u.streak_longest,
            'streak_frozen_until': u.streak_frozen_until,
            'last_active_date': u.last_active_date,
        })


class TwoFASetupView(APIView):
    """POST /api/v1/accounts/me/2fa/setup/ — inicia el enrolamiento 2FA.

    Genera (o regenera) un secreto TOTP pendiente y devuelve la URI de
    aprovisionamiento + un QR PNG (data URI) para escanear con la app
    autenticadora. NO activa 2FA todavía: eso ocurre al verificar un código
    válido en `TwoFAVerifyView`.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        import base64
        import io
        import pyotp
        import qrcode

        user = request.user
        if user.is_2fa_enabled:
            return Response(
                {"detail": "La autenticación en dos pasos ya está activada."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        secret = pyotp.random_base32()
        user.totp_secret = secret
        user.save(update_fields=["totp_secret"])

        issuer = getattr(settings, "TOTP_ISSUER", "AutoTest")
        otpauth_uri = pyotp.TOTP(secret).provisioning_uri(
            name=user.email, issuer_name=issuer
        )

        img = qrcode.make(otpauth_uri)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        qr_data_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()

        return Response(
            {"secret": secret, "otpauth_uri": otpauth_uri, "qr": qr_data_uri},
            status=status.HTTP_200_OK,
        )


class TwoFAVerifyView(APIView):
    """POST /api/v1/accounts/me/2fa/verify/ {code} — activa 2FA.

    Valida el código de 6 dígitos contra el secreto pendiente. Solo entonces
    marca `is_2fa_enabled=True`.
    """
    permission_classes = [permissions.IsAuthenticated]
    throttle_classes = [TwoFAVerifyRateThrottle]

    def post(self, request):
        import pyotp

        user = request.user
        code = str(request.data.get("code") or "").strip()

        if not user.totp_secret:
            return Response(
                {"detail": "Primero inicia la configuración de 2FA."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not code:
            return Response(
                {"detail": "Ingresa el código de 6 dígitos."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not pyotp.TOTP(user.totp_secret).verify(code, valid_window=1):
            return Response(
                {"detail": "Código inválido o expirado. Intenta nuevamente."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from .twofa import generate_recovery_codes
        plain_codes, hashed_codes = generate_recovery_codes()

        user.is_2fa_enabled = True
        user.totp_recovery_codes = hashed_codes
        user.save(update_fields=["is_2fa_enabled", "totp_recovery_codes"])
        return Response(
            {
                "detail": "Autenticación en dos pasos activada.",
                "is_2fa_enabled": True,
                # Se muestran UNA sola vez: el usuario debe guardarlos ahora.
                "recovery_codes": plain_codes,
            },
            status=status.HTTP_200_OK,
        )


class TwoFADisableView(APIView):
    """POST /api/v1/accounts/me/2fa/disable/ {code} — desactiva 2FA.

    Exige un código válido (o, si el secreto ya se perdió, permite limpiar el
    estado) antes de desactivar, para que un tercero con la sesión abierta no la
    apague trivialmente.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        import pyotp

        user = request.user
        if not user.is_2fa_enabled:
            return Response(
                {"detail": "La autenticación en dos pasos no está activada."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        code = str(request.data.get("code") or "").strip()
        # Acepta TOTP o un código de recuperación (para quien perdió su app y
        # entró con un código de recuperación).
        from .twofa import consume_recovery_code
        ok = bool(code) and (
            pyotp.TOTP(user.totp_secret).verify(code, valid_window=1)
            or consume_recovery_code(user, code)
        )
        if not ok:
            return Response(
                {"detail": "Código inválido. No se desactivó 2FA."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user.is_2fa_enabled = False
        user.totp_secret = ""
        user.totp_recovery_codes = []
        user.save(update_fields=["is_2fa_enabled", "totp_secret", "totp_recovery_codes"])
        return Response(
            {"detail": "Autenticación en dos pasos desactivada.", "is_2fa_enabled": False},
            status=status.HTTP_200_OK,
        )


class TwoFARecoveryRegenerateView(APIView):
    """POST /api/v1/accounts/me/2fa/recovery-codes/ {code} — regenera códigos.

    Exige un TOTP válido (el usuario tiene su app a mano) e invalida los códigos
    anteriores. Devuelve el nuevo set en texto plano una sola vez.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        import pyotp
        from .twofa import generate_recovery_codes

        user = request.user
        if not user.is_2fa_enabled or not user.totp_secret:
            return Response(
                {"detail": "La autenticación en dos pasos no está activada."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        code = str(request.data.get("code") or "").strip()
        if not code or not pyotp.TOTP(user.totp_secret).verify(code, valid_window=1):
            return Response(
                {"detail": "Código inválido. No se regeneraron los códigos."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        plain_codes, hashed_codes = generate_recovery_codes()
        user.totp_recovery_codes = hashed_codes
        user.save(update_fields=["totp_recovery_codes"])
        return Response({"recovery_codes": plain_codes}, status=status.HTTP_200_OK)


class TwoFAAdminDisableView(APIView):
    """POST /api/v1/accounts/users/<user_id>/2fa/disable/ — reset por admin.

    Red de seguridad: desactiva 2FA de un usuario que perdió su app y sus
    códigos de recuperación. Solo admin.
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, user_id):
        if not is_admin(request.user):
            return Response({"detail": "Solo un administrador puede hacer esto."},
                            status=status.HTTP_403_FORBIDDEN)
        try:
            target = Usuario.objects.get(pk=user_id)
        except Usuario.DoesNotExist:
            return Response({"detail": "Usuario no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        target.is_2fa_enabled = False
        target.totp_secret = ""
        target.totp_recovery_codes = []
        target.save(update_fields=["is_2fa_enabled", "totp_secret", "totp_recovery_codes"])
        return Response(
            {"detail": "2FA desactivada para el usuario.", "user_id": target.id, "is_2fa_enabled": False},
            status=status.HTTP_200_OK,
        )


class PushTokensView(APIView):
    """POST /api/v1/accounts/me/push-token/    registra/actualiza token
    DELETE /api/v1/accounts/me/push-token/<token>/   elimina
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from .models import PushToken
        token = (request.data.get('token') or '').strip()
        platform = (request.data.get('platform') or 'expo').strip()
        if not token:
            return Response({"detail": "token requerido."}, status=status.HTTP_400_BAD_REQUEST)
        obj, _ = PushToken.objects.update_or_create(
            token=token,
            defaults={'usuario': request.user, 'platform': platform},
        )
        return Response(PushTokenSerializer(obj).data, status=status.HTTP_200_OK)


class PushTokenDeleteView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, token):
        from .models import PushToken
        deleted, _ = PushToken.objects.filter(usuario=request.user, token=token).delete()
        if not deleted:
            return Response({"detail": "Token no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class NotificacionesView(ListAPIView):
    """GET /api/v1/accounts/me/notifications/?unread=true"""
    serializer_class = NotificacionSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        qs = self.request.user.notificaciones.all()
        if (self.request.query_params.get('unread') or '').lower() == 'true':
            qs = qs.filter(read_at__isnull=True)
        return qs


class NotificacionMarcarLeidaView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, pk):
        from django.utils import timezone as _tz
        updated = request.user.notificaciones.filter(pk=pk, read_at__isnull=True).update(read_at=_tz.now())
        if not updated:
            return Response({"detail": "No encontrada o ya leída."}, status=status.HTTP_404_NOT_FOUND)
        return Response({"ok": True})


class NotificacionesMarcarTodasView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from django.utils import timezone as _tz
        n = request.user.notificaciones.filter(read_at__isnull=True).update(read_at=_tz.now())
        return Response({"marcadas": n})


class MeAchievementsView(APIView):
    """GET /api/v1/accounts/me/achievements/ — catálogo + flag earned."""
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        from .gamification import LOGROS_CATALOGO
        from .models import UsuarioLogro

        obtenidos = {
            ul.logro.slug: ul.obtenido_en
            for ul in UsuarioLogro.objects.filter(usuario=request.user).select_related('logro')
        }
        items = []
        for slug, meta in LOGROS_CATALOGO.items():
            items.append({
                'slug': slug,
                'nombre': meta['nombre'],
                'descripcion': meta['descripcion'],
                'icono': meta['icono'],
                'obtenido_en': obtenidos.get(slug),
                'earned': slug in obtenidos,
            })
        return Response(LogroSerializer(items, many=True).data)


class MisCertificadosView(ListAPIView):
    """GET /api/v1/accounts/me/certificates/ — certificados del estudiante."""
    serializer_class = CertificadoSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Certificado.objects.filter(estudiante=self.request.user).order_by('-fecha_emision', '-id')


class ExamenFinalElegibilidadView(APIView):
    """GET /api/v1/accounts/me/courses/<curso_id>/final-exam/

    Estado del examen final del curso para el estudiante: si puede rendir,
    la razón si no (curso completado / plazo vencido / lecciones pendientes),
    progreso de lecciones y nº real de preguntas. Sin espera entre intentos.
    Alimenta el estado del botón "Prueba Final".
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, curso_id):
        from schools.models import Curso
        try:
            curso = Curso.objects.get(pk=curso_id)
        except Curso.DoesNotExist:
            return Response({"detail": "Curso no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        return Response(accounts_services.elegibilidad_examen_final(request.user, curso))


class MisExamenesFinalesView(APIView):
    """GET /api/v1/accounts/me/final-exams/

    Un ítem por curso inscrito con la elegibilidad de su examen final (misma
    forma que `me/courses/<id>/final-exam/` + `curso_id/curso_nombre/curso_slug`).
    Alimenta el modo "Prueba final {curso} real" del Gimnasio.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(accounts_services.examenes_finales_de(request.user))


class MisTemasView(APIView):
    """GET /api/v1/accounts/me/temas/

    Nivel del estudiante por tema de la Sesión Temática ('reforzar' /
    'progreso' / 'dominado' / null) y el tema recomendado. Sin porcentajes ni
    conteos. Alimenta el selector de temas del Gimnasio y la app.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        return Response(accounts_services.niveles_por_tema(request.user))


class VerifyCertificadoView(APIView):
    """GET /api/v1/accounts/certificates/<codigo>/verify/ — público (QR scan)."""
    permission_classes = [permissions.AllowAny]

    def get(self, request, codigo):
        try:
            cert = Certificado.objects.select_related('estudiante', 'curso').get(codigo=codigo)
        except (Certificado.DoesNotExist, ValueError):
            return Response({"valid": False, "detail": "Código no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        return Response({
            "valid": True,
            **CertificadoPublicoSerializer(cert).data,
        })


class GenerarPruebaGratisView(APIView):
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        tipo = request.data.get('tipo')
        categoria_id = request.data.get('categoria_id')

        ejercicios, error = accounts_services.seleccionar_ejercicios(tipo, categoria_id)
        if error:
            return Response({"detail": error.detail}, status=error.status)

        return Response({
            "tipo": tipo.lower().strip(),
            "preguntas": accounts_services.serializar_preguntas_publicas(ejercicios),
            "total": len(ejercicios),
        }, status=status.HTTP_201_CREATED)


class CalificarPruebaGratisView(APIView):
    """Corrige una práctica pública SIN persistir (sin login).

    La práctica gratuita no crea `Prueba` (usuario anónimo), así que no puede
    usar el submit autoritativo. Esta vista corrige en el servidor a partir de
    los ids de ejercicio + la selección del alumno, sin exponer la clave en el
    payload de las preguntas. Body: `{ respuestas: { ejercicio_id: 'a' | ['a','b'] } }`.
    """
    permission_classes = [permissions.AllowAny]

    def post(self, request):
        respuestas = request.data.get('respuestas')
        if not isinstance(respuestas, dict):
            return Response(
                {"detail": "respuestas debe ser un objeto { ejercicio_id: selección }."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        resultado = accounts_services.corregir_seleccion_libre(respuestas)
        return Response(resultado, status=status.HTTP_200_OK)


class ProgresoEstudiantesView(APIView):
    """Progreso agregado de estudiantes por escuela.

    Admin: cualquier escuela. Director: solo la suya. Estudiante: 403.
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, escuela_id):
        # Alcance: admin todo; director su escuela (o su sede, plan Pro);
        # ver schools.equipo.
        from schools.equipo import estudiantes_visibles
        visibles = estudiantes_visibles(request.user, escuela_id)
        if visibles is None:
            return Response({"detail": "No autorizado para esa escuela."}, status=status.HTTP_403_FORBIDDEN)

        curso_id = request.query_params.get("curso_id")
        try:
            curso_id_int = int(curso_id) if curso_id else None
        except (TypeError, ValueError):
            return Response({"detail": "curso_id inválido."}, status=status.HTTP_400_BAD_REQUEST)

        estudiantes_qs = visibles
        if curso_id_int is not None:
            estudiantes_qs = estudiantes_qs.filter(
                id__in=EstudianteCurso.objects.filter(curso_id=curso_id_int).values("estudiante_id")
            )

        estudiante_ids = list(estudiantes_qs.values_list("id", flat=True))
        if not estudiante_ids:
            return Response([], status=status.HTTP_200_OK)

        # Cursos inscritos por estudiante (filtrados a curso_id si vino).
        ec_qs = EstudianteCurso.objects.filter(estudiante_id__in=estudiante_ids)
        if curso_id_int is not None:
            ec_qs = ec_qs.filter(curso_id=curso_id_int)

        cursos_por_estudiante = defaultdict(set)
        for est_pk, curso_pk in ec_qs.values_list("estudiante_id", "curso_id"):
            cursos_por_estudiante[est_pk].add(curso_pk)

        todos_cursos = {c for cs in cursos_por_estudiante.values() for c in cs}

        # Lecciones por curso según el plan de estudio de la escuela (o el
        # curso base) → contar una sola vez.
        from schools.plan_estudio import lecciones_visibles_por_curso
        leccion_pk_por_curso = {
            c: set(ids) for c, ids in lecciones_visibles_por_curso(todos_cursos, int(escuela_id)).items()
        }
        lecciones_por_curso = {c: len(ids) for c, ids in leccion_pk_por_curso.items()}
        curso_de_leccion = {lid: c for c, ids in leccion_pk_por_curso.items() for lid in ids}

        # Lecciones vistas distintas (estudiante, curso, leccion) en una sola consulta.
        vistas_qs = (
            EstudianteLeccion.objects
            .filter(estudiante_id__in=estudiante_ids, leccion_id__in=list(curso_de_leccion))
            .values_list("estudiante_id", "leccion_id")
            .distinct()
        )
        vistas_por_estudiante_curso = defaultdict(set)
        for est_pk, leccion_pk in vistas_qs:
            vistas_por_estudiante_curso[(est_pk, curso_de_leccion[leccion_pk])].add(leccion_pk)

        # Solo el examen final del curso mide progreso: la práctica del
        # Gimnasio se registra pero no cuenta aquí.
        from django.db.models import Count, Q
        finales_qs = Prueba.objects.examenes_finales().filter(
            estudiante_id__in=estudiante_ids, completada_en__isnull=False,
        )
        if curso_id_int is not None:
            finales_qs = finales_qs.filter(curso_id=curso_id_int)
        pruebas_agg = (
            finales_qs
            .values("estudiante_id")
            .annotate(total=Count("id"), aprobadas=Count("id", filter=Q(aprobado=True)))
        )
        pruebas_por_estudiante = {p["estudiante_id"]: (p["total"], p["aprobadas"]) for p in pruebas_agg}

        respuesta = []
        for est in estudiantes_qs:
            cursos = cursos_por_estudiante.get(est.id, set())
            total_lecciones = sum(lecciones_por_curso.get(c, 0) for c in cursos)
            lecciones_vistas = sum(
                len(vistas_por_estudiante_curso.get((est.id, c), set()) & leccion_pk_por_curso.get(c, set()))
                for c in cursos
            )
            progreso_pct = round((lecciones_vistas / total_lecciones) * 100) if total_lecciones else 0

            total_p, aprobadas = pruebas_por_estudiante.get(est.id, (0, 0))
            aprobacion_pct = round((aprobadas / total_p) * 100) if total_p else 0

            respuesta.append({
                "id": est.id,
                "nombre": f"{est.nombre} {est.apellido}",
                "clasesVistas": progreso_pct,
                "aprobacionPruebas": aprobacion_pct,
                "intentosExamenFinal": total_p,
                "examenFinalAprobado": aprobadas > 0,
            })

        return Response(respuesta, status=status.HTTP_200_OK)

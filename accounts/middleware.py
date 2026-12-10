"""Registro de actividad: quién cambió qué desde el panel (admin y directores).

Después de cada POST/PUT/PATCH/DELETE exitoso (2xx) de un admin o un director,
guarda un `RegistroActividad`. DRF autentica con JWT dentro de la vista y deja
el usuario en el request de Django, así que aquí (después de la vista) ya se
sabe quién fue. Nunca rompe la respuesta: si algo falla al registrar, se ignora.

Qué se guarda de los datos enviados: el valor de los campos de
`CAMPOS_VISIBLES` y solo el nombre del resto. Nunca contraseñas, tokens ni
códigos (`SENSIBLES`). Rutas de la propia cuenta y de login no se registran.
"""
import json
import logging

from django.urls import resolve, Resolver404

logger = logging.getLogger(__name__)

METODOS = {"POST", "PUT", "PATCH", "DELETE"}
MAX_CUERPO = 64 * 1024

# Rutas que no son cambios de negocio (sesión, cuenta propia, dispositivos).
EXCLUIDAS = (
    "/token", "/login", "/logout", "/password", "/accounts/me/", "/social/", "/push-token",
    "/register", "/verify-email", "/healthz",
)
SENSIBLES = ("password", "token", "secret", "codigo", "code", "otp", "clave", "key_value")
CAMPOS_VISIBLES = {
    "accion", "activo", "basic_key", "days", "dias", "estado", "folio", "is_active", "is_director",
    "is_estudiante", "is_staff", "meses", "motivo", "nombre", "plan_id", "precio", "precio_referencia",
    "source", "tipo", "curso_id", "user_id", "escuela", "curso", "cantidad", "etiqueta",
}

# Último segmento reconocible de la ruta → qué es.
ENTIDADES = {
    "schools": "escuela", "registrar-escuela-director": "escuela y director", "list_user": "usuario",
    "retrive_update_delete-user": "usuario", "bulk-students": "alta masiva de estudiantes",
    "courses": "curso", "lessons": "lección", "units": "unidad", "exercices": "pregunta",
    "categories": "tema", "glosary": "término del glosario", "library": "documento",
    "plan-cursos": "precio de curso", "productos": "paquete de llaves", "planes-suscripcion": "plan de suscripción",
    "certificados": "certificado", "pruebas": "prueba", "solicitudes": "solicitud de acceso",
    "codigos": "códigos canjeables", "suscripciones": "suscripción", "costos": "costo de mantención",
    "planes-estudio": "plan de estudio", "2fa": "verificación en dos pasos", "transferencia": "transferencia",
    "activar_curso": "acceso", "extender_llave": "acceso", "revocar_llave": "acceso",
}
# Acciones con verbo propio (no CRUD).
ACCIONES = {
    "activar_curso": "Activó acceso", "extender_llave": "Extendió acceso", "revocar_llave": "Revocó acceso",
    "aprobar": "Aprobó solicitud de acceso", "rechazar": "Rechazó solicitud de acceso",
    "disable": "Quitó la verificación en dos pasos", "bulk-upload": "Importó preguntas",
    "generate": "Generó un curso con IA", "import": "Importó un curso", "upload": "Subió un documento",
}
VERBOS = {"POST": "Creó", "PUT": "Editó", "PATCH": "Editó", "DELETE": "Eliminó"}


def _rol(user):
    if not getattr(user, "is_authenticated", False):
        return None
    if user.is_staff or user.is_superuser:
        return "admin"
    if getattr(user, "is_director", False):
        return "director"
    return None


def _segmentos(path):
    partes = [p for p in path.split("/") if p]
    # Quita el prefijo /api/v1/<app>/.
    if len(partes) >= 3 and partes[0] == "api":
        partes = partes[3:]
    return partes


def describir(metodo, path, datos):
    """Texto corto del cambio, p. ej. "Editó escuela" o "Confirmó transferencia"."""
    seg = _segmentos(path)
    texto = [s for s in seg if not s.isdigit() and len(s) < 40]
    if "transferencia" in texto and metodo == "POST":
        accion = (datos or {}).get("accion")
        return {"confirmar": "Confirmó transferencia", "anular": "Anuló transferencia"}.get(accion, "Resolvió transferencia")
    if "suscripciones" in texto and "admin" in texto and metodo == "POST":
        return "Dio una cortesía de suscripción"
    for s in reversed(texto):
        if s in ACCIONES:
            return ACCIONES[s]
    entidad = next((ENTIDADES[s] for s in reversed(texto) if s in ENTIDADES), None)
    verbo = VERBOS.get(metodo, metodo)
    return f"{verbo} {entidad}" if entidad else f"{verbo} ({'/'.join(texto[-2:]) or path})"


def _datos(request):
    tipo = (request.content_type or "").lower()
    if "json" not in tipo:
        return {}
    try:
        largo = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        largo = 0
    if not largo or largo > MAX_CUERPO:
        return {}
    try:
        cuerpo = json.loads(request.body or b"{}")
    except (ValueError, UnicodeDecodeError):
        return {}
    return cuerpo if isinstance(cuerpo, dict) else {}


def _filtrar(datos):
    visibles, otros = {}, []
    for k, v in datos.items():
        kl = str(k).lower()
        if any(s in kl for s in SENSIBLES):
            continue
        if kl in CAMPOS_VISIBLES and (v is None or isinstance(v, (str, int, float, bool))):
            visibles[k] = v[:120] if isinstance(v, str) else v
        else:
            otros.append(str(k)[:40])
    salida = dict(visibles)
    if otros:
        salida["_campos"] = sorted(otros)[:30]
    return salida


class RegistroActividadMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        registrar = request.method in METODOS and not any(x in request.path for x in EXCLUIDAS)
        # El cuerpo se lee antes de la vista (después ya lo consumió DRF).
        datos = _datos(request) if registrar else {}
        response = self.get_response(request)
        if registrar and 200 <= response.status_code < 300:
            try:
                self._registrar(request, response, datos)
            except Exception:  # nunca romper la respuesta por la auditoría
                logger.exception("No se pudo registrar la actividad de %s %s", request.method, request.path)
        return response

    def _registrar(self, request, response, datos):
        user = getattr(request, "user", None)
        rol = _rol(user)
        if not rol:
            return
        from .models import RegistroActividad

        try:
            match = resolve(request.path)
            vista = (match.url_name or match.view_name or "")[:120]
            objeto_id = next((str(v) for v in match.kwargs.values() if v not in (None, "")), "")
        except Resolver404:
            vista, objeto_id = "", ""
        RegistroActividad.objects.create(
            usuario=user,
            rol=rol,
            metodo=request.method,
            ruta=request.path[:255],
            vista=vista,
            objeto_id=objeto_id[:64],
            descripcion=describir(request.method, request.path, datos)[:160],
            datos=_filtrar(datos),
            estado=response.status_code,
        )

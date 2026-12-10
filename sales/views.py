import json
import logging

from rest_framework import viewsets, status, mixins
from rest_framework.decorators import action
from django.utils import timezone
from .models import Producto, Venta, AccessKey, TransbankTransaction, Usuario, Escuela, Curso, EstudianteCurso, SolicitudAcceso
from .serializers import ProductoSerializer, VentaSerializer, AccessKeySerializer, EstudianteCursoSerializer, ActivarCursoSerializer, EstudianteCursoDetailSerializer, SolicitudAccesoSerializer
from rest_framework.response import Response
from transbank.error.transbank_error import TransbankError
from transbank.webpay.webpay_plus.transaction import Transaction
from transbank.common.options import WebpayOptions
from transbank.common.integration_commerce_codes import IntegrationCommerceCodes
from transbank.common.integration_api_keys import IntegrationApiKeys
from transbank.common.integration_type import IntegrationType
from rest_framework.views import APIView
from autotestAPI.auditoria import como_usuario
from django.db import IntegrityError, transaction as db_transaction
from django.db.models import Count
from django.http import HttpResponse
from .utils import extract_ids_from_buy_order, extract_dias_from_buy_order, parse_accounting_date
from rest_framework.exceptions import ValidationError
from django_filters.rest_framework import DjangoFilterBackend
from .serializers import EstudianteCursosActivosSerializer, CursoDisponibleSerializer
from abc import ABC, abstractmethod
from rest_framework import permissions as drf_permissions
from accounts.permissions import (
    IsAdmin,
    IsDirector,
    ReadOnlyOrAdmin,
    is_admin,
    is_director,
    is_estudiante,
)
from .services import (
    canjear_access_key,
    CanjeError,
    generar_codigos,
    anular_codigo,
    CodigoError,
    registrar_venta_transbank,
    registrar_venta_unificada,
    registrar_compra_curso_individual,
    registrar_intento_pago,
    registrar_movimiento_llaves,
    resolver_intento_pago,
    CompraCursoError,
    precio_final_producto,
    precio_plan,
    tiene_acceso_a_curso,
    cursos_con_acceso_vigente,
    inscripcion_previa,
    suscripcion_vigente,
    llaves_para_dias,
    SinSaldoError,
    # Helpers de activación seat/key (fuente única en services; ver más abajo).
    resolver_source_director as _resolver_source_director,
    decrementar_saldo as _decrementar_saldo,
    mensaje_sin_saldo as _mensaje_sin_saldo,
    asignar_por_source as _asignar_por_source,
)

logger = logging.getLogger(__name__)
from accounts.notifications import notificar


def _frontend_return_url():
    """URL de retorno de la pasarela, desde env (no hardcodear localhost).

    En producción FRONTEND_URL debe apuntar al dominio real; el default local
    solo aplica en desarrollo.
    """
    import os
    base = os.getenv('FRONTEND_URL', 'http://localhost:3000').rstrip('/')
    return f'{base}/pay_confirmation'


def _build_webpay_options():
    """Construye las opciones de Webpay Plus desde variables de entorno.

    Defaults = ambiente de INTEGRACIÓN de Transbank (plata simulada), para que
    el comportamiento actual no cambie sin config. Para pagos reales, definir en
    producción:
        TBK_ENVIRONMENT=LIVE
        TBK_COMMERCE_CODE=<código de comercio productivo>
        TBK_API_KEY=<api key productiva>
    El switch a producción es solo config, no requiere tocar código.
    """
    import os
    environment = os.getenv('TBK_ENVIRONMENT', 'TEST').upper()
    if environment == 'LIVE':
        return WebpayOptions(
            os.environ['TBK_COMMERCE_CODE'],
            os.environ['TBK_API_KEY'],
            IntegrationType.LIVE,
        )
    return WebpayOptions(
        os.getenv('TBK_COMMERCE_CODE', IntegrationCommerceCodes.WEBPAY_PLUS),
        os.getenv('TBK_API_KEY', IntegrationApiKeys.WEBPAY),
        IntegrationType.TEST,
    )


def _validar_monto_contra_producto(buy_order, amount):
    """Valida que `amount` coincida con el precio autoritativo del Producto.

    El primer id del buy_order (`order_<product_id>_<student_id>`) identifica el
    Producto. Devuelve (Response de error, None) si no valida, o (None, producto)
    si todo OK. Cierra el hueco de manipulación de precio en el cliente.
    """
    product_id, _ = extract_ids_from_buy_order(buy_order)
    if product_id is None:
        return Response(
            {"error": "buy_order tiene formato inválido. Esperado: order_<product_id>_<student_id>."},
            status=status.HTTP_400_BAD_REQUEST,
        ), None
    producto = Producto.objects.filter(id=product_id).first()
    if producto is None:
        # El flujo de compra individual de curso (product_id = curso) no está
        # soportado por el modelo de ventas; rechazamos ANTES de cobrar.
        return Response(
            {"error": "Producto no encontrado para esta compra."},
            status=status.HTTP_404_NOT_FOUND,
        ), None
    if not producto.activo:
        return Response({"error": "Este paquete ya no está disponible."},
                        status=status.HTTP_400_BAD_REQUEST), None
    esperado = precio_final_producto(producto)
    if int(round(float(amount))) != esperado:
        return Response(
            {"error": "El monto no coincide con el precio del producto.",
             "expected": esperado},
            status=status.HTTP_400_BAD_REQUEST,
        ), None
    return None, producto


def _validar_monto_contra_curso(buy_order, amount):
    """Valida `amount` contra el precio autoritativo del Curso (compra individual).

    El primer id del buy_order (`order_<curso_id>_<student_id>`) identifica el
    curso. Devuelve (Response de error | None, curso | None).
    """
    curso_id, _ = extract_ids_from_buy_order(buy_order)
    if curso_id is None:
        return Response(
            {"error": "buy_order tiene formato inválido. Esperado: order_<curso_id>_<student_id>."},
            status=status.HTTP_400_BAD_REQUEST,
        ), None
    curso = Curso.objects.filter(id=curso_id).first()
    if curso is None:
        return Response(
            {"error": "Curso no encontrado para esta compra."},
            status=status.HTTP_404_NOT_FOUND,
        ), None
    # El plan (días) lo dicta el buy_order (contrato estricto: siempre 4
    # segmentos para curso). El monto debe coincidir EXACTO con el precio del
    # plan activo (PlanCurso). Anti-tampering.
    dias = extract_dias_from_buy_order(buy_order)
    if dias is None:
        return Response(
            {"error": "buy_order de curso sin plan (días). Formato: order_<curso>_<student>_<dias>."},
            status=status.HTTP_400_BAD_REQUEST,
        ), None
    precio = precio_plan(curso, dias)
    if precio is None:
        return Response(
            {"error": "Plan de acceso no disponible para este curso."},
            status=status.HTTP_400_BAD_REQUEST,
        ), None
    if int(round(float(amount))) != precio:
        return Response(
            {"error": "El monto no coincide con el precio del plan.", "expected": precio},
            status=status.HTTP_400_BAD_REQUEST,
        ), None
    return None, curso


def _comprador(request, buyer_id):
    """Usuario del buy_order: el propio request.user, o el indicado si es admin
    (la propiedad ya la validó `_enforce_payment_ownership`)."""
    if buyer_id == request.user.id:
        return request.user
    return Usuario.objects.filter(id=buyer_id).first()


def _exigir_director_con_escuela(user):
    """Los Productos (llaves/suscripción) se aplican a la escuela del director
    comprador: a otro rol se le cobraría sin entregarle nada. Response 403 o None."""
    if user is not None and is_director(user) and user.escuela_id:
        return None
    return Response(
        {"error": "Solo un director con escuela puede comprar llaves o suscripciones."},
        status=status.HTTP_403_FORBIDDEN,
    )


def _resolver_compra_producto(request, buy_order, amount):
    """Comprador y Producto desde el buy_order AUTORITATIVO de Transbank.

    No se confía en `product_id`/`user_id` del cliente en la confirmación: el
    producto sale del buy_order (`order_<producto>_<usuario>`), el comprador
    debe ser `request.user` (admin: el usuario del buy_order) y el monto cobrado
    se revalida contra el precio del producto.
    Devuelve (Response de error | None, user, producto).
    """
    product_id, buyer_id = extract_ids_from_buy_order(buy_order)
    if product_id is None:
        return Response({"success": False, "details": "buy_order inválido en la confirmación."},
                        status=status.HTTP_400_BAD_REQUEST), None, None
    if buyer_id != request.user.id and not is_admin(request.user):
        return Response({"success": False, "details": "El comprador no coincide con el pago."},
                        status=status.HTTP_403_FORBIDDEN), None, None
    user = request.user if buyer_id == request.user.id else Usuario.objects.filter(id=buyer_id).first()
    producto = Producto.objects.filter(id=product_id).first()
    if user is None or producto is None:
        return Response({"success": False, "details": "Recursos no encontrados."},
                        status=status.HTTP_400_BAD_REQUEST), None, None
    if int(round(float(amount or 0))) != precio_final_producto(producto):
        return Response({"success": False, "details": "El monto cobrado no coincide con el precio del producto."},
                        status=status.HTTP_400_BAD_REQUEST), None, None
    return None, user, producto


def _scope_estudiante_curso(qs, user):
    """admin: todo; director: estudiantes de su escuela; estudiante: solo propios."""
    if is_admin(user):
        return qs
    if is_director(user):
        return qs.filter(estudiante_id__escuela_id=user.escuela_id)
    if is_estudiante(user):
        return qs.filter(estudiante_id=user)
    return qs.none()


def _enforce_payment_ownership(request, claimed_user_id):
    """Verifica que el user_id reclamado en el payload sea el del request.

    Admin puede iniciar/confirmar pagos para cualquier usuario. Cualquier
    otro rol debe coincidir con request.user.id — bloquea que A pague
    falsificando user_id=B.

    Returns Response (403) si falla, None si pasa.
    """
    if is_admin(request.user):
        return None
    try:
        claimed = int(claimed_user_id)
    except (TypeError, ValueError):
        return Response(
            {"error": "user_id inválido en payload."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if claimed != request.user.id:
        return Response(
            {"error": "No puedes iniciar/confirmar pagos para otro usuario."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


class ProductoViewSet(viewsets.ModelViewSet):
    """Catálogo de productos — lectura para todos los autenticados (tienda), escritura admin."""
    queryset = Producto.objects.all()
    serializer_class = ProductoSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['cant_basic_key', 'basic_access']
    permission_classes = [ReadOnlyOrAdmin]

    # El historial de precios (CambioPrecio, por señal) registra quién cambió.
    def perform_create(self, serializer):
        with como_usuario(self.request.user):
            serializer.save()

    def perform_update(self, serializer):
        with como_usuario(self.request.user):
            serializer.save()


def _generar_comprobante_pdf(venta):
    """Genera un PDF de comprobante de pago (sin validez tributaria)."""
    import io
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    W, H = A4
    x = 25 * mm
    right = W - 25 * mm
    y = H - 30 * mm

    # Encabezado
    c.setFillColorRGB(0.06, 0.06, 0.06)
    c.setFont("Helvetica-Bold", 22)
    c.drawString(x, y, "AutoTest")
    c.setFont("Helvetica", 10)
    c.setFillColorRGB(0.4, 0.4, 0.4)
    c.drawRightString(right, y, "Comprobante de pago")
    c.drawRightString(right, y - 14, f"N° {venta.id}")
    y -= 34
    c.setStrokeColorRGB(0.85, 0.85, 0.85)
    c.line(x, y, right, y)
    y -= 24

    def row(label, value):
        nonlocal y
        c.setFont("Helvetica", 9)
        c.setFillColorRGB(0.45, 0.45, 0.45)
        c.drawString(x, y, label)
        c.setFont("Helvetica-Bold", 11)
        c.setFillColorRGB(0.1, 0.1, 0.1)
        c.drawString(x, y - 14, str(value))
        y -= 32

    fecha = venta.fecha_venta.strftime("%d-%m-%Y %H:%M") if venta.fecha_venta else "—"
    escuela = venta.escuela.nombre if venta.escuela else "—"
    if venta.usuario:
        cliente = f"{venta.usuario.nombre or ''} {venta.usuario.apellido or ''}".strip() or venta.usuario.email
    else:
        cliente = "—"
    producto = (
        venta.producto.nombre if venta.producto
        else (venta.curso.nombre if venta.curso else "—")
    )
    currency = getattr(venta.producto, "currency", "CLP") if venta.producto else "CLP"
    try:
        monto = f"{currency} ${venta.monto_pagado:,.0f}".replace(",", ".")
    except (TypeError, ValueError):
        monto = f"{currency} ${venta.monto_pagado}"

    row("Fecha", fecha)
    row("Escuela", escuela)
    row("Cliente", cliente)
    row("Producto", producto)
    row("Método de pago", venta.pay_system or "—")
    row("Estado", venta.payment_status or "—")

    tx = getattr(venta, "transbank_transaction", None)
    if tx:
        if tx.buy_order:
            row("Orden de compra", tx.buy_order)
        if tx.status:
            row("Estado de la transacción", tx.status)

    # Total destacado
    y -= 6
    c.line(x, y, right, y)
    y -= 26
    c.setFont("Helvetica-Bold", 14)
    c.setFillColorRGB(0.1, 0.1, 0.1)
    c.drawString(x, y, "Total pagado")
    c.drawRightString(right, y, monto)
    y -= 44

    # Nota legal (honesta): no es un DTE.
    c.setFont("Helvetica-Oblique", 8)
    c.setFillColorRGB(0.5, 0.5, 0.5)
    c.drawString(x, y, "Comprobante de pago sin validez tributaria: no constituye boleta ni factura")
    c.drawString(x, y - 11, "electrónica (SII). Emitido automáticamente por AutoTest.")

    c.showPage()
    c.save()
    return buf.getvalue()


class VentaViewSet(viewsets.ModelViewSet):
    """admin: todo; director: ventas asociadas a su escuela; estudiante: sus propias compras."""
    queryset = Venta.objects.all()
    serializer_class = VentaSerializer
    permission_classes = [drf_permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        base = Venta.objects.select_related('producto', 'curso', 'escuela', 'usuario')
        if is_admin(user):
            return base
        if is_director(user):
            return base.filter(escuela_id=user.escuela_id)
        if is_estudiante(user):
            return base.filter(usuario=user)
        return Venta.objects.none()

    @action(detail=True, methods=["get"])
    def comprobante(self, request, pk=None):
        """GET /api/v1/sales/ventas/<id>/comprobante/ → PDF de comprobante.

        `get_object()` aplica el scoping de `get_queryset`: un director solo
        accede a ventas de su escuela; un estudiante a las suyas; en otro caso 404.
        """
        venta = self.get_object()
        pdf = _generar_comprobante_pdf(venta)
        resp = HttpResponse(pdf, content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="comprobante_{venta.id}.pdf"'
        return resp


class AccessKeyViewSet(viewsets.ModelViewSet):
    """admin: full; director: solo llaves derivadas de sus ventas; estudiante: 403.

    Una llave es 'del director' si existe una Venta del director cuyo flujo
    haya generado un EstudianteCurso con esta llave.
    """
    queryset = AccessKey.objects.all()
    serializer_class = AccessKeySerializer
    # Lectura: autenticado (scopeada por get_queryset). Escritura: solo admin.
    # Los directores NO crean/editan llaves por esta vía genérica —usan los
    # flujos con reglas de negocio (activar_curso / revocar_llave / extender)—;
    # exponer create/update/delete aquí permitiría otorgar acceso sin consumir
    # saldo ni pasar por la pasarela de pago.
    permission_classes = [ReadOnlyOrAdmin]

    def get_queryset(self):
        user = self.request.user
        if is_admin(user):
            return AccessKey.objects.all()
        if is_director(user):
            return AccessKey.objects.filter(
                estudiantecurso__estudiante_id__escuela_id=user.escuela_id
            ).distinct()
        return AccessKey.objects.none()


class EstudianteCursoViewSet(viewsets.ModelViewSet):
    queryset = EstudianteCurso.objects.all()
    serializer_class = EstudianteCursoSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['estudiante_id', 'curso_id']
    # Lectura: autenticado (scopeada por get_queryset). Escritura: solo admin.
    # Crear inscripciones directas saltaría el consumo de llaves/cupos; los
    # directores inscriben vía activar_curso.
    permission_classes = [ReadOnlyOrAdmin]

    def get_queryset(self):
        qs = EstudianteCurso.objects.select_related('access_key_id', 'curso_id')
        return _scope_estudiante_curso(qs, self.request.user)


class EstudianteCursoDetailViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = EstudianteCurso.objects.all()
    serializer_class = EstudianteCursoDetailSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ['estudiante_id', 'curso_id']
    permission_classes = [drf_permissions.IsAuthenticated]

    def get_queryset(self):
        queryset = _scope_estudiante_curso(EstudianteCurso.objects.all(), self.request.user)
        escuela_id = self.request.query_params.get("escuela")

        if escuela_id is not None:
            try:
                escuela_id = int(escuela_id)
                queryset = queryset.filter(estudiante_id__escuela=escuela_id)
            except ValueError:
                return queryset.none()

        return queryset

class EstudiantesCursosActivosPorEscuelaView(APIView):
    """GET /escuelas/<id>/estudiantes-cursos/ — admin o director de esa escuela."""
    permission_classes = [drf_permissions.IsAuthenticated]

    def get(self, request, escuela_id):
        # Alcance por rol/sede (plan Pro): ver schools.equipo.
        from schools.equipo import estudiantes_visibles
        visibles = estudiantes_visibles(request.user, escuela_id)
        if visibles is None:
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        # Prefetch los EstudianteCurso del estudiante con sus FK ya cargadas.
        # Reduce O(n) → O(1) en consultas para `get_registros`.
        from django.db.models import Prefetch

        registros_qs = (
            EstudianteCurso.objects
            .select_related('estudiante_id', 'curso_id', 'access_key_id')
        )
        estudiantes = (
            visibles
            .prefetch_related(Prefetch('estudiantecurso_set', queryset=registros_qs, to_attr='_prefetched_registros'))
            .order_by('apellido', 'nombre')
        )

        serializer = EstudianteCursosActivosSerializer(
            estudiantes,
            many=True,
            context={'request': request, 'escuela_id': escuela_id}
        )
        return Response(serializer.data, status=status.HTTP_200_OK)

class CursosDisponiblesParaUsuarioView(APIView):
    """Tienda — un usuario puede ver SU propio listado de cursos disponibles.

    admin: cualquiera; director: usuarios de su escuela; estudiante: solo
    si user_id == self.pk.
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def get(self, request, escuela_id, user_id):
        if not is_admin(request.user):
            if is_director(request.user):
                if request.user.escuela_id != escuela_id:
                    return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)
            elif is_estudiante(request.user):
                if request.user.pk != user_id:
                    return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)
            else:
                return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        # Obtener usuario y escuela
        try:
            user = Usuario.objects.get(id=user_id)
        except Usuario.DoesNotExist:
            return Response({"error": "Usuario no encontrado"}, status=status.HTTP_404_NOT_FOUND)

        try:
            escuela = Escuela.objects.get(id=escuela_id)
        except Escuela.DoesNotExist:
            return Response({"error": "Escuela no encontrada"}, status=status.HTTP_404_NOT_FOUND)

        # IDs de cursos que el usuario ya tiene
        owned_ids = set(
            EstudianteCurso.objects.filter(estudiante_id=user)
            .values_list("curso_id", flat=True)
        )

        # Todos los cursos del sistema (si luego los quieres por escuela, aquí se filtra).
        # Anotamos cantidad_lecciones para que el cliente calcule progreso sin
        # un fetch extra por curso (Leccion.curso es FK sin related_name → 'leccion').
        from django.db.models import Count
        from django.db.models import Q
        cursos = list(
            Curso.objects.annotate(cantidad_lecciones=Count('leccion', filter=Q(leccion__escuela__isnull=True)))
            .prefetch_related('planes')
        )
        # Con plan de estudio activo de su escuela, el total sale del plan.
        from schools.models import PlanEstudio
        from schools.plan_estudio import lecciones_visibles_ids
        con_plan = set(PlanEstudio.objects.filter(escuela_id=user.escuela_id, estado='activo')
                       .values_list('curso_id', flat=True)) if user.escuela_id else set()
        for c in cursos:
            if c.id in con_plan:
                c.cantidad_lecciones = len(lecciones_visibles_ids(c.id, user.escuela_id))

        serializer = CursoDisponibleSerializer(
            cursos,
            many=True,
            context={
                "owned_ids": owned_ids,
                "vigentes": cursos_con_acceso_vigente(user),
                "escuela": escuela,
            },
        )

        return Response(serializer.data, status=status.HTTP_200_OK)

def _escuela_de_codigos(request):
    """Escuela sobre la que opera el usuario en /codigos/ (o Response de error)."""
    user = request.user
    if is_director(user) and not is_admin(user):
        if not user.escuela_id:
            return None, Response({"error": "Tu cuenta no tiene una escuela asociada."}, status=status.HTTP_400_BAD_REQUEST)
        return user.escuela_id, None
    if is_admin(user):
        esc = request.data.get('escuela') if request.method == 'POST' else request.query_params.get('escuela')
        if not esc:
            return None, Response({"error": "Indica la escuela."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return Escuela.objects.get(pk=int(esc)).id, None
        except (Escuela.DoesNotExist, TypeError, ValueError):
            return None, Response({"error": "Escuela no encontrada."}, status=status.HTTP_404_NOT_FOUND)
    return None, Response({"error": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)


def _codigo_row(k, now):
    ec = next(iter(k.estudiantecurso_set.all()), None)
    if ec is not None:
        estado = "canjeado"
    elif k.status != 'active':
        estado = "anulado"
    elif k.valid_until and k.valid_until < now:
        estado = "vencido"
    else:
        estado = "disponible"
    return {
        "id": str(k.id),
        "key": k.key,
        "dias": k.dias,
        "llaves": k.llaves,
        "estado": estado,
        "creado": k.valid_from if ec is None else None,
        "vence": k.valid_until if ec is None else None,
        "canjeado_por": (
            {"id": ec.estudiante_id_id, "nombre": f"{ec.estudiante_id.nombre} {ec.estudiante_id.apellido}".strip(),
             "email": ec.estudiante_id.email}
            if ec else None
        ),
        "curso": {"id": ec.curso_id_id, "nombre": ec.curso_id.nombre} if ec else None,
        "acceso_hasta": k.valid_until if ec else None,
    }


class CodigosView(APIView):
    """GET/POST /api/v1/sales/codigos/ — códigos canjeables de una escuela.

    POST {cantidad, dias[, escuela (admin)]}: el director convierte llaves de su
    saldo en códigos (cantidad × ceil(dias/7) llaves); el admin los genera sin
    descontar. GET lista los códigos con su estado.
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def get(self, request):
        escuela_id, err = _escuela_de_codigos(request)
        if err is not None:
            return err
        qs = (
            AccessKey.objects.filter(escuela_id=escuela_id)
            .prefetch_related('estudiantecurso_set__estudiante_id', 'estudiantecurso_set__curso_id')
            .order_by('-valid_from')
        )
        now = timezone.now()
        rows = [_codigo_row(k, now) for k in qs]
        return Response({"count": len(rows), "results": rows})

    def post(self, request):
        escuela_id, err = _escuela_de_codigos(request)
        if err is not None:
            return err
        try:
            codigos = generar_codigos(
                escuela_id=escuela_id,
                cantidad=request.data.get('cantidad'),
                dias=request.data.get('dias'),
                descontar=not is_admin(request.user),
            )
        except CodigoError as e:
            return Response({"error": str(e), "code": e.code}, status=status.HTTP_400_BAD_REQUEST)
        now = timezone.now()
        return Response(
            {"codigos": [_codigo_row(k, now) for k in codigos],
             "basic_key": Escuela.objects.get(pk=escuela_id).basic_key},
            status=status.HTTP_201_CREATED,
        )


class CodigoAnularView(APIView):
    """POST /api/v1/sales/codigos/<uuid>/anular/ — anula un código no canjeado
    y devuelve sus llaves a la escuela."""
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request, codigo_id):
        user = request.user
        if not (is_admin(user) or is_director(user)):
            return Response({"error": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)
        qs = AccessKey.objects.filter(pk=codigo_id, escuela__isnull=False)
        if not is_admin(user):
            qs = qs.filter(escuela_id=user.escuela_id)
        codigo = qs.first()
        if codigo is None:
            return Response({"error": "Código no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            anular_codigo(codigo)
        except CodigoError as e:
            return Response({"error": str(e), "code": e.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"status": "anulado", "basic_key": Escuela.objects.get(pk=codigo.escuela_id).basic_key})


class CanjearLlaveView(APIView):
    """POST /api/v1/sales/canjear_llave/ — estudiante canjea su llave por inscripción.

    Body: {"access_key": "ABC123XYZ", "curso_id": 5}
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request):
        key_str = (request.data.get('access_key') or '').strip()
        curso_id = request.data.get('curso_id')
        if not curso_id:
            return Response({"error": "curso_id requerido."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            inscripcion = canjear_access_key(request.user, key_str, int(curso_id))
        except CanjeError as e:
            code = e.code
            http_status = {
                'missing_key': status.HTTP_400_BAD_REQUEST,
                'curso_not_found': status.HTTP_404_NOT_FOUND,
                'key_not_found': status.HTTP_404_NOT_FOUND,
                'key_inactive': status.HTTP_400_BAD_REQUEST,
                'key_expired': status.HTTP_400_BAD_REQUEST,
                'already_enrolled': status.HTTP_409_CONFLICT,
                'key_already_bound': status.HTTP_409_CONFLICT,
            }.get(code, status.HTTP_400_BAD_REQUEST)
            return Response({"error": str(e), "code": code}, status=http_status)
        except (TypeError, ValueError):
            return Response({"error": "curso_id inválido."}, status=status.HTTP_400_BAD_REQUEST)

        # Notificar
        try:
            from accounts.notifications import notificar
            notificar(
                request.user, tipo='test_passed',  # reuso slug "actividad"; placeholder
                titulo='Curso activado',
                mensaje=f'Tu acceso al curso {inscripcion.curso_id.nombre} fue activado.',
                data={'curso_id': inscripcion.curso_id_id},
            )
        except Exception:
            pass  # notificación es best-effort, no debe romper canje

        return Response({
            "message": "Inscripción creada.",
            "estudiante_curso_id": inscripcion.id,
            "curso_id": inscripcion.curso_id_id,
        }, status=status.HTTP_201_CREATED)


class ActivarCursoView(APIView):
    """Activación manual de curso para un estudiante.

    Body:
      user_id: int
      curso_id: int
      days: int (opcional, default 7) — solo aplica a source='key'
      source: 'key' | 'seat' | 'auto' (opcional, default 'auto')

    Reglas por rol:
    - admin: activa sin descontar saldo (source='key' crea AccessKey
      temporal con expiración; source='seat' crea AccessKey sin expiración
      pero NO descuenta seats — se asume decisión administrativa).
    - director:
        * source='auto' (default): usa seat si suscripción activa y quedan
          cupos; sino usa key si hay saldo; sino 400.
        * source='seat': falla si sin suscripción o sin cupos.
        * source='key': falla si sin llaves.
      Descuenta atómicamente con select_for_update.
    - estudiante: 403.

    Response 201:
      { message, access_key, valid_until, origen }
    """
    serializer_class = ActivarCursoSerializer
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request):
        if is_estudiante(request.user):
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)
        if not (is_admin(request.user) or is_director(request.user)):
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        user_id = request.data.get("user_id")
        curso_id = request.data.get("curso_id")
        days = request.data.get("days")
        source = (request.data.get("source") or "auto").lower().strip()
        if source not in ("auto", "key", "seat"):
            return Response({"error": "source debe ser 'auto', 'key' o 'seat'."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            days = int(days) if days not in (None, "") else 7
            if days <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return Response({"error": "days debe ser un entero positivo."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            user = Usuario.objects.get(id=user_id)
            curso = Curso.objects.get(id=curso_id)
        except (Curso.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Curso no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        except Usuario.DoesNotExist:
            return Response({"error": "Usuario no encontrado."}, status=status.HTTP_404_NOT_FOUND)

        if not user.is_estudiante:
            return Response({"error": "Solo se pueden activar cursos para estudiantes."}, status=status.HTTP_400_BAD_REQUEST)
        # Con acceso vigente (llave, compra o cupo de suscripción) no se vuelve a
        # cobrar; una inscripción sin acceso (revocada/vencida) se reactiva con
        # la llave nueva (asignar_por_source).
        if tiene_acceso_a_curso(user, curso.id):
            return Response(
                {"error": "El estudiante ya tiene acceso vigente a este curso. Usa extender_llave."},
                status=status.HTTP_409_CONFLICT,
            )

        # Admin sin escuela objetivo: siempre usa key (no toca saldos).
        if is_admin(request.user):
            resolved_source = "seat" if source == "seat" else "key"
            access_key = _asignar_por_source(user, curso, days, resolved_source, decrement_escuela=None,
                                             contar_seat=True)
            return Response({
                "message": "Clave activada con éxito.",
                "access_key": access_key.key,
                "valid_until": access_key.valid_until,
                "origen": access_key.origen,
            }, status=status.HTTP_201_CREATED)

        # Director: valida escuela + saldo/cupos con lock.
        if user.escuela_id != request.user.escuela_id:
            return Response(
                {"error": "Solo puedes activar cursos para estudiantes de tu escuela."},
                status=status.HTTP_403_FORBIDDEN,
            )

        keys_needed = llaves_para_dias(days)
        with db_transaction.atomic():
            escuela = Escuela.objects.select_for_update().get(pk=request.user.escuela_id)
            resolved_source = _resolver_source_director(escuela, source, keys_needed, user)
            if resolved_source is None:
                return Response(
                    {"error": _mensaje_sin_saldo(source, keys_needed)},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                _decrementar_saldo(escuela, resolved_source, keys_needed, user, request.user)
            except SinSaldoError as e:
                return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
            escuela.save()
            cobro = ({'llaves_cobradas': keys_needed, 'escuela_cobro': escuela}
                     if resolved_source == 'key' else {})
            access_key = _asignar_por_source(user, curso, days, resolved_source, decrement_escuela=None, **cobro)

        return Response({
            "message": "Clave activada con éxito.",
            "access_key": access_key.key,
            "valid_until": access_key.valid_until,
            "origen": access_key.origen,
        }, status=status.HTTP_201_CREATED)


# Los helpers de activación seat/key (_resolver_source_director, _decrementar_saldo,
# _mensaje_sin_saldo, _asignar_por_source) viven en `sales.services` y se importan
# arriba con alias, para compartir la lógica de saldo con el alta masiva (accounts).


class SolicitudAccesoViewSet(mixins.ListModelMixin,
                             mixins.CreateModelMixin,
                             viewsets.GenericViewSet):
    """Solicitudes de acceso in-app (estudiante → escuela+curso).

    - Estudiante: `POST` crea una solicitud (ingresa el código de la escuela +
      el curso); `GET` lista las propias; `cancelar` retira una pendiente.
    - Director/Admin: `GET` lista las de su escuela; `aprobar` enrola (consume
      llave/cupo como `activar_curso` y vincula la escuela si hacía falta);
      `rechazar` la descarta con un motivo. Ambas notifican al estudiante.
    """
    serializer_class = SolicitudAccesoSerializer
    permission_classes = [drf_permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        qs = SolicitudAcceso.objects.select_related('estudiante', 'escuela', 'curso')
        if is_admin(user):
            base = qs
        elif is_director(user) and user.escuela_id:
            base = qs.filter(escuela_id=user.escuela_id)
        else:  # estudiante (u otro): solo lo suyo
            base = qs.filter(estudiante_id=user.id)
        estado = self.request.query_params.get('estado')
        if estado:
            base = base.filter(estado=estado)
        return base

    def create(self, request, *args, **kwargs):
        if not is_estudiante(request.user):
            return Response({"detail": "Solo estudiantes pueden pedir acceso."},
                            status=status.HTTP_403_FORBIDDEN)
        codigo = (request.data.get('codigo_escuela') or '').strip().upper()
        curso_id = request.data.get('curso_id')
        mensaje = (request.data.get('mensaje') or '').strip()
        if not curso_id:
            return Response({"detail": "Se requiere 'curso_id'."},
                            status=status.HTTP_400_BAD_REQUEST)

        # Resolución de la escuela:
        #  - Con código: valida el código (y que no sea de OTRA escuela si ya
        #    pertenece a una).
        #  - Sin código: usa la escuela ya ligada al estudiante (evita pedirle
        #    el código cuando ya pertenece a una escuela).
        if codigo:
            escuela = Escuela.objects.filter(codigo=codigo).first()
            if escuela is None:
                return Response({"detail": "Código de escuela inválido."},
                                status=status.HTTP_404_NOT_FOUND)
            if request.user.escuela_id and request.user.escuela_id != escuela.id:
                return Response({"detail": "Ya perteneces a otra escuela; pide acceso a esa."},
                                status=status.HTTP_409_CONFLICT)
        elif request.user.escuela_id:
            escuela = request.user.escuela
        else:
            return Response({"detail": "Ingresa el código de tu escuela."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            curso = Curso.objects.get(id=curso_id)
        except (Curso.DoesNotExist, ValueError, TypeError):
            return Response({"detail": "Curso no encontrado."},
                            status=status.HTTP_404_NOT_FOUND)

        if tiene_acceso_a_curso(request.user, curso.id):
            return Response({"detail": "Ya tienes acceso vigente a este curso."},
                            status=status.HTTP_409_CONFLICT)
        if SolicitudAcceso.objects.filter(
            estudiante_id=request.user.id, curso_id=curso.id, estado='pendiente',
        ).exists():
            return Response({"detail": "Ya tienes una solicitud pendiente para este curso."},
                            status=status.HTTP_409_CONFLICT)

        solicitud = SolicitudAcceso.objects.create(
            estudiante=request.user, escuela=escuela, curso=curso, mensaje=mensaje,
        )
        self._notificar_directores(solicitud)
        return Response(self.get_serializer(solicitud).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def cancelar(self, request, pk=None):
        solicitud = SolicitudAcceso.objects.filter(pk=pk).first()
        if solicitud is None:
            return Response({"detail": "Solicitud no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        if solicitud.estudiante_id != request.user.id:
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)
        if solicitud.estado != 'pendiente':
            return Response({"detail": "La solicitud ya fue resuelta."}, status=status.HTTP_409_CONFLICT)
        solicitud.estado = 'cancelada'
        solicitud.resolved_at = timezone.now()
        solicitud.save(update_fields=['estado', 'resolved_at'])
        return Response(self.get_serializer(solicitud).data)

    @action(detail=True, methods=['post'])
    def aprobar(self, request, pk=None):
        solicitud = self._get_dir_pendiente(request, pk)
        if isinstance(solicitud, Response):
            return solicitud

        source = (request.data.get('source') or 'auto').lower().strip()
        if source not in ('auto', 'key', 'seat'):
            return Response({"error": "source debe ser 'auto', 'key' o 'seat'."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            days = int(request.data.get('days')) if request.data.get('days') else 7
        except (TypeError, ValueError):
            days = 7

        estudiante = solicitud.estudiante
        curso = solicitud.curso
        if estudiante.escuela_id and estudiante.escuela_id != solicitud.escuela_id:
            return Response({"error": "El estudiante pertenece a otra escuela."},
                            status=status.HTTP_409_CONFLICT)
        if tiene_acceso_a_curso(estudiante, curso.id):
            return Response({"error": "El estudiante ya tiene acceso vigente a este curso."},
                            status=status.HTTP_409_CONFLICT)
        # Una inscripción previa sin acceso vigente (vencida/revocada) se
        # reactiva con la llave nueva (`asignar_por_source`).

        if is_admin(request.user):
            resolved_source = 'seat' if source == 'seat' else 'key'
            # El cupo es de la escuela de la solicitud (el estudiante puede no
            # estar vinculado aún): vence con su suscripción y cuenta en ella.
            access_key = _asignar_por_source(estudiante, curso, days, resolved_source, contar_seat=True,
                                             escuela=solicitud.escuela)
        else:
            keys_needed = llaves_para_dias(days)
            with db_transaction.atomic():
                escuela = Escuela.objects.select_for_update().get(pk=solicitud.escuela_id)
                resolved_source = _resolver_source_director(escuela, source, keys_needed, estudiante)
                if resolved_source is None:
                    return Response({"error": _mensaje_sin_saldo(source, keys_needed)},
                                    status=status.HTTP_400_BAD_REQUEST)
                try:
                    _decrementar_saldo(escuela, resolved_source, keys_needed, estudiante, request.user)
                except SinSaldoError as e:
                    return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
                escuela.save()
                cobro = ({'llaves_cobradas': keys_needed, 'escuela_cobro': escuela}
                         if resolved_source == 'key' else {})
                access_key = _asignar_por_source(estudiante, curso, days, resolved_source, escuela=escuela,
                                                 **cobro)

        # Vincula la escuela si el estudiante no la tenía (flujo escuela+curso).
        if not estudiante.escuela_id:
            estudiante.escuela_id = solicitud.escuela_id
            estudiante.save(update_fields=['escuela'])

        solicitud.estado = 'aprobada'
        solicitud.resolved_at = timezone.now()
        solicitud.resuelta_por = request.user
        solicitud.save(update_fields=['estado', 'resolved_at', 'resuelta_por'])

        notificar(
            estudiante, 'access_request_resolved', '¡Solicitud aprobada!',
            f'Tu acceso al curso "{curso.nombre}" fue aprobado.',
            data={'curso_id': curso.id, 'estado': 'aprobada'},
        )
        return Response({
            "message": "Solicitud aprobada y curso activado.",
            "access_key": access_key.key,
            "valid_until": access_key.valid_until,
            "origen": access_key.origen,
            "solicitud": self.get_serializer(solicitud).data,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'])
    def rechazar(self, request, pk=None):
        solicitud = self._get_dir_pendiente(request, pk)
        if isinstance(solicitud, Response):
            return solicitud
        motivo = (request.data.get('motivo') or '').strip()
        solicitud.estado = 'rechazada'
        solicitud.motivo_rechazo = motivo
        solicitud.resolved_at = timezone.now()
        solicitud.resuelta_por = request.user
        solicitud.save(update_fields=['estado', 'motivo_rechazo', 'resolved_at', 'resuelta_por'])
        notificar(
            solicitud.estudiante, 'access_request_resolved', 'Solicitud rechazada',
            f'Tu solicitud para "{solicitud.curso.nombre}" fue rechazada.'
            + (f' Motivo: {motivo}' if motivo else ''),
            data={'curso_id': solicitud.curso_id, 'estado': 'rechazada'},
        )
        return Response(self.get_serializer(solicitud).data)

    # ---- helpers ----
    def _get_dir_pendiente(self, request, pk):
        """Carga una solicitud PENDIENTE que el director/admin puede resolver."""
        if not (is_admin(request.user) or is_director(request.user)):
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)
        solicitud = (
            SolicitudAcceso.objects
            .select_related('estudiante', 'curso', 'escuela')
            .filter(pk=pk).first()
        )
        if solicitud is None:
            return Response({"detail": "Solicitud no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        if is_director(request.user) and not is_admin(request.user):
            if solicitud.escuela_id != request.user.escuela_id:
                return Response({"detail": "La solicitud no pertenece a tu escuela."},
                                status=status.HTTP_404_NOT_FOUND)
        if solicitud.estado != 'pendiente':
            return Response({"detail": "La solicitud ya fue resuelta."}, status=status.HTTP_409_CONFLICT)
        return solicitud

    def _notificar_directores(self, solicitud):
        directores = Usuario.objects.filter(escuela_id=solicitud.escuela_id, is_director=True)
        nombre = f"{solicitud.estudiante.nombre} {solicitud.estudiante.apellido}".strip()
        mensaje = (
            f'{nombre} ({solicitud.estudiante.email}) pide acceso al curso '
            f'"{solicitud.curso.nombre}". Revísala en tu panel de Solicitudes.'
        )
        for director in directores:
            # `email=True`: además del aviso in-app, se envía correo (respeta la
            # preferencia `email_notifications` del director; best-effort).
            notificar(
                director, 'access_request', 'Nueva solicitud de acceso',
                mensaje,
                data={'solicitud_id': solicitud.id, 'curso_id': solicitud.curso_id,
                      'estudiante_id': solicitud.estudiante_id},
                email=True,
            )


class ExtenderLlaveView(APIView):
    """Extiende la fecha de validez de una `AccessKey` existente.

    Reglas:
    - admin: puede extender cualquier llave sin tocar saldo.
    - director: solo llaves de estudiantes de su escuela, y consume
      `ceil(days/7)` llaves del saldo (`basic_key`) — 1 llave habilita 7 días.
      Atómico con `select_for_update` para evitar carreras.
    - estudiante: 403.

    Body:
      access_key_id: UUID o id de la AccessKey
      days: int (días a sumar; si la llave ya expiró, se cuenta desde hoy)
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request):
        if is_estudiante(request.user) or not (is_admin(request.user) or is_director(request.user)):
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        access_key_id = request.data.get("access_key_id")
        days = request.data.get("days")
        if not access_key_id:
            return Response({"error": "access_key_id requerido."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            days = int(days) if days else 7
            if days <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return Response({"error": "days debe ser un entero positivo."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            access_key = AccessKey.objects.get(pk=access_key_id)
        except (AccessKey.DoesNotExist, ValueError):
            return Response({"error": "Llave no encontrada."}, status=status.HTTP_404_NOT_FOUND)

        # Los seats no tienen expiración: no pueden extenderse.
        if access_key.origen == "seat":
            return Response(
                {"error": "Los cupos de suscripción no tienen expiración; extender no aplica."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Necesitamos el curso asociado (para scope del director sobre su escuela).
        inscripcion = EstudianteCurso.objects.select_related("curso_id", "estudiante_id").filter(
            access_key_id=access_key,
        ).first()
        if inscripcion is None:
            return Response({"error": "La llave no está asociada a una inscripción."}, status=status.HTTP_400_BAD_REQUEST)

        curso = inscripcion.curso_id
        estudiante = inscripcion.estudiante_id

        if is_director(request.user):
            if estudiante.escuela_id != request.user.escuela_id:
                return Response(
                    {"error": "Solo puedes extender llaves de estudiantes de tu escuela."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        from django.utils import timezone
        from datetime import timedelta

        with db_transaction.atomic():
            if is_director(request.user):
                keys_needed = llaves_para_dias(days)
                escuela_locked = Escuela.objects.select_for_update().get(pk=request.user.escuela_id)
                if escuela_locked.basic_key < keys_needed:
                    return Response(
                        {"error": f"Tu escuela no tiene suficientes llaves disponibles (se requieren {keys_needed})."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                escuela_locked.basic_key -= keys_needed
                escuela_locked.save()
                registrar_movimiento_llaves(escuela_locked.pk, -keys_needed, 'extension')

            now = timezone.now()
            if is_director(request.user):
                # Registra lo cobrado para poder devolverlo si el alumno nunca
                # abre el curso. Una llave ya devuelta parte de cero.
                if access_key.devuelta_en:
                    access_key.llaves = keys_needed
                    access_key.devuelta_en = None
                else:
                    access_key.llaves = (access_key.llaves or 0) + keys_needed
                access_key.cobrada_a_id = escuela_locked.pk
            if access_key.valid_until and access_key.valid_until >= now:
                # Aún activa: sumar a la fecha actual de expiración.
                access_key.valid_until = access_key.valid_until + timedelta(days=days)
            else:
                # Expirada: reiniciar desde hoy.
                access_key.valid_from = now
                access_key.valid_until = now + timedelta(days=days)
                access_key.status = "active"
            access_key.save()

        return Response({
            "message": "Llave extendida con éxito.",
            "access_key_id": str(access_key.id),
            "access_key": access_key.key,
            "valid_from": access_key.valid_from,
            "valid_until": access_key.valid_until,
            "status": access_key.status,
        }, status=status.HTTP_200_OK)


class RevocarLlaveView(APIView):
    """POST /api/v1/sales/revocar_llave/ {access_key_id}

    Revoca una AccessKey (status='revoked'), retirando el acceso del estudiante
    al curso. NO reembolsa el saldo de la escuela al revocar; si el alumno nunca
    abrió el curso, las llaves vuelven al saldo cuando la llave vence
    (`services.devolver_llaves_no_usadas`).
    Si la llave es de origen 'seat', libera además el cupo (decrementa
    *_seats_used) para que vuelva al pool disponible.

    Permisos:
    - admin: cualquier llave.
    - director: solo llaves de estudiantes de su escuela.
    - estudiante: 403.
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request):
        from django.core.exceptions import ValidationError as DjangoValidationError

        if is_estudiante(request.user) or not (is_admin(request.user) or is_director(request.user)):
            return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        access_key_id = request.data.get("access_key_id")
        if not access_key_id:
            return Response({"error": "access_key_id requerido."}, status=status.HTTP_400_BAD_REQUEST)

        with db_transaction.atomic():
            try:
                access_key = AccessKey.objects.select_for_update().get(pk=access_key_id)
            except (AccessKey.DoesNotExist, ValueError, DjangoValidationError):
                return Response({"error": "Llave no encontrada."}, status=status.HTTP_404_NOT_FOUND)

            inscripcion = (
                EstudianteCurso.objects
                .select_related("curso_id", "estudiante_id")
                .filter(access_key_id=access_key)
                .first()
            )

            # Scope director: solo llaves de estudiantes de su escuela.
            if is_director(request.user):
                est = inscripcion.estudiante_id if inscripcion else None
                if est is None or est.escuela_id != request.user.escuela_id:
                    return Response(
                        {"error": "Solo puedes revocar llaves de estudiantes de tu escuela."},
                        status=status.HTTP_403_FORBIDDEN,
                    )

            if access_key.status == "revoked":
                return Response(
                    {"status": "already_revoked", "access_key_id": str(access_key.id)},
                    status=status.HTTP_200_OK,
                )

            # Una llave de cupo marca un curso de un estudiante con cupo (acceso a
            # todos los cursos): revocarla libera el cupo completo.
            if access_key.origen == "seat" and inscripcion is not None:
                from .suscripciones import liberar_cupo
                liberar_cupo(inscripcion.estudiante_id)

            access_key.status = "revoked"
            access_key.save(update_fields=["status"])

        return Response(
            {"status": "revoked", "access_key_id": str(access_key.id)},
            status=status.HTTP_200_OK,
        )


#Solo TransBank
class SaleInitiationViewSet(APIView):
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request):
        amount, session_id, buy_order = self.validate_payment_request(request.data)

        # buy_order es 'order_{course_id}_{student_id}'. Validamos que el
        # student_id parseado sea el del request.user (excepto admin).
        _, student_id = extract_ids_from_buy_order(buy_order)
        if student_id is None:
            return Response(
                {"error": "buy_order tiene formato inválido. Esperado: order_<course_id>_<student_id>."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        owner_check = _enforce_payment_ownership(request, student_id)
        if owner_check is not None:
            return owner_check

        rol_err = _exigir_director_con_escuela(_comprador(request, student_id))
        if rol_err is not None:
            return rol_err

        # Anti price-tampering (mismo criterio que el flujo unificado).
        price_err, _producto = _validar_monto_contra_producto(buy_order, amount)
        if price_err is not None:
            return price_err

        return_url = _frontend_return_url()

        options = _build_webpay_options()
        tx = Transaction(options)

        try:
            response = tx.create(buy_order, session_id, amount, return_url)
            registrar_intento_pago(
                usuario=_comprador(request, student_id),
                buy_order=buy_order,
                token=response['token'],
                item_type='producto',
                monto=amount,
                pay_system='WEBPAY',
            )
            return Response({'url': response['url'], 'token': response['token']}, status=status.HTTP_200_OK)
        except TransbankError as e:
            error_message = str(e)
            return Response({"error": error_message}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def validate_payment_request(self, data):
        amount = data.get('amount')
        session_id = data.get('session_id')
        buy_order = data.get('buy_order')

        if not amount or not isinstance(amount, (int, float)):
            raise ValidationError("Amount is required and must be a valid number.")
        if not session_id or not isinstance(session_id, str):
            raise ValidationError("Session ID is required and must be a valid string.")
        if not buy_order or not isinstance(buy_order, str):
            raise ValidationError("Buy Order is required and must be a valid string.")
        
        return amount, session_id, buy_order
        
class PaymentConfirmationView(APIView):
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request):
        token_ws, product_id, user_id = self.validate_payment_request(request.data)

        owner_check = _enforce_payment_ownership(request, user_id)
        if owner_check is not None:
            return owner_check

        if TransbankTransaction.objects.filter(token=token_ws).exists():
                return Response({
                    "success": False,
                    'details': 'Esta transacción ya fue procesada.'
                }, status=400)
        
        options = _build_webpay_options()
        tx = Transaction(options)
        try:
            result = tx.commit(token_ws)
        except TransbankError as e:
            resolver_intento_pago(token_ws, estado='rechazado', codigo='error_transbank')
            return Response({"success": False, "message": f"Error en la transacción: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

        if result['status'] != 'AUTHORIZED':
            resolver_intento_pago(token_ws, estado='rechazado', codigo=result.get('response_code', result['status']))
            return Response({"success": False, "details": "Pago no autorizado."}, status=status.HTTP_401_UNAUTHORIZED)

        err, user, producto = _resolver_compra_producto(request, result.get('buy_order'), result.get('amount'))
        if err is not None:
            return err
        escuela = user.escuela  # nullable; FK ya resuelve

        try:
            venta = registrar_venta_transbank(
                user=user,
                producto=producto,
                escuela=escuela,
                result=result,
                token_ws=token_ws,
                fecha_venta=parse_accounting_date(result['accounting_date']),
            )
        except IntegrityError:
            # Carrera entre dos confirmaciones del mismo token: ya se registró.
            return Response({"success": False, 'details': 'Esta transacción ya fue procesada.'}, status=400)
        except Exception as e:
            return Response({
                "success": False,
                'details': f'Error al guardar la venta o la transaccion: {str(e)}'
            }, status=500)

        resolver_intento_pago(token_ws, estado='autorizado', codigo=result['status'], venta=venta)
        return Response({"success": True, "details": "Venta creada con éxito.", "data": result}, status=status.HTTP_201_CREATED)

    def validate_payment_request(self, data):
        token_ws = data.get('token_ws')
        product_id = data.get('product_id')
        user_id = data.get('user_id')

        if not product_id or not isinstance(product_id, (int, float)):
            raise ValidationError("product_id is required and must be a valid number.")
        if not token_ws or not isinstance(token_ws, str):
            raise ValidationError("token_ws is required and must be a valid string.")
        if not user_id or not isinstance(user_id, (int, float)):
            raise ValidationError("user_id is required and must be a valid number.")
        
        return token_ws, product_id, user_id

#Pago unificado
class PaymentStrategy(ABC):
    @abstractmethod
    def create_transaction(self, amount, buy_order, session_id) -> dict:
        pass

    @abstractmethod
    def confirm_transaction(self, request_data) -> dict:
        pass

class TransbankUpstreamError(Exception):
    """Transbank (o algo delante) respondió algo inutilizable."""


class TransbankPaymentStrategy(PaymentStrategy):
    def create_transaction(self, amount, buy_order, session_id):
        options = _build_webpay_options()
        tx = Transaction(options)
        return_url = _frontend_return_url()
        try:
            response = tx.create(buy_order, session_id, amount, return_url)
        except json.JSONDecodeError as e:
            # El SDK hace json.loads del body: si Transbank (o un firewall/proxy
            # delante) responde HTML, el error crudo no dice nada. e.doc = body.
            logger.error("Transbank create devolvió no-JSON (host=%s): %r",
                         getattr(options, "integration_type", "?"), (e.doc or "")[:500])
            raise TransbankUpstreamError(
                "Transbank respondió algo que no es JSON (posible bloqueo de red/firewall). "
                "Revisar logs del servidor."
            ) from e

        return {
            "url": response["url"],
            "token": response["token"],
            "payment_method": "transbank"
        }

    def confirm_transaction(self, request_data):
        token, product_id, user_id = self.validate_payment_request(request_data)
        if TransbankTransaction.objects.filter(token=token).exists():
            return {
                "success": False,
                "message": "Esta transacción ya fue procesada."
            }

        options = _build_webpay_options()
        tx = Transaction(options)
        try:
            result = tx.commit(token)
        except TransbankError as e:
            resolver_intento_pago(token, estado='rechazado', codigo='error_transbank')
            return {"success": False, "message": f"Error en la transacción: {e}"}

        if result["status"] == "AUTHORIZED":
            return {
                "success": True,
                "user_id": user_id,
                "product_id": product_id,
                "amount": result["amount"],
                "status": result["status"],
                "transaction_date": result["transaction_date"],
                "extra_data": {
                    "token": token,
                    "buy_order": result["buy_order"],
                    "payment_type_code": result["payment_type_code"]
                }
            }
        else:
            resolver_intento_pago(
                token, estado='rechazado',
                codigo=result.get("response_code", result.get("status")),
            )
            return {
                "success": False,
                "message": "Pago no autorizado."
            }

    def validate_payment_request(self, data):
        token = data.get('token_ws')
        product_id = data.get('product_id')
        user_id = data.get('user_id')

        if not token or not isinstance(token, str):
            raise ValidationError("token_ws is required and must be a valid string.")
        if not product_id or not isinstance(product_id, (int, float)):
            raise ValidationError("product_id is required and must be a valid number.")
        if not user_id or not isinstance(user_id, (int, float)):
            raise ValidationError("user_id is required and must be a valid number.")

        return token, product_id, user_id

class MercadoPagoPaymentStrategy(PaymentStrategy):
    """Stub. La integración real con MercadoPago aún no está implementada.

    Para evitar conceder acceso gratis por accidente, ambos métodos lanzan
    NotImplementedError hasta que se cablee el SDK oficial de MercadoPago
    (verificación de firma del webhook, consulta de payment status, etc.).
    """

    def create_transaction(self, amount, buy_order, session_id):
        raise NotImplementedError(
            "MercadoPago no está implementado. Integrar SDK oficial antes de habilitar."
        )

    def confirm_transaction(self, request_data):
        raise NotImplementedError(
            "MercadoPago no está implementado. Integrar SDK oficial antes de habilitar."
        )

class UnifiedSaleInitiationView(APIView):
    permission_classes = [drf_permissions.IsAuthenticated]

    def post(self, request):
        try:
            amount, session_id, buy_order, method = self.validate_payment_request(request.data)

            item_type = (request.data.get("item_type") or "producto").lower().strip()
            if item_type in ("suscripcion", "subida"):
                return self._iniciar_suscripcion(request, amount, session_id, buy_order, method)

            _, student_id = extract_ids_from_buy_order(buy_order)
            if student_id is None:
                return Response(
                    {"error": "buy_order tiene formato inválido. Esperado: order_<product_id>_<student_id>."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            owner_check = _enforce_payment_ownership(request, student_id)
            if owner_check is not None:
                return owner_check

            # Anti price-tampering: el monto debe coincidir con el precio
            # autoritativo del item (no confiar en el `amount` del cliente).
            # item_type='curso' → compra individual de un estudiante; por defecto
            # 'producto' → compra de llaves (flujo escuela).
            if item_type == "curso":
                price_err, _item = _validar_monto_contra_curso(buy_order, amount)
            else:
                price_err = _exigir_director_con_escuela(_comprador(request, student_id))
                if price_err is None:
                    price_err, _item = _validar_monto_contra_producto(buy_order, amount)
            if price_err is not None:
                return price_err

            strategy = self.get_payment_strategy(method)
            payment_data = strategy.create_transaction(amount, buy_order, session_id)
            registrar_intento_pago(
                usuario=_comprador(request, student_id),
                buy_order=buy_order,
                token=payment_data.get("token"),
                item_type=item_type,
                monto=amount,
                pay_system=method,
            )
            return Response(payment_data, status=status.HTTP_200_OK)
        except NotImplementedError as e:
            return Response({"error": str(e)}, status=status.HTTP_501_NOT_IMPLEMENTED)
        except TransbankUpstreamError as e:
            return Response({"error": str(e)}, status=status.HTTP_502_BAD_GATEWAY)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    def _iniciar_suscripcion(self, request, amount, session_id, buy_order, method):
        """Alta, renovación o cambio de plan: el servidor cotiza y el monto del
        cliente debe coincidir (en una subida, el prorrateo de este momento)."""
        from .suscripciones import SuscripcionError, cotizar, parse_buy_order, plan_activo, registrar_intento
        datos = parse_buy_order(buy_order)
        if datos is None:
            return Response(
                {"error": "buy_order de suscripción inválido. Formato: sus_<plan>_<meses>_<usuario>."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        plan_id, meses, user_id = datos
        owner_check = _enforce_payment_ownership(request, user_id)
        if owner_check is not None:
            return owner_check
        comprador = _comprador(request, user_id)
        err = _exigir_director_con_escuela(comprador)
        if err is not None:
            return err
        try:
            cot = cotizar(comprador.escuela, plan_activo(plan_id), meses)
        except SuscripcionError as e:
            return Response({"error": str(e), "code": e.code}, status=status.HTTP_400_BAD_REQUEST)
        if cot["monto"] <= 0:
            return Response({"error": "No hay nada que pagar por este cambio."}, status=status.HTTP_400_BAD_REQUEST)
        if int(round(float(amount))) != cot["monto"]:
            return Response(
                {"error": "El monto no coincide con la cotización.", "expected": cot["monto"]},
                status=status.HTTP_400_BAD_REQUEST,
            )
        payment_data = self.get_payment_strategy(method).create_transaction(cot["monto"], buy_order, session_id)
        registrar_intento(
            usuario=comprador, buy_order=buy_order, token=payment_data.get("token"),
            cotizacion=cot, pay_system=method,
        )
        return Response(payment_data, status=status.HTTP_200_OK)

    def validate_payment_request(self, data):
        amount = data.get('amount')
        session_id = data.get('session_id')
        buy_order = data.get('buy_order')
        method = data.get('payment_method')

        if not amount or not isinstance(amount, (int, float)):
            raise ValidationError("Amount is required and must be a valid number.")
        if not session_id or not isinstance(session_id, str):
            raise ValidationError("Session ID is required and must be a valid string.")
        if not buy_order or not isinstance(buy_order, str):
            raise ValidationError("Buy Order is required and must be a valid string.")
        if not method or not isinstance(method, str):
            raise ValidationError("Payment method is required and must be a valid string.")

        return amount, session_id, buy_order, method

    def get_payment_strategy(self, method_name: str) -> PaymentStrategy:
        if method_name == "transbank":
            return TransbankPaymentStrategy()
        elif method_name == "mercadopago":
            return MercadoPagoPaymentStrategy()
        raise ValueError("Método de pago no soportado")

class UnifiedPaymentConfirmationView(APIView):
    permission_classes = [drf_permissions.IsAuthenticated]

    def _confirmar_suscripcion(self, request, method, result):
        from .suscripciones import SuscripcionError, avisar_compra, parse_buy_order, registrar_venta_webpay
        extra = result.get("extra_data") or {}
        token = extra.get("token")
        datos = parse_buy_order(extra.get("buy_order"))
        if datos is None:
            return Response({"success": False, "details": "buy_order inválido en la confirmación."},
                            status=status.HTTP_400_BAD_REQUEST)
        _, _, buyer_id = datos
        if buyer_id != request.user.id and not is_admin(request.user):
            return Response({"success": False, "details": "El comprador no coincide con el pago."},
                            status=status.HTTP_403_FORBIDDEN)
        user = request.user if buyer_id == request.user.id else Usuario.objects.filter(id=buyer_id).first()
        if user is None or not user.escuela_id:
            return Response({"success": False, "details": "Comprador sin escuela."},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            venta = registrar_venta_webpay(user=user, method=method, result=result)
        except IntegrityError:
            return Response({"success": False, "details": "Esta transacción ya fue procesada."},
                            status=status.HTTP_200_OK)
        except SuscripcionError as e:
            # Cobrado pero no aplicable: queda como intento rechazado para que el
            # admin lo resuelva a mano (reembolso o cortesía).
            logger.error("Pago de suscripción no aplicado (token=%s): %s", token, e)
            resolver_intento_pago(token, estado='rechazado', codigo=e.code)
            return Response({"success": False, "details": str(e), "code": e.code},
                            status=status.HTTP_400_BAD_REQUEST)
        resolver_intento_pago(token, estado='autorizado', codigo=result.get("status"), venta=venta)
        avisar_compra(venta)
        return Response({"success": True, "details": "Suscripción actualizada.", "data": result},
                        status=status.HTTP_201_CREATED)

    def post(self, request):
        try:
            owner_check = _enforce_payment_ownership(request, request.data.get("user_id"))
            if owner_check is not None:
                return owner_check

            method = request.data.get("payment_method")
            strategy = self.get_payment_strategy(method)

            try:
                result = strategy.confirm_transaction(request.data)
            except NotImplementedError as e:
                return Response({"error": str(e)}, status=status.HTTP_501_NOT_IMPLEMENTED)

            if not result["success"]:
                # Rechazo de negocio (pago no autorizado / token ya procesado): NO
                # es un fallo de autenticación. Devolver 401 acá colisiona con el
                # interceptor de refresh JWT del frontend, que reintenta el POST y
                # dispara un segundo commit sobre el mismo token. Respondemos 200
                # con success:false; el frontend inspecciona el flag `success`.
                return Response({"success": False, "details": result.get("message", "Pago no autorizado.")}, status=status.HTTP_200_OK)

            item_type = (request.data.get("item_type") or "producto").lower().strip()

            if item_type in ("suscripcion", "subida"):
                return self._confirmar_suscripcion(request, method, result)

            if item_type == "curso":
                # Compra individual de curso: otorga acceso 7 días al comprador.
                # El curso y el monto se derivan del buy_order autoritativo de
                # Transbank dentro del servicio (no del cliente).
                token = (result.get("extra_data") or {}).get("token")
                try:
                    venta = registrar_compra_curso_individual(
                        user=request.user,
                        method=method,
                        result=result,
                    )
                except IntegrityError:
                    return Response({"success": False, "details": "Esta transacción ya fue procesada."},
                                    status=status.HTTP_200_OK)
                except CompraCursoError as e:
                    http = (
                        status.HTTP_409_CONFLICT
                        if e.code in ("already_enrolled", "managed_by_school")
                        else status.HTTP_400_BAD_REQUEST
                    )
                    resolver_intento_pago(token, estado='rechazado', codigo=e.code)
                    return Response({"success": False, "details": str(e), "code": e.code}, status=http)
                resolver_intento_pago(token, estado='autorizado', codigo=result.get("status"), venta=venta)
                return Response({"success": True, "details": "Curso adquirido.", "data": result}, status=status.HTTP_201_CREATED)

            err, user, producto = _resolver_compra_producto(
                request, (result.get("extra_data") or {}).get("buy_order"), result.get("amount"),
            )
            if err is not None:
                return err

            try:
                venta = registrar_venta_unificada(
                    user=user,
                    producto=producto,
                    escuela=user.escuela,
                    method=method,
                    result=result,
                )
            except IntegrityError:
                # Carrera entre dos confirmaciones del mismo token: ya se registró.
                return Response({"success": False, "details": "Esta transacción ya fue procesada."},
                                status=status.HTTP_200_OK)

            resolver_intento_pago(
                (result.get("extra_data") or {}).get("token"),
                estado='autorizado', codigo=result.get("status"), venta=venta,
            )
            return Response({"success": True, "details": "Venta completada.", "data": result}, status=status.HTTP_201_CREATED)

        except Exception as e:
            return Response({"success": False, "error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    def get_payment_strategy(self, method_name: str) -> PaymentStrategy:
        if method_name == "transbank":
            return TransbankPaymentStrategy()
        elif method_name == "mercadopago":
            return MercadoPagoPaymentStrategy()
        raise ValueError("Método de pago no soportado")


# ============================================================
# Gestión de suscripción (cupos)
# ============================================================

class SubscriptionStatusView(APIView):
    """GET /api/v1/schools/<school_id>/subscription-status/

    Saldo de la escuela: llaves (`basic.keys_available`), el espejo de cupos
    (`basic`, compatibilidad) y la suscripción completa (`suscripcion`: plan,
    estado, fechas, cupos, cambio programado, funciones; null sin suscripción).
    Auth: admin (cualquier escuela) o director (solo la suya).
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    def get(self, request, school_id):
        from .suscripciones import resumen, suscripcion_de, cupos_activos
        try:
            school_id = int(school_id)
        except (TypeError, ValueError):
            return Response({"detail": "school_id inválido."}, status=status.HTTP_400_BAD_REQUEST)

        if not is_admin(request.user):
            if not is_director(request.user) or request.user.escuela_id != school_id:
                return Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)

        try:
            escuela = Escuela.objects.get(pk=school_id)
        except Escuela.DoesNotExist:
            return Response({"detail": "Escuela no encontrada."}, status=status.HTTP_404_NOT_FOUND)

        sus = suscripcion_de(escuela)
        usados = cupos_activos(sus).count() if sus else 0
        cupos = sus.plan.cupos if sus else 0
        basic = {
            "access": bool(sus and sus.con_acceso()),
            "seats_max": cupos,
            "seats_used": usados,
            "seats_available": max(0, cupos - usados),
            "keys_available": int(escuela.basic_key),
            "access_until": sus.fin if sus else None,
        }
        return Response({
            "escuela_id": escuela.id,
            "basic": basic,
            "suscripcion": resumen(escuela),
        })


class SubscriptionSeatsView(APIView):
    """Cupos de la suscripción de una escuela (un cupo = un estudiante).

    GET    /api/v1/schools/<school_id>/subscription-seats/        → cupos activos
    POST   /api/v1/schools/<school_id>/subscription-seats/        {estudiante_id} → asigna
    DELETE /api/v1/schools/<school_id>/subscription-seats/<cupo_id>/ → libera (reasignable)

    Permisos: admin (cualquier escuela) o director (solo la suya). Un director
    con sede (plan Pro) solo ve y mueve los cupos de alumnos de su sede.
    """
    permission_classes = [drf_permissions.IsAuthenticated]

    @staticmethod
    def _visibles(request, school_id):
        from schools.equipo import estudiantes_visibles
        return estudiantes_visibles(request.user, school_id)

    def _authz(self, request, school_id):
        try:
            school_id = int(school_id)
        except (TypeError, ValueError):
            return None, Response({"detail": "school_id inválido."}, status=status.HTTP_400_BAD_REQUEST)
        if not is_admin(request.user):
            if not is_director(request.user) or request.user.escuela_id != school_id:
                return None, Response({"detail": "No autorizado."}, status=status.HTTP_403_FORBIDDEN)
        return school_id, None

    def get(self, request, school_id, cupo_id=None):
        from .models import CupoSuscripcion
        school_id, err = self._authz(request, school_id)
        if err is not None:
            return err
        qs = (
            CupoSuscripcion.objects
            .filter(suscripcion__escuela_id=school_id, liberado_en__isnull=True,
                    estudiante__in=self._visibles(request, school_id))
            .select_related("estudiante")
            .annotate(cursos=Count("estudiante__estudiantecurso"))
            .order_by("-asignado_en")
        )
        results = [
            {
                "id": c.id,
                "estudiante": {
                    "id": c.estudiante_id,
                    "nombre": f"{c.estudiante.nombre} {c.estudiante.apellido}".strip(),
                    "email": c.estudiante.email,
                },
                "asignado_en": c.asignado_en,
                "cursos": c.cursos,
            }
            for c in qs
        ]
        return Response({"count": len(results), "results": results})

    def post(self, request, school_id, cupo_id=None):
        from .suscripciones import SuscripcionError, asignar_cupo
        school_id, err = self._authz(request, school_id)
        if err is not None:
            return err
        try:
            estudiante = Usuario.objects.get(pk=int(request.data.get("estudiante_id")), is_estudiante=True)
        except (Usuario.DoesNotExist, TypeError, ValueError):
            return Response({"error": "Estudiante no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        if estudiante.escuela_id != school_id:
            return Response({"error": "El estudiante no pertenece a tu escuela."}, status=status.HTTP_403_FORBIDDEN)
        if not self._visibles(request, school_id).filter(pk=estudiante.pk).exists():
            return Response({"error": "Estudiante no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        try:
            cupo = asignar_cupo(Escuela.objects.get(pk=school_id), estudiante, por=request.user)
        except SuscripcionError as e:
            return Response({"error": str(e), "code": e.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"status": "assigned", "id": cupo.id}, status=status.HTTP_201_CREATED)

    def delete(self, request, school_id, cupo_id):
        from .models import CupoSuscripcion
        from .suscripciones import liberar_cupo
        school_id, err = self._authz(request, school_id)
        if err is not None:
            return err
        cupo = (
            CupoSuscripcion.objects.select_related("estudiante")
            .filter(pk=cupo_id, suscripcion__escuela_id=school_id,
                    estudiante__in=self._visibles(request, school_id)).first()
        )
        if cupo is None:
            return Response({"detail": "Cupo no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        if cupo.liberado_en is not None:
            return Response({"status": "already_released"}, status=status.HTTP_200_OK)
        liberar_cupo(cupo.estudiante)
        return Response({"status": "released"}, status=status.HTTP_200_OK)

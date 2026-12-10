from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import (
    ProductoViewSet,
    VentaViewSet,
    AccessKeyViewSet,
    SaleInitiationViewSet,
    PaymentConfirmationView,
    EstudianteCursoViewSet,
    UnifiedSaleInitiationView,
    UnifiedPaymentConfirmationView,
    ActivarCursoView,
    ExtenderLlaveView,
    RevocarLlaveView,
    CanjearLlaveView,
    CodigosView,
    CodigoAnularView,
    EstudianteCursoDetailViewSet,
    EstudiantesCursosActivosPorEscuelaView,
    CursosDisponiblesParaUsuarioView,
    SolicitudAccesoViewSet,
)

from . import views_admin, views_suscripcion as vs

router = DefaultRouter()
router.register(r'productos', ProductoViewSet)
router.register(r'ventas', VentaViewSet)
router.register(r'access_key', AccessKeyViewSet)
router.register(r'estudiante_curso', EstudianteCursoViewSet)
router.register(r'estudiante-cursos-detail', EstudianteCursoDetailViewSet, basename='estudiante-curso-detail')
router.register(r'solicitudes', SolicitudAccesoViewSet, basename='solicitud-acceso')
router.register(r'admin/planes-suscripcion', vs.PlanSuscripcionAdminViewSet, basename='admin-planes-suscripcion')

urlpatterns = [
    # Suscripciones de escuelas (director + catálogo público + admin).
    path('suscripcion/planes/', vs.PlanesPublicosView.as_view(), name='suscripcion_planes'),
    path('suscripcion/', vs.MiSuscripcionView.as_view(), name='mi_suscripcion'),
    path('suscripcion/cotizar/', vs.CotizarView.as_view(), name='suscripcion_cotizar'),
    path('suscripcion/bajada/', vs.BajadaView.as_view(), name='suscripcion_bajada'),
    path('suscripcion/no-renovar/', vs.NoRenovarView.as_view(), name='suscripcion_no_renovar'),
    path('suscripcion/facturacion/', vs.FacturacionView.as_view(), name='suscripcion_facturacion'),
    path('suscripcion/transferencia/', vs.TransferenciaView.as_view(), name='suscripcion_transferencia'),
    path('suscripcion/transferencia/<int:venta_id>/', vs.TransferenciaView.as_view(), name='suscripcion_transferencia_anular'),
    path('admin/suscripciones/<int:escuela_id>/', vs.SuscripcionEscuelaAdminView.as_view(), name='admin_suscripcion_escuela'),
    path('admin/ventas/<int:venta_id>/transferencia/', vs.TransferenciaAdminView.as_view(), name='admin_transferencia'),
    # Sección Comercial del panel de admin.
    path('admin/panorama/', views_admin.PanoramaView.as_view(), name='admin_panorama'),
    path('admin/ventas/', views_admin.VentasAdminView.as_view(), name='admin_ventas'),
    path('admin/ventas/<int:venta_id>/', views_admin.VentaAdminDetalleView.as_view(), name='admin_venta_detalle'),
    path('admin/intentos/', views_admin.IntentosAdminView.as_view(), name='admin_intentos'),
    path('admin/precios/evolucion/', views_admin.PrecioEvolucionView.as_view(), name='admin_precio_evolucion'),
    path('admin/precios/historial/', views_admin.PrecioHistorialView.as_view(), name='admin_precio_historial'),
    path('admin/cartera/<str:segmento>/', views_admin.CarteraView.as_view(), name='admin_cartera'),
    path('admin/escuelas/<int:escuela_id>/ficha/', views_admin.EscuelaFichaView.as_view(), name='admin_escuela_ficha'),
    path('admin/oportunidades/', views_admin.OportunidadesView.as_view(), name='admin_oportunidades'),
    path('webpay_init/', SaleInitiationViewSet.as_view(), name='webpay_init_view'),
    path('webpay_confirm/', PaymentConfirmationView.as_view(), name='webpay_confirm_view'),
    path('pay_init/', UnifiedSaleInitiationView.as_view(), name='pay_init_view'),
    path('pay_confirm/', UnifiedPaymentConfirmationView.as_view(), name='pay_confirm_view'),
    path('activar_curso/', ActivarCursoView.as_view(), name='activar_curso_view'),
    path('extender_llave/', ExtenderLlaveView.as_view(), name='extender_llave_view'),
    path('revocar_llave/', RevocarLlaveView.as_view(), name='revocar_llave_view'),
    path('canjear_llave/', CanjearLlaveView.as_view(), name='canjear_llave_view'),
    path('codigos/', CodigosView.as_view(), name='codigos_view'),
    path('codigos/<uuid:codigo_id>/anular/', CodigoAnularView.as_view(), name='codigo_anular_view'),
    path('escuelas/<int:escuela_id>/estudiantes-cursos-activos/', EstudiantesCursosActivosPorEscuelaView.as_view(),name='estudiantes_cursos_activos_por_escuela'),
    path(
        "escuelas/<int:escuela_id>/usuario/<int:user_id>/cursos-disponibles/",
        CursosDisponiblesParaUsuarioView.as_view(),
        name="cursos_disponibles_por_usuario",
    ),
] + router.urls

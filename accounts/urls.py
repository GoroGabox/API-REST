from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView
from .views_admin import (
    AdminActividadView, AdminBandejaView, AdminBuscarView, AdminCalidadView, AdminEstadoView, AdminResumenView,
)
from .views_admin_aprendizaje import (
    AdminAprendizajeView, AdminCertificadosView, AdminIntentosView, AdminPreguntasStatsView,
)
from .views_admin_estudiantes import AdminEstudianteFichaView, AdminEstudiantesView
from .views_estudiante import MiAvanceView, MiHoyView
from .views_director import (
    DirectorActividadView, DirectorAprendizajeView, DirectorBandejaView, DirectorEstudianteFichaView,
    DirectorEstudiantesView, DirectorMovimientosLlavesView,
)
from .views_analitica import AnaliticaPruebasView, AnaliticaRespuestasView
from .views import (
    MyTokenObtainPairView,
    UsuarioListView,
    UsuarioRetrieveUpdateDestroyView,
    UsuarioRegisterView,
    BulkStudentCreateView,
    DirectorProfileViewSet,
    EstudianteProfileViewSet,
    PasswordResetRequestView,
    PasswordResetInviteView,
    CustomPasswordResetConfirmView,
    LogOutAPIView,
    CertificadoViewSet,
    PruebaViewSet,
    PruebaEjercicioViewSet,
    GroupViewSet,
    PermissionViewSet,
    EstudianteLeccionViewSet,
    GenerarPruebaView,
    GenerarPruebaGratisView,
    CalificarPruebaGratisView,
    ProgresoEstudiantesView,
    EscuelaConDirectorView,
    SubmitPruebaView,
    QuizLeccionView,
    MisPruebasView,
    MisPruebasDetalleView,
    MisCertificadosView,
    ExamenFinalElegibilidadView,
    MisExamenesFinalesView,
    VerifyCertificadoView,
    MeView,
    MeStatsView,
    MisTemasView,
    MeAchievementsView,
    TwoFASetupView,
    TwoFAVerifyView,
    TwoFADisableView,
    TwoFARecoveryRegenerateView,
    TwoFAAdminDisableView,
    PushTokensView,
    PushTokenDeleteView,
    NotificacionesView,
    NotificacionMarcarLeidaView,
    NotificacionesMarcarTodasView,
    SocialLoginGoogleView,
    SocialLoginAppleView,
)

router = DefaultRouter()
router.register(r'perfil-director', DirectorProfileViewSet)
router.register(r'perfil-estudiante', EstudianteProfileViewSet)
router.register(r'certificados', CertificadoViewSet)
router.register(r'pruebas', PruebaViewSet)
router.register(r'prueba-ejercicio', PruebaEjercicioViewSet)
router.register(r'groups', GroupViewSet, basename='group')
router.register(r'permissions', PermissionViewSet, basename='permission')
router.register(r'estudiante-leccion', EstudianteLeccionViewSet, basename='estudiante_leccion')

urlpatterns = [
    path('login/', MyTokenObtainPairView.as_view(), name='login_view'),
    path('social/google/', SocialLoginGoogleView.as_view(), name='social_google'),
    path('social/apple/', SocialLoginAppleView.as_view(), name='social_apple'),
    path('token/refresh/', TokenRefreshView.as_view(), name='token_refresh_view'),
    path('logout/', LogOutAPIView.as_view(), name='logout_view'),
    path('register/', UsuarioRegisterView.as_view(), name='user_register_view'),
    path('bulk-students/', BulkStudentCreateView.as_view(), name='bulk_students_view'),
    path('list_user/', UsuarioListView.as_view(), name='list_users_view'),
    path('retrive_update_delete-user/<int:pk>/', UsuarioRetrieveUpdateDestroyView.as_view(), name='retrive_update_delete_users_view'),
    path('reset_password/', PasswordResetRequestView.as_view(), name='reset_password'),
    path('password-reset-invite/<int:user_id>/', PasswordResetInviteView.as_view(), name='password_reset_invite'),
    path('new_password/<uidb64>/<token>/', CustomPasswordResetConfirmView.as_view(), name='new_password'),
    path('tests/generate/', GenerarPruebaView.as_view(), name='generate_test'),
    path('tests/generate_free/', GenerarPruebaGratisView.as_view(), name='generate_free_test'),
    path('tests/grade_free/', CalificarPruebaGratisView.as_view(), name='grade_free_test'),
    path("progreso-estudiantes/<int:escuela_id>/", ProgresoEstudiantesView.as_view(), name="progreso-estudiantes"),
    path("registrar-escuela-director/", EscuelaConDirectorView.as_view(), name="registrar_escuela_director"),

    # Pruebas: submit + historial + detalle
    path("tests/<int:prueba_id>/submit/", SubmitPruebaView.as_view(), name="submit_test"),
    path("lessons/<int:leccion_id>/quiz/", QuizLeccionView.as_view(), name="quiz_leccion"),
    path("me/tests/", MisPruebasView.as_view(), name="mis_pruebas"),
    path("me/tests/<int:prueba_id>/", MisPruebasDetalleView.as_view(), name="mis_pruebas_detalle"),

    # Certificados
    path("me/certificates/", MisCertificadosView.as_view(), name="mis_certificados"),
    path("certificates/<uuid:codigo>/verify/", VerifyCertificadoView.as_view(), name="verify_certificado"),

    # Examen final: estado / elegibilidad (puede rendir, plazo, curso completado)
    path("me/courses/<int:curso_id>/final-exam/", ExamenFinalElegibilidadView.as_view(), name="examen_final_elegibilidad"),
    path("me/final-exams/", MisExamenesFinalesView.as_view(), name="mis_examenes_finales"),
    path("analitica/pruebas/", AnaliticaPruebasView.as_view(), name="analitica_pruebas"),
    path("analitica/respuestas/", AnaliticaRespuestasView.as_view(), name="analitica_respuestas"),

    # Perfil + gamificación
    path("me/", MeView.as_view(), name="me_profile"),
    path("me/stats/", MeStatsView.as_view(), name="me_stats"),
    # Panel de admin (solo lectura): Resumen, Estado del sistema, Calidad del contenido.
    path("admin/resumen/", AdminResumenView.as_view(), name="admin_resumen"),
    path("admin/bandeja/", AdminBandejaView.as_view(), name="admin_bandeja"),
    path("director/bandeja/", DirectorBandejaView.as_view(), name="director_bandeja"),
    path("director/estudiantes/", DirectorEstudiantesView.as_view(), name="director_estudiantes"),
    path("director/aprendizaje/", DirectorAprendizajeView.as_view(), name="director_aprendizaje"),
    path("director/movimientos-llaves/", DirectorMovimientosLlavesView.as_view(), name="director_movimientos_llaves"),
    path("director/actividad/", DirectorActividadView.as_view(), name="director_actividad"),
    path("director/estudiantes/<int:user_id>/ficha/", DirectorEstudianteFichaView.as_view(), name="director_estudiante_ficha"),
    path("admin/estudiantes/", AdminEstudiantesView.as_view(), name="admin_estudiantes"),
    path("admin/aprendizaje/", AdminAprendizajeView.as_view(), name="admin_aprendizaje"),
    path("admin/aprendizaje/intentos/", AdminIntentosView.as_view(), name="admin_aprendizaje_intentos"),
    path("admin/aprendizaje/certificados/", AdminCertificadosView.as_view(), name="admin_aprendizaje_certificados"),
    path("admin/aprendizaje/preguntas/", AdminPreguntasStatsView.as_view(), name="admin_aprendizaje_preguntas"),
    path("admin/estudiantes/<int:user_id>/ficha/", AdminEstudianteFichaView.as_view(), name="admin_estudiante_ficha"),
    path("admin/estado/", AdminEstadoView.as_view(), name="admin_estado"),
    path("admin/actividad/", AdminActividadView.as_view(), name="admin_actividad"),
    path("admin/buscar/", AdminBuscarView.as_view(), name="admin_buscar"),
    path("admin/calidad/", AdminCalidadView.as_view(), name="admin_calidad"),
    path("me/temas/", MisTemasView.as_view(), name="me_temas"),
    path("me/hoy/", MiHoyView.as_view(), name="me_hoy"),
    path("me/avance/", MiAvanceView.as_view(), name="me_avance"),
    path("me/achievements/", MeAchievementsView.as_view(), name="me_achievements"),

    # 2FA (TOTP)
    path("me/2fa/setup/", TwoFASetupView.as_view(), name="me_2fa_setup"),
    path("me/2fa/verify/", TwoFAVerifyView.as_view(), name="me_2fa_verify"),
    path("me/2fa/disable/", TwoFADisableView.as_view(), name="me_2fa_disable"),
    path("me/2fa/recovery-codes/", TwoFARecoveryRegenerateView.as_view(), name="me_2fa_recovery"),
    path("users/<int:user_id>/2fa/disable/", TwoFAAdminDisableView.as_view(), name="admin_2fa_disable"),

    # Notificaciones + push
    path("me/push-token/", PushTokensView.as_view(), name="me_push_token"),
    path("me/push-token/<str:token>/", PushTokenDeleteView.as_view(), name="me_push_token_delete"),
    path("me/notifications/", NotificacionesView.as_view(), name="me_notifications"),
    path("me/notifications/<int:pk>/read/", NotificacionMarcarLeidaView.as_view(), name="me_notification_read"),
    path("me/notifications/read-all/", NotificacionesMarcarTodasView.as_view(), name="me_notifications_read_all"),
] + router.urls

import secrets
import string

from django.conf import settings
from django.db import models


# Alfabeto sin caracteres ambiguos (0/O, 1/I) para códigos legibles/dictables.
_CODIGO_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generar_codigo_escuela(length: int = 6) -> str:
    """Genera un código de escuela único (mayúsculas, sin ambigüedad).

    El estudiante lo ingresa para pedir acceso, así que prioriza que sea corto
    y fácil de dictar. Reintenta ante colisiones (rarísimas con 32^6).
    """
    while True:
        codigo = "".join(secrets.choice(_CODIGO_ALPHABET) for _ in range(length))
        if not Escuela.objects.filter(codigo=codigo).exists():
            return codigo


# Create your models here.
class Escuela(models.Model):
    """Modelo de licencia mixto (un solo tipo de llave y de suscripcion):

    - **Llaves** (`basic_key`): acceso TEMPORAL. Cada activacion descuenta 1
      llave y crea una AccessKey con expiracion (7 dias por defecto).
    - **Suscripcion** (`basic_access`): acceso acotado por cupos
      (`basic_seats_max`) y por la vigencia de la suscripcion
      (`basic_access_until`, null = sin vencimiento). Cada activacion descuenta
      1 seat; liberar un estudiante restituye el seat. No consume llaves.
    """
    id = models.AutoField(primary_key=True, auto_created=True)
    nombre = models.CharField(max_length=100)
    direccion = models.CharField(max_length=200)
    email = models.EmailField()
    telefono = models.CharField(max_length=20)

    # Código único que el estudiante ingresa para pedir acceso a esta escuela.
    codigo = models.CharField(max_length=12, unique=True, null=True, blank=True, db_index=True)

    # Llaves (unidades reservables con expiracion)
    basic_key = models.IntegerField(default=0)

    # Suscripcion (acceso ilimitado en tiempo con tope de cupos)
    basic_access = models.BooleanField(default=False)
    basic_seats_max = models.IntegerField(default=0)
    basic_seats_used = models.IntegerField(default=0)
    # Fin de la suscripción (null = sin vencimiento). Los cupos asignados vencen
    # con ella; renovar la extiende.
    basic_access_until = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        # Toda escuela nace con un código; se genera una sola vez y no cambia.
        if not self.codigo:
            self.codigo = generar_codigo_escuela()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.nombre

# Rutas fijas bajo /courses/ que un slug no puede ocupar (ver schools/urls.py).
_SLUGS_RESERVADOS = {"generate", "plan", "import"}


def slug_unico_curso(nombre, excluir_pk=None):
    """Slug estable para la URL pública del curso (/explore/<slug>).

    Sale del nombre ("Curso Profesional Clase A4" → "curso-profesional-clase-a4")
    y se desambigua con -2, -3… El front enlaza por slug para que la URL no
    dependa del id, que cambia entre bases (local vs producción).
    """
    from django.utils.text import slugify

    base = slugify(nombre or "")[:70] or "curso"
    if base in _SLUGS_RESERVADOS or base.isdigit():
        base = f"curso-{base}"
    slug, n = base, 2
    qs = Curso.objects.all()
    if excluir_pk is not None:
        qs = qs.exclude(pk=excluir_pk)
    while qs.filter(slug=slug).exists():
        slug, n = f"{base}-{n}", n + 1
    return slug


class Sede(models.Model):
    """Sucursal de una escuela (plan Pro). Un director o estudiante con sede
    solo opera dentro de ella; sin sede, ve toda la escuela."""
    escuela = models.ForeignKey(Escuela, on_delete=models.CASCADE, related_name='sedes')
    nombre = models.CharField(max_length=100)

    class Meta:
        ordering = ['nombre']
        constraints = [models.UniqueConstraint(fields=['escuela', 'nombre'], name='unique_sede_por_escuela')]

    def __str__(self):
        return f"{self.escuela} · {self.nombre}"


class Curso(models.Model):
    id = models.AutoField(primary_key=True, auto_created=True)
    nombre = models.CharField(max_length=100)
    # URL pública del curso. Se genera del nombre al crear si viene vacío;
    # editable por el admin, pero cambiarlo rompe los enlaces ya publicados.
    slug = models.SlugField(max_length=80, unique=True, blank=True)
    codigo = models.CharField(max_length=10, null=True)
    descripcion = models.TextField()
    # El precio vive en PlanCurso (fuente única): el plan de 7 días es el valor
    # unitario. `Curso` ya no guarda `costo`.
    url_image = models.URLField(null=True, default="http://placeholder.url")
    url_icon = models.URLField(null=True, default="http://placeholder.url")
    is_profesional = models.BooleanField(default=False)

    class Meta:
        ordering = ['id']

    def __str__(self):
        return self.nombre

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slug_unico_curso(self.nombre, excluir_pk=self.pk)
        super().save(*args, **kwargs)


class PlanCurso(models.Model):
    """Precio B2C de un curso por plan/duración (listado de valores por curso).

    Cada llave habilita 7 días; los planes son múltiplos de 7 (7/14/35). El
    precio es INDEPENDIENTE por plan (no un múltiplo fijo del unitario), lo que
    permite descuentos por duración. `precio_referencia` es el precio "antes"
    (tachado) para mostrar el ahorro. El plan de 7 días es el valor unitario que
    se muestra en /explore (fuente única de precio del curso).
    """
    DIAS_CHOICES = [(7, "7 días"), (14, "14 días"), (35, "35 días (1 mes + 5 de regalo)")]

    curso = models.ForeignKey(Curso, on_delete=models.CASCADE, related_name="planes")
    dias = models.IntegerField(choices=DIAS_CHOICES)
    precio = models.IntegerField()  # CLP, precio final del plan
    precio_referencia = models.IntegerField(null=True, blank=True)  # "antes" (tachado)
    etiqueta = models.CharField(max_length=60, blank=True, default="")
    activo = models.BooleanField(default=True)
    orden = models.IntegerField(default=0)

    class Meta:
        unique_together = ("curso", "dias")
        ordering = ["curso", "dias"]

    def __str__(self):
        return f"{self.curso.nombre} · {self.dias}d · ${self.precio}"


# Preguntas que usa una Sesión Temática del Gimnasio. Una categoría solo se
# ofrece para esa sesión si tiene al menos esta cantidad de ejercicios.
# Fuente única: `accounts.services.SIZES['categoria']` la reutiliza.
PREGUNTAS_SESION_TEMATICA = 15
# Preguntas por intento del quiz de unidad. Si la unidad tiene menos grupos de
# ejercicios en el banco, el quiz usa las preguntas embebidas de la lección.
PREGUNTAS_QUIZ_UNIDAD = 10


class Categoria(models.Model):
    id = models.AutoField(primary_key=True, auto_created=True)
    nombre = models.CharField(max_length=100)
    color_hex = models.CharField(max_length=10, default="#545050")
    def __str__(self):
        return self.nombre


class Unidad(models.Model):
    """Agrupacion de Lecciones dentro de un Curso (ej: 'Unidad 2 - Senales')."""
    curso = models.ForeignKey(Curso, on_delete=models.CASCADE, related_name='unidades')
    nombre = models.CharField(max_length=100)
    orden = models.IntegerField(default=0)
    descripcion = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['curso', 'orden', 'id']
        constraints = [
            models.UniqueConstraint(fields=['curso', 'orden'], name='unique_unidad_orden_por_curso'),
        ]

    def __str__(self):
        return f"{self.curso.nombre} / U{self.orden} - {self.nombre}"


class Leccion(models.Model):
    TIPO_CHOICES = [
        ('texto', 'Texto / Lectura'),
        ('video', 'Video'),
        ('audio', 'Audio'),
        ('quiz', 'Quiz'),
        ('drag', 'Drag & Drop'),
        ('identify', 'Identificar'),
    ]

    id = models.AutoField(primary_key=True, auto_created=True)
    curso = models.ForeignKey(Curso, on_delete=models.CASCADE)
    unidad = models.ForeignKey(Unidad, on_delete=models.SET_NULL, null=True, blank=True, related_name='lecciones')
    categoria = models.ForeignKey(Categoria, on_delete=models.SET_NULL, null=True)
    nombre = models.CharField(max_length=100)
    posicion = models.IntegerField()
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES, default='video')
    descripcion = models.CharField(max_length=255, null=True)
    contenido = models.TextField(blank=True, default='')          # markdown/HTML para detalle
    transcripcion = models.TextField(blank=True, default='')
    duracion_min = models.IntegerField(default=0)                  # minutos estimados
    url_video = models.URLField(default="http://placeholder.url")
    url_audio = models.URLField(default="http://placeholder.url")
    url_pdf = models.URLField(blank=True, default='')
    # Lección propia de una escuela (plan de estudio personalizado). Null = lección
    # de la plataforma. Las propias van con `unidad=None` y solo las agrega el
    # resolver `schools.plan_estudio` al plan de su escuela.
    escuela = models.ForeignKey(
        Escuela, on_delete=models.CASCADE, null=True, blank=True, related_name='lecciones_propias',
    )

    class Meta:
        ordering = ['curso', 'posicion', 'id']

    def __str__(self):
        return self.nombre


class LeccionFuente(models.Model):
    leccion = models.ForeignKey(Leccion, on_delete=models.CASCADE, related_name="fuentes")
    fuente_nombre = models.CharField(max_length=255)
    pagina_inicio = models.IntegerField()
    pagina_fin = models.IntegerField()
    tema_regulatorio = models.CharField(max_length=255, blank=True, default='')
    fragmento_resumen = models.TextField(blank=True, default='')
    hash_fragmento = models.CharField(max_length=64, blank=True, default='')

    class Meta:
        ordering = ['leccion', 'pagina_inicio']

    def __str__(self):
        return f"{self.leccion.nombre} / {self.fuente_nombre} pp. {self.pagina_inicio}-{self.pagina_fin}"

class LeccionRecurso(models.Model):
    """Todo lo que acompaña al texto de una lección: figuras, audio, video, PDFs.

    El texto vive en ``Leccion.contenido`` (Markdown). Las figuras se insertan en él
    con marcadores ``{{figura:<clave>}}`` (los pone el redactor del pipeline); el
    cliente reemplaza cada marcador por el recurso con esa ``clave``. Los recursos no
    referenciados se muestran aparte (galería, reproductor, descargas) según ``rol``.

    ``meta`` (JSON) guarda lo específico del tipo: ``pie``, ``alt``, ``pagina``,
    ``paginas``, ``ancho``, ``alto``, ``duracion_seg``, ``origen``, ``mapeo``, ``hash``…
    Los campos ``Leccion.url_audio/url_video/url_pdf`` son un ESPEJO de compatibilidad
    que se rellena desde aquí (``schools.services.sync_media_mirror``).
    """
    TIPO_CHOICES = [
        ('imagen', 'Imagen'),
        ('audio', 'Audio'),
        ('video', 'Video'),
        ('pdf', 'PDF'),
    ]
    ROL_CHOICES = [
        ('figura', 'Figura del libro'),
        ('narracion', 'Narración (audio de la lectura)'),
        ('principal', 'Medio principal'),
        ('paginas_libro', 'Páginas del libro'),
        ('descarga', 'Descarga'),
    ]

    leccion = models.ForeignKey(Leccion, on_delete=models.CASCADE, related_name="recursos")
    tipo = models.CharField(max_length=10, choices=TIPO_CHOICES)
    rol = models.CharField(max_length=20, choices=ROL_CHOICES, default='figura')
    clave = models.CharField(max_length=64)          # id del marcador ({{figura:<clave>}}) o 'audio', 'paginas'…
    url = models.URLField(max_length=500)
    orden = models.IntegerField(default=0)
    titulo = models.CharField(max_length=255, blank=True, default='')
    meta = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["orden", "id"]
        constraints = [
            models.UniqueConstraint(fields=["leccion", "clave"], name="uniq_recurso_leccion_clave"),
        ]

    def __str__(self):
        return f"{self.leccion_id} · {self.tipo}/{self.rol} · {self.clave}"


def slug_unico_glosario(termino, excluir_pk=None):
    """Slug estable de la ficha del término (`glosary/<slug>/`), desambiguado con -2, -3…"""
    from django.utils.text import slugify

    base = slugify(termino or "")[:110] or "termino"
    if base.isdigit():
        base = f"termino-{base}"
    slug, n = base, 2
    qs = Glosario.objects.all()
    if excluir_pk is not None:
        qs = qs.exclude(pk=excluir_pk)
    while qs.filter(slug=slug).exists():
        slug, n = f"{base}-{n}", n + 1
    return slug


class Glosario(models.Model):
    """Término del glosario. Las lecciones lo enlazan al mostrarse
    (`schools.glosario.terminos_en_leccion`), sin marcar el texto guardado.

    `formas` = variantes que se enlazan (plural, sinónimos, siglas; incluye el
    término). `fuentes` = de dónde sale la definición (solo de la fuente: guía,
    libro o cita literal de una lección). `origen=manual` = lo escribió el
    admin; `import_glosario` nunca lo pisa.
    """
    ORIGEN_CHOICES = [
        ('guia', 'Glosario de la guía'),
        ('libro', 'Glosario del libro'),
        ('leccion', 'Extraído de una lección'),
        ('manual', 'Manual'),
    ]

    id = models.AutoField(primary_key=True, auto_created=True)
    termino = models.CharField(max_length=150, null=True)
    slug = models.SlugField(max_length=120, unique=True, blank=True)
    significado = models.TextField(null=True)
    formas = models.JSONField(default=list, blank=True)
    categoria = models.ForeignKey(Categoria, null=True, blank=True, on_delete=models.SET_NULL,
                                  related_name='terminos_glosario')
    ejemplo = models.TextField(blank=True, default='')
    imagen_url = models.URLField(max_length=500, blank=True, default='')
    imagen_pie = models.CharField(max_length=300, blank=True, default='')
    imagen_recurso = models.ForeignKey('LeccionRecurso', null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name='terminos_glosario')
    fuentes = models.JSONField(default=list, blank=True)
    origen = models.CharField(max_length=10, choices=ORIGEN_CHOICES, default='manual')
    cursos = models.ManyToManyField(Curso, blank=True, related_name='terminos_glosario')
    enlazar = models.BooleanField(default=True)
    activo = models.BooleanField(default=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['termino', 'id']

    def __str__(self):
        return self.termino or f"Término #{self.pk}"

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slug_unico_glosario(self.termino, excluir_pk=self.pk)
        if self.termino and not self.formas:
            self.formas = [self.termino]
        super().save(*args, **kwargs)

class Recurso(models.Model):
    """Recursos descargables de la biblioteca (PDFs principalmente).

    `requires_owned_course=True` restringe la visibilidad al estudiante que
    posee acceso al curso vinculado.
    """
    TIPO_CHOICES = [
        ('pdf', 'PDF'),
        ('video', 'Video'),
        ('audio', 'Audio'),
        ('link', 'Enlace externo'),
    ]
    titulo = models.CharField(max_length=200)
    descripcion = models.CharField(max_length=500, blank=True, default='')
    categoria = models.ForeignKey(Categoria, on_delete=models.SET_NULL, null=True, blank=True)
    curso = models.ForeignKey(Curso, on_delete=models.SET_NULL, null=True, blank=True, related_name='recursos')
    leccion = models.ForeignKey('Leccion', on_delete=models.SET_NULL, null=True, blank=True,
                                related_name='recursos_biblioteca')  # 'recursos' = LeccionRecurso
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES, default='pdf')
    url = models.URLField()
    paginas = models.IntegerField(null=True, blank=True)
    size_bytes = models.BigIntegerField(null=True, blank=True)
    requires_owned_course = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']

    def __str__(self):
        return self.titulo


class Ejercicio(models.Model):
    id = models.AutoField(primary_key=True, auto_created=True)
    categoria = models.ForeignKey(Categoria, on_delete=models.SET_NULL, null=True)
    curso = models.ForeignKey(Curso, on_delete=models.SET_NULL, null=True)
    leccion = models.ForeignKey(Leccion, on_delete=models.SET_NULL, null=True)
    pregunta = models.TextField(null=True, blank=True, default="Pregunta", max_length=510)
    imagen = models.URLField(default="http://placeholder.url")
    opcion_a = models.CharField(max_length=255, null=True, blank=True)
    opcion_b = models.CharField(max_length=255, null=True, blank=True)
    opcion_c = models.CharField(max_length=255, null=True, blank=True)
    opcion_d = models.CharField(max_length=255, null=True, blank=True)
    opcion_e = models.CharField(max_length=255, null=True, blank=True)
    opcion_f = models.CharField(max_length=255, null=True, blank=True)
    respuesta = models.CharField(max_length=255, null=True)
    # Selección múltiple: `multiple=True` indica que hay varias opciones
    # correctas (el cliente renderiza checkboxes). `respuestas_correctas` es la
    # fuente de verdad para esos casos — lista de keys, p.ej. ["c", "e"]. Para
    # preguntas de respuesta única se sigue usando `respuesta` (texto de la
    # opción correcta); así no se rompe el catálogo ni el importador existentes.
    multiple = models.BooleanField(default=False)
    respuestas_correctas = models.JSONField(default=list, blank=True)
    explicacion = models.TextField(blank=True, default="")
    # Unidades (de uno o varios cursos/licencias) cuyo quiz puede usar este
    # ejercicio. Sin unidades = pool común. El curso sale de `unidad.curso`.
    unidades = models.ManyToManyField(
        'Unidad', through='EjercicioUnidad', related_name='ejercicios', blank=True,
    )
    # Variantes de una misma pregunta (mismo enunciado, otras alternativas)
    # comparten `grupo`: un quiz nunca muestra dos del mismo grupo.
    grupo = models.CharField(max_length=64, blank=True, default="")
    fuente = models.CharField(max_length=120, blank=True, default="")

    class Meta:
        ordering = ['id']

    def __str__(self):
        return self.pregunta


class EjercicioUnidad(models.Model):
    """Vínculo ejercicio ↔ unidad (un ejercicio puede servir a varias licencias)."""
    ORIGEN_CHOICES = [
        ('docx', 'Cuestionario del curso'),
        ('clasificacion', 'Clasificación automática'),
        ('manual', 'Manual'),
    ]
    ejercicio = models.ForeignKey(Ejercicio, on_delete=models.CASCADE, related_name='vinculos_unidad')
    unidad = models.ForeignKey(Unidad, on_delete=models.CASCADE, related_name='vinculos_ejercicio')
    origen = models.CharField(max_length=20, choices=ORIGEN_CHOICES, default='manual')
    confianza = models.FloatField(null=True, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['ejercicio', 'unidad'], name='unique_ejercicio_unidad'),
        ]

    def __str__(self):
        return f"{self.ejercicio_id} → {self.unidad}"


# ---------------------------------------------------------------------------
# Planes de estudio por escuela (curso base + capa de la escuela)
# ---------------------------------------------------------------------------

class PlanEstudio(models.Model):
    """Versión de un curso de la plataforma adaptada al plan de estudio legal de
    una escuela. Es una CAPA sobre el curso base (orden, ocultas, nombres y
    lecciones propias); el contenido del base se hereda. Lógica en
    ``schools.plan_estudio``.
    """
    ESTADO_CHOICES = [('borrador', 'Borrador'), ('activo', 'Activo')]

    escuela = models.ForeignKey(Escuela, on_delete=models.CASCADE, related_name='planes_estudio')
    curso = models.ForeignKey(Curso, on_delete=models.CASCADE, related_name='planes_estudio')
    nombre = models.CharField(max_length=150, blank=True, default='')
    codigo_resolucion = models.CharField(max_length=100, blank=True, default='')
    estado = models.CharField(max_length=10, choices=ESTADO_CHOICES, default='borrador')
    activado_en = models.DateTimeField(null=True, blank=True)
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    creado_en = models.DateTimeField(auto_now_add=True)
    actualizado_en = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['escuela', 'curso']
        constraints = [
            models.UniqueConstraint(fields=['escuela', 'curso'], name='uniq_plan_estudio_escuela_curso'),
        ]

    def __str__(self):
        return f"{self.escuela} · {self.curso}"


class PlanUnidad(models.Model):
    """Unidad del plan: una del curso base (``unidad_base``) o propia (sin base)."""
    plan = models.ForeignKey(PlanEstudio, on_delete=models.CASCADE, related_name='unidades')
    unidad_base = models.ForeignKey(
        Unidad, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    # Foto del nombre del base: si el base borra la unidad, el plan la conserva.
    nombre_base = models.CharField(max_length=100, blank=True, default='')
    propia = models.BooleanField(default=False)
    nombre_propio = models.CharField(max_length=100, blank=True, default='')
    descripcion_propia = models.CharField(max_length=255, blank=True, default='')
    orden = models.IntegerField(default=0)
    oculta = models.BooleanField(default=False)

    class Meta:
        ordering = ['plan', 'orden', 'id']
        constraints = [
            models.UniqueConstraint(
                fields=['plan', 'unidad_base'], condition=models.Q(unidad_base__isnull=False),
                name='uniq_plan_unidad_base',
            ),
        ]

    def nombre_efectivo(self):
        if self.nombre_propio:
            return self.nombre_propio
        if self.unidad_base_id:
            return self.unidad_base.nombre
        return self.nombre_base

    def descripcion_efectiva(self):
        if self.descripcion_propia:
            return self.descripcion_propia
        return self.unidad_base.descripcion if self.unidad_base_id else ''

    def __str__(self):
        return f"{self.plan_id} / {self.orden} - {self.nombre_efectivo()}"


class PlanLeccion(models.Model):
    """Lección (base o propia de la escuela) ubicada en una unidad del plan."""
    plan = models.ForeignKey(PlanEstudio, on_delete=models.CASCADE, related_name='lecciones')
    plan_unidad = models.ForeignKey(PlanUnidad, on_delete=models.CASCADE, related_name='lecciones')
    leccion = models.ForeignKey(Leccion, on_delete=models.CASCADE, related_name='en_planes')
    orden = models.IntegerField(default=0)
    oculta = models.BooleanField(default=False)
    nombre_propio = models.CharField(max_length=100, blank=True, default='')

    class Meta:
        ordering = ['plan_unidad', 'orden', 'id']
        constraints = [
            models.UniqueConstraint(fields=['plan', 'leccion'], name='uniq_plan_leccion'),
        ]

    def __str__(self):
        return f"{self.plan_id} / {self.leccion_id}"


class CambioPlanEstudio(models.Model):
    """Registro append-only de cada modificación a un plan de estudio, con su
    costo ponderado (``puntos``, congelado al registrar). Base del reporte de
    costo de mantención por escuela."""
    TIPO_CHOICES = [
        ('crear_plan', 'Crear plan'),
        ('editar_plan', 'Editar datos del plan'),
        ('activar', 'Activar plan'),
        ('desactivar', 'Desactivar plan'),
        ('reordenar_unidades', 'Reordenar unidades'),
        ('reordenar_lecciones', 'Reordenar lecciones'),
        ('mover_leccion', 'Mover lección de unidad'),
        ('ocultar', 'Ocultar'),
        ('mostrar', 'Mostrar'),
        ('renombrar', 'Renombrar'),
        ('agregar_unidad', 'Agregar unidad propia'),
        ('quitar_unidad', 'Quitar unidad propia'),
        ('agregar_leccion', 'Agregar lección propia'),
        ('editar_leccion', 'Editar lección propia'),
        ('eliminar_leccion', 'Eliminar lección propia'),
        ('agregar_recurso', 'Agregar recurso'),
        ('quitar_recurso', 'Quitar recurso'),
        ('aceptar_novedad', 'Aceptar novedad del curso base'),
        ('base_eliminada', 'Lección del curso base eliminada'),
    ]
    ORIGEN_CHOICES = [('director', 'Director'), ('admin', 'Admin'), ('sistema', 'Sistema')]

    plan = models.ForeignKey(
        PlanEstudio, on_delete=models.SET_NULL, null=True, blank=True, related_name='cambios',
    )
    escuela = models.ForeignKey(Escuela, on_delete=models.CASCADE, related_name='cambios_plan_estudio')
    curso = models.ForeignKey(Curso, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    tipo = models.CharField(max_length=30, choices=TIPO_CHOICES)
    origen = models.CharField(max_length=10, choices=ORIGEN_CHOICES, default='director')
    objeto_tipo = models.CharField(max_length=20, blank=True, default='')  # plan|unidad|leccion|recurso
    objeto_id = models.IntegerField(null=True, blank=True)
    antes = models.JSONField(null=True, blank=True)
    despues = models.JSONField(null=True, blank=True)
    caracteres = models.IntegerField(default=0)
    puntos = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    fecha = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ['-fecha', '-id']
        indexes = [models.Index(fields=['escuela', 'fecha'], name='idx_cambio_plan_esc_fecha')]

    def __str__(self):
        return f"{self.escuela_id} · {self.tipo} · {self.fecha:%Y-%m-%d}"


class CostoMantencion(models.Model):
    """Costo de mantener los cursos de una escuela que no sale del log de
    cambios: horas de staff, medios (almacenamiento, TTS) o IA. Lo anota el
    admin (o un servicio)."""
    TIPO_CHOICES = [
        ('horas_staff', 'Horas de staff'),
        ('medios', 'Medios / almacenamiento'),
        ('ia', 'IA'),
        ('otro', 'Otro'),
    ]
    escuela = models.ForeignKey(Escuela, on_delete=models.CASCADE, related_name='costos_mantencion')
    plan = models.ForeignKey(
        PlanEstudio, on_delete=models.SET_NULL, null=True, blank=True, related_name='costos',
    )
    cambio = models.ForeignKey(
        CambioPlanEstudio, on_delete=models.SET_NULL, null=True, blank=True, related_name='costos',
    )
    tipo = models.CharField(max_length=20, choices=TIPO_CHOICES)
    minutos = models.IntegerField(default=0)
    monto_clp = models.IntegerField(default=0)
    descripcion = models.CharField(max_length=255, blank=True, default='')
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
    )
    fecha = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ['-fecha', '-id']

    def __str__(self):
        return f"{self.escuela_id} · {self.tipo} · {self.monto_clp}"



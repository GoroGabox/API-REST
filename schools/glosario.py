"""Glosario: qué términos aparecen en una lección y dónde se usa cada término.

Fuente única de «términos de esta lección» (`LeccionDetalleSerializer.glosario`,
manifest offline) y de «cursos donde aparece el término» (`Glosario.cursos`,
`import_glosario`, `reindexar_glosario`). El algoritmo puro vive en
`content_pipeline.processors.glosario_match` (mismo contrato que los clientes).
"""
from __future__ import annotations

import threading

from django.db.models import Count, Max

from content_pipeline.processors import glosario_match

from .models import Glosario, Leccion

_lock = threading.Lock()
_cache: dict = {"version": None, "indice": None, "datos": None}


def _version():
    agg = Glosario.objects.filter(activo=True, enlazar=True).aggregate(n=Count('id'), m=Max('actualizado_en'))
    return agg['n'], agg['m']


def _cargar():
    """Índice compilado de los términos enlazables (cacheado por versión: nº de
    términos + último `actualizado_en`, así otro proceso que edita también invalida)."""
    version = _version()
    with _lock:
        if _cache["version"] == version and _cache["indice"] is not None:
            return _cache["indice"], _cache["datos"]
    terminos = list(
        Glosario.objects.filter(activo=True, enlazar=True)
        .select_related('categoria', 'imagen_recurso')
        .only('id', 'slug', 'termino', 'formas', 'significado', 'imagen_url', 'imagen_pie', 'categoria__nombre',
              'imagen_recurso__meta', 'imagen_recurso__url')
    )
    datos = {t.slug: t for t in terminos}
    indice = glosario_match.construir_indice({'slug': t.slug, 'formas': t.formas or [t.termino]} for t in terminos)
    with _lock:
        _cache.update(version=version, indice=indice, datos=datos)
    return indice, datos


def invalidar():
    with _lock:
        _cache.update(version=None, indice=None, datos=None)


def _url(url):
    from .serializers import _url_media
    return _url_media(url) if url else ''


def rotulos_de_imagen(t: Glosario) -> dict:
    """``imagen_base_sin_texto`` + ``imagen_rotulos`` desde ``imagen_recurso.meta``
    (figura con rótulos, docs/contenido_lecciones.md). Solo si la figura vinculada es la
    misma ``imagen_url`` del término, la base es una URL y los rótulos validan; si no,
    ``''`` y ``[]`` (el cliente muestra ``imagen_url``, que trae el texto)."""
    from content_pipeline.processors import figura_rotulos
    vacio = {'imagen_base_sin_texto': '', 'imagen_rotulos': []}
    rec = t.imagen_recurso if t.imagen_recurso_id else None
    meta = (rec.meta if rec is not None else None) or {}
    base, rotulos = meta.get('base_sin_texto'), meta.get('rotulos')
    if not t.imagen_url or not isinstance(base, str) or not base.startswith(('http://', 'https://')):
        return vacio
    if getattr(rec, 'url', t.imagen_url) not in (t.imagen_url, None, ''):
        return vacio
    if not rotulos or figura_rotulos.validar(rotulos):
        return vacio
    return {'imagen_base_sin_texto': _url(base), 'imagen_rotulos': rotulos}


def describir(t: Glosario) -> dict:
    """Lo que el cliente necesita para la tarjeta del término (en la lección)."""
    return {
        'id': t.id, 'slug': t.slug, 'termino': t.termino, 'formas': t.formas or [t.termino],
        'significado': t.significado or '', 'imagen_url': _url(t.imagen_url), 'imagen_pie': t.imagen_pie or '',
        'categoria_nombre': t.categoria.nombre if t.categoria_id else None,
        **rotulos_de_imagen(t),
    }


def terminos_en_leccion(contenido: str) -> list[dict]:
    """Términos que el cliente enlaza en la lección, en orden de 1.ª aparición."""
    if not contenido:
        return []
    indice, datos = _cargar()
    if not indice:
        return []
    from content_pipeline.processors.content_blocks import parse_blocks, parse_inline
    enlazados: set = set()
    orden: list = []
    for texto in glosario_match._textos_enlazables(parse_blocks(contenido), {"fuente": False}):
        for tok in parse_inline(texto):
            if tok["t"] not in glosario_match._TOKENS_ENLAZABLES:
                continue
            for seg in glosario_match.segmentar(tok["v"], indice, enlazados):
                if "termino" in seg:
                    orden.append(seg["termino"])
    return [describir(datos[s]) for s in orden if s in datos]


def _slugs(contenido, indice):
    from content_pipeline.processors.content_blocks import parse_blocks, parse_inline
    enlazados: set = set()
    for texto in glosario_match._textos_enlazables(parse_blocks(contenido), {"fuente": False}):
        for tok in parse_inline(texto):
            if tok["t"] in glosario_match._TOKENS_ENLAZABLES:
                glosario_match.segmentar(tok["v"], indice, enlazados)
    return enlazados


def reindexar(stdout=None) -> dict:
    """Recalcula `Glosario.cursos` (en qué cursos base aparece cada término) y
    devuelve ``{slug: [leccion_id]}``. Considera solo lecciones del curso base
    (`escuela` nula): las lecciones propias de escuelas no publican términos."""
    invalidar()
    indice, datos = _cargar()
    lecciones = Leccion.objects.filter(escuela__isnull=True).only('id', 'curso_id', 'contenido')
    por_termino: dict[str, set] = {}
    lecciones_por_termino: dict[str, list] = {}
    for lec in lecciones.iterator():
        for slug in _slugs(lec.contenido or '', indice):
            por_termino.setdefault(slug, set()).add(lec.curso_id)
            lecciones_por_termino.setdefault(slug, []).append(lec.id)
    # Los no enlazables (enlazar=False) también indexan sus cursos por formas.
    otros = Glosario.objects.filter(activo=True, enlazar=False)
    if otros.exists():
        idx_otros = glosario_match.construir_indice({'slug': t.slug, 'formas': t.formas or [t.termino]} for t in otros)
        for lec in lecciones.iterator():
            for slug in _slugs(lec.contenido or '', idx_otros):
                por_termino.setdefault(slug, set()).add(lec.curso_id)
                lecciones_por_termino.setdefault(slug, []).append(lec.id)
    for t in Glosario.objects.all():
        t.cursos.set(por_termino.get(t.slug, set()))
    if stdout:
        stdout.write(f"  {len(por_termino)} términos aparecen en algún curso")
    return lecciones_por_termino


def lecciones_del_termino(t: Glosario, limite: int = 30) -> list[dict]:
    """Lecciones del curso base donde aparece el término (para su ficha)."""
    idx = glosario_match.construir_indice([{'slug': t.slug, 'formas': t.formas or [t.termino]}])
    out = []
    qs = (Leccion.objects.filter(escuela__isnull=True, curso__in=t.cursos.all())
          .select_related('curso', 'unidad').only('id', 'nombre', 'contenido', 'posicion', 'curso__nombre',
                                                   'curso__slug', 'unidad__orden')
          .order_by('curso_id', 'unidad__orden', 'posicion'))
    for lec in qs.iterator():
        if t.slug in _slugs(lec.contenido or '', idx):
            out.append({'curso_id': lec.curso_id, 'curso_slug': lec.curso.slug, 'curso_nombre': lec.curso.nombre,
                        'leccion_id': lec.id, 'leccion_nombre': lec.nombre})
            if len(out) >= limite:
                break
    return out

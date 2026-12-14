"""Revisa los guiones de audio (``transcripcion``) contra su lección antes de sintetizar.

    python manage.py revisar_guiones --file out/c/c_audio.json --out out/c/revision
    python manage.py revisar_guiones --file out/c/c_audio.json --out out/c/revision --llm

Escribe ``revision_guiones.json`` y ``revision_guiones.html`` (lección y guion lado a lado,
hallazgos y reproductor si la lección ya tiene audio). No toca la BD ni el JSON del curso.
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.llm.client import LLMClient, draft_model
from content_pipeline.media import revision_audio as ra


class Command(BaseCommand):
    help = "Revisa los guiones de audio (reglas + rúbrica con IA opcional)."

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True, help="JSON del curso con transcripcion.")
        parser.add_argument("--out", required=True, help="Carpeta de salida.")
        parser.add_argument("--llm", action="store_true", help="Rúbrica 1–5 con IA (Haiku).")
        parser.add_argument("--solo-estimar", action="store_true", help="Con --llm: solo estima tokens y costo.")
        parser.add_argument("--model", default=None, help="Modelo (def. COURSE_LLM_MODEL_DRAFT).")
        parser.add_argument("--limit", type=int, default=None, help="Revisar solo los primeros N guiones.")

    def handle(self, *args, **opts):
        path = Path(opts["file"])
        if not path.exists():
            raise CommandError(f"No existe {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        model = opts["model"] or draft_model()

        if opts["solo_estimar"]:
            ls = ra.lecciones_con_guion(data)[: opts["limit"] or None]
            est = ra.estimar_costo([l["contenido"] + l["transcripcion"] for l in ls], model,
                                   system=ra.GUION_LLM_SYSTEM, salida_por_llamada=500)
            self.stdout.write(f"{est['llamadas']} guiones · ~{est['input_tokens']:,} tokens de entrada · "
                              f"~{est['output_tokens']:,} de salida · ~US${est['costo_usd']} ({model})")
            return

        client = None
        if opts["llm"]:
            if not LLMClient.is_available():
                raise CommandError("--llm requiere ANTHROPIC_API_KEY y el SDK anthropic.")
            client = LLMClient(model=model)

        rev = ra.revisar_curso_guiones(data, client=client, model=model, limit=opts["limit"],
                                       on_progress=lambda m: self.stdout.write(f"  {m}"))
        if not rev["lecciones"]:
            self.stdout.write(self.style.WARNING("Ninguna lección trae transcripcion."))
        if client is not None:
            rev["llm"] = client.meter.as_dict()

        out = Path(opts["out"])
        out.mkdir(parents=True, exist_ok=True)
        (out / "revision_guiones.json").write_text(json.dumps(rev, ensure_ascii=False, indent=2), encoding="utf-8")
        (out / "revision_guiones.html").write_text(ra.html_revision_guiones(rev), encoding="utf-8")

        r = rev["resumen"]
        self.stdout.write(self.style.SUCCESS(
            f"{r['lecciones']} guiones · {r['con_hallazgos']} con hallazgos · {r['hallazgos']} hallazgos"))
        for regla, n in r["por_regla"].items():
            self.stdout.write(f"  {regla}: {n}")
        if client is not None:
            self.stdout.write(f"IA: US${rev['llm']['costo_usd']} en {rev['llm']['llamadas']} llamadas")
        self.stdout.write(f"→ {out / 'revision_guiones.html'}")

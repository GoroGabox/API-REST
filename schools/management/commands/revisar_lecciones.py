"""Revisa el texto de las lecciones de un curso antes de narrarlo (no toca la BD).

    python manage.py revisar_lecciones --file out/c/c_pub.json --out out/c/revision
    python manage.py revisar_lecciones --file out/c/c_pub.json --out out/c/revision --llm --solo-estimar
    python manage.py revisar_lecciones --file out/c/c_pub.json --out out/c/revision --llm

Escribe ``revision_texto.json`` y ``revision_texto.html``. En la hoja se marcan las
correcciones aceptadas y se descarga ``aprobacion_texto.json`` para ``corregir_lecciones``.
"""
from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from content_pipeline.llm.client import LLMClient, draft_model
from content_pipeline.media import revision_audio as ra


class Command(BaseCommand):
    help = "Revisa el texto de las lecciones (reglas + IA opcional) y arma la hoja de aprobación."

    def add_arguments(self, parser):
        parser.add_argument("--file", required=True, help="JSON del curso.")
        parser.add_argument("--out", required=True, help="Carpeta de salida.")
        parser.add_argument("--llm", action="store_true", help="Revisión de ortografía/gramática con IA (Haiku).")
        parser.add_argument("--solo-estimar", action="store_true", help="Con --llm: solo estima tokens y costo.")
        parser.add_argument("--model", default=None, help="Modelo (def. COURSE_LLM_MODEL_DRAFT).")
        parser.add_argument("--limit", type=int, default=None, help="Revisar solo las primeras N lecciones.")

    def handle(self, *args, **opts):
        path = Path(opts["file"])
        if not path.exists():
            raise CommandError(f"No existe {path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        model = opts["model"] or draft_model()

        if opts["solo_estimar"]:
            textos = [l["contenido"] for l in ra.lecciones_de_texto(data)[: opts["limit"] or None]]
            est = ra.estimar_costo(textos, model, system=ra.TEXTO_LLM_SYSTEM)
            self.stdout.write(f"{est['llamadas']} lecciones · ~{est['input_tokens']:,} tokens de entrada · "
                              f"~{est['output_tokens']:,} de salida · ~US${est['costo_usd']} ({model})")
            return

        client = None
        if opts["llm"]:
            if not LLMClient.is_available():
                raise CommandError("--llm requiere ANTHROPIC_API_KEY y el SDK anthropic.")
            client = LLMClient(model=model)

        rev = ra.revisar_curso_texto(data, client=client, model=model, limit=opts["limit"],
                                     on_progress=lambda m: self.stdout.write(f"  {m}"))
        if client is not None:
            rev["llm"] = client.meter.as_dict()

        out = Path(opts["out"])
        out.mkdir(parents=True, exist_ok=True)
        (out / "revision_texto.json").write_text(json.dumps(rev, ensure_ascii=False, indent=2), encoding="utf-8")
        (out / "revision_texto.html").write_text(ra.html_revision_texto(rev), encoding="utf-8")

        r = rev["resumen"]
        self.stdout.write(self.style.SUCCESS(
            f"{r['lecciones']} lecciones · {r['con_hallazgos']} con hallazgos · {r['hallazgos']} hallazgos"))
        for regla, n in r["por_regla"].items():
            self.stdout.write(f"  {regla}: {n}")
        if client is not None:
            self.stdout.write(f"IA: US${rev['llm']['costo_usd']} en {rev['llm']['llamadas']} llamadas")
        self.stdout.write(f"→ {out / 'revision_texto.html'}")

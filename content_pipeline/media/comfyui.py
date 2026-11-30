"""Cliente mínimo de la API de ComfyUI local para escalar imágenes con un modelo (RealESRGAN).

Solo un flujo: LoadImage → UpscaleModelLoader → ImageUpscaleWithModel → SaveImage. La imagen
se sube con ``/upload/image`` y el resultado se baja con ``/view``; nada se escribe a mano en
las carpetas de ComfyUI. Sin IA generativa: el escalado no inventa contenido nuevo, pero sí
deforma el texto chico, así que se usa solo sobre imágenes sin texto (o con el texto ya borrado).

    from content_pipeline.media import comfyui
    grande = comfyui.escalar(img)            # PIL.Image ×4
"""
from __future__ import annotations

import io
import json
import os
import time
import urllib.request
import uuid

API = os.environ.get("COMFYUI_URL", "http://127.0.0.1:8188")
MODELO = os.environ.get("COMFYUI_UPSCALE_MODEL", "RealESRGAN_x4plus.pth")


class ComfyUIError(RuntimeError):
    pass


def disponible(api: str = API) -> bool:
    try:
        urllib.request.urlopen(api + "/system_stats", timeout=3).read()
        return True
    except OSError:
        return False


def _json(req, timeout: float = 30):
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def _subir(png: bytes, nombre: str, api: str) -> str:
    frontera = uuid.uuid4().hex
    cuerpo = (f"--{frontera}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{nombre}\"\r\n"
              f"Content-Type: image/png\r\n\r\n").encode() + png + (
        f"\r\n--{frontera}\r\nContent-Disposition: form-data; name=\"overwrite\"\r\n\r\ntrue\r\n--{frontera}--\r\n").encode()
    req = urllib.request.Request(api + "/upload/image", data=cuerpo,
                                 headers={"Content-Type": f"multipart/form-data; boundary={frontera}"})
    return _json(req)["name"]


def escalar(img, modelo: str = MODELO, api: str = API, timeout: float = 300):
    """La imagen (PIL) escalada por el modelo (×4 con RealESRGAN_x4plus). El alfa se descarta:
    quien llama compone sobre el fondo que corresponda."""
    from PIL import Image

    buf = io.BytesIO()
    img.convert("RGB").save(buf, "PNG")
    nombre = _subir(buf.getvalue(), f"mejora_{uuid.uuid4().hex[:12]}.png", api)
    flujo = {
        "1": {"class_type": "LoadImage", "inputs": {"image": nombre}},
        "2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": modelo}},
        "3": {"class_type": "ImageUpscaleWithModel", "inputs": {"upscale_model": ["2", 0], "image": ["1", 0]}},
        "4": {"class_type": "SaveImage", "inputs": {"images": ["3", 0], "filename_prefix": "mejora/x"}},
    }
    req = urllib.request.Request(api + "/prompt", data=json.dumps({"prompt": flujo, "client_id": uuid.uuid4().hex}).encode(),
                                 headers={"Content-Type": "application/json"})
    pid = _json(req)["prompt_id"]
    t0 = time.time()
    while True:
        h = _json(api + f"/history/{pid}")
        if pid in h:
            estado = h[pid].get("status", {})
            if estado.get("status_str") == "error":
                raise ComfyUIError(json.dumps(estado)[:500])
            if h[pid].get("outputs"):
                break
        if time.time() - t0 > timeout:
            raise ComfyUIError(f"ComfyUI no respondió en {timeout:.0f} s")
        time.sleep(0.3)
    out = h[pid]["outputs"]["4"]["images"][0]
    url = f"{api}/view?filename={out['filename']}&subfolder={out['subfolder']}&type={out['type']}"
    with urllib.request.urlopen(url, timeout=60) as r:
        return Image.open(io.BytesIO(r.read())).convert("RGB")

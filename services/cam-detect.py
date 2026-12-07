#!/usr/bin/env python3
import io
import json
import os
import sys
import zipfile
import numpy as np
from PIL import Image
from tflite_runtime.interpreter import Interpreter

HOME = "/data/data/com.termux/files/home"
MODEL_PATH = os.path.join(HOME, "g8-server", "models", "efficientdet_lite2.tflite")

PT_LABELS = {
    "person": "pessoa",
    "car": "carro",
    "motorcycle": "moto",
    "bicycle": "bicicleta",
    "truck": "caminhao",
    "bus": "onibus",
    "cat": "gato",
    "dog": "cachorro",
    "bird": "passaro",
    "backpack": "mochila",
}

MIN_SCORES = {
    "pessoa": 0.42,
    "carro": 0.40,
    "moto": 0.40,
    "caminhao": 0.42,
    "onibus": 0.42,
    "bicicleta": 0.40,
    "gato": 0.42,
    "cachorro": 0.42,
    "passaro": 0.45,
    "mochila": 0.45,
}

_INTERP = None
_INP = None
_SCORE_IDX = None
_LABELS = None


def _load_labels(path):
    if not os.path.exists(path):
        return []
    try:
        with zipfile.ZipFile(path, "r") as z:
            for name in z.namelist():
                if "label" in name.lower():
                    return [l.strip() for l in z.read(name).decode("utf-8", errors="ignore").splitlines()]
    except Exception:
        pass
    return []


def _get_engine(model_path=MODEL_PATH):
    global _INTERP, _INP, _SCORE_IDX, _LABELS
    if _INTERP is not None:
        return _INTERP, _INP, _SCORE_IDX, _LABELS

    labels = _load_labels(model_path)
    interp = Interpreter(model_path=model_path, num_threads=4)
    interp.allocate_tensors()
    inp = interp.get_input_details()[0]
    outs = interp.get_output_details()

    score_idx = None
    for d in outs:
        shp = [int(x) for x in d["shape"]]
        if shp and shp[-1] == len(labels) and len(labels) > 0:
            score_idx = d["index"]
            break
    if score_idx is None:
        score_idx = outs[-1]["index"]

    _INTERP = interp
    _INP = inp
    _SCORE_IDX = score_idx
    _LABELS = labels
    return _INTERP, _INP, _SCORE_IDX, _LABELS


def detect_bytes(img_bytes, min_score=0.40, model_path=MODEL_PATH):
    if not img_bytes:
        return {"tags": [], "scores": {}, "summary": "Movimento"}

    interp, inp, score_idx, labels = _get_engine(model_path)
    h, w = int(inp["shape"][1]), int(inp["shape"][2])

    im = Image.open(io.BytesIO(img_bytes)).convert("RGB").resize((w, h), Image.Resampling.BILINEAR)
    arr = np.expand_dims(np.asarray(im, dtype=inp["dtype"]), axis=0)
    interp.set_tensor(inp["index"], arr)
    interp.invoke()

    raw = np.squeeze(interp.get_tensor(score_idx))
    if raw.ndim == 2:
        max_per_class = raw.max(axis=0)
    else:
        max_per_class = raw

    if max_per_class.max() > 1.0 or max_per_class.min() < 0.0:
        max_per_class = 1.0 / (1.0 + np.exp(-max_per_class))

    scores_out = {}
    for cid in np.argsort(max_per_class)[::-1]:
        sc = float(max_per_class[cid])
        if sc < 0.25:
            break
        raw_name = labels[cid] if 0 <= cid < len(labels) else f"id_{cid}"
        pt_name = PT_LABELS.get(raw_name.lower())
        if not pt_name:
            continue
        cutoff = max(min_score, MIN_SCORES.get(pt_name, min_score))
        if sc >= cutoff and pt_name not in scores_out:
            scores_out[pt_name] = round(sc, 3)

    tags = list(scores_out.keys())
    if tags:
        summary = ", ".join(f"{t.capitalize()} ({round(scores_out[t]*100)}%)" for t in tags)
    else:
        summary = "Movimento (sem objeto)"

    return {
        "tags": tags,
        "scores": scores_out,
        "summary": summary,
    }


def detect_file(path, min_score=0.40, model_path=MODEL_PATH):
    with open(path, "rb") as f:
        return detect_bytes(f.read(), min_score=min_score, model_path=model_path)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Uso: cam-detect.py <imagem.jpg>")
        sys.exit(1)
    print(json.dumps(detect_file(sys.argv[1]), ensure_ascii=False, indent=2))

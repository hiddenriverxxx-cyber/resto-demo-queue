#!/usr/bin/env python3
"""Gemini 免费层客户端（纯标准库）。

能力：
  - 自动发现当前可用的免费 Flash 系列模型（防 Google 改模型名导致 404）
  - 结构化 JSON 输出（responseSchema）
  - 多图输入（看图审核）
  - 429 / 500 / 503 退避重试；404 自动换模型重试
"""
import base64
import json
import os
import re
import time
import urllib.error
import urllib.request

BASE = "https://generativelanguage.googleapis.com/v1beta"
BAD_MODEL_WORDS = ("tts", "image", "audio", "embedding", "veo", "imagen", "lyria", "learnlm")
PREFERRED_MODELS = [
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
    "gemini-flash-latest",
    "gemini-3.5-flash",
]

_model_cache = None
_last_call_ts = 0.0


def api_key():
    k = os.environ.get("GEMINI_API_KEY", "").strip()
    if not k:
        raise RuntimeError("GEMINI_API_KEY 未设置")
    return k


def _http(path, body=None, method="GET", timeout=180):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key()},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read().decode("utf-8") or "{}")
        except Exception:
            payload = {}
        return e.code, payload


def list_models():
    st, data = _http("/models?pageSize=200", timeout=40)
    if st != 200:
        raise RuntimeError(f"list models failed {st}: {str(data)[:200]}")
    out = []
    for m in data.get("models", []):
        if "generateContent" in m.get("supportedGenerationMethods", []):
            out.append(m["name"].split("/")[-1])
    return out


def pick_model(reset=False):
    """返回本次运行使用的模型名：GEMINI_MODEL 环境变量优先，否则自动挑可用 Flash 模型。"""
    global _model_cache
    if _model_cache and not reset:
        return _model_cache
    env = os.environ.get("GEMINI_MODEL", "").strip()
    if env:
        _model_cache = env
        return env
    try:
        avail = list_models()
    except Exception:
        avail = []
    good = [m for m in avail if not any(b in m for b in BAD_MODEL_WORDS)]
    for p in PREFERRED_MODELS:
        if p in good:
            _model_cache = p
            return p
    for m in good:
        if "flash-lite" in m:
            _model_cache = m
            return m
    for m in good:
        if "flash" in m:
            _model_cache = m
            return m
    _model_cache = "gemini-3.5-flash-lite"
    return _model_cache


def _extract_text(data):
    cands = data.get("candidates") or []
    if not cands:
        fb = (data.get("promptFeedback") or {}).get("blockReason")
        raise RuntimeError(f"Gemini 无候选返回（blockReason={fb}）: {str(data)[:300]}")
    parts = ((cands[0].get("content") or {}).get("parts")) or []
    texts = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text") and not p.get("thought")]
    if not texts:
        raise RuntimeError(f"Gemini 返回无文本: {str(data)[:300]}")
    return "".join(texts).strip()


def _parse_json(text):
    t = text.strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        i, j = t.find("{"), t.rfind("}")
        if i >= 0 and j > i:
            return json.loads(t[i : j + 1])
        raise


def generate(prompt, schema=None, images=None, model=None, max_tokens=8192, temperature=0.2, retries=5, tag=""):
    """调用 Gemini。images: [(bytes, mime), ...]。schema 给定时返回 dict，否则返回 str。"""
    global _last_call_ts, _model_cache
    parts = [{"text": prompt}]
    for blob, mime in images or []:
        parts.append({"inline_data": {"mime_type": mime, "data": base64.b64encode(blob).decode("ascii")}})
    gen_cfg = {"temperature": temperature, "maxOutputTokens": max_tokens}
    if schema:
        gen_cfg["responseMimeType"] = "application/json"
        gen_cfg["responseSchema"] = schema
    body = {"contents": [{"parts": parts}], "generationConfig": gen_cfg}

    last_err = None
    for attempt in range(retries):
        m = model or pick_model()
        # 温和限速：两次调用至少间隔 1 秒，避免免费层 RPM 超限
        gap = time.time() - _last_call_ts
        if gap < 1.0:
            time.sleep(1.0 - gap)
        _last_call_ts = time.time()
        try:
            st, data = _http(f"/models/{m}:generateContent", body, method="POST")
        except Exception as e:  # noqa: BLE001
            last_err = f"network error: {e}"
            time.sleep(3 * (attempt + 1))
            continue
        if st == 200:
            try:
                text = _extract_text(data)
            except Exception as e:  # noqa: BLE001
                last_err = str(e)
                time.sleep(2 * (attempt + 1))
                continue
            if schema:
                try:
                    return _parse_json(text)
                except Exception as e:  # noqa: BLE001
                    last_err = f"JSON parse failed: {e}; raw={text[:200]}"
                    time.sleep(2 * (attempt + 1))
                    continue
            return text
        msg = str((data.get("error") or {}).get("message", data))[:300]
        last_err = f"HTTP {st}: {msg}"
        if st == 404 and not model:
            # 模型下线 → 重新发现可用模型
            _model_cache = None
            pick_model(reset=True)
            time.sleep(2)
            continue
        if st in (429, 500, 502, 503, 504):
            sleep_s = min(45, 5 * (2 ** attempt))
            print(f"  [gemini{(' ' + tag) if tag else ''}] HTTP {st}, retry in {sleep_s}s (attempt {attempt + 1}/{retries})", flush=True)
            time.sleep(sleep_s)
            continue
        break
    raise RuntimeError(f"Gemini call failed{(' [' + tag + ']') if tag else ''}: {last_err}")


def generate_json(prompt, schema, images=None, model=None, max_tokens=8192, temperature=0.2, tag=""):
    return generate(prompt, schema=schema, images=images, model=model, max_tokens=max_tokens, temperature=temperature, tag=tag)


if __name__ == "__main__":
    print("picked model:", pick_model())
    print(generate("只回复一句中文：云端 Gemini 模块自检通过。", max_tokens=60, tag="selftest"))

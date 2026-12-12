"""Live benchmark of free-tier NVIDIA NIM candidates on this machine.

Tasks (each <=12s, max_retries=0, API key from env/config, never printed):
  1. Vision/action JSON  - synthetic screen, blue CLICK TARGET at rel ~(750,250)
  2. Hinglish/Hindi reasoning - Devanagari word problem, Hinglish arithmetic
  3. Tool calling - "Notepad kholo" via the OpenAI tools parameter
Score: vision 30, reasoning 30, tool 20, speed 20.
Writes benchmark_results.json (no secrets).
"""
from __future__ import annotations
import base64, io, json, os, re, time
from pathlib import Path

CANDIDATES = [
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
    "meta/llama-3.2-90b-vision-instruct",
    "meta/llama-3.3-70b-instruct",
    "qwen/qwen2.5-72b-instruct",
]
TIMEOUT = 12.0
TARGET_X, TARGET_Y = 750, 250  # 0-1000 relative

def make_screen() -> str:
    from PIL import Image, ImageDraw
    img = Image.new("RGB", (1280, 720), (245, 245, 245))
    d = ImageDraw.Draw(img)
    d.rectangle([60, 60, 420, 140], outline=(180, 180, 180), width=3)
    d.text((80, 95), "DISTRACTOR WINDOW", fill=(90, 90, 90))
    # blue box centred at rel (750,250) -> px (960,180)
    d.rectangle([880, 140, 1040, 220], fill=(30, 90, 220))
    d.text((895, 172), "CLICK TARGET", fill=(255, 255, 255))
    buf = io.BytesIO(); img.save(buf, format="JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()

def extract_json(text):
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.I)
    s, e = raw.find("{"), raw.rfind("}")
    if s < 0 or e <= s: return None
    try: return json.loads(raw[s:e+1])
    except Exception: return None

def err_kind(exc) -> str:
    m = str(exc)[:300]
    return m

def main():
    sys_path = Path(__file__).parent
    import sys; sys.path.insert(0, str(sys_path))
    from app_config import get_api_key
    key = get_api_key()
    if not key:
        print("NVIDIA_API_KEY not found (env/config) - abort"); return 2
    from openai import OpenAI
    client = OpenAI(api_key=key, base_url="https://integrate.api.nvidia.com/v1",
                    timeout=TIMEOUT, max_retries=0)
    img_url = make_screen()
    vision_prompt = (
        "This is a computer screen. A blue box says CLICK TARGET near the "
        "upper right. Reply with ONLY one JSON object, no markdown, e.g. "
        '{"action":"click","x":500,"y":250,"label":"Clicking Search"}. '
        "x/y are relative 0-1000 (0=top-left, 1000=bottom-right). "
        "Click the centre of the blue CLICK TARGET box.")
    reasoning_prompt = (
        "दुकान पर एक पेन 25 रुपये का है। Ahmed ne 4 pen kharide aur 200 "
        "rupaye diye. Use kitne rupaye wapas milenge? "
        "Jawab sirf Hinglish (Roman script) mein ek line mein do, "
        "calculation ke saath. Format example: '4 pen = 100 rupaye, "
        "200 - 100 = 100 rupaye wapas milenge.'")
    tool_schema = [{"type": "function", "function": {
        "name": "open_app", "description": "Open a Windows app",
        "parameters": {"type": "object", "properties": {
            "app": {"type": "string", "enum": ["chrome", "notepad", "calculator", "cmd", "explorer", "vscode"]}},
            "required": ["app"], "additionalProperties": False}}}]

    results = []
    for model in CANDIDATES:
        r = {"model": model, "vision": {}, "reasoning": {}, "tool": {}, "score": 0, "errors": 0}
        total_t = 0.0
        # --- task 1 vision (one retry on transient 503, like the app) ---
        t0 = time.monotonic()
        try:
            for _vx in range(2):
                try:
                    resp = client.chat.completions.create(model=model, temperature=0.1, max_tokens=800,
                        messages=[{"role": "user", "content": [
                            {"type": "text", "text": vision_prompt},
                            {"type": "image_url", "image_url": {"url": img_url}}]}])
                    break
                except Exception as _ve:
                    if _vx == 0 and "temporarily" in str(_ve):
                        time.sleep(2); continue
                    raise
            dt = time.monotonic() - t0; total_t += dt
            raw = (resp.choices[0].message.content or "").strip()
            data = extract_json(raw)
            pts = 0; ok_coord = False
            if data and isinstance(data.get("action"), str):
                pts += 15
                if data["action"].lower() in ("click", "move", "double_click"):
                    pts += 5
                try:
                    x, y = float(data.get("x")), float(data.get("y"))
                    if abs(x - TARGET_X) <= 130 and abs(y - TARGET_Y) <= 130:
                        pts += 10; ok_coord = True
                except Exception: pass
            r["vision"] = {"seconds": round(dt, 2), "points": pts, "json_ok": bool(data),
                           "coord_ok": ok_coord, "reply": raw[:200]}
        except Exception as exc:
            dt = time.monotonic() - t0; total_t += dt; r["errors"] += 1
            r["vision"] = {"seconds": round(dt, 2), "points": 0, "error": err_kind(exc)}
        # --- task 2 reasoning ---
        t0 = time.monotonic()
        try:
            resp = client.chat.completions.create(model=model, temperature=0.1, max_tokens=400,
                messages=[{"role": "user", "content": reasoning_prompt}])
            dt = time.monotonic() - t0; total_t += dt
            raw = (resp.choices[0].message.content or "").strip()
            pts = 0
            if "100" in raw: pts += 18
            low = raw.lower()
            if "rupaye" in low or "rupay" in low or "रुपये" in raw: pts += 6
            if ("wapas" in low or "वापस" in raw or "milenge" in low) and len(raw) <= 300: pts += 6
            r["reasoning"] = {"seconds": round(dt, 2), "points": pts, "reply": raw[:250]}
        except Exception as exc:
            dt = time.monotonic() - t0; total_t += dt; r["errors"] += 1
            r["reasoning"] = {"seconds": round(dt, 2), "points": 0, "error": err_kind(exc)}
        # --- task 3 tool calling ---
        t0 = time.monotonic()
        try:
            resp = client.chat.completions.create(model=model, temperature=0.1, max_tokens=800,
                messages=[{"role": "user", "content": "Notepad kholo"}],
                tools=tool_schema, tool_choice="auto")
            dt = time.monotonic() - t0; total_t += dt
            msg = resp.choices[0].message
            tcs = getattr(msg, "tool_calls", None) or []
            pts = 0; detail = ""
            for tc in tcs:
                detail = f"{tc.function.name}({tc.function.arguments})"
                try: args = json.loads(tc.function.arguments or "{}")
                except Exception: args = {}
                if tc.function.name == "open_app" and args.get("app") == "notepad": pts = 20
                elif tc.function.name == "open_app": pts = 10
            r["tool"] = {"seconds": round(dt, 2), "points": pts, "call": detail,
                         "content": (getattr(msg, "content", None) or "")[:150]}
        except Exception as exc:
            dt = time.monotonic() - t0; total_t += dt; r["errors"] += 1
            r["tool"] = {"seconds": round(dt, 2), "points": 0, "error": err_kind(exc)}
        speed = 20 if total_t <= 6 else 16 if total_t <= 12 else 10 if total_t <= 24 else 5 if total_t <= 36 else 0
        if r["errors"]: speed = 0
        r["speed_points"] = speed; r["total_seconds"] = round(total_t, 2)
        r["score"] = r["vision"]["points"] + r["reasoning"]["points"] + r["tool"]["points"] + speed
        results.append(r)
        print(f"{model}: score={r['score']} errors={r['errors']} total={r['total_seconds']}s "
              f"vision={r['vision'].get('points')} reasoning={r['reasoning'].get('points')} tool={r['tool']['points']} speed={speed}", flush=True)

    results.sort(key=lambda x: (-x["score"], x["total_seconds"]))
    out = {"timeout_s": TIMEOUT, "target_rel": [TARGET_X, TARGET_Y], "results": results,
           "winner": results[0]["model"] if results else None,
           "error_free_fallbacks": [r["model"] for r in results if r["errors"] == 0]}
    Path("benchmark_results.json").write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print("WINNER:", out["winner"]); print("ERROR-FREE:", out["error_free_fallbacks"])
    return 0

if __name__ == "__main__":
    raise SystemExit(main())

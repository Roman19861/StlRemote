import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

import pipeline

IS_FROZEN = getattr(sys, "frozen", False)
BASE_DIR = (
    sys._MEIPASS
    if IS_FROZEN and hasattr(sys, "_MEIPASS")
    else os.path.dirname(os.path.abspath(__file__))
)
DATA_DIR = (
    os.path.join(os.path.expanduser("~"), "Documents", "SLA_STL_Prep")
    if IS_FROZEN
    else BASE_DIR
)
UPLOADS_DIR = os.path.join(DATA_DIR, "uploads")
OUTPUT_DIR = os.path.join(DATA_DIR, "output")
STATIC_DIR = os.path.join(BASE_DIR, "static")

os.makedirs(UPLOADS_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)
if not IS_FROZEN:
    os.makedirs(STATIC_DIR, exist_ok=True)

app = FastAPI(title="SLA STL Prep — Подготовка моделей к фотополимерной печати")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.mount("/output", StaticFiles(directory=OUTPUT_DIR), name="output")

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
JOB_QUEUE: queue.Queue[str] = queue.Queue()


def _detect_height_from_name(filename: str, fallback: float) -> float:
    m_cm = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:см|cm)\b", filename, re.I)
    if m_cm:
        return float(m_cm.group(1).replace(",", ".")) * 10.0
    m_mm = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:мм|mm)\b", filename, re.I)
    if m_mm:
        return float(m_mm.group(1).replace(",", "."))
    return fallback


def _run_job_subprocess(job_id: str, job: dict):
    """Запускает обработку одной модели в изолированном Python-подпроцессе."""
    src_path = job["src_path"]
    params = job["params"]
    work_subdir = f"_work_{job_id}"

    runner_code = (
        "import json, sys; "
        "import pipeline; "
        "p = json.loads(sys.argv[1]); "
        "pipeline.process_one("
        "p['src_path'], p['workspace'], p['output_dir'], "
        "target_height_mm=p['target_height'], "
        "wall_mm=p['wall'], "
        "bottom_mm=p['bottom'], "
        "hole_diam_mm=p['hole_diam'], "
        "num_holes=p['num_holes'], "
        "channel_diam_mm=p['channel_diam'], "
        "work_subdir=p['work_subdir'], "
        "part_number=p.get('part_number', ''), "
        "decimate_target=p.get('decimate_target', 0), "
        "top_pin=p.get('top_pin', True)"
        ")"
    )
    payload = json.dumps(
        {
            "src_path": src_path,
            "workspace": DATA_DIR,
            "output_dir": OUTPUT_DIR,
            "target_height": params["target_height"],
            "wall": params["wall"],
            "bottom": params["bottom"],
            "hole_diam": params["hole_diam"],
            "num_holes": params["num_holes"],
            "channel_diam": params["channel_diam"],
            "part_number": params.get("part_number", ""),
            "decimate_target": params.get("decimate_target", 0),
            "top_pin": params.get("top_pin", True),
            "work_subdir": work_subdir,
        },
        ensure_ascii=False,
    )

    if IS_FROZEN:
        cmd = [sys.executable, "--run-job", payload]
    else:
        cmd = [sys.executable, "-u", "-c", runner_code, payload]

    creationflags = (
        subprocess.CREATE_NO_WINDOW if sys.platform == "win32" and IS_FROZEN else 0
    )

    proc = subprocess.Popen(
        cmd,
        cwd=DATA_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )

    assert proc.stdout is not None
    for line in proc.stdout:
        clean_line = line.rstrip("\r\n")
        if not clean_line:
            continue
        with JOBS_LOCK:
            job["logs"].append(clean_line)
            if "[1/5" in clean_line:
                job["stage"] = "Масштабирование"
            elif "[2/5" in clean_line:
                job["stage"] = "Ремонт сетки"
            elif "[3/5" in clean_line:
                job["stage"] = "Рендер превью"
            elif "[Cavity]" in clean_line or "Обработка:" in clean_line:
                job["stage"] = "Полая оболочка и отверстия"
            elif "[Финал PrusaSlicer]" in clean_line:
                job["summary"] = clean_line.replace("[Финал PrusaSlicer]", "").strip()
            if "[WARNING]" in clean_line:
                msg = clean_line.split("[WARNING]", 1)[1].strip()
                if msg and msg not in job["warnings"]:
                    job["warnings"].append(msg)

    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"Процесс завершился с кодом {rc}")


def _worker_loop():
    while True:
        job_id = JOB_QUEUE.get()
        try:
            with JOBS_LOCK:
                job = JOBS.get(job_id)
                if not job:
                    continue
                job["status"] = "processing"
                job["stage"] = "Запуск"
                job["started_at"] = time.time()

            _run_job_subprocess(job_id, job)

            base_name = os.path.splitext(job["filename"])[0]
            dec_t = int(job["params"].get("decimate_target", 0) or 0)
            opt_suffix = f"_opt{dec_t // 1000}k" if dec_t > 0 else ""
            out_stl = f"{base_name}_hollow{opt_suffix}.stl"
            out_png = f"{base_name}_preview.png"
            with JOBS_LOCK:
                job["status"] = "done"
                job["stage"] = "Готово"
                job["finished_at"] = time.time()
                if os.path.exists(os.path.join(OUTPUT_DIR, out_stl)):
                    job["result_stl"] = out_stl
                    job["result_size_mb"] = round(
                        os.path.getsize(os.path.join(OUTPUT_DIR, out_stl)) / 1e6, 2
                    )
                if os.path.exists(os.path.join(OUTPUT_DIR, out_png)):
                    job["preview_png"] = out_png
        except Exception as exc:
            with JOBS_LOCK:
                if job_id in JOBS:
                    JOBS[job_id]["status"] = "error"
                    JOBS[job_id]["stage"] = "Ошибка"
                    JOBS[job_id]["error"] = str(exc)
                    JOBS[job_id]["finished_at"] = time.time()
        finally:
            # Удаляем временный загруженный исходник после завершения задачи, чтобы не забивать диск
            try:
                src_path = JOBS.get(job_id, {}).get("src_path")
                if src_path:
                    src_dir = os.path.dirname(src_path)
                    if os.path.isdir(src_dir) and os.path.abspath(src_dir).startswith(os.path.abspath(UPLOADS_DIR)):
                        shutil.rmtree(src_dir, ignore_errors=True)
            except Exception:
                pass
            JOB_QUEUE.task_done()


threading.Thread(target=_worker_loop, daemon=True).start()


@app.get("/", response_class=HTMLResponse)
def index():
    index_path = os.path.join(STATIC_DIR, "index.html")
    with open(index_path, "r", encoding="utf-8") as f:
        return f.read()


@app.get("/api/status")
def system_status():
    blender_path = pipeline._find_blender_exe()
    blender_found = bool(blender_path and os.path.exists(blender_path))
    blender_ver = ""
    if blender_found:
        m = re.search(r"Blender\s+([\d.]+)", blender_path, re.I)
        blender_ver = m.group(1) if m else "OK"
    sculta_path = pipeline._find_sculta_exe()
    return JSONResponse(
        {
            "blender_found": blender_found,
            "blender_version": blender_ver,
            "blender_path": blender_path if blender_found else "",
            "sculta_found": bool(sculta_path and os.path.exists(sculta_path)),
            "prusa_found": os.path.exists(pipeline.PRUSA_EXE),
            "output_dir": OUTPUT_DIR,
        }
    )


@app.post("/api/open-output")
def open_output_folder():
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(OUTPUT_DIR)
        else:
            subprocess.Popen(["xdg-open", OUTPUT_DIR])
        return JSONResponse({"ok": True, "path": OUTPUT_DIR})
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/jobs/clear")
def clear_finished_jobs():
    removed = 0
    with JOBS_LOCK:
        to_remove = [jid for jid, j in JOBS.items() if j["status"] in ("done", "error")]
        for jid in to_remove:
            del JOBS[jid]
            removed += 1
    return JSONResponse({"removed": removed})


@app.get("/api/jobs")
def list_jobs():
    with JOBS_LOCK:
        items = list(JOBS.values())
    items.sort(key=lambda x: x["created_at"], reverse=True)
    return JSONResponse(items)


@app.post("/api/upload")
async def upload_stl(
    file: UploadFile = File(...),
    target_height: float = Form(200.0),
    auto_height_from_name: bool = Form(True),
    wall: float = Form(1.8),
    bottom: float = Form(5.0),
    hole_diam: float = Form(10.0),
    num_holes: int = Form(2),
    channel_diam: float = Form(3.5),
    part_number: str = Form(""),
    decimate_target: int = Form(0),
    top_pin: bool = Form(True),
):
    if not file.filename or not file.filename.lower().endswith(".stl"):
        raise HTTPException(status_code=400, detail="Поддерживаются только файлы .stl")

    safe_name = os.path.basename(file.filename)
    job_id = uuid.uuid4().hex[:8]
    upload_path = os.path.join(UPLOADS_DIR, f"{job_id}_{safe_name}")

    with open(upload_path, "wb") as out_f:
        while chunk := await file.read(1024 * 1024):
            out_f.write(chunk)

    final_height = (
        _detect_height_from_name(safe_name, target_height)
        if auto_height_from_name
        else target_height
    )

    # Сохраняем копию с чистым именем внутри временной папки задачи при обработке,
    # а чтобы выходной файл назывался <оригинал>_hollow.stl — переименовываем/кладём в uploads/<job_id>/<safe_name>
    job_upload_dir = os.path.join(UPLOADS_DIR, job_id)
    os.makedirs(job_upload_dir, exist_ok=True)
    clean_src_path = os.path.join(job_upload_dir, safe_name)
    os.replace(upload_path, clean_src_path)

    job = {
        "id": job_id,
        "filename": safe_name,
        "src_path": clean_src_path,
        "status": "queued",
        "stage": "В очереди",
        "created_at": time.time(),
        "started_at": None,
        "finished_at": None,
        "params": {
            "target_height": final_height,
            "wall": wall,
            "bottom": bottom,
            "hole_diam": hole_diam,
            "num_holes": num_holes,
            "channel_diam": channel_diam,
            "part_number": part_number.strip(),
            "decimate_target": max(0, int(decimate_target)),
            "top_pin": bool(top_pin),
        },
        "logs": [],
        "warnings": [],
        "summary": "",
        "result_stl": None,
        "result_size_mb": None,
        "preview_png": None,
        "error": None,
    }
    with JOBS_LOCK:
        JOBS[job_id] = job
    JOB_QUEUE.put(job_id)
    return JSONResponse(job)


@app.get("/api/download/{filename}")
def download_result(filename: str):
    safe_name = os.path.basename(filename)
    path = os.path.join(OUTPUT_DIR, safe_name)
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Файл не найден")
    return FileResponse(path, filename=safe_name, media_type="application/octet-stream")


def get_local_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


if __name__ == "__main__":
    import uvicorn

    local_ip = get_local_ip()
    print("=" * 60)
    print("SLA STL Prep — Веб-сервер запущен!")
    print(f"  Локально на этом ПК:  http://127.0.0.1:8000")
    print(f"  По локальной сети:    http://{local_ip}:8000")
    print("=" * 60)
    uvicorn.run(app, host="0.0.0.0", port=8000, log_level="warning")

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pymeshlab

# ==============================================================================
# НАСТРОЙКИ КОНВЕЙЕРА
# ==============================================================================
TARGET_HEIGHT_MM = 200.0
USE_LOCAL_VLM = False
VLM_MODEL = "qwen3-vl:8b"
OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
PREVIEW_SIZE_PX = 512

import glob

NO_WINDOW_FLAGS = (
    subprocess.CREATE_NO_WINDOW
    if sys.platform == "win32" and getattr(sys, "frozen", False)
    else 0
)


def _get_resource_dir():
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    return os.path.dirname(os.path.abspath(__file__))


def _blender_version_key(path):
    m = re.search(r"Blender\s+(\d+(?:\.\d+)*)", path, re.I)
    if not m:
        return (0,)
    return tuple(int(p) for p in m.group(1).split("."))


def _find_blender_exe():
    env_path = os.environ.get("BLENDER_EXE")
    if env_path and os.path.exists(env_path):
        return env_path
    patterns = [
        r"C:\Program Files\Blender Foundation\Blender *\blender.exe",
        r"C:\Program Files (x86)\Blender Foundation\Blender *\blender.exe",
    ]
    candidates = []
    for pat in patterns:
        candidates.extend(glob.glob(pat))
    if candidates:
        candidates.sort(key=_blender_version_key, reverse=True)
        return candidates[0]
    found = shutil.which("blender")
    return found or r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe"


def _find_sculta_exe():
    res_dir = _get_resource_dir()
    bundled = [
        os.path.join(res_dir, "bin", "sculta.exe"),
        os.path.join(os.path.dirname(sys.executable), "bin", "sculta.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\sculta\sculta.exe"),
    ]
    for p in bundled:
        if p and os.path.exists(p):
            return p
    return shutil.which("sculta") or bundled[-1]


BLENDER_EXE = _find_blender_exe()
PRUSA_EXE = r"C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer-console.exe"
SCULTA_EXE = _find_sculta_exe()


def run_prusa_info(stl_path):
    if not os.path.exists(PRUSA_EXE):
        return None
    res = subprocess.run(
        [PRUSA_EXE, "--info", stl_path],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW_FLAGS,
    )
    return res.stdout.strip()


def _safe_reorient_faces(ms):
    """Безопасно выравнивает нормали в PyMeshLab; если остались non-manifold грани — передаёт чистку в Blender."""
    try:
        ms.meshing_re_orient_faces_coherently()
    except Exception:
        try:
            ms.meshing_repair_non_manifold_edges(method="Remove Faces")
            ms.meshing_repair_non_manifold_vertices()
            ms.meshing_remove_unreferenced_vertices()
            ms.meshing_re_orient_faces_coherently()
        except Exception:
            print("  [2/5 Ремонт PyMeshLab] Остались non-manifold грани, выравнивание нормалей передано в Blender.")


def prescale_and_repair(src_stl, repaired_stl, preview_stl, target_height_mm, decimate_target=0):
    """Сначала масштабирует модель до ~target_height_mm, затем ремонтирует сетку, опционально сжимает и делает превью."""
    t0 = time.time()
    ms = pymeshlab.MeshSet()
    ms.load_new_mesh(src_stl)
    bb = ms.current_mesh().bounding_box()
    max_dim = max(bb.dim_x(), bb.dim_y(), bb.dim_z())

    if max_dim > 1e-6 and abs(max_dim - target_height_mm) > 1.0:
        factor = target_height_mm / max_dim
        ms.compute_matrix_from_scaling_or_normalization(
            axisx=factor, axisy=factor, axisz=factor, uniformflag=True, freeze=True
        )
        bb2 = ms.current_mesh().bounding_box()
        print(
            f"  [1/5 Масштаб] x{factor:.4f}: "
            f"{bb.dim_x():.2f}x{bb.dim_y():.2f}x{bb.dim_z():.2f} -> "
            f"{bb2.dim_x():.2f}x{bb2.dim_y():.2f}x{bb2.dim_z():.2f} мм"
        )
    else:
        print(f"  [1/5 Масштаб] Уже около {target_height_mm:.0f} мм ({max_dim:.2f} мм).")

    # Ремонт строго ПОСЛЕ масштабирования
    ms.meshing_remove_duplicate_vertices()
    ms.meshing_remove_duplicate_faces()
    ms.meshing_repair_non_manifold_edges()
    ms.meshing_repair_non_manifold_vertices()
    try:
        ms.meshing_close_holes(maxholesize=100)
    except Exception:
        pass
    _safe_reorient_faces(ms)
    faces_after_repair = ms.current_mesh().face_number()
    print(f"  [2/5 Ремонт PyMeshLab] Граней: {faces_after_repair:,} ({time.time() - t0:.1f} с)")

    if decimate_target and decimate_target > 0 and faces_after_repair > decimate_target:
        t_dec = time.time()
        ms.set_selection_none()
        ms.meshing_decimation_quadric_edge_collapse(
            targetfacenum=int(decimate_target),
            qualitythr=0.3,
            preserveboundary=True,
            preservenormal=False,
            preservetopology=True,
            optimalplacement=True,
        )
        ms.meshing_repair_non_manifold_edges()
        ms.meshing_repair_non_manifold_vertices()
        _safe_reorient_faces(ms)
        print(
            f"  [2/5 Умное сжатие] {faces_after_repair:,} -> {ms.current_mesh().face_number():,} граней "
            f"({time.time() - t_dec:.1f} с)"
        )

    ms.save_current_mesh(repaired_stl)

    # Лёгкая копия (< 200k граней и < 32 МБ) для sculta
    if ms.current_mesh().face_number() > 150_000:
        ms.meshing_decimation_clustering(threshold=pymeshlab.PercentageValue(0.45))
        if ms.current_mesh().face_number() > 150_000:
            ms.meshing_decimation_quadric_edge_collapse(targetfacenum=150_000)
    ms.save_current_mesh(preview_stl)
    print(
        f"  [2/5 Превью-сетка] Граней: {ms.current_mesh().face_number():,}, "
        f"{os.path.getsize(preview_stl) / 1e6:.2f} МБ"
    )


def inspect_and_render_sculta(preview_stl, preview_png, work_dir):
    if not os.path.exists(SCULTA_EXE):
        print("  [3/5 Sculta] sculta.exe не найден, пропускаю.")
        return ""
    t0 = time.time()
    ins = subprocess.run(
        [SCULTA_EXE, "inspect", "--unit", "mm", "--no-yup", preview_stl],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW_FLAGS,
    )
    pipe = f'm = load("{preview_stl.replace(os.sep, "/")}")\n'
    rnd = subprocess.run(
        [
            SCULTA_EXE,
            "render",
            "--allow-import-dir",
            work_dir,
            "--unit",
            "mm",
            "--no-strict",
            "--view",
            "quad",
            "--size",
            str(PREVIEW_SIZE_PX),
            "--out",
            preview_png,
            "-",
        ],
        input=pipe,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW_FLAGS,
    )
    if rnd.returncode == 0 and os.path.exists(preview_png):
        print(f"  [3/5 Sculta] Рендер {os.path.basename(preview_png)} готов ({time.time() - t0:.2f} с)")
    else:
        print(f"  [3/5 Sculta] Ошибка рендера: {rnd.stderr.strip()}")
    return ins.stdout.strip()


def ask_local_vlm(preview_png, inspect_text):
    if not USE_LOCAL_VLM or not os.path.exists(preview_png):
        return None
    t0 = time.time()
    with open(preview_png, "rb") as f:
        img_b64 = base64.b64encode(f.read()).decode("ascii")

    prompt = (
        "Ты диспетчер SLA/MSLA печати. Скрипт сделает фигурку полой (стенка 2.7 мм, дно 5 мм, 2 отверстия 10 мм в дне). "
        "По 4 ракурсам (F=Front, R=Right, T=Top, ISO=Изометрия) и сводке sculta:\n"
        f"{inspect_text[:700]}\n"
        "Ответь кратко на русском в JSON с полями: "
        '{"object_description": "...", "bottom_axis": "+X|-X|+Y|-Y|+Z|-Z", "print_notes": "..."}.'
    )
    payload = {
        "model": VLM_MODEL,
        "think": False,
        "messages": [{"role": "user", "content": prompt, "images": [img_b64]}],
        "stream": False,
    }
    req = urllib.request.Request(
        OLLAMA_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data.get("message", {}).get("content", "").strip()
        print(f"  [4/5 {VLM_MODEL}] Ответ за {time.time() - t0:.1f} с:\n{content}")
        m = re.search(r"\{.*\}", content, re.S)
        if m:
            return json.loads(m.group(0))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        print(f"  [4/5 {VLM_MODEL}] Пропущено ({e}), использую авто-определение основания.")
    return None


def run_blender_hollow(
    repaired_stl,
    out_stl,
    bottom_axis="AUTO",
    target_height_mm=TARGET_HEIGHT_MM,
    wall_mm=1.8,
    bottom_mm=5.0,
    hole_diam_mm=10.0,
    num_holes=2,
    channel_diam_mm=3.5,
    part_number="",
    top_pin=True,
):
    t0 = time.time()
    blender_exe = _find_blender_exe()
    if not os.path.exists(blender_exe):
        raise RuntimeError(
            "Blender не найден! Установите бесплатный Blender (4.x / 5.x) с https://www.blender.org/download/ "
            "и повторите попытку."
        )
    script_path = os.path.join(_get_resource_dir(), "process_stl.py")
    cmd = [
        blender_exe,
        "--background",
        "--python-exit-code",
        "1",
        "--python",
        script_path,
        "--",
        "--input",
        repaired_stl,
        "--output",
        out_stl,
        "--bottom-axis",
        bottom_axis,
        "--skip-repair",
        "--target-height",
        str(target_height_mm),
        "--wall",
        str(wall_mm),
        "--bottom",
        str(bottom_mm),
        "--hole-diam",
        str(hole_diam_mm),
        "--num-holes",
        str(num_holes),
        "--channel-diam",
        str(channel_diam_mm),
    ]
    if part_number:
        cmd.extend(["--part-number", str(part_number)])
    if not top_pin:
        cmd.append("--no-top-pin")
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=NO_WINDOW_FLAGS,
    )
    for line in res.stdout.splitlines():
        if line.strip().startswith("[") or "Обработка:" in line or "Saved" in line or "Result" in line:
            print("   ", line.strip())
    if res.returncode != 0:
        print("  [5/5 Blender] ОШИБКА:\n", res.stderr[-1000:])
        raise RuntimeError(f"Blender failed with code {res.returncode}")
    print(f"  [5/5 Blender] Готово за {time.time() - t0:.1f} с")


def detect_height_from_name(filename, default_mm=TARGET_HEIGHT_MM):
    """Пытается извлечь высоту из имени файла (например '25см' -> 250.0, '200мм' -> 200.0)."""
    m_cm = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:см|cm)\b", filename, re.I)
    if m_cm:
        return float(m_cm.group(1).replace(",", ".")) * 10.0
    m_mm = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:мм|mm)\b", filename, re.I)
    if m_mm:
        return float(m_mm.group(1).replace(",", "."))
    return default_mm


def process_one(
    src_stl,
    workspace,
    output_dir,
    target_height_mm=TARGET_HEIGHT_MM,
    wall_mm=1.8,
    bottom_mm=5.0,
    hole_diam_mm=10.0,
    num_holes=2,
    channel_diam_mm=3.5,
    work_subdir="_work",
    part_number="",
    decimate_target=0,
    top_pin=True,
):
    t_start = time.time()
    fname = os.path.basename(src_stl)
    base_name = os.path.splitext(fname)[0]
    work_dir = os.path.join(workspace, work_subdir)
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(output_dir, exist_ok=True)

    opt_suffix = f"_opt{int(decimate_target) // 1000}k" if decimate_target and int(decimate_target) > 0 else ""
    repaired_stl = os.path.join(work_dir, "model_repaired.stl")
    preview_stl = os.path.join(work_dir, "model_preview.stl")
    preview_png = os.path.join(output_dir, f"{base_name}_preview.png")
    out_hollow_stl = os.path.join(output_dir, f"{base_name}_hollow{opt_suffix}.stl")

    print("=" * 70)
    opt_info = f", сжатие={int(decimate_target) // 1000}k" if opt_suffix else ""
    print(f"ЗАДАЧА: {fname} (цель: высота={target_height_mm:.1f} мм, стенка={wall_mm} мм, дно={bottom_mm} мм{opt_info})")

    prescale_and_repair(src_stl, repaired_stl, preview_stl, target_height_mm, decimate_target=decimate_target)

    info_mid = run_prusa_info(repaired_stl)
    if info_mid:
        manifold_line = next((l for l in info_mid.splitlines() if "manifold" in l), "")
        print(f"  [PrusaSlicer проверка] {manifold_line.strip()}")

    inspect_text = inspect_and_render_sculta(preview_stl, preview_png, work_dir)
    vlm_res = ask_local_vlm(preview_png, inspect_text)

    bottom_axis = "AUTO"
    if isinstance(vlm_res, dict) and vlm_res.get("bottom_axis") in {"+X", "-X", "+Y", "-Y", "+Z", "-Z"}:
        print(f"  [Диспетчер] VLM предложила ось низа: {vlm_res['bottom_axis']} (проверим через геометрию)")

    run_blender_hollow(
        repaired_stl,
        out_hollow_stl,
        bottom_axis=bottom_axis,
        target_height_mm=target_height_mm,
        wall_mm=wall_mm,
        bottom_mm=bottom_mm,
        hole_diam_mm=hole_diam_mm,
        num_holes=num_holes,
        channel_diam_mm=channel_diam_mm,
        part_number=part_number,
        top_pin=top_pin,
    )

    info_end = run_prusa_info(out_hollow_stl)
    if info_end:
        summary_lines = [l.strip() for l in info_end.splitlines() if any(k in l for k in ("size_", "manifold", "open_edges", "volume"))]
        print("  [Финал PrusaSlicer]", " | ".join(summary_lines))

    shutil.rmtree(work_dir, ignore_errors=True)
    print(f"ГОТОВО: {out_hollow_stl} (общее время: {time.time() - t_start:.1f} с)")
    return out_hollow_stl, preview_png, info_end


def main():
    workspace = os.path.dirname(os.path.abspath(__file__))
    output_dir = os.path.join(workspace, "output")

    if "--file" in sys.argv:
        idx = sys.argv.index("--file")
        if idx + 1 < len(sys.argv):
            process_one(sys.argv[idx + 1], workspace, output_dir)
        return

    stl_files = sorted(
        f for f in os.listdir(workspace)
        if f.lower().endswith(".stl") and not f.lower().endswith("_hollow.stl")
    )
    if not stl_files:
        print("В папке не найдено исходных .stl файлов.")
        return

    for f in stl_files:
        # Запускаем каждый файл в отдельном процессе, чтобы C++ память PyMeshLab полностью освобождалась
        subprocess.run(
            [sys.executable, "-u", os.path.abspath(__file__), "--file", os.path.join(workspace, f)],
            check=True,
        )


if __name__ == "__main__":
    main()

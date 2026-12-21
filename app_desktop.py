import json
import os
import socket
import sys
import threading
import time
import traceback


def _run_job_mode(payload_json: str) -> int:
    """Режим воркера: вызывается из server.py в frozen-сборке для обработки одной модели."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

    try:
        import pipeline

        p = json.loads(payload_json)
        pipeline.process_one(
            p["src_path"],
            p["workspace"],
            p["output_dir"],
            target_height_mm=p["target_height"],
            wall_mm=p["wall"],
            bottom_mm=p["bottom"],
            hole_diam_mm=p["hole_diam"],
            num_holes=p["num_holes"],
            channel_diam_mm=p["channel_diam"],
            work_subdir=p["work_subdir"],
            part_number=p.get("part_number", ""),
            decimate_target=p.get("decimate_target", 0),
            top_pin=p.get("top_pin", True),
        )
        sys.stdout.flush()
        return 0
    except Exception:
        traceback.print_exc(file=sys.stdout)
        sys.stdout.flush()
        return 1


def _find_free_port(preferred: int = 8000) -> int:
    for port in [preferred] + list(range(preferred + 1, preferred + 30)):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("0.0.0.0", port))
                return port
            except OSError:
                continue
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("0.0.0.0", 0))
        return s.getsockname()[1]


def _wait_for_server(port: int, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def main():
    if "--run-job" in sys.argv:
        idx = sys.argv.index("--run-job")
        if idx + 1 >= len(sys.argv):
            sys.exit(2)
        sys.exit(_run_job_mode(sys.argv[idx + 1]))

    import uvicorn
    import webview
    import server

    port = _find_free_port(8000)
    config = uvicorn.Config(
        server.app,
        host="0.0.0.0",
        port=port,
        log_level="warning",
        access_log=False,
    )
    uv_server = uvicorn.Server(config)

    t = threading.Thread(target=uv_server.run, daemon=True)
    t.start()

    _wait_for_server(port, timeout=10.0)

    local_ip = server.get_local_ip()
    title = f"SLA STL Prep v1.4.1 — Подготовка моделей к SLA-печати (LAN: http://{local_ip}:{port})"

    webview.settings["ALLOW_DOWNLOADS"] = True
    webview.create_window(
        title,
        f"http://127.0.0.1:{port}",
        width=1280,
        height=860,
        min_size=(960, 640),
    )
    webview.start()

    uv_server.should_exit = True
    t.join(timeout=2.0)


if __name__ == "__main__":
    main()

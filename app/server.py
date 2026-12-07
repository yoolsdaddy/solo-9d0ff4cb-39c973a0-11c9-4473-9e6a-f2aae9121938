"""Flask 路由与页面入口。

启动方式（容器 / 本地）：
    gunicorn -w 1 --threads 16 -b 0.0.0.0:8000 app.server:app
    或：python -m flask --app app.server run --host 0.0.0.0 --port 8000

注意：引擎内部有后台线程与每工位一个消费线程，因此 gunicorn 必须使用
单个 worker（`-w 1`），线程模型由引擎自身保证并发与串行名额。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from flask import Flask, jsonify, render_template, request

from .engine import (
    STATION_IDS,
    ApiError,
    StationManager,
)


def create_app(manager: Optional[StationManager] = None) -> Flask:
    base_dir = Path(__file__).resolve().parent
    app = Flask(
        __name__,
        template_folder=str(base_dir / "templates"),
        static_folder=str(base_dir / "static"),
    )
    app.json.ensure_ascii = False

    mgr = manager or StationManager()
    mgr.start()
    app.extensions["station_manager"] = mgr

    def manager_of() -> StationManager:
        return app.extensions["station_manager"]

    @app.errorhandler(ApiError)
    def _handle_api_error(err: ApiError):
        return jsonify({"ok": False, "error": err.message}), err.status

    @app.errorhandler(404)
    def _handle_404(err):  # noqa: ANN001
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": f"接口不存在: {request.path}"}), 404
        return err

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/health")
    def health():
        m = manager_of()
        snap = m.snapshot()
        return jsonify({
            "ok": True,
            "service": "ci-dual-station-watch",
            "stations": [
                {"id": s["id"], "status": s["status"],
                 "slot_busy": s["slot_busy"], "epoch": s["epoch"]}
                for s in snap["stations"]
            ],
        })

    @app.get("/api/state")
    def api_state():
        return jsonify(manager_of().snapshot())

    @app.post("/api/tasks")
    def create_task():
        data = request.get_json(silent=True) or {}
        sample = data.get("sample", "ok")
        target = data.get("target", "auto")
        dual_keep = bool(data.get("dual_keep", False))
        try:
            task = manager_of().create_task(sample, target, dual_keep=dual_keep)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from exc
        return jsonify({"ok": True, "task": manager_of()._task_dict(task)}), 201

    @app.post("/api/stations/<sid>/fault")
    def set_fault(sid: str):
        data = request.get_json(silent=True) or {}
        if "enabled" not in data:
            raise ApiError(400, "缺少字段 enabled（布尔值）")
        st = manager_of().set_disk_fault(sid, bool(data["enabled"]))
        return jsonify({"ok": True, "station": {"id": st.id,
                                                "disk_fault": st.disk_fault}})

    @app.post("/api/stations/<sid>/mode")
    def set_mode(sid: str):
        data = request.get_json(silent=True) or {}
        mode = data.get("mode")
        try:
            st = manager_of().set_check_mode(sid, mode)
        except ApiError:
            raise
        return jsonify({"ok": True, "station": {"id": st.id,
                                                "check_mode": st.check_mode}})

    @app.post("/api/stations/<sid>/reset")
    def reset_station(sid: str):
        st, check = manager_of().reset_station(sid)
        return jsonify({"ok": True,
                        "station": {"id": st.id, "status": st.status,
                                    "epoch": st.epoch},
                        "check": manager_of()._check_dict(check)}), 202

    @app.post("/api/stations/<sid>/check")
    def manual_check(sid: str):
        check = manager_of().manual_check(sid)
        return jsonify({"ok": True, "check": manager_of()._check_dict(check)}), 202

    @app.post("/api/tasks/<task_id>/reassign")
    def reassign_task(task_id: str):
        data = request.get_json(silent=True) or {}
        target = data.get("target")
        if target not in ("auto", *STATION_IDS):
            raise ApiError(400, "target 必须是 auto / A / B")
        task = manager_of().reassign_task(task_id, target)
        return jsonify({"ok": True, "task": manager_of()._task_dict(task)})

    @app.post("/api/backups/<backup_id>/replica")
    def supplement_backup(backup_id: str):
        """值班员从原包补备：目标恢复且有效自检通过后，重新复制副本。"""
        bk = manager_of().retry_backup(backup_id)
        return jsonify({"ok": True,
                        "backup": manager_of()._backup_dict(bk)}), 202

    @app.get("/api/logs/tasks/<task_id>")
    def task_log(task_id: str):
        return jsonify({"ok": True, "kind": "task", "id": task_id,
                        "log": manager_of().read_log("task", task_id)})

    @app.get("/api/logs/checks/<check_id>")
    def check_log(check_id: str):
        return jsonify({"ok": True, "kind": "check", "id": check_id,
                        "log": manager_of().read_log("check", check_id)})

    @app.get("/api/logs/backups/<backup_id>")
    def backup_log(backup_id: str):
        return jsonify({"ok": True, "kind": "backup", "id": backup_id,
                        "log": manager_of().read_log("backup", backup_id)})

    return app


# gunicorn 入口：gunicorn -w 1 --threads 16 app.server:app
app = create_app()

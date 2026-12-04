"""Flask 试跑页：页面路由 + 试跑 API。

启动（容器内）：
    gunicorn -w 1 -b 0.0.0.0:8000 app.web:app
本地开发：
    python -m app.web            # 或 flask --app app.web run --debug
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from flask import Flask, jsonify, render_template, request

from .scenario import default_payload
from .simulator import (
    DETAIL_PAGE_SIZE,
    ScenarioError,
    run_scenario,
    run_scenario_detail,
    strip_internal,
)

logger = logging.getLogger("preview-trial")


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder=str(Path(__file__).resolve().parent / "templates"),
        static_folder=str(Path(__file__).resolve().parent / "static"),
    )
    # Flask 3 用 JSON Provider 控制中文输出（旧的 JSON_AS_ASCII 配置已失效）。
    app.json.ensure_ascii = False

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/health")
    def health():
        return jsonify({"status": "ok", "service": "preview-cpu-trial"})

    @app.get("/api/defaults")
    def defaults():
        return jsonify(default_payload())

    @app.post("/api/simulate")
    def simulate():
        payload = request.get_json(silent=True)
        if payload is None:
            return jsonify({"error": "请求体必须是 JSON（Content-Type: application/json）"}), 400
        try:
            result = run_scenario(payload)
        except ScenarioError as exc:
            logger.info("场景校验失败: %s", exc)
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001 - 页面需要把任何引擎异常显示出来
            logger.exception("试跑失败")
            return jsonify({"error": f"试跑引擎内部错误：{exc}"}), 500
        return jsonify(strip_internal(result))

    @app.post("/api/simulate/detail")
    def simulate_detail():
        """长试跑明细分页：按方案 id + 周期 offset/limit 拉取，单页 ≤200 周期。

        请求体在试跑提交内容（tasks/profiles）之外附带 profile_id、offset、
        limit，服务端用同一批任务与方案重新确定性试跑后返回窗口内明细。
        """
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "请求体必须是 JSON（Content-Type: application/json）"}), 400
        profile_id = str(payload.get("profile_id") or "").strip()
        if not profile_id:
            return jsonify({"error": "缺少 profile_id（要查看哪一组方案的明细）"}), 400
        try:
            offset = int(payload.get("offset", 0))
            limit = int(payload.get("limit", DETAIL_PAGE_SIZE))
        except (TypeError, ValueError):
            return jsonify({"error": "offset / limit 必须是整数"}), 400
        try:
            run = run_scenario_detail(payload, profile_id, offset, limit)
        except ScenarioError as exc:
            logger.info("明细分页参数不合法: %s", exc)
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            logger.exception("明细分页试跑失败")
            return jsonify({"error": f"试跑引擎内部错误：{exc}"}), 500
        return jsonify(strip_internal(run))

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1")

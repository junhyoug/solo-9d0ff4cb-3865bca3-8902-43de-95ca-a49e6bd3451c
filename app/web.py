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
from .simulator import ScenarioError, run_scenario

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
        return jsonify(result)

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, debug=os.environ.get("FLASK_DEBUG") == "1")

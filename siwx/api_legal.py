"""条款版本检查 API（启动时由前端调用）。

- `GET /api/legal/check`：比对远端 manifest 与本地版本；过时则下载并净化，
  结果写入 data_dir()/legal/；任何网络失败都返回 outdated=False（静默降级）。
- `GET /api/legal/text`：返回上次下载并净化过的条款片段（没有则 404）。
"""
from flask import Blueprint, Response, jsonify, request

from siwx import legal

bp = Blueprint("legal_api", __name__, url_prefix="/api/legal")


@bp.get("/check")
def check():
    force = request.args.get("force") == "1"
    return jsonify(legal.check(force=force))


@bp.get("/text")
def text():
    got = legal.cached_text()
    if not got:
        return jsonify({"error": "尚无本地缓存的远端条款"}), 404
    version, body = got
    resp = Response(body, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Legal-Version"] = version
    return resp

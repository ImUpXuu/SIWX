"""设置 API —— 缓存总览、自动同步与清除（解密输出 / 密钥库）。"""
import json
import time
import shutil
from pathlib import Path

from flask import Blueprint, jsonify, request

from siwx import keystore
from siwx import logger as log
from siwx import validate

bp = Blueprint("settings_api", __name__, url_prefix="/api/settings")


from siwx import paths as _paths


def _out_root() -> Path:
    return _paths.out_root()


_DEFAULT_AUTO_SYNC = {
    "enabled": False,
    "interval_minutes": 30,
    "last_run": 0,
    "last_ok": None,
    "last_message": "未运行",
}


def _auto_sync_file() -> Path:
    return _paths.app_root() / "auto_sync.json"


def load_auto_sync() -> dict:
    cfg = dict(_DEFAULT_AUTO_SYNC)
    try:
        data = json.loads(_auto_sync_file().read_text(encoding="utf-8"))
        if isinstance(data, dict):
            cfg.update(data)
    except FileNotFoundError:
        pass                                # 首次运行无配置文件，正常
    except Exception as e:
        # 损坏 → 静默回默认会让用户的 enabled=true 无声丢弃，定时同步悄悄停摆
        log.warn("settings", f"auto_sync.json 解析失败，已回默认（下次保存将覆盖）: "
                             f"{type(e).__name__}: {e}")
    try:
        cfg["interval_minutes"] = max(1, min(int(cfg.get("interval_minutes") or 30), 1440))
    except (TypeError, ValueError):
        cfg["interval_minutes"] = 30
    cfg["enabled"] = bool(cfg.get("enabled"))
    return cfg


def save_auto_sync(cfg: dict) -> dict:
    current = load_auto_sync()
    current.update({k: v for k, v in (cfg or {}).items() if k in _DEFAULT_AUTO_SYNC})
    current["enabled"] = bool(current.get("enabled"))
    try:
        current["interval_minutes"] = max(1, min(int(current.get("interval_minutes") or 30), 1440))
    except (TypeError, ValueError):
        current["interval_minutes"] = 30
    p = _auto_sync_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)
    return current


def mark_auto_sync_result(ok: bool, message: str) -> dict:
    cfg = load_auto_sync()
    cfg.update({"last_run": int(time.time()), "last_ok": bool(ok), "last_message": str(message or "")})
    return save_auto_sync(cfg)


def _dir_size(p: Path) -> int:
    total = 0
    for f in p.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def _media_cache_stats() -> dict:
    """审计 D1：两套媒体缓存的只读占用统计（设置页展示用）。

    只读不改：不做新的清理入口，现有「清除解密输出」整块删除已覆盖
    sns_media（它在 output/<账号>/sns_media 下）。
    """
    stats: dict = {"chat": None, "sns_media": None}
    try:
        from siwx import media as _media
        with _media._IMG_CACHE_LOCK:
            stats["chat"] = {
                "bytes": _media._IMG_CACHE_BYTES,
                "max_bytes": _media._IMG_CACHE_MAX_BYTES,
                "entries": len(_media._IMG_CACHE),
            }
    except Exception as e:  # noqa: BLE001  统计失败不影响概览其余部分
        log.warn("settings", f"聊天图片缓存统计失败: {type(e).__name__}: {e}")
    try:
        from siwx import sns_cdn as _sns_cdn
        total = 0
        root = _out_root()
        if root.is_dir():
            for d in root.iterdir():
                if d.is_dir():
                    total += _dir_size(d / "sns_media")
        stats["sns_media"] = {
            "bytes": total,
            "max_bytes": _sns_cdn.SNS_MEDIA_CACHE_MAX_BYTES,
        }
    except Exception as e:  # noqa: BLE001  统计失败不影响概览其余部分
        log.warn("settings", f"sns_media 缓存统计失败: {type(e).__name__}: {e}")
    return stats


@bp.get("/overview")
def overview():
    outputs = []
    root = _out_root()
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if d.is_dir():
                manifest = d / ".siwx_cache.json"
                outputs.append({
                    "wxid": d.name,
                    "size_mb": round(_dir_size(d) / 1048576, 1),
                    "manifest": manifest.is_file(),
                })
    return jsonify({
        "keystore": {"count": len(keystore.load()), "path": str(keystore.store_path())},
        "outputs": outputs,
        "media_cache": _media_cache_stats(),
        "output_root": str(root),
        "auto_sync": load_auto_sync(),
    })


@bp.get("/env")
def env():
    """环境信息 —— 供「复制环境信息」按钮与 bug 报告使用。

    text 字段已对路径中的用户名打码，可直接粘贴到公开 issue。
    """
    from siwx import env_info
    return jsonify({
        "info": env_info.collect(),
        "text": env_info.format_text(),
    })


@bp.get("/auto-sync")
def auto_sync_get():
    return jsonify(load_auto_sync())


@bp.post("/auto-sync")
def auto_sync_set():
    data = request.get_json(silent=True) or {}
    cfg = save_auto_sync({
        "enabled": data.get("enabled", False),
        "interval_minutes": data.get("interval_minutes", 30),
    })
    return jsonify(cfg)


@bp.post("/clear")
def clear():
    data = request.get_json(silent=True) or {}
    kind = data.get("kind", "")
    wxid = data.get("wxid")
    removed = []
    if kind == "output":
        root = _out_root()
        if wxid:
            # 单账号清除：wxid 是裸请求值，此前 root/wxid 直接 rmtree，可删任意
            # 绝对路径（"C:/Users/..." 会顶掉 root）。必须先过账号名校验 + 越界检查。
            target = validate.account_dir(wxid, must_exist=False)
            if target is None:
                return jsonify({"error": "wxid 非法"}), 400
            targets = [target]
        else:
            targets = [d for d in root.iterdir() if d.is_dir()] if root.is_dir() else []
        for t in targets:
            if t.exists():
                shutil.rmtree(t, ignore_errors=True)
                if t.exists():
                    # rmtree ignore_errors 失败不可见（假成功）——目录仍在就不进 removed
                    log.warn("settings", f"[clear] 目录删除失败（可能被占用）: {t}")
                else:
                    removed.append(t.name)
    elif kind == "keys":
        p = keystore.store_path()
        if p.is_file():
            try:
                p.unlink()
                removed.append("keystore.bin")
            except OSError as e:
                log.warn("settings", f"[clear] 密钥库删除失败: {e}")
    else:
        return jsonify({"error": "未知 kind（output / keys）"}), 400
    # 破坏性操作必须留痕
    log.info("settings", f"[clear] kind={kind} wxid={wxid} removed={removed}")
    return jsonify({"removed": removed})

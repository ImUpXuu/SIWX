#!/usr/bin/env python3
"""贡献规范化文件校验（.github/ISSUE_TEMPLATE/*.yml 等）。

GitHub Issue 表单 YAML 格式错误会直接不显示；本脚本替代原 pytest 中会因缺
pyyaml 而静默跳过的 TestContributionTemplates，在缺失 pyyaml 时直接失败。

用法：
    python scripts/check_contribution_templates.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

VALID_BLOCK_TYPES = ("markdown", "input", "textarea", "dropdown", "checkboxes")
EXPECTED_ISSUE_TEMPLATES = ("bug_report.yml", "feature_request.yml", "question.yml")
REQUIRED_BUG_FIELDS = (
    "siwx_version",
    "os_version",
    "arch",
    "os",
    "wechat_version",
    "run_mode",
    "env_info",
)


def check_templates() -> list[str]:
    """返回错误描述列表；空列表表示全部通过。"""
    errors: list[str] = []
    try:
        import yaml
    except ImportError as exc:
        return [f"未安装 pyyaml，无法校验 YAML 表单（{exc}）"]

    def _load(path: Path):
        return yaml.safe_load(path.read_text(encoding="utf-8"))

    tpl_dir = ROOT / ".github" / "ISSUE_TEMPLATE"
    if not tpl_dir.is_dir():
        errors.append("缺少 .github/ISSUE_TEMPLATE 目录")
    else:
        found = {p.name for p in tpl_dir.glob("*.yml")}
        missing = set(EXPECTED_ISSUE_TEMPLATES) - found
        if missing:
            errors.append(f"缺少 Issue 模板: {sorted(missing)}")

        for name in EXPECTED_ISSUE_TEMPLATES:
            p = tpl_dir / name
            if not p.is_file():
                continue
            data = _load(p)
            if not isinstance(data, dict):
                errors.append(f"{name} 顶层不是映射对象")
                continue
            for key in ("name", "description", "body"):
                if key not in data:
                    errors.append(f"{name} 缺少 {key}")
            body = data.get("body") or []
            ids = [b.get("id") for b in body if isinstance(b, dict) and b.get("id")]
            if len(ids) != len(set(ids)):
                errors.append(f"{name} 存在重复 id")
            for block in body:
                btype = block.get("type") if isinstance(block, dict) else None
                if btype not in VALID_BLOCK_TYPES:
                    errors.append(f"{name} 含不支持的字段类型: {btype!r}")

        bug_path = tpl_dir / "bug_report.yml"
        if bug_path.is_file():
            bug = _load(bug_path)
            body = bug.get("body") or []
            required = {
                b["id"]
                for b in body
                if isinstance(b, dict)
                and b.get("id")
                and (b.get("validations") or {}).get("required")
            }
            for field in REQUIRED_BUG_FIELDS:
                if field not in required:
                    errors.append(f"bug_report.yml 未强制要求 {field}")

            arch = next((b for b in body if isinstance(b, dict) and b.get("id") == "arch"), None)
            if not arch:
                errors.append("bug_report.yml 缺少 arch 字段")
            else:
                if arch.get("type") != "dropdown":
                    errors.append(f"bug_report.yml 的 arch 类型应为 dropdown，实际 {arch.get('type')!r}")
                options = " ".join((arch.get("attributes") or {}).get("options") or []).lower()
                for opt in ("x64", "arm64"):
                    if opt not in options:
                        errors.append(f"bug_report.yml 的 arch 选项缺少 {opt}")

        cfg_path = tpl_dir / "config.yml"
        if not cfg_path.is_file():
            errors.append("缺少 .github/ISSUE_TEMPLATE/config.yml")
        else:
            cfg = _load(cfg_path)
            if not isinstance(cfg, dict) or cfg.get("blank_issues_enabled") is not False:
                errors.append("config.yml 应设置 blank_issues_enabled: false")

    if not (ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").is_file():
        errors.append("缺少 .github/PULL_REQUEST_TEMPLATE.md")
    if not (ROOT / "CONTRIBUTING.md").is_file():
        errors.append("缺少 CONTRIBUTING.md")

    return errors


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    errors = check_templates()
    if errors:
        print("✗ 贡献模板校验失败：", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print("✓ 贡献模板校验通过：Issue 表单 / config.yml / PR 模板 / CONTRIBUTING.md 均合法")
    return 0


if __name__ == "__main__":
    sys.exit(main())

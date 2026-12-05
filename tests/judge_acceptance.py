#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
只读独立裁判验收脚本 (Read-Only Acceptance Judge)
由 Gemini 编写并锁定，用于校验 Codex Quota Pilot 的全部契约断言。
严禁在被测实现中修改本文件；所有写入测试均在临时隔离沙盒目录中执行，绝不触碰用户真实的 ~/.codex。
"""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def assert_true(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(f"[JUDGE FAILED] {msg}")


def run_cli(args, env_overrides=None, timeout=30):
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if env_overrides:
        env.update(env_overrides)
    proc = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "cli.py")] + list(args),
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
    )
    return proc


def build_fake_jwt(payload_dict: dict) -> str:
    import base64

    header = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "typ": "JWT"}).encode()).decode().rstrip("=")
    body = base64.urlsafe_b64encode(json.dumps(payload_dict).encode()).decode().rstrip("=")
    return f"{header}.{body}.sig_placeholder"


def create_mock_codex_home(base_dir: Path):
    codex_home = base_dir / "mock_codex_home"
    codex_home.mkdir(parents=True, exist_ok=True)

    # 写入哨兵 config.toml，校验任何切号动作绝不篡改 config.toml
    config_content = 'model = "gpt-6-astra"\nmodel_reasoning_effort = "ultra"\n'
    config_path = codex_home / "config.toml"
    config_path.write_text(config_content, encoding="utf-8")

    # 构造初始活跃账号 A (Pro)
    auth_a = {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": build_fake_jwt({"email": "alpha_pro@example.com", "chatgpt_plan_type": "pro"}),
            "access_token": "tok_access_alpha_refreshed_v2",
            "refresh_token": "tok_refresh_alpha_v2",
            "oauth_provenance": {"issuer": "https://auth.openai.com", "client_id": "app_test"},
            "login_owner_id": "user-alpha-001",
            "account_id": "acc-alpha-pro-111",
        },
        "last_refresh": "2026-12-04T12:00:00Z",
    }
    (codex_home / "auth.json").write_text(json.dumps(auth_a, indent=2), encoding="utf-8")

    # 构造模拟 state_5.sqlite
    db_path = codex_home / "state_5.sqlite"
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    cur.execute(
        "CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT, metadata TEXT, position INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER)"
    )
    cur.execute(
        "CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT, source TEXT, title TEXT, tokens_used INTEGER, model TEXT, reasoning_effort TEXT, updated_at INTEGER)"
    )
    now_ts = int(time.time())
    cur.execute("INSERT INTO projects VALUES ('p1', 'demo-workspace', '{}', 0, 1000, 2000)")
    cur.execute(
        "INSERT INTO threads VALUES ('t1', 'D:\\workspace\\demo', 'vscode', '开发任务A', 128500, 'gpt-6.2-astra', 'ultra', ?)",
        (now_ts - 120,),
    )
    cur.execute(
        "INSERT INTO threads VALUES ('t2', 'D:\\workspace\\demo', '{\"subagent\":{}}', '子任务', 4000, 'gpt-6.2-astra', 'ultra', ?)",
        (now_ts - 60,),
    )
    conn.commit()
    conn.close()
    return codex_home, config_content


def test_required_structure():
    required_files = [
        PROJECT_ROOT / "cli.py",
        PROJECT_ROOT / "README.md",
        PROJECT_ROOT / "pilot_core" / "__init__.py",
        PROJECT_ROOT / "pilot_core" / "paths.py",
        PROJECT_ROOT / "pilot_core" / "models.py",
        PROJECT_ROOT / "pilot_core" / "appserver_client.py",
        PROJECT_ROOT / "pilot_core" / "accounts_vault.py",
        PROJECT_ROOT / "pilot_core" / "telemetry.py",
        PROJECT_ROOT / "pilot_core" / "win_dock.py",
        PROJECT_ROOT / "pilot_core" / "ui_widget.py",
        PROJECT_ROOT / "pilot_core" / "installer.py",
    ]
    for f in required_files:
        assert_true(f.exists(), f"缺少必需工程文件: {f}")


def test_models_normalization():
    sys.path.insert(0, str(PROJECT_ROOT))
    from pilot_core import models  # noqa: E402

    now_ts = int(time.time())
    # Case 1: Pro 账号 (primary=10080 分钟即 7d 周窗口, secondary=None, 带 1 张免费重置券)
    raw_pro = {
        "ordinaryUsageAllowed": True,
        "rateLimits": {
            "limitId": "codex",
            "primary": {"usedPercent": 4, "windowDurationMins": 10080, "resetsAt": now_ts + 86400 * 5},
            "secondary": None,
            "planType": "pro",
        },
        "rateLimitResetCredits": {"availableCount": 1},
        "accountId": "acc-pro-1",
    }
    # 支持灵活的函数命名：优先查找 normalize_rate_limits / parse_rate_limits
    fn = getattr(models, "normalize_rate_limits", None) or getattr(models, "parse_rate_limits", None)
    assert_true(callable(fn), "pilot_core.models 需提供 normalize_rate_limits 或 parse_rate_limits 函数")

    snap_pro = fn(raw_pro)
    d_pro = snap_pro.to_dict() if hasattr(snap_pro, "to_dict") else dict(snap_pro)
    assert_true(d_pro.get("window_5h") is None, f"Pro 账号 10080 分钟窗口不应被误标为 5h: {d_pro}")
    w7_pro = d_pro.get("window_7d")
    assert_true(w7_pro is not None and w7_pro.get("remaining_percent") == 96, f"Pro 账号 7d 剩余百分比应为 96: {d_pro}")
    assert_true(d_pro.get("reset_credits_available") == 1, f"应正确解析免费重置券数量 1: {d_pro}")

    # Case 2: Plus 账号 (primary=300 分钟即 5h 窗口, secondary=10080 分钟即 7d 窗口)
    raw_plus = {
        "ordinaryUsageAllowed": True,
        "rateLimits": {
            "limitId": "codex",
            "primary": {"usedPercent": 35, "windowDurationMins": 300, "resetsAt": now_ts + 7200},
            "secondary": {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": now_ts + 200000},
            "planType": "plus",
        },
        "rateLimitResetCredits": {"availableCount": 0},
        "accountId": "acc-plus-2",
    }
    snap_plus = fn(raw_plus)
    d_plus = snap_plus.to_dict() if hasattr(snap_plus, "to_dict") else dict(snap_plus)
    assert_true(
        d_plus.get("window_5h") is not None and d_plus["window_5h"].get("remaining_percent") == 65,
        f"Plus 账号 5h 剩余百分比应为 65: {d_plus}",
    )
    assert_true(
        d_plus.get("window_7d") is not None and d_plus["window_7d"].get("remaining_percent") == 80,
        f"Plus 账号 7d 剩余百分比应为 80: {d_plus}",
    )


def test_isolated_vault_and_atomic_switch():
    tmp_root = Path(tempfile.mkdtemp(prefix="codex_pilot_judge_"))
    try:
        codex_home, orig_config = create_mock_codex_home(tmp_root)
        state_dir = tmp_root / "pilot_state"
        env_iso = {
            "CODEX_PILOT_STATE_DIR": str(state_dir),
            "CODEX_PILOT_CODEX_HOME": str(codex_home),
            "QT_QPA_PLATFORM": "offscreen",
        }

        # 1. status 自动纳管当前账号 A
        r_status = run_cli(["status", "--json"], env_overrides=env_iso)
        assert_true(r_status.returncode == 0, f"cli.py status --json 失败: {r_status.stderr}")
        st_data = json.loads(r_status.stdout)
        assert_true("tok_access_alpha" not in r_status.stdout, "status 输出严禁泄露明文 access_token")
        assert_true(int(st_data.get("accounts_count", 0)) >= 1, f"应自动纳管当前活跃账号: {st_data}")

        # 2. 导入第二个账号 B (Plus)
        auth_b = {
            "auth_mode": "chatgpt",
            "OPENAI_API_KEY": None,
            "tokens": {
                "id_token": build_fake_jwt({"email": "beta_plus@example.com", "chatgpt_plan_type": "plus"}),
                "access_token": "tok_access_beta_v1",
                "refresh_token": "tok_refresh_beta_v1",
                "oauth_provenance": {"issuer": "https://auth.openai.com", "client_id": "app_test"},
                "login_owner_id": "user-beta-002",
                "account_id": "acc-beta-plus-222",
            },
            "last_refresh": "2026-12-04T11:00:00Z",
        }
        import_file = tmp_root / "beta_auth.json"
        import_file.write_text(json.dumps(auth_b, indent=2), encoding="utf-8")

        r_imp = run_cli(["import", str(import_file), "--label", "备用Plus号"], env_overrides=env_iso)
        assert_true(r_imp.returncode == 0, f"cli.py import 失败: {r_imp.stderr}")

        # 模拟账号 A 在使用过程中 refresh_token 被官方刷新为 v3
        active_auth_path = codex_home / "auth.json"
        mutated_a = json.loads(active_auth_path.read_text(encoding="utf-8"))
        mutated_a["tokens"]["refresh_token"] = "tok_refresh_alpha_ROTATED_V3"
        active_auth_path.write_text(json.dumps(mutated_a, indent=2), encoding="utf-8")

        # 3. 切换到账号 B
        r_sw_b = run_cli(["switch", "acc-beta-plus-222", "--json"], env_overrides=env_iso)
        assert_true(r_sw_b.returncode == 0, f"切换到账号 B 失败: {r_sw_b.stderr} / {r_sw_b.stdout}")

        now_active = json.loads(active_auth_path.read_text(encoding="utf-8"))
        assert_true(
            now_active["tokens"]["account_id"] == "acc-beta-plus-222",
            "切号后 auth.json 的 account_id 应变为 acc-beta-plus-222",
        )

        # 4. 切回账号 A，验证 ROTATED_V3 refresh_token 没有丢失！
        r_sw_a = run_cli(["switch", "acc-alpha-pro-111", "--json"], env_overrides=env_iso)
        assert_true(r_sw_a.returncode == 0, f"切回账号 A 失败: {r_sw_a.stderr}")
        back_active = json.loads(active_auth_path.read_text(encoding="utf-8"))
        assert_true(
            back_active["tokens"]["refresh_token"] == "tok_refresh_alpha_ROTATED_V3",
            "切号前必须自动回存当前活跃账号的最新轮换 refresh_token，严禁被旧快照覆盖丢失！",
        )

        # 5. 核心红线校验：config.toml 字节级零改动
        after_config = (codex_home / "config.toml").read_text(encoding="utf-8")
        assert_true(after_config == orig_config, "红线违规：切号过程严禁修改 config.toml！")

        # 6. 离屏 UI 高清预览图导出校验
        preview_png = tmp_root / "offscreen_preview.png"
        r_ui = run_cli(["live", "--offscreen-preview", str(preview_png)], env_overrides=env_iso, timeout=40)
        assert_true(r_ui.returncode == 0, f"离屏 UI 渲染失败: {r_ui.stderr} / {r_ui.stdout}")
        assert_true(preview_png.exists() and preview_png.stat().st_size > 15000, "导出的 UI 预览 PNG 不存在或体积过小")

    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def test_real_readonly_quota_probe():
    """在不修改真实 ~/.codex 的前提下，测试使用隔离 state_dir 读取本机当前真实额度"""
    tmp_state = Path(tempfile.mkdtemp(prefix="codex_pilot_realprobe_"))
    try:
        real_config_path = Path.home() / ".codex" / "config.toml"
        before_cfg = real_config_path.read_bytes() if real_config_path.exists() else None

        r_q = run_cli(["quota", "--json"], env_overrides={"CODEX_PILOT_STATE_DIR": str(tmp_state)}, timeout=35)
        assert_true(r_q.returncode == 0, f"真实 app-server 额度只读探测失败: {r_q.stderr}")
        q_data = json.loads(r_q.stdout)
        assert_true(isinstance(q_data, dict), "quota --json 必须输出 JSON 对象")

        if before_cfg is not None:
            assert_true(real_config_path.read_bytes() == before_cfg, "探测过程不得修改真实 ~/.codex/config.toml")
    finally:
        shutil.rmtree(tmp_state, ignore_errors=True)


def main():
    test_required_structure()
    test_models_normalization()
    test_isolated_vault_and_atomic_switch()
    test_real_readonly_quota_probe()
    print("ALL_ACCEPTANCE_CHECKS_PASSED")


if __name__ == "__main__":
    main()

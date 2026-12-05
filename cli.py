"""Command line entry point for Codex Quota Pilot."""

import argparse
import json
import os
import shutil
import sys
import tempfile
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from pilot_core import __version__, accounts_vault as vault, installer, paths, telemetry
from pilot_core.appserver_client import refresh_quotas


def parser():
    cli = argparse.ArgumentParser(description="Codex 多账号与额度驾驶舱")
    cli.add_argument("--version", action="version", version=__version__)
    commands = cli.add_subparsers(dest="command", required=True)

    def command(name, help_text):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--json", action="store_true", help="输出结构化 JSON")
        return sub

    command("status", "查看插件与当前账号状态")
    command("accounts", "列出已保存账号")
    command("quota", "查询实时额度").add_argument("--all", action="store_true")
    sub = command("import", "导入官方 auth.json 快照")
    sub.add_argument("path", type=Path)
    sub.add_argument("--label")
    sub = command("switch", "切换至指定账号，best 表示按健康度选择")
    sub.add_argument("target")
    sub.add_argument("--restart-app", action="store_true")
    sub = command("label", "修改账号备注")
    sub.add_argument("target")
    sub.add_argument("new_label")
    command("remove", "移除已保存的备用账号").add_argument("target")
    command("login", "在隔离目录中使用官方登录").add_argument("--label")
    sub = command("live", "运行额度顶栏或导出预览")
    sub.add_argument("--floating", action="store_true")
    sub.add_argument("--offscreen-preview", type=Path, metavar="PNG")
    sub = command("install", "部署到当前用户的安装目录")
    sub.add_argument("--autostart", action="store_true")
    sub.add_argument("--target", type=Path)
    sub = command("uninstall", "退出顶栏并移除安装文件")
    sub.add_argument("--purge-accounts", action="store_true")
    sub.add_argument("--target", type=Path)
    return cli


def _preview(destination):
    if destination.suffix.lower() != ".png":
        raise ValueError("预览文件需使用 .png 扩展名")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from pilot_core.ui_widget import render_preview

    home, state = paths.codex_home(), paths.state_dir()
    stats = telemetry.read_telemetry()
    with tempfile.TemporaryDirectory(prefix="codex_pilot_preview_") as temp:
        copy_home = Path(temp) / "home"
        copy_state = Path(temp) / "state"
        copy_home.mkdir()
        # Freeze the saved profiles and active credential together for rendering.
        # Do not initialize a missing source vault merely to take a preview.
        has_vault = (state / "vault.json").is_file()
        with vault.locked_account_keys() if has_vault else nullcontext(()) as keys:
            if (home / "auth.json").is_file():
                shutil.copyfile(home / "auth.json", copy_home / "auth.json")
            if has_vault:
                (copy_state / "profiles").mkdir(parents=True)
                shutil.copyfile(state / "vault.json", copy_state / "vault.json")
                for key in keys:
                    shutil.copyfile(state / "profiles" / (key + ".json"), copy_state / "profiles" / (key + ".json"))
        with paths.temporary_paths(CODEX_PILOT_STATE_DIR=copy_state, CODEX_PILOT_CODEX_HOME=copy_home):
            accounts = refresh_quotas(all_accounts=True, readonly_active=True)
        for row in accounts:
            quota = row.get("last_quota_snapshot") or {}
            if row.get("is_current") and quota.get("stale"):
                recorded = telemetry.recorded_quota(home, row["account_key"])
                if recorded and recorded["fetched_at"] > (quota.get("fetched_at") or 0):
                    row["last_quota_snapshot"] = recorded
        path = render_preview(destination.resolve(), accounts, stats)
        sources = []
        for row in accounts:
            snap = row.get("last_quota_snapshot") or {}
            measured = any(snap.get(key) for key in ("window_5h", "window_7d", "window_other"))
            sources.append(dict(plan=row.get("plan_type"), source=snap.get("source") or
                                ("vault" if snap.get("stale") and measured else
                                 "unavailable" if snap.get("stale") else "app-server"),
                                fetched_at=snap.get("fetched_at"), stale=snap.get("stale", True)))
    return dict(preview=str(path), accounts_count=len(accounts), sources=sources,
                telemetry_available=stats["available"])


def dispatch(args):
    cmd = args.command
    if cmd in ("status", "accounts"):
        vault.sync_current_auth()
        rows = vault.list_accounts()
        result = dict(accounts_count=len(rows), accounts=rows)
        if cmd == "status":
            root = paths.install_root()
            result.update(version=__version__, installed=(root / "live-runtime" / "cli.py").is_file(),
                          install_root=str(root), state_dir=str(paths.state_dir()),
                          current_account=next((r for r in rows if r["is_current"]), None))
        return result
    if cmd == "quota":
        isolated_probe = ("CODEX_PILOT_STATE_DIR" in os.environ and
                          paths.codex_home() == (Path.home() / ".codex").resolve())
        rows = refresh_quotas(all_accounts=args.all, readonly_active=isolated_probe)
        return dict(accounts_count=len(rows), accounts=rows,
                    current=next((r["last_quota_snapshot"] for r in rows if r["is_current"]), None))
    if cmd == "import":
        return vault.import_auth_file(args.path, args.label)
    if cmd == "label":
        vault.sync_current_auth()
        return vault.set_account_label(args.target, args.new_label)
    if cmd == "remove":
        vault.sync_current_auth()
        return vault.remove_account(args.target)
    if cmd == "switch":
        if args.target.casefold() == "best":
            refresh_quotas(all_accounts=True)
        return vault.switch_account(args.target, restart_desktop=args.restart_app)
    if cmd == "login":
        return vault.isolated_oauth_login(label=args.label)
    if cmd == "install":
        return installer.install(autostart=args.autostart, target=args.target)
    if cmd == "uninstall":
        return installer.uninstall(purge_accounts=args.purge_accounts, target=args.target)
    if args.offscreen_preview:
        return _preview(args.offscreen_preview)
    with installer.live_instance(summon_existing=True) as signals:
        if signals is None:
            return {"summoned": True, "message": "已唤醒正在运行的额度顶栏"}
        from pilot_core.ui_widget import run_live
        return run_live(floating=args.floating, should_stop=signals, should_summon=signals.should_summon)


def _table(rows):
    # The headings and grid are aligned for Chinese full-width glyphs.
    import unicodedata
    widths = [max(sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in str(value))
                  for value in col) for col in zip(*rows)]
    for row in rows:
        cells = []
        for width, value in zip(widths, row):
            value = str(value)
            display = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in value)
            cells.append(value + " " * (width - display))
        print("  ".join(cells).rstrip())


def print_text(cmd, data):
    if "accounts" in data:
        if cmd == "status":
            print(f"Codex Quota Pilot {data['version']}  ·  {'已安装' if data['installed'] else '源码运行'}")
            print(f"安装目录  {data['install_root']}")
        if not data["accounts"]:
            print("尚无账号。可使用 login 或 import 添加。")
            return
        rows = [["序号", "账号", "套餐", "5h 余量", "7d 余量", "其他窗口", "状态"]]
        for r in data["accounts"]:
            snap = r.get("last_quota_snapshot") or {}
            def percent(w):
                return f"{w['remaining_percent']}%" if w else "—"
            flags = ["当前"] if r.get("is_current") else []
            if snap.get("ordinary_usage_allowed") is False:
                flags.append("触发限流")
            if snap.get("stale"):
                flags.append("缓存" if snap.get("fetched_at") else "额度不可用")
            rows.append([r["index"], r.get("label") or r.get("email") or r["account_key"],
                         (r.get("plan_type") or "—").upper(), percent(snap.get("window_5h")),
                         percent(snap.get("window_7d")), " · ".join(w["label"] + " " + percent(w)
                         for w in snap.get("window_other", [])) or "—", " · ".join(flags) or "—"])
        _table(rows)
    elif data.get("summoned"):
        print(data["message"])
    elif "preview" in data:
        print(f"预览已保存到 {data['preview']}")
        for snap in data["sources"]:
            date = datetime.fromtimestamp(snap["fetched_at"]).strftime("%Y-%m-%d %H:%M") if snap["fetched_at"] else "—"
            print(f"{(snap['plan'] or '—').upper()}  {snap['source']}  {date}")
    elif cmd in ("install", "uninstall"):
        print(f"{'安装' if cmd == 'install' else '卸载'}完成  {data['install_root']}")
    else:
        print(f"已完成  {data.get('label') or data.get('email') or data.get('account_key', '')}")


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        data = dispatch(args)
        if isinstance(data, int):
            return data
        if args.json:
            print(json.dumps(data, ensure_ascii=False, allow_nan=False))
        else:
            print_text(args.command, data)
        return 0
    except (OSError, ValueError, RuntimeError, LookupError, TimeoutError) as error:
        message = str(error)
        if args.json:
            print(json.dumps({"error": message}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())

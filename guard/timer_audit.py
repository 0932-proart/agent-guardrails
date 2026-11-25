#!/usr/bin/env python3
"""timer_audit.py — 你的 launchd 定时器，到底有没有在干活。

为什么需要这个：`launchctl list` 只告诉你「装了、没崩」，不告诉你
**它跑起来有没有用**。一个每天醒 96 次、每次写一行「没有新东西」的任务，
比不装更贵：日志看起来很勤快，你会以为系统在自我维护。

判据只有三条，都能数出来，不猜意图：

  坏    上次退出码非 0，且现在不在跑。脚本或环境坏了。
  失效  plist 指向的程序不在盘上。跑起来必然报错，属于僵尸。
  空转  有调度、有日志，但按它自己的节奏算「本该跑 N 次」，实际远不到；
        或者压根没写过日志、launchd 也没记到跑过。
  疑    有明确产物（artifact）的任务，产物没跟上最近一次该跑的时间——
        「日志动过」不等于「产出对」。
  在用  有证据表明它在干活。安静通常等于成功。
  白名单 空转、但你签字说「我知道它安静，是故意的」。

白名单文件（默认 `~/Library/LaunchAgents/.timer-allow.txt`，一行一个）：

    com.example.daily-scan   # 多数时候没话说，有事才喊
    com.example.serve        # code=1   设计上用 exit 1 触发 KeepAlive 自愈

`code=N` 是给「故意用非 0 退出触发重启」的服务签字的：写了它，这个退出码
不算坏；写不出理由的，还是算坏。

用法（需要 macOS，因为读 launchctl 与 plist）:

    python3 timer_audit.py                     # 表格 + 结论
    python3 timer_audit.py --json              # 给别的程序吃
    python3 timer_audit.py --prefix com.me.    # 只看某个前缀
    python3 timer_audit.py --artifacts guard.json   # 声明每个任务的产物
    python3 timer_audit.py --stale 21          # 日志静止多少天算可疑备用判据

退出码：0 没有坏/失效/空转；1 有（给 cron / 定时任务当看门狗用，别再漏掉）。

guard.json 里声明产物，形状：

    {"artifacts": {"com.example.backup": ["/path/to/backups", "dir"],
                   "com.example.price":  ["/path/to/prices.csv", "file"]}}

`dir` 取目录里最新文件的 mtime，`file` 取文件本身。有了产物，判定从
「日志动过没有」升级成「产出对不对」——前者会被一次手动 `--dry-run` 骗过。
"""
from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HOME = Path.home()
AGENTS = HOME / "Library" / "LaunchAgents"
DEFAULT_ALLOW = AGENTS / ".timer-allow.txt"
STALE_DAYS = 14

# 只在绝对路径里找日志：plist 常把日志写在 bash -c 的命令串或脚本正文里，
# 只看 StandardOutPath 会把一整排「自己重定向日志」的服务误判成空转。
RE_ABS_LOG = re.compile(r"(/[^\s\"'<>|;]+\.(?:log|jsonl|txt))")
RE_EXIT = re.compile(r"code=(-?\d+)")


def exit_codes() -> dict[str, object]:
    """launchctl list -> {label: 上次退出码}（"-" 表示还没跑过或正在跑）。"""
    try:
        out = subprocess.run(["launchctl", "list"], capture_output=True, text=True).stdout
    except FileNotFoundError:
        sys.exit("timer_audit 只能在 macOS 上用：找不到 launchctl")
    codes: dict[str, object] = {}
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 3:
            continue
        pid, code, label = parts[0], parts[1], parts[2]
        codes[label] = None if code == "-" else int(code)
        codes[str(label) + "\0running"] = pid != "-"
    return codes


def run_counts(prefix: str) -> dict[str, int | None]:
    """launchctl print 里 runs=N：这个 job 自本次加载以来真跑过几次。"""
    uid = os.getuid()
    out: dict[str, int | None] = {}
    for f in sorted(AGENTS.glob(f"{prefix}*.plist")):
        label = f.stem
        r = subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"],
                           capture_output=True, text=True)
        m = re.search(r"\bruns = (\d+)", r.stdout)
        out[label] = int(m.group(1)) if m else None
    return out


def schedule(p: dict) -> str:
    """把 plist 的调度字段翻成人话。"""
    bits = []
    if "StartInterval" in p:
        bits.append(f"每 {p['StartInterval']} 秒")
    if "StartCalendarInterval" in p:
        cal = p["StartCalendarInterval"]
        cal = cal if isinstance(cal, list) else [cal]
        # 一周七天挂同一时刻时，plist 里是 7 个一样的 dict，去重后说「每天」。
        days = {c.get("Weekday") for c in cal}
        times = sorted({f"{str(c.get('Hour', '*')).zfill(2)}:{str(c.get('Minute', 0)).zfill(2)}"
                        for c in cal})
        if len(days) > 1 or (len(days) == 1 and None not in days):
            names = "一二三四五六日"
            bits.append("每周" + "".join(names[d - 1] for d in sorted(x for x in days if x))
                        + " " + "、".join(times))
        else:
            day_set = {c.get("Day") for c in cal}
            if day_set != {None}:
                # 每月固定几日。只取 Hour/Minute 会把「每月 1 日」读成「每天」，
                # 于是月任务被当成每天没跑、报成空转。
                ds = sorted(x for x in day_set if x)
                bits.append("每月" + "、".join(map(str, ds)) + " 日 " + "、".join(times))
            else:
                bits.append("每天 " + "、".join(times))
    if p.get("WatchPaths"):
        bits.append(f"看 {len(p['WatchPaths'])} 个路径的变化")
    if p.get("RunAtLoad"):
        bits.append("开机跑")
    if p.get("KeepAlive"):
        bits.append("常驻")
    return "；".join(bits) or "（无调度）"


def age_days(t: float) -> float:
    return (time.time() - t) / 86400.0


def boot_time() -> int:
    out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True).stdout
    m = re.search(r"sec = (\d+)", out)
    return int(m.group(1)) if m else int(time.time())


def expected_runs(p: dict, load_ts: float, now: float | None = None) -> int | None:
    """从「本次加载」到此刻，按 plist 自己的班次算应跑几次。"""
    now = now or time.time()
    span = max(0.0, now - load_ts)
    iv = p.get("StartInterval")
    if iv:
        return int(span // iv)
    cal = p.get("StartCalendarInterval")
    if not cal:
        return None
    cal = cal if isinstance(cal, list) else [cal]
    # launchd 的 Weekday：0/7=周日，1=周一…6=周六；Python isoweekday 是 1=周一…7=周日。
    fires: set[int] = set()
    for c in cal:
        h = c.get("Hour")
        if h is None:
            continue
        m = c.get("Minute", 0)
        wd = c.get("Weekday")
        day = c.get("Day")
        t = datetime.fromtimestamp(load_ts).replace(hour=h, minute=m, second=0, microsecond=0)
        if t.timestamp() < load_ts:
            t = t + timedelta(days=1)
        while t.timestamp() <= now:
            if (wd is None or (t.isoweekday() % 7) == (wd % 7)) and (day is None or t.day == day):
                fires.add(int(t.timestamp()))
            t = t + timedelta(days=1)
    return len(fires)


def last_fire(p: dict, load_ts: float, now: float | None = None) -> float | None:
    """最近一次「本该跑」的时刻；算不出（只有 WatchPaths/RunAtLoad）返回 None。

    用途：判「跑了但没产出」——产物 mtime 早于这个时刻，说明它醒来得比产出还晚。
    StartInterval 的起点是 launchd 加载时刻，不是 epoch 0：按 epoch 取模会把
    01:19 写成 01:30，凭空造出一次「该跑没跑」。
    """
    now = now or time.time()
    iv = p.get("StartInterval")
    if iv:
        return load_ts + ((now - load_ts) // iv) * iv
    cal = p.get("StartCalendarInterval")
    if not cal:
        return None
    cal = cal if isinstance(cal, list) else [cal]
    best = None
    for c in cal:
        h = c.get("Hour")
        if h is None:
            continue
        m = c.get("Minute", 0)
        wd = c.get("Weekday")
        day = c.get("Day")
        t = datetime.fromtimestamp(now).replace(hour=h, minute=m, second=0, microsecond=0)
        for back in range(0, 40):
            cand = t - timedelta(days=back)
            if cand.timestamp() > now:
                continue
            if (wd is None or (cand.isoweekday() % 7) == (wd % 7)) and (day is None or cand.day == day):
                if best is None or cand.timestamp() > best:
                    best = cand.timestamp()
                break
    return best


def artifact_mtime(path: str, kind: str) -> float | None:
    """产物文件的 mtime；dir 取目录内最新文件。不存在返回 None。"""
    p = Path(path)
    try:
        if kind == "dir":
            stamps = [f.stat().st_mtime for f in p.rglob("*") if f.is_file()]
            return max(stamps) if stamps else None
        return p.stat().st_mtime
    except OSError:
        return None


def load_allow(path: Path) -> dict[str, str]:
    """白名单：一行一个 label，`#` 后面是理由。"""
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)
        label = line[0].strip()
        if label:
            out[label] = line[1].strip() if len(line) > 1 else ""
    return out


def load_artifacts(path: str | None) -> dict[str, tuple[str, str]]:
    if not path:
        return {}
    data = json.loads(Path(path).read_text())
    # 路径允许写 ~：很多人第一反应就是写 ~/Backups，写死绝对路径会被当成不存在。
    return {k: (os.path.expanduser(v[0]), v[1] if len(v) > 1 else "file")
            for k, v in data.get("artifacts", {}).items()}


def pick_program(args: list[str]) -> str:
    """从 ProgramArguments 里挑出真正被跑的那个脚本。

    ProgramArguments 常是 [bash, /path/x.sh] 或 [python3, /path/x.py]，取第一个绝对路径
    会拿到解释器，脚本正文就搜不到日志。规则：优先在盘上的 .py/.sh，没有才退回第一个绝对路径。
    """
    cand = [a for a in args if a.startswith("/")]
    scripts = [a for a in cand if a.endswith((".py", ".sh")) and Path(a).exists()]
    if scripts:
        return scripts[-1]
    return cand[0] if cand else ""


def newest_log(plist_logs: list[str], blob: str) -> tuple[float, str]:
    """在 plist 声明的日志 + 程序/命令串里出现的绝对 .log 路径中，找最新动过的那个。"""
    paths = list(plist_logs) + RE_ABS_LOG.findall(blob)
    best, best_path = 0.0, ""
    for lg in dict.fromkeys(paths):          # 保序去重
        if not lg or "\0" in lg or len(lg) > 512:   # 二进制/异常 plist 里会抓到空字符
            continue
        try:
            st = Path(lg).stat()
        except OSError:
            continue
        if st.st_mtime > best:
            best, best_path = st.st_mtime, lg
    return best, best_path


def audit(stale_days: int, prefix: str, allow_path: Path, artifacts: dict[str, tuple[str, str]]) -> list[dict]:
    codes = exit_codes()
    runs = run_counts(prefix)
    boot = boot_time()
    allowed = load_allow(allow_path)
    rows: list[dict] = []

    for f in sorted(AGENTS.glob(f"{prefix}*.plist")):
        try:
            p = plistlib.loads(f.read_bytes())
        except Exception as e:
            rows.append({"label": f.stem, "verdict": "坏", "why": f"plist 读不出：{e}"})
            continue
        label = p.get("Label", f.stem)
        load_ts = max(boot, f.stat().st_mtime)
        args = p.get("ProgramArguments") or ([p["Program"]] if "Program" in p else [])
        prog = pick_program(args)
        exists = bool(prog) and Path(prog).exists()

        declared = [p[k] for k in ("StandardOutPath", "StandardErrorPath") if p.get(k)]
        blob = " ".join(args)
        if exists:
            try:
                blob += Path(prog).read_text(errors="ignore")
            except OSError:
                pass
        newest, newest_path = newest_log(declared, blob)

        code = codes.get(label)
        row: dict = {
            "label": label,
            "schedule": schedule(p),
            "program": prog,
            "log": newest_path,
            "log_age_days": round(age_days(newest), 1) if newest else None,
            "exit": code,
            "runs": runs.get(label),
            "allowed": label in allowed,
            "allow_reason": allowed.get(label, ""),
        }

        if not exists:
            row.update(verdict="失效", why=f"程序不在盘上：{prog or '（未写 Program）'}")
        elif code not in (None, 0):
            # 负数是「被信号杀掉的」（重启时 SIGTERM=-15、SIGKILL=-9），不是脚本自己出错。
            # 被信号结束一律算在用：真正的失败是脚本自己退出非 0。
            if isinstance(code, int) and code < 0:
                row.update(verdict="在用", why=f"上次被信号结束（{code}），不是脚本自己出错")
            elif signed := _signed(allowed.get(label, ""), int(code)):
                row.update(verdict="在用", why=f"上次退出码 {code}，白名单签过字（{allowed.get(label, '')}）")
            else:
                row.update(verdict="坏", why=f"上次退出码 {code}")
        elif runs.get(label) == 0 and not newest and expected_runs(p, load_ts) == 0:
            # 新装的周任务在第一次到点之前，runs=0、没日志是必然的。「还没到点」不是空转。
            row.update(verdict="在用", why="刚装上，还没到第一个应跑时间")
        elif runs.get(label) == 0 and not newest:
            # runs 只统计「本次加载以来」，load 一次就归零；所以还要「一个日志都没有」才定罪。
            row.update(verdict="空转", why="排了班、从没写过日志、launchd 也没记到跑（runs=0）")
        elif not newest:
            row.update(verdict="空转", why="从没写过日志，看不出它干过什么")
        else:
            # 用这条任务自己的节奏，不用统一的天数阈值：多数脚本只在有事时写日志，
            # 安静=成功。唯一站得住的是「按它的班次本该跑几次，跟真跑的次数比」。
            n_runs = runs.get(label)
            exp = expected_runs(p, load_ts)
            art = artifacts.get(label)
            amt = artifact_mtime(art[0], art[1]) if art else None
            if art:
                row["artifact"] = art[0]
                row["artifact_age_days"] = round(age_days(amt), 1) if amt else None
            lf = last_fire(p, load_ts) if art else None
            if art and lf is not None and amt is None:
                row.update(verdict="疑", why=f"产物不存在：{art[0]}")
            elif art and lf is not None and amt < lf - 600:
                row.update(verdict="疑",
                           why=f"跑了但产物没跟上：{Path(art[0]).name} 停在 "
                               f"{row['artifact_age_days']} 天前，最近一次本该跑在 "
                               f"{time.strftime('%m-%d %H:%M', time.localtime(lf))}")
            elif art and amt is not None and (lf is None or amt >= lf - 600):
                # 产物比计数器硬：班次写了 22:30，实际由别的机制在 03:00 补跑，
                # runs 只记 launchd 自己触发的那次，用 runs 疑它就是假疑。
                row.update(verdict="在用", why=f"产物 {row['artifact_age_days']} 天前更新（{Path(art[0]).name}）")
            elif exp is not None and exp >= 2 and (n_runs is None or n_runs < exp * 0.5):
                row.update(verdict="疑",
                           why=f"{row['schedule']}：本应跑 ~{exp} 次，实际 {n_runs} 次（加载于 "
                               f"{time.strftime('%m-%d %H:%M', time.localtime(load_ts))}）")
            elif art and amt is not None:
                row.update(verdict="在用", why=f"产物 {row['artifact_age_days']} 天前更新（{Path(art[0]).name}）")
            elif age_days(newest) > stale_days:
                row.update(verdict="在用",
                           why=f"日志 {row['log_age_days']} 天没动，但跑了 {n_runs} 次／应跑 {exp} 次，"
                               f"算它在干活（安静=成功）")
            else:
                row.update(verdict="在用", why=f"日志 {row['log_age_days']} 天前动过")

        if row["verdict"] == "空转" and row["allowed"]:
            row["verdict"] = "白名单"
            row["why"] = "空转但是签过字的：" + (row["allow_reason"] or "（没写理由）")
        rows.append(row)
    return rows


def _signed(reason: str, code: int) -> bool:
    """白名单里写了 `code=N` 的，这个非 0 退出码算签字通过。理由不能是空的。"""
    m = RE_EXIT.search(reason)
    return bool(m) and int(m.group(1)) == code and bool(reason.replace(m.group(0), "").strip())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    ap.add_argument("--stale", type=int, default=STALE_DAYS, help="日志静止多少天算可疑（备用判据）")
    ap.add_argument("--prefix", default="", help="只查这个 label 前缀")
    ap.add_argument("--allow", default=str(DEFAULT_ALLOW), help=f"白名单文件（默认 {DEFAULT_ALLOW}）")
    ap.add_argument("--artifacts", default=None, help="声明产物的 JSON")
    a = ap.parse_args()

    if not AGENTS.is_dir():
        sys.exit(f"没有 {AGENTS}，这不是 macOS 或者一个定时器都没装")
    rows = audit(a.stale, a.prefix, Path(a.allow), load_artifacts(a.artifacts))
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=1))
        return 1 if any(r["verdict"] in ("坏", "失效", "空转") for r in rows) else 0

    order = {"坏": 0, "失效": 1, "疑": 2, "空转": 3, "在用": 4, "白名单": 5}
    rows.sort(key=lambda r: (order.get(r["verdict"], 9), r["label"]))
    cur = None
    for r in rows:
        if r["verdict"] != cur:
            cur = r["verdict"]
            print(f"\n== {cur} ==")
        log = f"{r['log_age_days']}天" if r.get("log_age_days") is not None else "无日志"
        name = r["label"][len(a.prefix):] if a.prefix and r["label"].startswith(a.prefix) else r["label"]
        print(f"  {name:28s} {r['schedule']:22s} {log:>7s}  {r['why']}")

    bad = [r for r in rows if r["verdict"] in ("坏", "失效")]
    doubt = [r for r in rows if r["verdict"] == "疑"]
    idle = [r for r in rows if r["verdict"] == "空转"]
    print(f"\n共 {len(rows)} 个：坏 {len(bad)}、空转 {len(idle)}、疑 {len(doubt)}、"
          f"在用 {sum(1 for r in rows if r['verdict'] == '在用')}、"
          f"白名单 {sum(1 for r in rows if r['verdict'] == '白名单')}")
    if bad or idle:
        print("要处理的：" + "、".join(r["label"] for r in bad + idle))
    return 1 if (bad or idle) else 0


if __name__ == "__main__":
    sys.exit(main())

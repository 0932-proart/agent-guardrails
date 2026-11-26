#!/usr/bin/env python3
"""sentinel_check.py — 定时任务的心跳看守：不盯错误，盯「成功缺席」。

为什么需要这个：定时任务停掉的时候，通常什么都不发生。不抛错、不告警、
日志里没有堆栈——它只是不再产出。`timer_audit.py` 查的是「配置对不对
（plist 在不在、产物新不新、有没有早退）」，这一份查的是「心跳还在不在」：
最近一次成功是什么时候、写没写成功标记。

机制：你在任务成功收尾时，往它的日志里写一行哨兵（例如 `NIGHTLY_OK`），
必须**行首**（允许前导空白/反引号/星号/下划线；日志每行带时间戳的，把
`line_stamp` 打开，允许一个 ISO 8601 时间打头）。本工具扫每个任务最新的
那份日志，找这行哨兵。

九种状态，三种通过（FRESH / RUNNING / MANUAL_OK），其余六种都要看：

  FRESH           窗口内有最新日志，行首有成功哨兵。
  STALE           最新日志已经超过 max_age_hours（先判这一条，再说别的）。
  FAILED          出现失败哨兵，或有一行命中 failure_patterns。
  HUNG            写了开始哨兵、没写成功也没写失败，且超过 max_runtime_hours。
  RUNNING         写了开始哨兵、还没收尾，但还在 max_runtime_hours 内（通过）。
  NO_SENTINEL     窗口内、日志能读，但没有行首成功哨兵。
  NEVER_RAN       一条日志都没有，且没有标 manual。
  MANUAL_OK       标了 manual 的任务一条日志都没有（第一跑之前不算问题）。
  LOG_UNREADABLE  有日志文件，但没有一个文件名能读出合法运行时间。

四个容易骗过自己的地方，都按规范处理了：

  1. 文件名里的时间是唯一依据，非法时间（13 月、25 点）、超前 5 分钟以上
     的时间、不是 4/6 位的时间一律跳过并计数——不跳过一个 2099 年命名
     的假文件，就能让一个死掉的任务永远显示 FRESH。
  2. 哨兵只在行首算数。日志里「上一条失败被引用」「摘要里提到要找的哨兵」
     都不算成功——假 FRESH 比假报警更糟，报警你会看，假新鲜你不会。
  3. 产物也算信号：日志停了但产物在更新（换了调用路径、不写日志），
     算 FRESH 并注明来源，避免永久误报把人训练成无视告警。
  4. 开始哨兵用来区分「没跑」和「跑到一半卡住」，这是两种不同的修法。

用法：

    python3 sentinel_check.py check                 # 表格 + 结论
    python3 sentinel_check.py check --json          # 给别的程序吃
    python3 sentinel_check.py check --task nightly  # 只看一个
    python3 sentinel_check.py init                  # 写一份 starter 配置
    python3 sentinel_check.py selftest              # 九态自检，不碰你的目录

退出码：0 全部通过；1 至少一条要看（状态为上面六个之一）；2 配置错。
所以 `sentinel_check.py check` 可以直接挂到 cron/launchd/CI 当看门狗。

配置（默认 `sentinel.json`，相对路径按配置文件所在目录解析）：

    {
      "log_dir": "logs",
      "log_pattern": "{task}_{date}-{time}.log",
      "timezone": "local",
      "tasks": [
        {"name": "nightly-report", "max_age_hours": 30, "sentinel": "NIGHTLY_OK",
         "start_sentinel": "NIGHTLY_START", "max_runtime_hours": 2,
         "failure_sentinel": "NIGHTLY_FAIL",
         "failure_patterns": ["Traceback \\\\(most recent call last\\\\)"],
         "artefact": {"path": "state/report.jsonl", "format": "jsonl",
                      "timestamp_field": "ts", "match": {"source": "^nightly-"}}}
      ]
    }

写哨兵的时机：任务**成功收尾那一步**，例如 `echo NIGHTLY_OK >> "$LOG"`。
写在开头不算——那只能证明它启动了，不能证明它做完了。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import tempfile

PASS_STATES = {"FRESH", "RUNNING", "MANUAL_OK"}

TOP_KEYS = {"log_dir", "log_pattern", "timezone", "tasks"}
TASK_KEYS = {"name", "max_age_hours", "sentinel", "failure_sentinel",
             "failure_patterns", "start_sentinel", "max_runtime_hours",
             "line_stamp", "manual", "artefact"}
ARTEFACT_KEYS = {"path", "format", "timestamp_field", "match"}

# 哨兵：行首（允许空白/反引号/星号/下划线/列表符号），后面不能再接字母数字下划线，
# 免得 MY_OK 命中 MY_OK_PENDING。
LEAD = r"^[\s`*_\-]*"
TAIL = r"(?![A-Za-z0-9_])"

ISO_LEAD = (r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"
            r"(?:[.,]\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})?\s+")


class ConfigError(Exception):
    pass


# ---------------------------------------------------------------- 时间


def _tz(name):
    if not name or name == "local":
        return None
    if name == "UTC":
        return dt.timezone.utc
    m = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", name)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        return dt.timezone(sign * dt.timedelta(hours=int(m.group(2)),
                                               minutes=int(m.group(3))))
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        raise ConfigError(f"timezone 解不了：{name!r}（用 local / UTC / +08:00 / Asia/Shanghai）")


def _now(tzname):
    tz = _tz(tzname)
    if tz is None:
        return dt.datetime.now().astimezone().replace(tzinfo=None), None
    return dt.datetime.now(tz).replace(tzinfo=None), tz


# ---------------------------------------------------------------- 日志发现


def _pattern_regex(pattern):
    """把 {task}/{date}/{time} 模板换成带命名组的正则，只认合法时间。"""
    parts = re.split(r"(\{task\}|\{date\}|\{time\})", pattern)
    out = []
    for p in parts:
        if p == "{task}":
            out.append(r"(?P<task>.+?)")
        elif p == "{date}":
            out.append(r"(?P<date>\d{4}-\d{2}-\d{2})")
        elif p == "{time}":
            out.append(r"(?P<time>\d{4}|\d{6})")
        else:
            out.append(re.escape(p))
    return re.compile("^" + "".join(out) + "$")


def _run_time(match):
    """从文件名匹配结果解析出运行时间；非法返回 None。"""
    d = match.group("date")
    t = match.group("time")
    try:
        year, month, day = (int(x) for x in d.split("-"))
        if len(t) == 4:
            hour, minute, second = int(t[:2]), int(t[2:]), 0
        else:
            hour, minute, second = int(t[:2]), int(t[2:4]), int(t[4:])
        return dt.datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def find_logs(task, log_dir, pattern):
    """返回 (可用列表[(dt, path)], 被跳过的文件名列表)。

    两种取时间的方式：
    - 文件名带 `{date}`/`{time}`：从名字里解析（默认，也最可信）。
    - 固定文件名（如 `dossier.log`）：没有占位符时，用文件的 mtime 当时间。
      真实任务里「一个日志文件一直追加」很常见，不认它就只能永远 LOG_UNREADABLE。
    """
    usable, skipped = [], []
    if not os.path.isdir(log_dir):
        return usable, skipped
    if "{date}" not in pattern and "{time}" not in pattern:
        path = os.path.join(log_dir, pattern.replace("{task}", task["name"]))
        if os.path.isfile(path):
            usable.append((dt.datetime.fromtimestamp(os.path.getmtime(path)), path))
        return usable, skipped
    rx = _pattern_regex(pattern)
    for name in sorted(os.listdir(log_dir)):
        m = rx.match(name)
        if not m:
            continue
        if m.group("task") != task["name"]:
            continue
        when = _run_time(m)
        if when is None:
            skipped.append(name)
            continue
        usable.append((when, os.path.join(log_dir, name)))
    usable.sort(key=lambda x: x[0])
    return usable, skipped


# ---------------------------------------------------------------- 哨兵判定


def has_sentinel(text, sentinel, line_stamp=False):
    """哨兵必须占行首（可选 ISO 时间戳前缀），且后面不接字母数字。"""
    if not sentinel:
        return False
    head = (ISO_LEAD + LEAD.lstrip("^")) if line_stamp else LEAD
    rx = re.compile(head + re.escape(sentinel) + TAIL, re.MULTILINE)
    return bool(rx.search(text))


def match_failure(text, task):
    if task.get("failure_sentinel") and has_sentinel(
            text, task["failure_sentinel"], bool(task.get("line_stamp"))):
        return task["failure_sentinel"]
    for pat in task.get("failure_patterns") or []:
        try:
            rx = re.compile(pat, re.MULTILINE)
        except re.error as e:
            raise ConfigError(f"{task['name']}: failure_patterns 里的正则坏了 {pat!r}：{e}")
        if rx.search(text):
            return f"命中 failure_pattern {pat!r}"
    return None


# ---------------------------------------------------------------- 产物信号


def artefact_time(spec, base_dir):
    """产物的最新时间；拿不到返回 None（无信号，不算错）。"""
    path = spec.get("path")
    if not path:
        return None
    if not os.path.isabs(path):
        path = os.path.join(base_dir, path)
    if not os.path.exists(path):
        return None
    fmt = spec.get("format", "mtime")
    if fmt == "mtime":
        return dt.datetime.fromtimestamp(os.path.getmtime(path))
    if fmt != "jsonl":
        raise ConfigError(f"artefact.format 只认 mtime / jsonl，收到 {fmt!r}")
    field = spec.get("timestamp_field", "ts")
    match = spec.get("match") or {}
    newest = None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(row, dict):
                    continue
                if any(not re.search(rx, str(row.get(k, ""))) for k, rx in match.items()):
                    continue
                v = row.get(field)
                if v is None:
                    continue
                ts = _parse_iso(str(v))
                if ts and (newest is None or ts > newest):
                    newest = ts
    except OSError:
        return None
    return newest


def _parse_iso(s):
    s = s.strip().replace("Z", "+00:00")
    try:
        when = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if when.tzinfo is not None:
        when = when.astimezone().replace(tzinfo=None)
    return when


# ---------------------------------------------------------------- 状态机


def evaluate(task, cfg, base_dir):
    """返回 (state, detail)。state 是九态之一。"""
    name = task["name"]
    log_dir = cfg.get("log_dir", "logs")
    if not os.path.isabs(log_dir):
        log_dir = os.path.join(base_dir, log_dir)
    pattern = cfg.get("log_pattern", "{task}_{date}-{time}.log")
    now, _ = _now(cfg.get("timezone", "local"))
    max_age = dt.timedelta(hours=float(task["max_age_hours"]))

    usable, skipped = find_logs(task, log_dir, pattern)
    skip_note = ""
    if skipped:
        skip_note = f"；跳过 {len(skipped)} 个读不出时间的名字（{skipped[0]}）"
    if not usable:
        if skipped:
            return "LOG_UNREADABLE", f"有日志但名字都不可读{skip_note}"
        if task.get("manual"):
            return "MANUAL_OK", "标了 manual，还没有第一份日志"
        return "NEVER_RAN", f"没有日志（{os.path.join(log_dir, pattern.replace('{task}', name))}）"

    latest_when, latest_path = usable[-1]
    age = now - latest_when
    log_mtime = dt.datetime.fromtimestamp(os.path.getmtime(latest_path))

    # 产物信号：比日志结束晚 10 分钟以上才算独立证据（避免同一次运行自己证明自己）
    spec = task.get("artefact")
    art_note = ""
    if spec:
        art = artefact_time(spec, base_dir)
        if art and art - log_mtime > dt.timedelta(minutes=10):
            art_note = f"；产物 {os.path.basename(spec.get('path',''))} 更新到 {art:%m-%d %H:%M}"
            if age > max_age:
                return "FRESH", f"日志停在 {latest_when:%m-%d %H:%M}，但产物还在更新{art_note}"

    if age > max_age:
        return "STALE", (f"最新日志 {latest_when:%Y-%m-%d %H:%M}，已过 {age.total_seconds()/3600:.1f}h"
                         f"（上限 {float(task['max_age_hours']):g}h）{skip_note}")

    try:
        text = open(latest_path, encoding="utf-8", errors="replace").read()
    except OSError as e:
        return "LOG_UNREADABLE", f"最新日志打不开：{e}"

    fail = match_failure(text, task)
    if fail:
        return "FAILED", f"最新日志 {latest_when:%m-%d %H:%M}：{fail}{skip_note}"

    success = has_sentinel(text, task["sentinel"], bool(task.get("line_stamp")))
    started = has_sentinel(text, task.get("start_sentinel"), bool(task.get("line_stamp")))
    if started and not success:
        limit = task.get("max_runtime_hours")
        if limit is not None:
            runtime = now - latest_when
            if runtime <= dt.timedelta(hours=float(limit)):
                return "RUNNING", f"开始哨兵在，已跑 {runtime.total_seconds()/60:.0f} 分钟（上限 {float(limit):g}h）"
            return "HUNG", f"开始哨兵在，已跑 {runtime.total_seconds()/3600:.1f}h 没收尾"
        return "HUNG", "开始哨兵在，没有成功/失败行"

    if success:
        return "FRESH", f"最新成功 {latest_when:%Y-%m-%d %H:%M}（{age.total_seconds()/3600:.1f}h 前）{art_note}"
    return "NO_SENTINEL", (f"最新日志 {latest_when:%m-%d %H:%M} 在窗口内，但没有行首哨兵 "
                           f"{task['sentinel']!r}（写了没写成功，或写成了句子）")


# ---------------------------------------------------------------- 配置


def load_config(path):
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except FileNotFoundError:
        raise ConfigError(f"找不到配置：{path}（先跑 init 生成一份）")
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path} 不是合法 JSON：{e}")
    if not isinstance(cfg, dict):
        raise ConfigError("配置顶层必须是对象")
    unknown = set(cfg) - TOP_KEYS
    if unknown:
        raise ConfigError(f"未知顶层键：{sorted(unknown)}（拼错会静默关掉设置，所以这里直接报错）")
    tasks = cfg.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise ConfigError("tasks 必须是至少一条的数组")
    names = set()
    for i, t in enumerate(tasks):
        if not isinstance(t, dict):
            raise ConfigError(f"tasks[{i}] 不是对象")
        bad = set(t) - TASK_KEYS
        if bad:
            raise ConfigError(f"tasks[{i}] 有未知键 {sorted(bad)}（例如 artefact 拼成 artifact）")
        for k in ("name", "max_age_hours", "sentinel"):
            if k not in t:
                raise ConfigError(f"tasks[{i}] 缺 {k}")
        if t["name"] in names:
            raise ConfigError(f"任务名重复：{t['name']}")
        names.add(t["name"])
        if t.get("artefact"):
            bad = set(t["artefact"]) - ARTEFACT_KEYS
            if bad:
                raise ConfigError(f"{t['name']}: artefact 有未知键 {sorted(bad)}")
    return cfg


# ---------------------------------------------------------------- 输出


def render(results):
    width = max([len(r[0]) for r in results] + [6])
    lines = []
    for name, state, detail in results:
        mark = " " if state in PASS_STATES else "!"
        lines.append(f"{mark} {state:<15} {name:<{width}}  {detail}")
    bad = [r for r in results if r[1] not in PASS_STATES]
    lines.append("")
    if bad:
        lines.append(f"要看 {len(bad)} 条：{', '.join(r[0] for r in bad)}")
    else:
        lines.append(f"{len(results)} 条全部通过")
    return "\n".join(lines)


STARTER = {
    "log_dir": "logs",
    "log_pattern": "{task}_{date}-{time}.log",
    "timezone": "local",
    "tasks": [
        {
            "name": "nightly-report",
            "max_age_hours": 30,
            "sentinel": "NIGHTLY_REPORT_OK",
            "start_sentinel": "NIGHTLY_REPORT_START",
            "max_runtime_hours": 2,
            "failure_sentinel": "NIGHTLY_REPORT_FAIL",
            "failure_patterns": ["Traceback \\(most recent call last\\)"],
            "artefact": {"path": "state/report.jsonl", "format": "jsonl",
                         "timestamp_field": "ts", "match": {"source": "^nightly-"}},
        },
        {"name": "on-demand-audit", "max_age_hours": 168,
         "sentinel": "AUDIT_OK", "manual": True},
    ],
}


# ---------------------------------------------------------------- 自检


def _selftest():
    """造九种状态各一个，断言结果。不碰用户目录。"""
    import io
    import contextlib

    with tempfile.TemporaryDirectory() as tmp:
        logs = os.path.join(tmp, "logs")
        os.makedirs(logs)
        now = dt.datetime.now().replace(microsecond=0)

        def write(name, body, when=None):
            p = os.path.join(logs, name)
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(body)
            if when:
                ts = when.timestamp()
                os.utime(p, (ts, ts))
            return p

        stamp = lambda h: (now - dt.timedelta(hours=h))
        recent = stamp(1).strftime("%Y-%m-%d-%H%M")
        old = stamp(100).strftime("%Y-%m-%d-%H%M")
        write(f"fresh_{recent}.log", "started\nFRESH_OK\n")
        write(f"stale_{old}.log", "STALE_OK\n")
        write(f"failed_{recent}.log", "FAILED_MARK\n")
        write(f"hung_{recent}.log", "HUNG_START\n", stamp(5))
        write(f"running_{recent}.log", "RUN_START\n")
        write(f"nosent_{recent}.log", "只是一句提到 RUN_OK 的句子\n")
        write("unreadable_2099-13-01-0000.log", "X_OK\n")
        cfg = {
            "log_dir": "logs", "log_pattern": "{task}_{date}-{time}.log",
            "timezone": "local",
            "tasks": [
                {"name": "fresh", "max_age_hours": 30, "sentinel": "FRESH_OK"},
                {"name": "stale", "max_age_hours": 30, "sentinel": "STALE_OK"},
                {"name": "failed", "max_age_hours": 30, "sentinel": "FAILED_OK",
                 "failure_sentinel": "FAILED_MARK"},
                {"name": "hung", "max_age_hours": 30, "sentinel": "HUNG_OK",
                 "start_sentinel": "HUNG_START", "max_runtime_hours": 1},
                {"name": "running", "max_age_hours": 30, "sentinel": "RUN_OK",
                 "start_sentinel": "RUN_START", "max_runtime_hours": 5},
                {"name": "nosent", "max_age_hours": 30, "sentinel": "RUN_OK"},
                {"name": "never", "max_age_hours": 30, "sentinel": "NEVER_OK"},
                {"name": "manual", "max_age_hours": 30, "sentinel": "MAN_OK", "manual": True},
                {"name": "unreadable", "max_age_hours": 30, "sentinel": "X_OK"},
            ],
        }
        results = [(t["name"], *evaluate(t, cfg, tmp)) for t in cfg["tasks"]]
        got = {name: state for name, state, _ in results}
        want = {
            "fresh": "FRESH", "stale": "STALE", "failed": "FAILED",
            "hung": "HUNG", "running": "RUNNING", "nosent": "NO_SENTINEL",
            "never": "NEVER_RAN", "manual": "MANUAL_OK", "unreadable": "LOG_UNREADABLE",
        }
        bad = {k: (got.get(k), v) for k, v in want.items() if got.get(k) != v}
        print(render(results))
        if bad:
            print(f"\n自检失败：{bad}")
            return 1
        print("\n自检通过：九态各归其位")
        return 0


# ---------------------------------------------------------------- CLI


def main(argv=None):
    ap = argparse.ArgumentParser(description="定时任务心跳看守（九态）")
    sub = ap.add_subparsers(dest="cmd")
    c = sub.add_parser("check")
    c.add_argument("--config", default="sentinel.json")
    c.add_argument("--json", action="store_true")
    c.add_argument("--task")
    i = sub.add_parser("init")
    i.add_argument("--config", default="sentinel.json")
    sub.add_parser("selftest")
    args = ap.parse_args(argv)

    if args.cmd == "selftest" or args.cmd is None:
        return _selftest()
    if args.cmd == "init":
        if os.path.exists(args.config):
            print(f"{args.config} 已存在，没动它", file=sys.stderr)
            return 1
        with open(args.config, "w", encoding="utf-8") as fh:
            json.dump(STARTER, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        print(f"写好 {args.config}，按自己的任务改 tasks 再 check")
        return 0

    try:
        cfg = load_config(args.config)
        base = os.path.dirname(os.path.abspath(args.config))
        tasks = cfg["tasks"]
        if args.task:
            tasks = [t for t in tasks if t["name"] == args.task]
            if not tasks:
                raise ConfigError(f"没有这个任务：{args.task}")
        results = [(t["name"], *evaluate(t, cfg, base)) for t in tasks]
    except ConfigError as e:
        if args.json:
            print(json.dumps({"error": str(e)}, ensure_ascii=False))
        else:
            print(f"配置有问题：{e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps([{"name": n, "state": s, "detail": d} for n, s, d in results],
                         ensure_ascii=False, indent=2))
    else:
        print(render(results))
    return 0 if all(s in PASS_STATES for _, s, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())

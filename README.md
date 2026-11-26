# agent-guardrails

给 agent 时代留的几个看守脚本。两个都只回答一个问题：**它最近干成了什么**，但查的层不一样。

| 工具 | 查什么 | 什么时候用 |
|---|---|---|
| `guard/timer_audit.py` | **配置审计**：plist 指向还在不在、退出码、有没有早退、声明的产物跟没跟上 | 装机时、改完 launchd 之后 |
| `guard/sentinel_check.py` | **心跳看守**：任务自己写没写成功哨兵、最后一次成功是多久前 | 长期挂着，当看门狗 |

前者会被骗：脚本路径对、产物也对，可它某个分支悄悄不跑了。后者骗不过——任务不给哨兵，就是没成功。
反过来只有心跳也不行：任务换了调用路径、不写日志，心跳会永久假报警，得靠产物信号兜。
两个一起用，一个管「配置还对不对」，一个管「心跳还在不在」。

你的 Mac 上装了一堆定时任务：备份、巡检、抓数据、给 agent 发心跳。
`launchctl list` 会告诉你它们「装了、没崩」。它不会告诉你**它们跑起来有没有用**。

`launchctl list` 会告诉你它们「装了、没崩」。它不会告诉你**它们跑起来有没有用**。
下面先说 `timer_audit.py` 的判据，再说 `sentinel_check.py`。

## 配置审计：timer_audit.py 的判据

它是在我自己的机器上长出来的。我有 51 个 launchd 任务，某天发现其中几个每天醒几十次、
每次往日志里写一行「没有新东西」——日志看起来很勤快，让我以为系统在自我维护。
真正坏掉的那几个反而没人报：脚本路径改过、产物停在十天前、日志还在被别的进程 touch。

## 判据

不猜意图，只数四件事：

| 判定 | 依据 |
|---|---|
| **坏** | 上次退出码非 0，且现在不在跑。被信号杀掉（重启、`kickstart -k`）不算坏 |
| **失效** | plist 指向的程序不在盘上。跑起来必然报错 |
| **空转** | 有调度、有日志，但按它自己的班次算「本该跑 N 次」，实际远不到；或压根没写过日志 |
| **疑** | 你给它声明了产物，产物没跟上最近一次该跑的时间 |
| **用** | 有证据在干活。安静通常等于成功 |

两个容易搞错的地方，这里都处理了：

- **`runs` 只统计「本次加载以来」**。改一次 plist 就归零，所以不能单看 `runs=0` 定罪，
  还要「一个日志都没有」。同理，新装的周任务在第一次到点前 `runs=0` 是正常的，不算空转。
- **「日志动过」不等于「产出对」**。一次手动 `--dry-run` 就能把日志刷新，
  而真正的产物停在十天前。声明产物之后，判定看产物。

## 安装

一个文件，没有依赖，只用 Python 标准库（macOS 自带的 python3 就够）：

```bash
git clone https://github.com/0932-proart/agent-guardrails.git
cd agent-guardrails && python3 guard/timer_audit.py
```

不想 clone 也行：把 `guard/timer_audit.py` 单独拷走，`python3 timer_audit.py` 即可。它只读 plist 与日志，不写任何东西。

## 输出长什么样

```
== 坏 ==
  com.example.backup        每天 03:00                     0.2天  上次退出码 1

== 空转 ==
  com.example.sync          每 3600 秒                    无日志  从没写过日志，看不出它干过什么

== 疑 ==
  com.example.report        每天 22:30                     9.1天  跑了但产物没跟上：latest.pdf 停在 9.1 天前…

== 在用 ==
  com.example.watch         每 60 秒                      0.0天  日志 0.0 天前动过

共 4 个：坏 1、空转 1、疑 1、在用 1、白名单 0
```

退出码：0 = 没有坏/失效/空转；1 = 有。

## 用法

```bash
# 全部（只扫 ~/Library/LaunchAgents，不需要 sudo）
python3 guard/timer_audit.py

# 只看自己的
python3 guard/timer_audit.py --prefix com.yourname.

# 声明产物，开启「跑了但没产出」这一档
cp guard.example.json guard.json   # 改成你的 label 与路径
python3 guard/timer_audit.py --artifacts guard.json

# 给 cron / 另一个 agent 当看门狗
python3 guard/timer_audit.py --json
echo $?   # 0 = 没有坏/失效/空转；1 = 有
```

## 白名单：给「安静是故意」的任务签字

默认读 `~/Library/LaunchAgents/.timer-allow.txt`，一行一个 label，`#` 后面写理由：

```
com.example.daily-scan   # 多数时候没话说，有事时才喊
com.example.serve        # code=1   设计上用 exit 1 触发 KeepAlive 自愈
```

`code=N` 是给「故意用非 0 退出触发重启」的服务签字的。写了它，这个退出码不算坏；
写不出理由的，还是算坏。**白名单不是垃圾桶**：写不出理由的别留。

## 心跳看守：sentinel_check.py

`timer_audit.py` 看的是「配置对不对」。这一份看「**成功还在不在**」——定时任务停掉时通常什么都不发生，
不抛错、不告警、日志里没有堆栈，它只是不再产出。判据换成任务自己写的哨兵。

### 怎么用

任务**成功收尾那一步**往日志写一行哨兵（行首，后面别接字母数字）：

```bash
echo NIGHTLY_BACKUP_OK >> "$LOG"
```

想看「跑到一半卡住」，开头再写一行开始哨兵：

```bash
echo NIGHTLY_BACKUP_START >> "$LOG"
```

生成配置、跑：

```bash
python3 guard/sentinel_check.py init          # 写一份 sentinel.json 模板
python3 guard/sentinel_check.py check
python3 guard/sentinel_check.py check --json  # 给别的程序吃
python3 guard/sentinel_check.py check --task nightly-backup
python3 guard/sentinel_check.py selftest      # 九态自检，不碰你的目录
```

退出码：0 全过；1 至少一条要看；2 配置错（未知键直接报错，免得 `artifact` 拼错静默关掉设置）。

### 九种状态

| 状态 | 含义 | 过不过 |
|---|---|---|
| FRESH | 窗口内有最新日志，行首有成功哨兵 | 过 |
| RUNNING | 写了开始哨兵还没收尾，但在 `max_runtime_hours` 内 | 过 |
| MANUAL_OK | 标了 `manual` 的任务还没跑过第一回 | 过 |
| STALE | 最新日志超过 `max_age_hours`（先判这条） | 要看 |
| FAILED | 失败哨兵，或命中了 `failure_patterns` | 要看 |
| HUNG | 开始哨兵在，超过 `max_runtime_hours` 还没收尾 | 要看 |
| NO_SENTINEL | 窗口内、日志能读，但没有行首成功哨兵 | 要看 |
| NEVER_RAN | 一条日志都没有，也没标 `manual` | 要看 |
| LOG_UNREADABLE | 有日志文件，但名字读不出合法时间 | 要看 |

### 四个容易骗过自己的地方

1. **文件名里的时间是唯一依据**。非法时间（13 月、25 点）、超前 5 分钟、不是 4/6 位的时间全跳过并计数——
   否则一个叫 `x_2099-12-01-0000.log` 的假文件能让死掉的任务永远显示新鲜。
2. **哨兵只在行首算数**。日志里「引用了上一条失败」或「摘要里提到要找的哨兵」都不算成功。
   假新鲜比假报警更糟：报警你会看，假新鲜你不会。
3. **产物也算信号**。日志停了但产物在更新（换了调用路径、不写日志），算 FRESH 并注明来源，
   避免永久误报把人训练成无视告警。
4. **开始哨兵区分「没跑」和「跑到一半」**。两种修法完全不同。

### 输出长什么样

```
  FRESH           nightly-backup     最新成功 2026-11-27 00:52（0.0h 前）
! STALE           weekly-audit       最新日志 2026-11-22 20:52，已过 100.0h（上限 10h）
  MANUAL_OK       on-demand-cleanup  标了 manual，还没有第一份日志

要看 1 条：weekly-audit
```

### 配置长什么样

```json
{
  "log_dir": "logs",
  "log_pattern": "{task}_{date}-{time}.log",
  "timezone": "local",
  "tasks": [
    {"name": "nightly-backup", "max_age_hours": 30, "sentinel": "NIGHTLY_BACKUP_OK",
     "start_sentinel": "NIGHTLY_BACKUP_START", "max_runtime_hours": 3,
     "failure_patterns": ["Traceback \\(most recent call last\\)"],
     "artefact": {"path": "state/backups.jsonl", "format": "jsonl",
                  "timestamp_field": "ts", "match": {"job": "^nightly-backup$"}}}
  ]
}
```

`log_dir` 相对配置文件所在目录解析；`timezone` 填任务写时间用的那个钟（`local` / `UTC` / `+08:00` / `Asia/Shanghai`）。

`log_pattern` 带 `{task}`/`{date}`/`{time}` 时，时间从文件名解析（最可信）；
不带这些占位符时（比如 `"log_pattern": "dossier.log"`，一个文件一直追加），就用文件 mtime 当时间。
真实任务两种都有，别为了迁就工具去改日志命名。

## 跟已有的几个工具什么关系

心跳看守这件事别人已经做得更细，这个脚本不假装首创，只说清分工：

- [dead-mans-switch](https://github.com/jimy-r/dead-mans-switch)：同样是「盯成功缺席」，九态状态机、产物双信号、
  文件名时间校验这几条规范都照它来。差别是这个脚本单文件、无依赖、中文注释，判定细节写在 docstring 里。
- [agent-control-tower](https://socket.dev/npm/package/agent-control-tower)：死信开关 + 面板（JSONL 进 git + 静态页），
  要面板的话用它。
- [agent-chain-doctor](https://agentspace.cc/tool/agent-chain-doctor)：单 shell 脚本报「已知的静默失败模式」，偏体检。

`timer_audit.py` 属于「配置审计」，跟它们不重叠：它查 plist 与产物，不需要任务改代码。

## 它不做什么

- 不修改任何 plist、不 `launchctl load/unload`、不 kill 进程
- 不装依赖，只用 Python 标准库
- 不联网
- 要 macOS（读 `launchctl` 与 plist），Python 3.9+

## 为什么值得跑

因为它会告诉你**你最不想听的那句**：这个任务还在跑，但它已经三个月没产出任何东西了。
没人替你看着的话，你要等到真正需要那份备份的那个下午才会发现。

## 来历

写它的人在一台 Mac 上跑着几十个 launchd 任务：备份、巡检、抓数据、给 agent 发心跳。
有天把每一个都问了一遍「你上次到底干成了什么」，才发现真在干活的和假装在干活的，
从 `launchctl list` 里长得一模一样。这个脚本就是那次盘点留下来的。

## License

MIT


# agent-guardrails

给 agent 时代留的几个看守脚本。第一个是 **timer-audit**：它不问「任务还在不在跑」，只问「它最近干成了什么」。

你的 Mac 上装了一堆定时任务：备份、巡检、抓数据、给 agent 发心跳。
`launchctl list` 会告诉你它们「装了、没崩」。它不会告诉你**它们跑起来有没有用**。

这个工具只回答一个问题：**每一个定时器，最近到底干成了什么？**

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


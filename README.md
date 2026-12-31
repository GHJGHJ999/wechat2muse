# wechat-ilink-muse-bridge

[![CI](https://github.com/gfydfhcf/wechat-ilink-muse-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/gfydfhcf/wechat-ilink-muse-bridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/gfydfhcf/wechat-ilink-muse-bridge)](https://github.com/gfydfhcf/wechat-ilink-muse-bridge/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md) | [日本語](README.ja.md)

**把 Muse（Meta 的个人 AI 助理）接进微信。**

基于腾讯官方 iLink / ClawBot 协议（`ilinkai.weixin.qq.com`），扫码授权后，
你的 Muse 分身就能在微信里实时收发消息：你发微信，它秒回；它也能
主动给你推送提醒（快递、服务器告警、日程……），实现 App + 微信双通道。

核心客户端 `ilink.py` 不依赖任何框架，单独拿走就是一个极简 iLink 客户端；
仓库同时给出两种长轮询接法：独立 `daemon.py`，和生产在用的 Muse hook 方案。

<p align="center">
  <img src="docs/demo-chat-1.jpg" alt="真实使用截图：日常对话与发送视频" width="300">
  <img src="docs/demo-chat-2.jpg" alt="真实使用截图：课程推送与每日摘要" width="300">
  <br><em>真实使用截图：每日推送、日常对话、发送视频（敏感信息已打码）</em>
</p>

## 社区改编

- [wechat-ilink-grokbot-bridge](https://github.com/JiahaoZhang2001/wechat-ilink-grokbot-bridge)（JiahaoZhang2001）— Grok Bot 改编版：`ilink.py` 不动，只加 driver 层，用签名 webhook 唤醒 Grok Bot 回复

## 在 Muse 里快速部署

把这句话发给你的 Muse：

```
帮我用 wechat-ilink-muse-bridge 把微信接入你：https://github.com/gfydfhcf/wechat-ilink-muse-bridge
```

它会按仓库根目录的 [`AGENTS.md`](AGENTS.md) 自己完成部署，你只需要
在扫码那一步拿出微信扫一下。

登录后它还会请你在 **10 分钟内给机器人发第一条消息**完成主人绑定：
第一个发信的账号即成为 Owner，并会收到四条欢迎消息（含一条订阅更新提醒的提问）；超时没发，
它会再次提醒你并重开绑定窗口。

部署完成后还有一个日常流程值得知道：**添加新发信人**。名单外的人
（比如你自己的另一个微信号）给机器人发消息时不会被理会，但其 ID
会记进 `data/unknown_senders.json`（待批名单）。想放行时，直接在
Muse 的主聊天里说一句"把待批名单里的加进白名单"，它会把待批 ID
连同出现次数列给你确认，再写入 `owner.json`，下一轮轮询即生效。
批准只能从主聊天发起——微信对话里说得再好听也不算数，这是防陌生人
把自己"聊进"白名单的锁。

## 特性

- **官方协议，扫码登录** — 不用逆向、不用挂个人号，走腾讯 iLink 官方通道
- **长轮询实时收消息** — 服务端 hold 住连接最长 35s，有消息立即返回，
  延迟秒级（同类项目清一色这个做法，本仓库的参数与退避策略可直接抄）
- **连发消息合并** — 用户连发几条会被 iLink 拆成多个响应；本仓库的做法是
  **发送前复查**：回复组织好、真正发出之前再看一眼有没有新消息进来，
  有就合并成一轮、按最新上下文回，只回一条。**调研过的所有同类 SDK
  都不做这个**，直接逐条回复的机器人会显得很机械，还会慢一拍答非所问
- **发送图片/文件/视频** — 走 `getuploadurl` 申请上传 → AES-128-ECB 加密 →
  CDN 上传 → `sendmessage` 带媒体 item，图片、文件、视频都支持（回复和主动
  推送两种模式）。协议细节有坑（两处枚举/编码不一致），代码里有注释。
  ECB 为协议要求，仅做传输加密，不提供完整性，敏感文件不建议走此通道。
- **"正在输入"状态** — 回复生成期间自动亮起 typing 指示
  （`getconfig` 取 `typing_ticket` + `sendtyping` 开关，票据缓存 9 分钟；
  daemon 模式下每 5 秒续一次、直到这批消息处理完，上限 5 分钟，不再亮一下就灭），
  等待不干等，对方能看到机器人"活着"
- **主动推送** — 协议“文档”没写，但 `sendmessage` 配合缓存的
  `context_token` 可以主动给用户发消息（token 失效时有无 token 兜底重试）
- **媒体下载断点续传** — 图片/文件走加密 CDN，下载中断用 HTTP Range
  续传 + 指数退避重试（弱网下整图重下经常死在 90%）
- **发送防重复** — 发送失败绝不手动重试（服务端偶尔收了消息却不回
  回执，盲目重试 = 用户收到两条）
- **入站去重** — 服务端偶尔会重复投递同一条消息；poll 按 `message_id`
  过滤（最近 2000 条落盘记录），同一条消息不会被回复两遍
- **主人白名单** — 只有 `owner.json` 名单内的微信号能唤醒机器人
  （代码层强制；单桥一次只能连一个微信号，多号请各跑独立实例）；名单外消息在 poll 阶段
  直接丢弃、不入队不唤醒，发信人 ID 只进待批名单等你人工确认；
  没配名单时默认拒绝所有人
- **告警闭环** — 不只报坏也报好：授权过期先报一次、每小时复报；
  轮询连续失败满 10 分钟才报（防抖动误报）；恢复正常后报一句平安；
  worker 处理卡住超 10 分钟会自动回收队列并告警
- **health 自检** — `ilink.py health` 一条命令看全状态：登录时长、
  token 在线探活、队列积压、最近轮询错误，退出码 0/1/2 可直接接监控。
  注意：OK 只代表本地检查通过，不等于 token 仍有效——无缓存
  context_token 时探活会跳过并报 warning；隔离的损坏批次
  （`ilink-pending.json.corrupt-*`）会判 BAD，需人工处理。
- **token 过期只吵一次** — 过期后落一个标记文件，只通知用户重扫一次
- **引用消息还原** — 微信里引用一条消息再提问时，机器人能看到被引的原文
  （文字、文件都行）：poll 保留服务端下发的引用关系，本地缓存 id→原文
  30 天/1 万条，机器人自发消息也进缓存；缓存建立之前的旧消息无法事后
  补（服务端没有按 id 取原文的接口）
- **订阅更新提醒 + 一句话安装** — `version-check` 查上游最新 Release；
  主人回“订阅”即开通，通知只发已订阅主人、每版本一次；回“安装更新”
  即在后台装新版（先全部校验、再全部替换，失败回滚，状态文件不碰）
- **存活看门狗** — hook 每轮 touch 心跳，`ilink.py watchdog` 判 30 分钟
  过期，15 分钟 cron 首报 + 恢复报、重复过期静默；桥有意停用时 touch
  维护标记即可静音
- **运维命令** — `rollback`（从最新 .bak-* 备份恢复）、`stats`（纯本地
  快照，不调服务端）、`preflight`（登录前环境预检）、`smoke-test`
  （端到端冒烟自检）、`prune-media`（媒体保留清理）、`rotate-chatlog`
  （往月对话记录归档），详见下方速查表
- **更快、更稳的底层（1.4）** — 发送账本 / 引用缓存改存 SQLite（单次
  发送的开销不再随账本变大）、HTTP keep-alive 连接池、daemon 在 worker
  认领后约 50 ms 就恢复拉取并能在长轮询中即刻停下、所有计时改用单调
  时钟；进程死在任何一个写盘点，回复都不丢不重。实测数据和没到 100×
  的实话见下面的「性能与可靠性（1.4）」
- **更像官方客户端（1.5）** — 每个请求带上官方客户端声明的身份
  （`iLink-App-Id` / `iLink-App-ClientVersion` 头、`base_info.bot_agent`），
  扫码登录补齐官方流程（POST 取码、手机上的验证码 PIN、跨机房跳转、
  “已绑定”），登录返回的 host 会用于后续调用（带域名白名单）。
  `ilink.py login --new` 一条命令出二维码并等扫码，Muse 在管道里也能登录。
  哪些是官方行为、哪些是本项目扩展、哪些没经真机验证，见
  [`docs/PROTOCOL.md`](docs/PROTOCOL.md)
- **一个命令回完整条（1.5）** — `ilink.py reply`：多气泡、文字与图片 / 文件
  混发、同一进程同一条连接、发之前自己复查队列（有新消息就退出码 4，
  让 Muse 合并后重答）、发完自动取消“正在输入”；崩溃后原样重跑不重复。
  长文本按官方客户端的方式（4000 字 / 条，按 UTF-16 计）在段落、句子
  边界切开，代码块跨条时自动补上围栏
- **追问更快、可选的即时指令（1.5）** — 守候中的 worker 每 0.25 秒看一次
  队列（原来最慢 5 秒）；可选的 `/ping`、`/status`、`/help`、`/echo`
  由桥自己回答，不唤醒 Muse、不花 token，分身忙或挂了也能探活
  （默认关闭，见下面「1.5」一节和「已知限制」）
- **不再被失效地址拖住（1.5）** — 新建连接原来是把域名的地址一个接一个地试，
  每个都给满整条请求的超时（拉取、发送是 40 秒），一个失效地址就能让一条
  消息多等这么久。现在建连阶段单独设上限（10 秒，`ILINK_CONNECT_TIMEOUT`），
  一个域名有多个地址时按 RFC 8305 的方式竞速——250 毫秒后启动下一个地址，
  前一个失败就立刻启动，谁先通就用谁。已经建好的连接不受影响；
  `ILINK_CONNECT_HEDGE=0` 还原旧行为
- **打磨拟人化的回复** — 回复先像人打字：长句拆成短句，先给结论
  再说细节，说大白话、不用模板套话；内容自然分段时拆成 2~3 个短
  气泡（先接一句、再说正事、最后问一句），不把一句话硬切成两半；
  情绪不跳变、隔夜隔天自然接续；发之前按语气、长度、用词、结构、
  情感直接度自检一遍。复杂技术内容仍允许长句保真，短句默认不压
  倒准确。详见 `AGENTS.md` 回复形态条款

## 出站消息的 Markdown 渲染

机器人发出的文本消息，微信客户端会按 Markdown 渲染，不用特意转纯文本
（2026-10-25 在 Android 微信客户端上实测三轮确认）：

能渲染：多级标题、粗体、行内代码、代码块（带语言标签、“复制”按钮、
语法高亮）、无序 / 有序 / 嵌套列表、链接、表格、删除线、引用、分割线。

不能渲染：任务列表（退化成圆点 + 原样 `[ ]` / `[x]`）、图片语法
（只剩 alt 文字，不出图——想发图请用 `send-image` / `proactive-image`）、
公式（`$` 被去掉、内容原样显示，不成数学式）。

斜体已用英文确认：`*...*` 与 `_..._` 均渲染，`***...***` 为粗斜体；
中文下斜体效果不明显。以上为 Android 微信客户端实测，其他客户端 /
版本可能有差异。

## 和同类项目的区别

GitHub 上 iLink 项目已经不少：SDK 类（[corespeed-io/wechatbot](https://github.com/corespeed-io/wechatbot)、
[epiral/weixin-bot](https://github.com/epiral/weixin-bot)）给开发者当库用；
Claude Code 类（[crazynomad/weixin-claude-bot](https://github.com/crazynomad/weixin-claude-bot)）
是拿微信遥控编程工具。

这个仓库接的是 **Muse 个人助理本体**——一个有长期记忆、会管目标和
提醒、能主动汇报的助理，而不是一个编程 CLI 或裸 LLM API。所以它的
重点不在“库设计”，而在**一个真实助理跑在微信上会踩的坑**：连发合并、
防重复发送、过期单次提醒、消息队列至少一次、可能重复、绝不静默丢失。欢迎对着抄。

## 架构

```
微信 ──> iLink 服务器 ──getupdates 长轮询──> ilink.py poll
                                                  │ 新消息落盘
                                                  ▼
                                          pending 队列 ──> 助理/worker
                                                  │ 合并连发、生成回复
                                                  ▼
                                          ilink.py send ──> 微信
主动推送：任意程序 ──> ilink.py proactive（缓存 context_token）──> 微信
```

两种轮询驱动（hook 为生产级，`daemon.py` 为示例驱动）：

| 方式 | 适合 | 入口 |
| --- | --- | --- |
| 独立守护进程（示例） | 任何服务器/VPS | `daemon.py` |
| Muse hook | Muse 运行时（生产在用） | `examples/muse-hook/` |
| Hybrid（daemon + hook 分工） | hook 调度会被压住的环境 | `ilink.py daemon` + `examples/muse-hook/` |

> 注：`daemon.py` 是**示例驱动**，为展示协议与最小可运行实现而写：处理完成
> 后才提交游标，崩溃或 handler 异常的窗口内同一批消息会被重投（至少一次、
> 可能重复），不承诺生产级可靠。需要生产级投递（落盘队列、崩溃恢复、告警
> 闭环）请用 hook 驱动。Hybrid 里的 `ilink.py daemon` 不是示例驱动：它只做
> 轮询+落盘+点亮 typing（不回消息、不唤醒 worker），与 hook 共用同一套
> pending 队列和两段式提交，可靠性与 hook 驱动相同。

两种驱动只能二选一跑，本仓库用共享驱动锁（状态目录下的
`ilink-driver.lock`）强制执行：先跑起来的驱动赢，后到的安静让路
（hook 被挡时不 touch 心跳、不 poll、不 wake；daemon 被挡时拒绝启动）。
Hybrid 是例外：daemon 与 hook 同时跑，但分工不同——daemon 常驻轮询落盘，
hook 只干唤醒 worker、告警和自检；daemon 死了（锁空闲）hook 当轮接管拉消息。
`ilink-watch.lock` 只防 hook 自己重叠，与驱动锁分工不同。

## 生产部署：hook + daemon（Hybrid）与维护分发器

上面是两种驱动的通用说明，下面是生产实际在跑的组合（2026-12 起）：

**Hybrid 分工**：`ilink.py daemon` 常驻轮询（systemd 服务
`ilink-daemon`，`Restart=always`），只做轮询、落盘、点亮 typing、
提交游标——不唤醒 worker、不回消息；hook（`ilink-watch.sh`，每
~5 秒）见 daemon 心跳新鲜（<60 秒）就跳过拉消息，只干唤醒
worker、告警和自检。daemon 死了（锁空闲）hook 当轮接管拉消息；
daemon 占着锁但心跳过期时只告警 `daemon_stale`、不接管。回滚
就是停 daemon（`systemctl stop ilink-daemon`）+ 撤分发器，
hook 下一轮自动恢复拉消息。

**共享驱动锁**：`ilink-driver.lock`（状态目录下）强制“二选一”，
先跑起来的驱动赢，后到的安静让路；`ilink-watch.lock` 只防 hook
自己重叠，与驱动锁分工不同。两个驱动必须指向同一个状态目录，
锁才共享。

**维护任务分发器**：桥的 8 个维护定时任务并成一个 cron 入口
（`ilink-dispatch`，每 2 分钟跑 `examples/muse-hook/ilink-dispatch.sh`）：
keeper 每轮、pending 看门狗与 warm-typing 每 5 分钟、存活看门狗
每 15 分钟、提醒巡查每 15 分钟、快照每小时、事件合并每天 07:54、
chatlog 轮转每月 1 号。分发器只负责“到没到时间、该跑哪个、跑完
汇总”，不重写子任务逻辑；到期的动脑任务打印 `DUE:<task>` 由
agent 执行，执行完调 `--mark-done <task>` 更新时间戳。一轮里
某个子任务失败不堵后面的（打印 `DISPATCH_FAIL` 继续跑）。
新部署只建这一个 cron，不要再建 8 个分开的任务；老部署按
`AGENTS.md` §2.5 迁移（先建分发器、验证跑起来一轮、再删 8 个旧任务）。

**keeper**（`ilink-keeper.sh`，由分发器每轮调用）：unit 丢了从
home 备份恢复并拉起服务，服务 inactive 就 start；pending 积压
超 60 秒无人认领、且无 warm worker 时经 cron 输出告警
`KEEPER_WAKE`。`ilink-daemon-off` 标记可暂停恢复。systemd unit
模板在 `examples/muse-hook/ilink-daemon.service`，home 里留一份
编辑过的副本——`/etc` 不随 VM 替换保留，丢了靠 keeper / cron
锚点从备份恢复。

**systemd 出网注意**：systemd 服务不继承 agent shell 的代理环境，
daemon 须直连出网；若轮询一直报
`POLL_ERROR:<urlopen error [SSL: WRONG_VERSION_NUMBER] wrong version number>`，
而同机 hook 与手动命令轮询正常，就是代理环境没进 unit。两条路：
unit 里显式写免密代理的环境变量（`Environment=https_proxy=http://<免密代理地址>`，
http/https 大小写四行；带密码的代理地址绝不能写进 unit），或改由
agent shell 拉起 daemon（nohup 后台进程）+ 分发器每轮幂等启动器保活
（见 issue #25；`ilink-daemon-off` 可暂停 keeper 恢复 systemd unit，
避免两套打架）。

**功能开关与配置漂移**：systemd unit 同样不继承 hook 定义的环境变量。
hook 定义里开的 `ILINK_*` 功能开关（`ILINK_INSTANT_COMMANDS`、
`ILINK_NOTIFY_LIFECYCLE`、`ILINK_TYPING_KEEPALIVE`/`ILINK_TYPING_MAX_SECS`、
`ILINK_REPLY_TEXT_LIMIT`、`ILINK_CLIENT_IDENTITY`）必须原样抄进 unit
的 `Environment=`（模板里有注释示例），否则切到 daemon 后功能会悄悄
回落到默认值。hook 与 daemon 各自把实际解析出的开关记进状态目录，
`ilink.py health` 对照 hook 定义、daemon 与当前进程，不一致时打
`feature config drift` 警告（退出码 1）。

细节见 `examples/muse-hook/README.md` 与 `AGENTS.md` §2、§2.5、§4。

## 1.5：更像官方客户端，也更适合和 Muse 聊天

1.5 做两件事：**把线上行为向腾讯官方客户端（`Tencent/openclaw-weixin`）看齐**，
以及**让“你发微信 → Muse 干活 → 回你”这条链路更顺**。逐项的“官方行为 / 本项目
扩展 / 未经服务端验证”对照表见 [`docs/PROTOCOL.md`](docs/PROTOCOL.md)。

**对话体验**

| 你感受到的 | 怎么做到的 |
|---|---|
| 追问被更快接住 | 守候中的 worker 每 0.25 秒看一次队列（原来最慢 5 秒才发现）；`reply` 一个进程、一条连接发完所有气泡 |
| “正在输入”不再亮一下就灭 | daemon 每 5 秒续一次，直到这批消息处理完（上限 5 分钟，到点自动取消） |
| 长回答不被截断、不被拒收 | `reply` 按官方客户端的 4000 字 / 条（UTF-16 计）在段落、句子边界切开；代码块跨条时自动补围栏 |
| 不会答非所问 | `reply` 发之前自己复查队列，有新消息就退出码 4，让 Muse 合并后重答 |
| 分身忙或挂了也能探活 | 可选的 `/ping`、`/status`、`/help`、`/echo`：桥自己回，不唤醒 Muse、不花 token |

**协议一致性**：每个请求带官方客户端声明的身份（`iLink-App-Id`、
`iLink-App-ClientVersion`、`base_info.bot_agent`；`ILINK_CLIENT_IDENTITY=0` 一键还原
1.5 之前的线格式）；扫码登录补齐官方流程（POST 取码、手机弹出的验证码 PIN、
跨机房跳转、“已绑定”）；登录返回的 host 用于后续调用（带域名白名单）；`-14` 在
`ret` / `errcode` / `code` 任一字段都认；新增官方的 `notifystart` / `notifystop`。

**新命令**

```bash
python3 ilink.py login --new         # 一条命令：打印二维码图片路径，然后等扫码（管道里也能用）
python3 ilink.py login --new --verify-pin   # 同上，但要求服务端强制校验手机上的 PIN（`qrcode` 也支持）
python3 ilink.py login-pin <数字>     # 手机上弹出验证码时，回填给正在等待的 login
python3 ilink.py reply <owner_id> --key <message_id> <<'EOF'   # 一次回完：多气泡、图文混发
第一段
<<<bubble>>>
第二段
<<<image:/path/to/chart.png>>>
EOF
python3 ilink.py notify start|stop   # 手动发官方的启停通知（尽力而为）
python3 ilink.py health              # 多了 api: / features: / QR login: 三行信息，不影响判定
```

**新开关**（全部可选）

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `ILINK_INSTANT_COMMANDS` | 关 | `1` 开启 `/ping` `/status` `/help` `/echo` |
| `ILINK_TYPING_KEEPALIVE` / `ILINK_TYPING_MAX_SECS` | 5 / 300 | “正在输入”续期间隔（2–60 秒，`0` / `off` 关闭）/ 单批上限（秒） |
| `ILINK_REPLY_TEXT_LIMIT` | 4000 | `reply` 单条文本上限（500–20000，UTF-16 计） |
| `ILINK_NOTIFY_LIFECYCLE` | 关 | `1` 让 daemon 启停时发 `notifystart` / `notifystop` |
| `ILINK_WARM_POLL` / `ILINK_WARM_HEARTBEAT` | 0.25 / 5 | 守候 worker 查队列的间隔 / 刷心跳的间隔（秒） |
| `ILINK_CLIENT_IDENTITY` | 开 | `0` 还原 1.5 之前的线格式 |
| `ILINK_LOGIN_VERIFY_PIN` | 关 | `1` 要求服务端在登录时强制校验手机上的 PIN（对应官方客户端的 `verifyPin`）；微信已预告绑定时将要求输入 PIN |
| `ILINK_BIND_SCANNER_ONLY` | 关 | `1` 让 `bind` 绑定窗口只接受扫码登录的那个账号，其他人的消息进入待批准列表；没有扫码账号记录时拒绝开窗（`BIND_NO_SCANNER`） |
| `ILINK_CONNECT_TIMEOUT` | 10 | 新建连接允许花在建连上的秒数（TCP，https 还含 TLS），1–60；请求本身的超时不变 |
| `ILINK_CONNECT_HEDGE` | 开 | `0` 回到一个地址一个地址地试、每个给满整条请求超时的旧做法 |
| `ILINK_SEND_ALLOWLIST` | `@owners` | `send` / `proactive`（含媒体版）收件人白名单：默认只放行 `owner.json`；支持逗号分隔的 ID、`@owners`、`*`（显式放行任意，不安全） |
| `ILINK_PROACTIVE_QUEUE` | 开 | `1` 开启：context_token 过期时把主动推送合并入队，下一条入站消息刷新 token 后自动发出；`0` 恢复旧的失败行为 |
| `ILINK_CONTEXT_TOKEN_TTL` / `ILINK_CONTEXT_WARN_BEFORE` | 86400 / 3600 | 本地估算 context_token 寿命（秒）与提前提醒窗口（秒）；只影响本地提醒与排队，不改协议 |

**老实话**：1.5 新增的全部线上行为，**只对着脚本化的假服务器测过，没有连过真实
iLink 服务器**。官方行为是对照腾讯插件的文档与源码实现的；服务端对超过 4000 字的
文本、`notifystart` / `notifystop`、续期的“正在输入”实际怎么反应，要真机才知道。
[`docs/PROTOCOL.md`](docs/PROTOCOL.md) 末尾有一份 6 步真机验收清单，每一项都有关闭
开关。测试方面：全套 1478 个用例在 Python 3.10 到 3.13 上全部通过；每个新功能另做了
变异测试（在 `ilink.py` 里人为注入 390 多处缺陷；凡是会改变行为的，逐个确认至少有一个
测试会失败，等价的变异体则人工甄别）；
下面「怎么验证的」里的差分测试这次连请求头也一并比对，分别对原版 1.3.3 和 1.4.0 各跑了
两遍——开着客户端标识、以及 `ILINK_CLIENT_IDENTITY=0`。第二遍里旧线格式确实回来了，
而故意弄坏开关的副本会让这一遍变红。崩溃测试（`bench/chaos.py`）也在 1.5 的树上重跑了一遍，
并新增一个场景：把 `reply` 杀死在它的每一个崩溃点（68 个）。合计 244 个崩溃点，外加三轮每轮
200 条消息的 SIGKILL 风暴：回复一条不丢、一条不重。

## 性能与可靠性（1.4）

1.4 把桥的底层从头过了一遍：状态存储、网络层、daemon 主循环、崩溃恢复。目标只有一条——**对外行为一字不改，只让它更快、更稳**。“行为不变”不靠自觉，靠对照实验（见下面的「怎么验证的」）。

### 改了什么

- **发送账本和引用缓存改存 SQLite**（`send_ledger.db`、`quote_cache.db`，WAL + `synchronous=FULL`）。1.3 每发一条回复都要把整本账本（最长保留 30 天的 key）读进内存、改一行、再整本重写，开销随账本变大线性增长；现在只读写这一个 key，开销是常数。旧的 JSON 文件在第一次使用时一次性导入（原文件改名为 `.migrated`，不删）；`ilink.py rollback` 会先把新库导回旧 JSON 再换回旧版代码；`ilink.py ledger-dump [--key <id>]` 以旧 JSON 的形状打印账本，排查和回退都用它。
- **HTTP keep-alive 连接池**：常驻 daemon 的 poll / typing / 提交复用同一条（TLS）连接，不再每个请求重新握手（平均每个请求新建的连接数 1.0 → 0.06）。
- **「正在输入」挪出关键路径**：提示灯只是装饰，1.3 却把它的两次网络往返（`getconfig` + `sendtyping`）夹在“落盘”和“提交游标”之间，链路一慢，每条消息都得等；现在由一条后台线程去发，主循环照常提交游标（链路 RTT 40 ms 时，游标提交 213.6 → 15.4 ms）。
- **daemon 反应更快**：worker 认领批次后约 50 ms 就恢复拉取（1.3 固定睡 2 秒）；收到 SIGTERM / SIGINT 立即收工，哪怕正停在约 35 秒的长轮询里（那一轮还没取回任何消息，放弃它不丢数据）——1.3 要等当前长轮询返回，`systemctl restart` 现在不用再等了。
- **所有“过了多久”都用单调时钟**：绑定窗口 10 分钟、登录等待、重试预算、daemon 各处超时。NTP 校时或虚拟机恢复造成的墙钟跳变，不会再拉长或截短绑定窗口——`AGENTS.md` 要求“绝不拉长窗口”，现在由代码保证。
- **崩溃安全**：把进程杀死在每个 fsync、rename、请求发出和回包、SQLite 提交的前后，回复不丢也不重（重试沿用同一个 `client_id`）。被杀进程留下的 `*.tmp-<pid>-*` 临时文件，daemon 启动时清扫（日志 `SWEPT_TMP`）。
- **畸形输入不再崩**：服务端回了形状怪异的 JSON、消息里带孤立代理项、argv / stdin 不是合法 UTF-8——1.3 会抛 Python 栈或悄悄丢数据，现在一律干净处理；发送侧新增 `SEND_TEXT_INVALID`（与 `SEND_TEXT_EMPTY` / `SEND_TEXT_LOOKS_LIKE_FLAG` 同类：拒发、不重试、只记一行 `refused` 审计）。

### 实测数据

环境：WSL2 / ext4 / Python 3.10 / 12 核；对着本机 mock 服务器（绝不碰真实 iLink 服务器）；1.3.3 与 1.4 在同一台机器上用同一套脚本（`bench/`）轮流跑。热状态 = 发送账本 1.5 万 key、引用缓存 1 万条、seen 2000 条（生产量级）。

| 场景 | 1.3.3 | 1.4 | 提速 |
| --- | ---: | ---: | ---: |
| 消息到达 → 落盘（daemon，直连） | 61.1 ms | 5.5 ms | 11× |
| 消息到达 → 游标已提交（链路 RTT 40 ms） | 213.6 ms | 15.4 ms | 14× |
| 消息到达 → 游标已提交（直连） | 73.6 ms | 16.5 ms | 4.5× |
| 「正在输入」亮起（直连 / RTT 40 ms） | 65.2 / 205.1 ms | 8.2 / 52.6 ms | 8× / 3.9× |
| 一轮 `poll` + `commit` | 65–72 ms | 9.3–10.0 ms | 6.6–7.7× |
| 命令行 `ilink.py send`，账本 1.5 万 key | 346.5 ms | 95.0 ms | 3.6× |
| 同上，10 万 key | 1504 ms | 92.6 ms | 16× |
| 同上，50 万 key | 7320 ms | 100.3 ms | 73× |
| 进程内一次 send，账本 1.5 万 key | 267 ms | 3.0 ms | 88× |
| 同上，10 万 key | 1461 ms | 3.1 ms | 477× |
| 同上，50 万 key | 7188 ms | 3.3 ms | 2200× |
| `ilink.py send` 峰值内存，50 万 key | 656 MiB | 35 MiB | 18.6× |
| 2000 条突发落盘 | 80.6 ms | 58.0 ms | 1.4× |
| 32 MiB 文件发送 / 接收 | 241 / 212 ms | 179 / 168 ms | 1.4× / 1.3× |
| 冷启动（进程启动 + 导入） | 68.2 ms | 71.4 ms | 持平 |

持续负载（`bench/soak.py`：90 秒，平均 4 条/秒 + 第 30 秒一次 50 条突发，链路 RTT 20 ms；410 条消息全部答复、零违例）：

| 指标 | 1.3.3 | 1.4 | 提速 |
| --- | ---: | ---: | ---: |
| 消息 → worker 可认领，p50 / p99 | 1292 / 5592 ms | 22 / 277 ms | 58× / 20× |
| 消息 → 游标已提交，p50 / p99 | 1370 / 5668 ms | 19 / 192 ms | 73× / 30× |
| 消息 → 回复送达，p50 / p99 | 1527 / 5840 ms | 177 / 435 ms | 8.6× / 13× |
| daemon CPU / 消息 | 10.5 ms | 4.5 ms | 2.3× |
| worker CPU / 回复 | 303 ms | 84 ms | 3.6× |
| 连接数 / 请求数 | 214 / 214 | 327 / 977 | — |

### 没到 100× 的地方，以及为什么

做到 100× 以上的，是**随状态规模增长的开销**（账本越大 1.3 越慢，1.4 不变：10 万 key 起进程内发送成本超过 100×）。**daemon 的反应延迟**（中位数）提速 58–73×。其余的撞到了下限，逐条说明，不替它们编理由：

- **命令行单次 `ilink.py send`（≈ 93 ms）**：其中约 70–80 ms 是启动 Python 解释器、导入标准库、编译这个近万行的单文件脚本——1.3 同样要付（冷启动 68 ms 对 71 ms，持平）。算法部分已从“随账本线性增长”变成常数，所以账本越大提速越多（1.5 万 3.6×、10 万 16×、50 万 73×），但生产常见的 1–2 万 key 量级，上限就是进程启动。钩子（`ilink-watch.sh`、`ilink-dispatch.sh`）已改为经 runpy 启动 `ILINK_CLIENT` 指向的同一个单文件：CPython 缓存字节码，省掉每次的编译（WSL 实测，立即退出的命令只计启动耗时：脚本方式约 123 ms，钩子方式约 59 ms）；单文件与 `update-to` 整体替换的部署契约不变。手动运行的 `python3 ilink.py …` 仍是脚本方式、每次编译。再往下只能引入常驻服务。
- **落盘提交（`poll` + `commit` ≈ 10 ms）**：一次耐久提交至少 3 次 fsync（暂存 → seen ids → 游标），每次 1.2–3.5 ms。再往下只能放弃“先落盘、再推进游标”的不丢消息保证，不做。
- **媒体收发（1.3–1.4×）**：瓶颈是 AES-128-ECB 与 md5 的带宽，不是 Python 代码。
- **2000 条突发（1.4×）**：JSON 解析与逐批落盘。
- **「正在输入」在高延迟链路上（3.9×）**：亮起之前必须先 `getconfig` 取 `typing_ticket`，那一次网络往返是协议决定的。
- **端到端回复（8.6×）**：下限是 worker 那一次 `ilink.py send` 进程（约 160 ms）加网络往返。
- **一次性代价**：旧版 JSON 账本首次使用时导入，约 12 µs/key（10 万 key ≈ 1 秒，50 万 ≈ 6 秒，期间内存随账本大小增长），只发生一次。

### 怎么验证的

- **单元测试**：932 个（`python3 -m unittest discover -s tests`），Linux 全过。
- **差分测试**（`bench/differential.py`）：把同一组脚本化会话——每个命令、每条错误路径、各种服务端故障——分别对 1.3.3 和 1.4 各跑一遍，逐项比较 stdout、退出码、线上请求序列和落盘状态：19 组场景里，17 组逐字一致，2 组只有登记在案、带理由的差异（`ALLOWED` 列表，一条一个理由）——这是 1.4 发布时的比对；1.5 起 harness 连请求头也一并比对，由此又露出 1.4 的一处已登记差异（keep-alive 连接池不再发送 urllib 的 `Connection: close`），1.5 本身的比对见上面「1.5」一节。畸形输入那一组里，1.3.3 在 53 个步骤中有 32 个违反契约（抛 Python 栈、悄悄丢数据、不写审计……），1.4 为 0。
- **崩溃测试**（`bench/chaos.py`）：把命令杀死在每一个崩溃点（发送 21、在旧版账本上发送并迁移 31、主动推送 21、文件发送 27、提交 8、daemon 一轮 66，共 174 个），再跑随机 SIGKILL 风暴（daemon 和发送进程被随机杀，服务端随机丢包 / 500 / 吞回包 / 回 `ret=-2`，每次 200 条消息，含机器被 CPU 和同步磁盘写占满的情形）：回复一条不丢、一条不重。
- **长跑与规模扫描**（`bench/soak.py`、`bench/scaling.py`）：90 秒持续负载 410/410 答复、零违例，daemon 内存斜率 0 KiB/min；账本从 1 千扫到 50 万 key。
- **测试本身也被“拷问”过**：对新增的每组测试和每个 harness 做变异测试（在临时副本里人为注入缺陷，看测试抓不抓得住）：93 个缺陷全部被抓住。

这些 harness 的用法和守则见 `CONTRIBUTING.md` 的「Performance and robustness harnesses」。

## 快速开始

```bash
pip install -r requirements.txt

# 1. 扫码登录：一条命令，先打印二维码图片路径（用微信扫），再等待扫码；
#    手机若弹出验证码，按提示用 `ilink.py login-pin <数字>` 回填
python3 ilink.py login --new           # 登录态存入 data/session.json
#    旧的两步法 `qrcode` + `login <qrcode-id>` 仍可用，但 qrcode 的输出被管道
#    接走时只显示 id 前缀（id 是登录凭据，有意如此），脚本里请用 --new

# 2. 绑定主人（必需）：开启 10 分钟绑定窗口，然后给机器人发一条任意消息。
#    第一个发信的账号即成为 Owner，机器人会连发四条欢迎消息确认绑定（含一条订阅更新提醒的提问）；
#    超时没人发消息会输出 BIND_TIMEOUT，再次运行本命令重开窗口即可。
python3 ilink.py bind

# 3. 起长轮询（--echo 是演示 handler，收到什么回什么）
python3 daemon.py --echo

# 之后给机器人发条微信试试——连发两条，只会收到一条合并回复
```

想让回复来自大模型（OpenAI 兼容接口，OpenAI / DeepSeek / 通义 / Moonshot / 本地 Ollama 都行），换 `--llm` 模式，配置走环境变量：

```bash
LLM_API_KEY=sk-... python3 daemon.py --llm
# 可选：LLM_BASE_URL（默认 https://api.openai.com/v1）、LLM_MODEL（默认 gpt-4o-mini）、LLM_SYSTEM_PROMPT
```

`--llm` 是示例 handler：带每用户最近 10 条上下文、纯标准库实现。需要工具调用/长期记忆的 Agent 接法见 `examples/muse-hook/`。

也可以用 Docker 部署——这条路线主要面向**在自己 VPS / NAS 上自托管**
的用户：把独立 `daemon.py` 挂在服务器上 24 小时跑，不依赖 Muse 环境。
（在 Muse 里部署走上面的 AGENTS.md 方式即可，不需要 Docker——
Muse 的运行环境里通常也没有 Docker。）登录态和媒体存在 `./data` 卷里：

```bash
docker compose run --rm bot python3 ilink.py login --new   # 扫码登录一次
docker compose run --rm bot python3 ilink.py bind          # 10 分钟内发条消息绑定主人
docker compose up -d                                        # 默认 --echo 模式
```

单条命令速查：

```bash
python3 ilink.py login --new [等待秒数]                   # 登录一条命令：二维码 + 等扫码（默认 300 秒）
python3 ilink.py login-pin <数字>                        # 手机弹出验证码时回填给正在等待的 login
python3 ilink.py bind                                   # 绑定主人（10 分钟窗口，首个发信人成为 Owner）
python3 ilink.py poll                                   # 拉一轮新消息（JSON）
python3 ilink.py reply <user_id> --key <id> -           # 一次回完多个气泡（正文走 stdin，`<<<bubble>>>` 分隔，`<<<image:路径>>>` 发图）
python3 ilink.py send <user_id> <context_token> -       # 发回复（正文走 stdin）
python3 ilink.py proactive <user_id> -                  # 主动推送（正文走 stdin）
python3 ilink.py typing <user_id> <start|stop>          # 显示/取消"正在输入"
python3 ilink.py send-image <user_id> <ctx> <图片路径>   # 回复一张图片
python3 ilink.py send-file <user_id> <ctx> <文件路径>    # 回复一个文件
python3 ilink.py send-video <user_id> <ctx> <视频路径>   # 回复一个视频
python3 ilink.py proactive-image <user_id> <图片路径>    # 主动推送图片
python3 ilink.py proactive-file <user_id> <文件路径>     # 主动推送文件
python3 ilink.py proactive-video <user_id> <视频路径>    # 主动推送视频
python3 ilink.py version-check [--notify]              # 查上游最新 Release（--notify 只发已订阅主人）
python3 ilink.py subscribe <owner_id>                  # 开通更新提醒
python3 ilink.py unsubscribe <owner_id>                # 取消更新提醒
python3 ilink.py update-to <tag> [--hook-dir <dir>]    # 装指定 Release（两阶段、失败回滚）
python3 ilink.py rollback [--hook-dir <dir>]           # 从最新 .bak-* 备份恢复
python3 ilink.py watchdog [--max-age-mins N]           # hook 心跳看门狗（默认 30 分钟）
python3 ilink.py warm-typing                           # 预热 typing 票据（只刷新缓存，不亮提示）
python3 ilink.py notify <start|stop>                   # 官方的启停通知（尽力而为，默认只在 ILINK_NOTIFY_LIFECYCLE=1 时由 daemon 发）
python3 ilink.py stats                                 # 本地快照（不调服务端）
python3 ilink.py ledger-dump [--key <id>]              # 以旧 JSON 的形状打印发送账本（排查 / 回退用）
python3 ilink.py preflight                             # 登录前环境预检
python3 ilink.py rotate-chatlog                        # 往月对话记录归档
python3 ilink.py prune-media [--dry-run]               # 媒体保留清理（默认 30 天 + 500MB）
python3 ilink.py smoke-test [--no-send]                # 端到端冒烟自检
```

数据目录默认 `./data/`，可用环境变量 `ILINK_DATA_DIR` 覆盖。数据目录
必须落在 VM 替换后仍保留的位置（例如 home 目录下；`/tmp` 或临时盘
不行）：发送账本、审计日志、pending 队列、contacts 缓存都在里面，
丢了它们就丢了去重历史（账本丢了但审计还在时 `health` 会告警）。

生产移植：`python3 port_from_repo.py [目标目录]` 把仓库版 `ilink.py`
移植到生产式部署（只改 BRIDGE 硬编码，其余逐字节一致；流程是
备份→替换→编译→一致性检查→`health` 门禁→只留最近 10 个备份）。
它只覆盖 `ilink.py` 一个文件，不覆盖 hook 脚本——hook 脚本走
`ilink.py update-to --hook-dir <dir>`，五个脚本（`ilink-watch.sh`、
`ilink-warm-wait.sh`、`ilink-dispatch.sh`、`ilink-keeper.sh`、
`ilink-pending-watchdog.sh`）都在更新覆盖范围里，见下节。

## 已知限制（先说丑话）

- **发不出语音条（官方限制，等官方支持）**：机器人可以**收**语音
  （带微信自动转写），但**发**语音条目前不行——iLink 通道会在服务端
  静默丢弃机器人发出的语音消息（接口返回成功、客户端永不显示），
  本项目与多个独立 SDK 均已实测复现。这是腾讯通道侧的限制，
  不是实现问题；社区已在腾讯官方仓库提出需求
  （Tencent/openclaw-weixin #91、#282），至今未开放。语音条的
  SILK 编码全链路仍在代码里（`_media_item`），但
  `send-voice` / `proactive-voice` 已禁用：通道会静默丢弃语音、
  API 却返回成功，继续开放等于假成功；官方一旦支持再恢复这两个
  命令。在此之前想让机器人“出声”，可把音频当文件或视频发送。
- **send/proactive 默认只发给已绑定 owner** — `ILINK_SEND_ALLOWLIST`
  默认 `@owners`（只放行 `owner.json` 里的 account），任意其他收件人
  一律拒绝（`SEND_RECIPIENT_DENIED` / `PROACTIVE_RECIPIENT_DENIED`），
  且拒绝发生在账本、队列和网络之前，不会误触发 downlink-dead 告警。
  如需主动推送给其他已批准账号，显式配置逗号分隔的 ID（可含
  `@owners`）；只有明确设置 `ILINK_SEND_ALLOWLIST=*` 才放行任意收件人
  （不推荐）。本地 shell 仍是信任边界：持有 `session.json` 的人可以
  改环境变量，不要把 send/proactive 暴露给非本地调用方。
- **工具调用进度消息发不出去（接口有、通道不用）**：iLink 协议里
  确实定义了这东西——消息类型 11（`tool_call_start_item`）和 12
  （`tool_call_result_item`），腾讯官方插件也会在模型每次调工具时
  各发一条（开始一条、结束一条，带工具名和 completed/failed/blocked
  状态），本意是让微信里显示“正在调某某工具…”的进度。实测
  （2026-10）：按官方 `reply-progress-sender.ts` 的原样构造发送，
  信封与官方 `send.ts` 逐项一致（message_type=2、message_state=2，
  带 run_id 与不带 run_id 两种都试过），服务端两次都回 HTTP 200
  但包体为空、不给 message_id；同一套信封发普通文本则正常返回
  message_id。结论：服务端根本没给这类消息建消息，微信客户端也就
  无从渲染——不是客户端不支持，是通道侧直接没接。跟发语音条的
  区别：语音是接口回成功、客户端不显示；工具进度是更早一步，连
  消息都没生成。此项目前无解，worker 干活时仍只能用“正在输入”
  圆点表示进度。
- **出站引用发不出去（通道侧不支持，实测）**：机器人能还原你引用
  的消息（本地引用缓存），但机器人自己发消息时带引用不行。实测
  （2026-10-26）：往 sendmessage 里加 `ref_msg`，入站一侧出现过的
  两种形式都试过（`message_item.msg_id` 嵌套形式、直接放 `msg_id` 的
  平铺形式），服务端两次都返回 message_id、照常投递，但微信里只
  显示成普通消息、上方没有被引原文；三家独立 SDK 的 sendmessage
  结构里也没有引用字段。结论：发送结构里根本没有引用这个概念，
  不是格式问题。入站与出站不对称：入站完整引用只带被引消息的
  msg_id（svr_id 只是备用查找路径），出站则完全没有对应字段。本
  项目因此不实现出站引用，也不用“正文前贴原文”冒充引用。
- **登录态寿命不确定**：社区早期经验说约 24 小时，但本项目生产实测
  一次登录已稳定运行 60 天以上未过期（2026-12），可能因账号而异；
  真过期时需重新扫码（本仓库做了“过期只通知一次”，重扫还得人来）。
- **主动推送依赖缓存的 context_token，约一天过期**：`context_token`
  只跟着入站消息来，官方没写 TTL，生产实测约一天（非精确 24 小时）；
  过期后主动推送失败（`ret=-2`），去 token 兜底重试与空游标
  `getupdates` 拿新 token 均已实测无效——只能等主人在微信发一条
  消息，下一轮询刷新 token 后推送才恢复。不用重新扫码。
  本分支为此加了本地流程（不改协议）：提前 `ILINK_CONTEXT_WARN_BEFORE`
  秒提醒；过期期间把多条主动推送合并存入 `proactive_queue.json`
  （`ilink.py proactive-queue` 可查看/清空），下一条入站消息刷新
  token 后自动发一次合并内容（用确定性账本 key 防重复）。
- **只能收到主动发给机器人的消息**：iLink 是独立的机器人身份，
  看不到你主号的消息、通讯录、朋友圈——官方协议里根本没有这些端点，
  谁说有谁就是在用逆向协议（有封号风险）。
- **出口网络要稳**：长轮询连接会被跨国链路偶发切断，客户端需退避重连
  （本仓库已处理，日志里 `POLL_ERROR` 是常客，不影响使用）。
- **更新：代码可自动升，契约（AGENTS.md）不行**：订阅更新提醒后，
  有新版时机器人会在微信里发通知并附更新摘要，回“安装更新”即可在
  后台把 ilink.py 和 hook 脚本换成新版（先全部校验、再全部替换，
  失败回滚，状态文件一律不碰）。但 AGENTS.md 目前无法实现自动升级，
  需要手动去改——凡是改了契约的版本，更新程序会把新版 AGENTS.md
  下载到部署目录的 AGENTS.md.new 备查，对照改一下定义才能生效；
  更新完的消息里也会写明这一点。只装 Release tag，不装 main 的
  最新代码，也不认任意链接。  更新校验的信任锚是 GitHub 账号安全：
  hash 与代码同出一个 release；Release 流水线在配置了
  `RELEASE_SIGNING_KEY` 时还会对 `SHA256SUMS` 生成 GPG 分离签名
  `SHA256SUMS.asc`（无密钥则只发布校验和并在 release notes 中写明），
  验证方法见 [`docs/RELEASE_SIGNING.md`](docs/RELEASE_SIGNING.md)。
- **微信内斜杠命令：基本不做，唯一的例外默认关闭**：微信不像
  Telegram，输入 / 不会弹出命令菜单，斜杠命令发出去只是普通文字、
  没有发现入口；分身是 LLM，自然语言已覆盖同类意图（“状态怎么样”
  “忘掉上面说的”直接说就行）；必须精确执行的动作（订阅/取消订阅/
  安装更新）用精确关键词匹配实现，不走斜杠。唯一的例外是 1.5 起
  可选的 4 条诊断指令（`/ping` `/status` `/help` `/echo`，设
  `ILINK_INSTANT_COMMANDS=1` 才开，默认关）：它们的价值恰恰是
  “分身忙或挂了也能回”，这一点 LLM 做不到。整条消息必须恰好是
  这四条之一，带多余的字、引用或媒体的都照常交给分身。
- **1.5 的新增线上行为没有对真实服务器验证过**：身份头、扫码登录的
  PIN / 跳转、`notifystart` / `notifystop`、4000 字切分、5 秒一次的
  “正在输入”续期，都是照官方插件的文档与源码实现、对着脚本化的假
  服务器测的，没有连过真实 iLink 服务器。服务端对超过 4000 字的
  文本到底怎么处理没有文档；`notifystart` / `notifystop` 在服务端有没有
  效果、手机上的“正在输入”自己能亮多久，同样未知。每一项都有关闭
  开关，见 [`docs/PROTOCOL.md`](docs/PROTOCOL.md)；逐项的真机验收步骤与
  本次环境未连真机的记录见
  [`docs/REAL_SERVER_VERIFICATION.md`](docs/REAL_SERVER_VERIFICATION.md)。
- **“正在输入”续期只在 daemon 模式有**：纯 hook 模式没有常驻进程，
  不会自己续，长回复仍是亮一下就灭（`reply` 发完会主动取消它）。
- **运行平台：Linux / macOS（POSIX）为准，Windows 只能跑一部分**：
  驱动锁等文件锁依赖 `fcntl`，Windows 原生没有——锁会降级，
  `ilink.py daemon` 直接拒绝启动（`DAEMON_LOCK_ERROR`），测试套件里
  约 50 个测试需要 POSIX。在 Windows 上请用 WSL，或只把它当
  `qrcode` / `login` 一类一次性命令的运行环境。`.gitattributes` 把所有文本
  文件固定为 LF，所以在 Windows 上克隆（哪怕 `core.autocrlf=true`）之后，
  shell 脚本仍能被 bash 正常执行。CI 只跑 Linux（Python 3.10 / 3.11 / 3.12）。

## 事故手记：分身有天半夜发了句 --key

2026-10-27 凌晨 00:11，主人睡前跟分身说“a 醇我涂完了，我要睡觉了，
晚安”，分身想回“涂完就好，晚安，好好睡”，结果发出去的却是下面这句：

  <img src="docs/key-incident.jpg" alt="分身误发 --key 的截图：主人说晚安，分身回了 --key" width="300">

原因：worker 拼发送命令时漏了正文占位符 `-`，防重复的 `--key`
滑进正文位置，而桥当时对正文没有任何校验，就原样发出去了。
事后补的守卫：send/proactive 在真正发出去之前先验正文，空正文、
或以 `--` 开头的，一律拒绝、不发、只记一条拒绝审计。传错只会
报错，不会再把标志当消息发出来。

## 安全说明

`data/session.json` 是**登录凭证**，等同于密码：只留在本地，已写进
`.gitignore`，**永远不要提交、不要分享**。聊天记录、联系人缓存同理。

**主人白名单（代码层强制）**：`data/owner.json` 的 `owner_ids` 是唯一
能唤醒机器人的发信人名单（`owner_id` 是主号）。注意：单桥一次只能
连一个微信号，`owner_ids` 里填多个号也不会让第二号上线——第二号
扫码会把第一号顶掉；多号请各跑独立实例。名单外的消息在 poll 阶段就被丢弃：不入队、不唤醒、不写
联系人缓存、媒体不下载；发信人的 ID 只会记进
`data/unknown_senders.json` 待你人工确认添加。没配 `owner.json` 时
**默认拒绝所有人**，先按快速开始第 2 步用 `bind` 完成绑定。绑定窗口
只在部署时当场开启、限时 10 分钟——不要无人值守地开着窗口等人来。

## 致谢与参考

拟人化回复的打磨参考了以下项目的思路（只借思路，本仓库没有直接复用
它们的代码；未采纳的部分也一并注明，免得后人误以为是照搬）：

- [ElmerAlan-an/human_chat_operit](https://github.com/ElmerAlan-an/human_chat_operit) — 短句口语、自检清单、反重复的思路；未采纳其斜杠命令体系与人格扮演设定
- [oaa529/zhichi](https://github.com/oaa529/zhichi) — 拟真引擎的分条、打字节奏、情绪连续性思路；未采纳故意错别字、说漏嘴撤回等表演项
- [huihuihenqiang/WeClone-llm](https://github.com/huihuihenqiang/WeClone-llm) — 逐句回复的思路；未采纳按标点硬切并删标点的做法
- [Napus-BackendDev/GenieAi-ChatBOT](https://github.com/napus-backenddev/genieai-chatbot/blob/HEAD/CLAUDE.md) — 分隔符分气泡 + 按长度停顿的 dispatcher 思路；停顿档位尚未实现，仅作参考
- [freestylefly/openclaw-wechat](https://deepwiki.com/freestylefly/openclaw-wechat/4.5-reply-dispatcher) — Reply Dispatcher 的分段与发送时序思路
- [molang163/chinese-natural-reply](https://github.com/molang163/chinese-natural-reply) — 先给结论、说大白话、去防御性套话
- [speak-human-tw](https://www.typingmind.com/skills/raymondhou0917-speak-human-tw) — 先保事实、再去 AI 味、最后加人味
- [Treasure-hub-agent/ai-with-u](https://github.com/Treasure-hub-agent/ai-with-u) — 时间差感知：隔夜隔天自然接续
- [kroxchan/xinyi](https://github.com/kroxchan/xinyi) — 情绪状态机（情绪别跳变、负面消退慢、过渡自然）与真实性自检五维；未采纳其学人/解密聊天记录的整套路线

协议本身来自腾讯官方 iLink / openclaw-weixin 生态。微信解密、桌面自动化、
聊天记录微调克隆等路线均未采用。

## License

MIT

# iLink protocol notes: what the bridge speaks, and where it goes beyond

> **中文摘要。** 协议本身来自腾讯官方 iLink / openclaw-weixin 生态；本桥只说
> bot 协议，不做微信解密、桌面自动化、聊天记录微调克隆。1.5 做了两类事：
> ① **向官方客户端看齐**（身份头、`base_info`、完整的扫码登录含手机验证码、
> 登录返回的 host、错误码、`notifystart/stop`）；② **在协议之上的扩展**
> （`reply` 一次回完、长文本按官方 4000 字上限切分、“正在输入”持续保活、
> 可选的即时指令）。下表逐项标明“官方行为 / 本项目扩展 / 未经服务端验证”。
> **所有 1.5 新增项都只对着脚本化的假服务器测过，没有连过真实 iLink 服务器**——
> 文末有一份真机验收清单，醒来后照着做即可。

This page records what the bridge does on the wire, which parts follow the
official client, which parts are the bridge's own, and what has and has not
been verified. The protocol's source of truth is Tencent's official plugin,
[`Tencent/openclaw-weixin`](https://github.com/Tencent/openclaw-weixin)
(its `docs/protocol.md` and its TypeScript source). The bridge speaks the bot
protocol only: no WeChat decryption, no desktop automation, no chat-log
cloning.

## How to read the status column

| Status | Meaning |
|---|---|
| **Conformant** | The official client does the same, as its documentation and source show. |
| **Extension** | Behaviour the bridge adds. The wire stays within the official schema (ordinary calls the official client also makes); nothing new is invented on the wire. |
| **Unverified** | Shaped like the official behaviour, but what the *server* does with it has not been confirmed on a real device. Opt-in or kill-switched. |
| **Not done** | Deliberately not implemented; the reason is given in section 3. |

"Verified" below means: covered by the test suite against a scripted fake
server, and checked against the official documentation. It never means "ran
against `ilinkai.weixin.qq.com`" — see section 5.

## 1. The wire

| Call | Official client | Bridge | Status |
|---|---|---|---|
| `POST ilink/bot/getupdates` | Long poll with the `get_updates_buf` cursor; the server suggests `longpolling_timeout_ms` | Same. The client-side timeout is the suggestion plus a margin. The cursor advances in a second phase, after the batch is durably on disk | Conformant |
| `POST ilink/bot/sendmessage` | Text / image / file / video items, `context_token`, a `client_id`, `message_type` 2, `message_state` 2 | Same. The `client_id` is stable across retries, so the server can dedupe; a local ledger dedupes across processes (see section 2) | Conformant |
| `POST ilink/bot/getuploadurl` + CDN | AES-128-ECB upload through the encrypted CDN | Same, including the two encoding traps documented in the code. ECB is a protocol requirement, not an integrity guarantee | Conformant |
| `POST ilink/bot/getconfig`, `sendtyping` | A `typing_ticket` from `getconfig`, then `sendtyping` status 1 / 2 | Same; tickets are cached 9 minutes. Refreshing the indicator every 5 s is section 2 | Conformant |
| `POST ilink/bot/msg/notifystart`, `notifystop` | Sent when the client starts and stops | `ilink.py notify start\|stop`; the daemon sends them when `ILINK_NOTIFY_LIFECYCLE=1`. 10 s call timeout, and the daemon's stop waits at most 3 s | Request shape conformant, **effect unverified**; off by default |
| `get_bot_qrcode`, `get_qrcode_status` (QR login) | POST with `{"local_token_list": []}`; statuses `wait`, `scaned`, `confirmed`, `expired`, `need_verifycode`, `verify_code_blocked`, `scaned_but_redirect`, `binded_redirect`; digits ride on the next poll as `verify_code`; the redirect host takes over polling | Same (POST first, the old GET as a fallback). The digits come from `ilink.py login-pin` (or a terminal) and are never printed. Stricter than the official client in one place: a redirect host is followed only if it is `https`, a bare DNS name under `qq.com` / `wechat.com` (plus `ILINK_HOST_ALLOW`). `ILINK_LOGIN_VERIFY_PIN=1` (or `--verify-pin`) adds `bot_spam_business_data`, the base64 of `{"verify_pin":1}`, to the code request as the official `verifyPin` does, and then never falls back to the body-less GET | Conformant (1.5); whether the server then always asks for the PIN is its decision |
| Request identity | Headers `iLink-App-Id: bot` and `iLink-App-ClientVersion` (the plugin version packed as `0x00MMNNPP`, as a decimal string); `base_info {channel_version, bot_agent}` | Sent on every call: `channel_version` is `2.4.10/wechat2muse-<version>` (the server reads the first three numbers; the rest is a free suffix), `bot_agent` is `wechat2muse/<version>`. `ILINK_CLIENT_IDENTITY=0` restores the exact pre-1.5 wire format | Conformant (1.5) |
| API host | After login, calls go to the `baseurl` the login returned | Same, but only if the saved value passes the same host check as a login redirect; otherwise the default host. `ILINK_BASE_URL` overrides, `ILINK_USE_SESSION_BASEURL=0` ignores the saved host | Conformant (1.5), stricter |
| Error codes | `-14` in `ret` / `errcode` / `code` = session expired; the official client pauses for an hour | `-14` in any of the three fields counts. A streak shorter than an hour is `TOKEN_STALE` (transient: keep polling, do not ask for a re-scan); a longer one is `TOKEN_EXPIRED`; any successful call resets it | Conformant (1.5) |
| Send refusal (`errcode`) | A non-zero numeric `errcode` on `sendmessage`, even with HTTP 200, a zero or missing `ret`, and a `message_id` in the body | A refusal: `SEND_FAILED` (exit 1) or `PROACTIVE_FAILED`, and a keyed send keeps its ledger intent so a retry reuses the `client_id`. `-14` in `errcode` is still session expiry. Only real JSON numbers count; `ret` keeps its own rules | Stricter than 1.5; follows the community fork NewFuture 3.3.1 |

## 2. What the bridge adds on top

None of these changes what is sent for a given message; they decide *which*
ordinary calls are made, and *when*.

**`ilink.py reply`: one answer, several bubbles, one process.** Every bubble
goes through the same `send` / `send-image` / `send-file` / `send-video`
code as before (ledger, intent-before-network, audit log, same-`client_id`
retry). What `reply` adds is the sequencing: one interpreter and one
keep-alive connection for the whole answer, the queue re-checked by the
command itself right before the first bubble leaves (`REPLY_STALE`, exit 4,
when newer messages are waiting), validation of the *whole* reply before any
bubble is sent, and the typing indicator stopped at the end. Keys are
`<message_id>` for one bubble and `<message_id>-N` for several, so re-running
a reply after any crash is safe. *Extension.*

**Long text is cut like the official client does.** The official channel
declares `outbound.textChunkLimit: 4000` and its host sends longer text as
several ordinary messages. `reply` does the same: it counts UTF-16 code units
(what JavaScript's `length` means), cuts at a paragraph, line, sentence or
word boundary in that order of preference, and closes and reopens a fenced
code block that spans a cut so each message renders on its own. The limit is
`ILINK_REPLY_TEXT_LIMIT` (500–20000). `send` and `proactive` never cut.
*Extension; the 4000 comes from the plugin's declared limit — what the server
does with longer text is undocumented.*

**Typing keepalive.** One `sendtyping` makes WeChat show "typing…" for a short
while; the official client repeats it every few seconds while its agent
works. The daemon does the same: every 5 s (`ILINK_TYPING_KEEPALIVE`, 2–60,
`0` / `off` disables) for as long as a batch is waiting or claimed, up to
`ILINK_TYPING_MAX_SECS` (default 300) per batch, and ends the indicator with
a `stop` when the work is done. It only repeats a start the bridge itself made
for that user, never creates one, and gives up after three failures in a row.
Daemon only; the hook-only driver has no keepalive. *Extension; cadence
follows the official client, how long the phone keeps the indicator on its
own is not documented.*

**Instant commands (opt-in).** With `ILINK_INSTANT_COMMANDS=1`, an owner's
message that is exactly `/ping`, `/status`, `/help` or `/echo <text>` is
answered by the bridge during the poll round — one ordinary text message, no
worker woken, no model turn — so the channel can be checked from the chat
itself while Muse is busy or down. The official client answers a few slash
commands the same way before its agent sees them. Anything with extra words,
a quote or media goes to Muse as usual. The reply is keyless on purpose (it
carries a latency, so it cannot be re-sent verbatim) and the message is
recorded as seen the moment it is delivered, so a crash before the cursor
commit cannot answer it twice. This is a deliberate, narrow exception to the
"no slash commands" stance in the README: diagnostics only, default off.
*Extension.*

**Login in one command.** `ilink.py login --new` fetches the QR code, prints
`QR_IMAGE:<path>`, flushes, and waits for the scan with the PIN step,
redirects and QR refreshes the two-step form has. The code's id never leaves
the process, which matters because `qrcode` prints only a prefix of it when
its output is a pipe (on purpose: the id is a login credential). *Extension.*

**Connecting without stalls.** The JSON API goes over a keep-alive pool, so
most calls never connect at all. A call that does have to open a connection
used to hand every address of the host the whole request timeout in turn
(`socket.create_connection`): with 40 s for a poll or a send, one dead
address — a broken IPv6 route, one down member of a multi-address record —
held a message back by up to 40 s. Two changes, only for connections the pool
opens: the connect phase (TCP, plus the TLS handshake for https) is bounded by
`ILINK_CONNECT_TIMEOUT` (10 s) while the request keeps its own timeout, and a
name with several addresses is raced as RFC 8305 describes — families
interleaved, the next attempt after 250 ms or at once when the previous one
failed, first to complete wins, every other socket closed. A host with one
address takes exactly the path `create_connection` takes, and
`ILINK_CONNECT_HEDGE=0` gives back the stock classes. Transport only: what is
sent does not change. The numbers are the runtime defaults of the official
plugin's own HTTP stack (checked on Node 26: undici's connect timeout is 10 s
and Node's `autoSelectFamily` is on). *Extension; exercised on real loopback
sockets, including a listener that drops SYNs, and on a simulated clock for
the exact schedule — never against the real server.*

**Exactly-once sending, owner allowlist, inbound dedupe.** The SQLite send
ledger, `owner.json`, the seen-id store and the two-phase cursor are
bridge-only mechanisms that existed before 1.5 and are unchanged.

## 3. Not done on purpose

| Idea | Why not |
|---|---|
| Tool-progress items (message item types 11 / 12) | The types exist in the protocol and the official plugin sends them while a model calls tools. A live experiment (2026-10, documented in the README) sent them in the official envelope: HTTP 200, empty body, no `message_id`; the server never created a message. Nothing to render. |
| `message_state` 1 (GENERATING) / streaming edits | Present on the type surface; the official plugin never sends it. Nothing confirms the server renders or replaces such a message, and a silent drop would look like a lost answer. |
| Outbound voice | The channel silently drops it (success response, never shown). `send-voice` / `proactive-voice` stay disabled; send audio as a file. |
| Outbound quotes (`ref_msg`) | Tried live in 2026-10: delivered as a plain message without the quote. |
| Reading the owner's own chats, contacts or Moments | The protocol has no such endpoints. |
| The official client's outbound Markdown filter | Measured by running the plugin's own `StreamingMarkdownFilter` (3.0.0-beta-1): it removes the `*` / `_` of any emphasis pair that wraps CJK text, so `把 user_id 改成 account_id 并检查` goes out as `把 userid 改成 accountid 并检查` and `单价*数量 + 运费*2` as `单价数量 + 运费2`; it also drops `#####` / `######` markers and images. Copying it would corrupt identifiers in exactly the technical Chinese replies this bridge exists for. AGENTS.md passes the useful part on as advice (bold, not italics, in Chinese text) and the bridge sends Markdown as written. |
| Real-name authorization (`get_auth_url`, `bot_spam_ticket`) | The official 3.0 betas ask for it only when someone binds a bot that is *not their own*; binding your own account skips it, and that is the only case this bridge has (the person who scans is the person who is served). Not implemented. |
| `SKRouteTag` header / `_cradle_hostname` query parameter | Tencent's routing for its own test environments (`routeTag` in the plugin's config). Nothing to configure for a production account. |
| Scanner-only owner binding | Opt-in, not the default: `ILINK_BIND_SCANNER_ONLY=1` makes the bind window admit only the account that scanned the login QR code (`ilink_user_id` from the confirmation). Any other sender is queued for approval, and a session without that id refuses to open a window (`BIND_NO_SCANNER`). By default the first sender in the window still wins, as before. The strict mode assumes `ilink_user_id` equals the `from_user_id` of that person's messages, which is probably true but not yet seen on a device, so a mismatch shows up as `BIND_TIMEOUT`, never as a wrong owner. `health` prints whether the scanner is one of the owners (`QR login:`); check it after binding. |

## 4. New switches (all optional)

| Variable | Default | Effect |
|---|---|---|
| `ILINK_CLIENT_IDENTITY` | on | `0` restores the pre-1.5 wire format (no identity headers, `base_info` with `channel_version` only) |
| `ILINK_LOGIN_VERIFY_PIN` | off | `1` / `true` / `yes` / `on` (or `--verify-pin` on `qrcode` and `login --new`) asks the server to require the phone PIN at login |
| `ILINK_BIND_SCANNER_ONLY` | off | `1` / `true` / `yes` / `on`: the `bind` window admits only the account that scanned the login QR code; other senders are queued in `unknown_senders.json`. Without a recorded scanned id the window is refused (`BIND_NO_SCANNER`) |
| `ILINK_CHANNEL_VERSION`, `ILINK_BOT_AGENT` | — | Override the declared version string (must start with `N.N.N`) / agent string (sanitised) |
| `ILINK_USE_SESSION_BASEURL` | on | `0` ignores the host the login returned |
| `ILINK_HOST_ALLOW` | — | Extra domains (comma separated) a login redirect or saved host may use, besides `qq.com` and `wechat.com` |
| `ILINK_REPLY_TEXT_LIMIT` | 4000 | Longest text bubble `reply` sends, UTF-16 units, clamped 500–20000 |
| `ILINK_TYPING_KEEPALIVE` | 5 | Seconds between indicator refreshes (daemon), clamped 2–60; `0` / `off` / `false` / `no` disables |
| `ILINK_TYPING_MAX_SECS` | 300 | Longest one batch keeps the indicator lit, clamped 10–3600 |
| `ILINK_INSTANT_COMMANDS` | off | `1` / `true` / `yes` / `on` answers `/ping`, `/status`, `/help`, `/echo` in the bridge |
| `ILINK_NOTIFY_LIFECYCLE` | off | Same words; the daemon sends `notifystart` / `notifystop` |
| `ILINK_WARM_POLL` | 0.25 | Seconds between queue checks while a worker is warm (`ilink-warm-wait.sh`) |
| `ILINK_WARM_HEARTBEAT` | 5 | Seconds between marker refreshes (clamped 1–15; the hook treats a marker as dead after 45) |
| `ILINK_WARM_IDLE`, `ILINK_WARM_TOTAL` | 180, 1800 | Quiet seconds before the warm worker leaves / the cap on one warm session |
| `ILINK_CONNECT_TIMEOUT` | 10 | Seconds a new connection may take to connect (TCP, plus the TLS handshake for https), clamped 1–60; the request keeps its own timeout |
| `ILINK_CONNECT_HEDGE` | on | `0` / `false` / `no` / `off` gives back sequential connecting with no connect bound |

`ilink.py health` prints what the switches resolve to (`features:`), the host
calls go to (`api:`), and whether the account that scanned the QR code is an
owner (`QR login:`). When the hook definition or the resident daemon has
recorded its own feature snapshot, health also prints `hook features:` /
`daemon features:`; a mismatch between them or against the `features:` line is
reported as `feature config drift` (WARN, exit 1). The three informational
lines above never change the verdict.

## 5. Evidence, and its limits

* **Tests.** The full suite (1,478 tests) passes on Python 3.10, 3.11, 3.12
  and 3.13 (Linux, current `cryptography`, `py_compile -W error` clean). The
  `reply` splitter has a property-based fuzz on top of its example tests.
* **Differential runs.** `bench/differential.py` replays 19 scripted
  sessions (every command, every error path, injected server faults) against
  the original 1.3.3 and the 1.4.0 trees and compares stdout, exit codes,
  every request's path, body, header names and protocol-fixed header values,
  and the state files. Each tree pair was run twice: as shipped, and with
  `ILINK_CLIENT_IDENTITY=0`. Every difference is either absent or listed in
  the harness's allow-list with its reason; in the second run the identity
  entries are *not* honoured, so a kill switch that leaked would turn it red
  (a deliberately broken copy does). What 1.5 adds to the list: the
  `api:` / `features:` health lines, one daemon-log line per start, error
  classes in `POLL_ERROR`, the typing-session state file — and, only while
  the switch is on, the identity headers and `base_info`.
* **Mutation testing.** Each new feature's tests were checked by injecting
  defects into `ilink.py` (inverted conditions, dropped lines, swapped
  constants — over 390 in all) and into the harness helpers (29 more),
  confirming a test fails for every one that changes behaviour (equivalent
  mutants, such as base64 against URL-safe base64 for a payload with no `+`
  or `/`, were picked out by hand). A survivor meant a missing test, and
  each one found was fixed.
* **Crash testing.** `bench/chaos.py` kills each command at every crash point
  (every fsync, rename, request, SQLite commit) and checks the exactly-once
  invariants. 1.5 adds a scenario that does this to a three-bubble `reply`
  (text, file, text — 68 crash points). The whole campaign ran on the 1.5
  tree: 244 crash points, none violating, and three 200-message SIGKILL
  storms with every message answered once. The new scenario was itself
  checked with three deliberate defects (bubbles sent without their keys, in
  reverse order, all under one key); each turned it red.
* **Fake server only.** Every wire behaviour above is exercised against a
  scripted fake. **Nothing in 1.5 has been run against the real iLink
  server.** The official behaviour was read from Tencent's plugin; where the
  bridge follows it (identity headers, QR login, `notify`, the 4000 limit,
  the 5 s indicator cadence) it is as right as that reading, and where the
  server's reaction is the open question the table above says *unverified*.
* **Python.** Run locally on 3.10, 3.11, 3.12 and 3.13; the CI matrix is
  3.10 / 3.11 / 3.12 on Linux. The target is POSIX; native Windows lacks
  `fcntl` (see the README's limitations).

## 6. First things to check on a real device

Run these once after upgrading, in this order. Each is cheap, and each has an
off switch if it misbehaves.

1. `python3 ilink.py health` — read `api:` and `features:`; the verdict
   should be OK or the same warnings as before the upgrade.
2. Log in again only if you must: `python3 ilink.py login --new`. If the
   phone asks for digits, the output says `LOGIN_PIN_REQUIRED`; answer with
   `python3 ilink.py login-pin <digits>`. (WeChat has announced that binding
   will require the PIN; `login --new --verify-pin` asks for it now, so the
   step can be rehearsed.)
3. Set `ILINK_INSTANT_COMMANDS=1` where the daemon runs, restart it, and send
   `/ping` from WeChat. Expect `pong ✅` and a delivery latency.
4. Ask Muse for something long (a few thousand characters): expect two or
   more consecutive messages, and `REPLY_SPLIT` in the worker's output.
5. Ask for something slow: with the daemon running, "typing…" should stay on
   until the answer arrives (and go away after it).
6. Optional: `ILINK_NOTIFY_LIFECYCLE=1`, restart the daemon, and look for
   `NOTIFY_START: NOTIFY_OK:start` in `ilink-daemon.log`.

If something is off: `ILINK_CLIENT_IDENTITY=0` puts the wire format back to
1.4's, `ILINK_TYPING_KEEPALIVE=off` stops the refreshes, and unsetting the two
opt-ins returns to the 1.4 behaviour. Please report what the server did.

For the detailed per-feature real-server procedure for typing renewal,
4000-character splitting and `notifystart` / `notifystop` — and an explicit
record that none of them has been verified on a real server from the
development environment — see `docs/REAL_SERVER_VERIFICATION.md`.

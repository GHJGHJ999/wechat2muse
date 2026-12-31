# wechat-ilink-muse-bridge

[![CI](https://github.com/gfydfhcf/wechat-ilink-muse-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/gfydfhcf/wechat-ilink-muse-bridge/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/gfydfhcf/wechat-ilink-muse-bridge)](https://github.com/gfydfhcf/wechat-ilink-muse-bridge/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)

[中文](README.md) | [English](README.en.md) | [日本語](README.ja.md)

**Bring Muse (Meta's personal AI assistant) into WeChat.**

Built on Tencent's official iLink / ClawBot protocol (`ilinkai.weixin.qq.com`).
After a one-time QR-code authorization, your Muse can chat with you inside
WeChat in real time: you message, it replies in seconds — and it can also
push you proactive notifications (deliveries, server alerts, reminders...),
giving you a dual channel of app + WeChat.

The core client `ilink.py` is framework-free — lift it out on its own and you
have a minimal iLink client. The repo also ships two long-polling drivers:
a standalone `daemon.py`, and the Muse hook setup used in production.

<p align="center">
  <img src="docs/demo-chat-1.jpg" alt="Real usage: daily chat and video sending" width="300">
  <img src="docs/demo-chat-2.jpg" alt="Real usage: class push and daily digest" width="300">
  <br><em>Real usage screenshots: daily pushes, everyday chat, video sending (sensitive details redacted)</em>
</p>

## Community adaptations

- [wechat-ilink-grokbot-bridge](https://github.com/JiahaoZhang2001/wechat-ilink-grokbot-bridge) (JiahaoZhang2001) — a Grok Bot adaptation: `ilink.py` untouched, only a driver layer added, waking Grok Bot with signed webhooks

## Quick deploy inside Muse

Send this sentence to your Muse:

```
Use wechat-ilink-muse-bridge to connect WeChat to you: https://github.com/gfydfhcf/wechat-ilink-muse-bridge
```

It will deploy everything itself by following [`AGENTS.md`](AGENTS.md) in the
repo root — you only need to pick up WeChat once, at the QR-scan step.

After login it will ask you to **send the bot a first message within 10
minutes** to bind the owner: the first sender becomes the Owner and
receives a four-part welcome (the fourth asks about subscribing to
release reminders); if nobody messages in time, it reminds
you again and reopens the binding window.

One day-to-day flow worth knowing once deployed: **approving a new
sender**. A message from someone outside the allowlist (say, your own
second WeChat account) is ignored, but the sender's id is recorded in
`data/unknown_senders.json` — the approval queue. To let them in, just
say so in your main chat with Muse: it lists the pending ids with
their sighting counts for your confirmation, then adds the approved one
to `owner.json`, effective from the next poll. Approvals can only come
from the main chat, never from inside a WeChat conversation — that lock
keeps a stranger from talking their way onto the allowlist.

## Features

- **Official protocol, QR-code login** — no reverse engineering, no
  personal-account hacks; everything runs over Tencent's official iLink channel
- **Real-time long polling** — the server holds each `getupdates` request for
  up to 35s and returns the instant a message arrives, so latency is seconds
  (every project in this space does long polling; this repo's parameters and
  backoff strategy are copy-ready)
- **Rapid-fire message merging** — when a user fires off several messages,
  iLink splits them into multiple responses. This repo does a **pre-send
  re-check**: after composing a reply but before actually sending it, it
  glances at the queue once more; anything new gets merged in and answered
  in context — one reply per burst. **None of the SDKs we surveyed do this**;
  bots that answer message-by-message feel mechanical and reply to stale
  context
- **Send images, files & videos** — `getuploadurl` → AES-128-ECB encryption → CDN
  upload → `sendmessage` with a media item. Images, files and videos are
  supported, in reply mode and proactive mode. The protocol has traps
  (two enum/encoding mismatches); they are documented in code comments
- **"Typing…" indicator** — lights up while a reply is being composed
  (`getconfig` for a `typing_ticket` + `sendtyping` to toggle it, ticket
  cached for 9 minutes; in daemon mode it is refreshed every 5 s until
  the batch is done, up to 5 minutes, instead of flashing once), so the
  user can see the bot is alive
- **Proactive push** — undocumented, but `sendmessage` with a cached
  `context_token` can message the user first (with a no-token fallback
  retry if the cached token is stale)
- **Resumable media downloads** — images/files arrive via an encrypted CDN;
  interrupted downloads resume with HTTP Range + exponential-backoff retries
  (on a weak network, restarting a whole image often dies at 90%)
- **No duplicate sends** — a failed send is never blindly retried (the server
  occasionally accepts a message but drops the receipt; a blind retry means
  the user gets two copies)
- **Inbound dedupe** — the server occasionally redelivers the same message;
  poll filters by `message_id` (last 2000 persisted to disk), so one message
  never gets two replies
- **Owner allowlist** — only senders listed in `owner.json` can wake the
  bot (enforced in code; one bridge binds one WeChat account at a time —
  run a separate instance per account for several accounts).
  Anyone else is dropped at poll time — never queued, never waking the
  agent — and their id lands in an approval queue for manual review.
  With no allowlist configured, everyone is denied by default
- **Closed-loop alerting** — bad news *and* good news: token expiry is
  reported once, then hourly; poll failures alert only after 10 continuous
  minutes (no crying wolf over jitter); recovery gets announced; a worker
  stuck for 10+ minutes has its queue recycled and flagged
- **health self-check** — `ilink.py health` shows login age, a live token
  probe, queue backlog and the last poll error in one command, with
  exit codes 0/1/2 for monitoring
- **Token expiry nags once** — on expiry a marker file is written and the
  user is asked to re-scan exactly once
- **Quoted-message restoration** — when you quote a message and ask about
  it in WeChat, the bot sees the quoted original (text or file): poll
  keeps the server's quote reference and a local id-to-original cache
  (30 days / 10k entries, including the bot's own messages). Messages
  from before the cache existed can't be recovered afterwards — the
  server offers no fetch-by-id endpoint
- **Subscription update reminders + one-sentence install** —
  `version-check` queries the upstream latest Release; owners opt in by
  replying "subscribe", notifications go only to subscribed owners once
  per version, and replying "install update" installs the new release
  in the background (verify everything first, then swap, roll back on
  failure, state files untouched)
- **Liveness watchdog** — the hook touches a heartbeat every run;
  `ilink.py watchdog` flags staleness after 30 minutes, a 15-minute
  cron reports the first sighting and the recovery, repeat staleness
  stays silent; a maintenance flag silences it while the bridge is
  intentionally stopped
- **Ops commands** — `rollback` (restore from the newest .bak-*
  backup), `stats` (offline snapshot, no server calls), `preflight`
  (pre-login environment check), `smoke-test` (end-to-end self-check),
  `prune-media` (media retention cleanup), `rotate-chatlog` (monthly
  chatlog archiving); see the cheat sheet below
- **A faster, sturdier core (1.4)** — the send ledger and quote cache
  live in SQLite (the cost of one send no longer grows with the ledger),
  an HTTP keep-alive connection pool, the daemon resumes polling about
  50 ms after a worker claims a batch and can stop at once in the middle
  of a long poll, every timer runs on a monotonic clock; a process
  killed at any write point never loses or repeats a reply. Numbers —
  and the plain truth about where 100× was not reached — are in
  "Performance and reliability (1.4)" below
- **Closer to the official client (1.5)** — every request carries the
  identity the official client declares (`iLink-App-Id` /
  `iLink-App-ClientVersion` headers, `base_info.bot_agent`); QR login
  follows the official flow (POST for the code, the verification digits
  the phone shows, cross-data-centre redirects, "already bound"); the host
  the login returned is used for later calls (domain-allowlisted).
  `ilink.py login --new` fetches the code and waits for the scan in one
  command, so an agent whose output is a pipe can log in. Which parts are
  official behaviour, which are this project's extensions and which are
  unverified on a real device: [`docs/PROTOCOL.md`](docs/PROTOCOL.md)
- **One command per answer (1.5)** — `ilink.py reply`: several bubbles,
  text mixed with images / files, one process and one connection, the
  queue re-checked by the command itself (newer messages → exit 4, so
  Muse merges and answers again), the typing indicator stopped at the
  end; re-running after a crash never duplicates. Long text is cut the way
  the official client does (4000 characters per message, counted in UTF-16
  units) at paragraph and sentence boundaries, with code fences closed and
  reopened across a cut
- **Faster follow-ups, optional instant commands (1.5)** — a warm worker
  looks at the queue every 0.25 s (it used to take up to 5 s); optional
  `/ping`, `/status`, `/help` and `/echo` are answered by the bridge
  itself — no worker woken, no tokens spent, so the channel can be checked
  while Muse is busy or down (off by default; see section "1.5" below and
  "Known limitations")
- **No stall on a dead address (1.5)** — a new connection used to try a
  host's addresses one after another and give each the whole request
  timeout (40 s for a poll or a send), so a single dead address held a
  message up that long. Connecting is now bounded (10 s,
  `ILINK_CONNECT_TIMEOUT`) and a name with several addresses is raced the
  RFC 8305 way — the next address starts after 250 ms, or at once when the
  previous one failed, and the first to answer wins. Connections already
  open are untouched; `ILINK_CONNECT_HEDGE=0` brings the old behaviour back
- **Human-like replies, polished** — replies read like a human texting:
  long sentences are broken into short ones, conclusion first, then
  detail, in plain words with no template phrasing; content that
  naturally segments goes out as 2–3 short bubbles (a reaction, the
  substance, a question), never splitting one sentence across bubbles;
  emotions don't flip abruptly and conversations resume naturally
  after a gap; each reply gets a self-check on tone, length, word
  choice, structure, and emotional directness. Complex technical
  content may keep longer sentences — the short-sentence default never
  overrides accuracy. See the delivery clause in `AGENTS.md`

## Markdown rendering in outbound messages

Text messages the bot sends are rendered as Markdown by the WeChat
client — no need to convert to plain text first (verified in three
rounds of live tests on the Android WeChat client, 2026-10-25):

Renders: multi-level headings, bold, italic (`*...*` and `_..._` both
work, `***...***` is bold italic), inline code, code blocks (with a
language label, a copy button and syntax highlighting), unordered /
ordered / nested lists, links, tables, strikethrough, blockquotes,
horizontal rules.

Does not render: task lists (degrade to bullets with literal `[ ]` /
`[x]`), image syntax (only the alt text survives, no image — use
`send-image` / `proactive-image` to send pictures), formulas (the `$`
delimiters are stripped and the content shows as-is, not as math).

Italic is hard to notice in Chinese text; it was confirmed with English.
Results above are from the Android WeChat client — other clients /
versions may differ.

## How it differs from similar projects

There are already plenty of iLink projects on GitHub: SDKs
([corespeed-io/wechatbot](https://github.com/corespeed-io/wechatbot),
[epiral/weixin-bot](https://github.com/epiral/weixin-bot)) meant to be used
as libraries, and Claude Code bridges
([crazynomad/weixin-claude-bot](https://github.com/crazynomad/weixin-claude-bot))
that turn WeChat into a remote control for a coding tool.

This repo connects **Muse the personal assistant itself** — an assistant with
long-term memory, goals and reminders that reports back proactively — not a
coding CLI or a bare LLM API. So the focus is not library design, but **the
pitfalls a real assistant hits when it lives on WeChat**: burst merging,
duplicate-send prevention, nag-once token expiry, and an at-least-once
queue that may redeliver but never silently loses a message. Steal away.

## Architecture

```
WeChat ──> iLink server ──getupdates long poll──> ilink.py poll
                                                       │ new messages to disk
                                                       ▼
                                               pending queue ──> assistant/worker
                                                       │ merge bursts, compose reply
                                                       ▼
                                               ilink.py send ──> WeChat
Proactive push: any program ──> ilink.py proactive (cached context_token) ──> WeChat
```

Two polling drivers (the hook driver is the production-grade one;
`daemon.py` is an example driver). Only one may run at a time, and
this is now enforced by a shared driver lock
(`ilink-driver.lock` in the hook state dir): the first driver wins
and the latecomer stays quiet — the daemon refuses to start when
the hook heartbeat is fresh, and a hook run that cannot take the
lock exits without polling or waking.

| Driver | Best for | Entry point |
| --- | --- | --- |
| Standalone daemon (example) | any server / VPS | `daemon.py` |
| Muse hook | the Muse runtime (used in production) | `examples/muse-hook/` |

> Note: `daemon.py` is an **example driver**, written to show the protocol
> and the smallest runnable loop. It commits only after handling, so a
> crash or a handler exception mid-burst re-delivers the batch
> (at-least-once; duplicates possible) — it does not promise
> production-grade delivery. For that (durable on-disk queue, crash
> recovery, closed-loop alerting), use the hook driver.

## Production setup: hook + daemon (hybrid) and the maintenance dispatcher

The above is the general picture for the two drivers; this is the
combination actually running in production (since Dec 2026):

**Hybrid split**: `ilink.py daemon` polls around the clock (systemd
service `ilink-daemon`, `Restart=always`) and only polls, lands batches,
lights typing and commits the cursor — it never wakes the worker and
never replies. The hook (`ilink-watch.sh`, about every 5s) skips polling
while the daemon heartbeat is fresh (<60s) and only wakes the worker,
alerts and self-checks. If the daemon dies (lock free), the hook takes
over polling for that round; if the daemon holds the lock but its
heartbeat is stale, the hook only alerts `daemon_stale` and does not
take over. Rollback is stopping the daemon
(`systemctl stop ilink-daemon`) plus removing the dispatcher, and the
hook resumes polling on its next run.

**Shared driver lock**: `ilink-driver.lock` (in the state directory)
enforces "pick one" — whichever driver starts first wins and the other
quietly steps aside; `ilink-watch.lock` only guards the hook against
overlapping with itself. Both drivers must point at the same state
directory for the lock to be shared.

**Maintenance dispatcher**: the bridge's 8 recurring maintenance jobs
are folded into a single cron entry (`ilink-dispatch`, running
`examples/muse-hook/ilink-dispatch.sh` every 2 minutes): keeper every
round, pending watchdog and warm-typing every 5 minutes, liveness
watchdog every 15 minutes, reminder watch every 15 minutes, snapshot
hourly, memory merge daily at 07:54, chatlog rotation on the 1st of the
month. The dispatcher only decides what is due and runs it; it does not
reimplement any subtask. Thinking subtasks print `DUE:<task>` for the
agent to do, then confirm with `--mark-done <task>`. A failed subtask
never blocks the rest of the round (it prints `DISPATCH_FAIL` and the
round continues). New deployments set up only this one cron — do not
create 8 separate jobs; existing deployments migrate per `AGENTS.md`
§2.5 (create the dispatcher first, verify one round, then delete the
8 old jobs).

**Keeper** (`ilink-keeper.sh`, called every round by the dispatcher):
restores a missing unit from the home backup and starts it, starts an
inactive service, and alerts `KEEPER_WAKE` via cron output when a batch
sits in pending over 60 seconds with nobody claiming it and no warm
worker on duty. Touch `ilink-daemon-off` to pause recovery. The systemd
unit template is `examples/muse-hook/ilink-daemon.service`; keep an
edited copy next to the data dir — `/etc` does not survive a VM
replacement, and a lost unit is restored from backup by the keeper /
cron anchor.

**systemd egress note**: a systemd service does not inherit the agent
shell's proxy environment, so the daemon needs direct egress. If
polling keeps failing with `POLL_ERROR:<urlopen error
[SSL: WRONG_VERSION_NUMBER] wrong version number>` while hooks and
manual commands on the same machine poll fine, the proxy environment
never reached the unit. Two fixes: add no-auth proxy variables to the
unit explicitly (`Environment=https_proxy=http://<no-auth proxy>`,
all four http/https upper/lowercase lines; never put an authenticated
proxy URL with a password in a unit file), or start the daemon from
the agent shell instead (nohup background process) with the dispatcher
running an idempotent starter every round to keep it alive (see issue
#25; touch `ilink-daemon-off` to pause the keeper's systemd-unit
restore so the two drivers don't fight).

**Feature switches and config drift**: a systemd unit does not inherit
the hook definition's environment either. Any `ILINK_*` switch enabled
for the hook (`ILINK_INSTANT_COMMANDS`, `ILINK_NOTIFY_LIFECYCLE`,
`ILINK_TYPING_KEEPALIVE` / `ILINK_TYPING_MAX_SECS`,
`ILINK_REPLY_TEXT_LIMIT`, `ILINK_CLIENT_IDENTITY`) must be repeated in
the unit's `Environment=` lines (see the commented template), or the
feature silently falls back to its default once the daemon takes over.
The hook and daemon each record the switches they actually resolved in
the state dir; `ilink.py health` compares the hook definition, the
daemon and its own process and warns `feature config drift` (exit 1)
when they disagree.

Details: `examples/muse-hook/README.md` and `AGENTS.md` §2, §2.5, §4.

## 1.5: closer to the official client, better for talking to Muse

1.5 does two things: it **brings the bridge's wire behaviour closer to
Tencent's official client** (`Tencent/openclaw-weixin`), and it **smooths the
path "you message → Muse works → it answers"**. The item-by-item table of
what is official behaviour, what is this project's extension and what is
unverified on a real device is in [`docs/PROTOCOL.md`](docs/PROTOCOL.md).

**What you notice**

| You notice | How |
|---|---|
| Follow-ups are picked up sooner | a warm worker looks at the queue every 0.25 s (it used to take up to 5 s); `reply` sends all bubbles from one process over one connection |
| "Typing…" no longer flashes once and dies | the daemon refreshes it every 5 s until the batch is done (up to 5 minutes, then it cancels it) |
| Long answers are neither cut off nor refused | `reply` cuts at the official client's 4000 characters per message (UTF-16 units), at paragraph and sentence boundaries; a fenced code block that spans a cut is closed and reopened |
| No answers to a stale question | `reply` re-checks the queue itself before sending; newer messages mean exit code 4 and Muse merges and answers again |
| The channel can be checked while Muse is busy or down | optional `/ping`, `/status`, `/help`, `/echo`: the bridge answers, no worker is woken, no tokens spent |

**Wire conformance**: every request carries the identity the official client
declares (`iLink-App-Id`, `iLink-App-ClientVersion`, `base_info.bot_agent`;
`ILINK_CLIENT_IDENTITY=0` restores the pre-1.5 wire format); QR login follows
the official flow (POST for the code, the digits the phone shows, redirects
to another data centre, "already bound"); the host the login returned is
used for later calls (domain-allowlisted); `-14` counts in any of `ret` /
`errcode` / `code`; the official `notifystart` / `notifystop` exist.

**New commands**

```bash
python3 ilink.py login --new         # one command: print the QR image path, then wait for the scan (works on a pipe)
python3 ilink.py login --new --verify-pin   # same, but ask the server to require the phone PIN (also on `qrcode`)
python3 ilink.py login-pin <digits>  # when the phone shows digits: hand them to the waiting login
python3 ilink.py reply <owner_id> --key <message_id> <<'EOF'   # answer in one go: several bubbles, text + media
first part
<<<bubble>>>
second part
<<<image:/path/to/chart.png>>>
EOF
python3 ilink.py notify start|stop   # send the official start/stop notification by hand (best effort)
python3 ilink.py health              # now also prints api: / features: / QR login: lines (verdict unchanged)
```

**New switches** (all optional)

| Variable | Default | Effect |
|---|---|---|
| `ILINK_INSTANT_COMMANDS` | off | `1` enables `/ping` `/status` `/help` `/echo` |
| `ILINK_TYPING_KEEPALIVE` / `ILINK_TYPING_MAX_SECS` | 5 / 300 | seconds between indicator refreshes (2–60, `0` / `off` disables) / longest one batch keeps it lit |
| `ILINK_REPLY_TEXT_LIMIT` | 4000 | longest text bubble `reply` sends (500–20000, UTF-16 units) |
| `ILINK_NOTIFY_LIFECYCLE` | off | `1` makes the daemon send `notifystart` / `notifystop` |
| `ILINK_WARM_POLL` / `ILINK_WARM_HEARTBEAT` | 0.25 / 5 | seconds between queue checks / marker refreshes of a warm worker |
| `ILINK_CLIENT_IDENTITY` | on | `0` restores the pre-1.5 wire format |
| `ILINK_LOGIN_VERIFY_PIN` | off | `1` asks the server to require the phone PIN at login (the official client's `verifyPin`); WeChat has announced it will require the PIN when binding |
| `ILINK_BIND_SCANNER_ONLY` | off | `1` makes the `bind` window admit only the account that scanned the login QR code; other senders are queued for approval. Without a recorded scanned id the window is refused (`BIND_NO_SCANNER`) |
| `ILINK_CONNECT_TIMEOUT` | 10 | seconds a new connection may take to connect (TCP, and TLS for https), 1–60; the request keeps its own timeout |
| `ILINK_CONNECT_HEDGE` | on | `0` goes back to connecting address by address with the whole request timeout |

**The plain truth**: all of 1.5's new wire behaviour was tested **against a
scripted fake server only — never the real iLink server**. Official behaviour
was implemented from Tencent's documentation and source; how the server
reacts to text over 4000 characters, to `notifystart` / `notifystop` and to a
refreshed "typing…" is only knowable on a real device. The end of
[`docs/PROTOCOL.md`](docs/PROTOCOL.md) has a six-step device checklist, and
every item has an off switch. On testing: the full suite (1,478 tests) passes
on Python 3.10 through 3.13; each new feature was also mutation-tested (over
390 defects injected into `ilink.py`; every one that changes behaviour was
confirmed to fail at least one test, the equivalent ones were picked out by
hand); and the differential harness described under "How it was verified" now
compares request headers too and was run against both the original 1.3.3 and
1.4.0, with the client identity on and with `ILINK_CLIENT_IDENTITY=0` — in the
second run the old wire format is back, and a deliberately leaking switch
turns that run red. The crash campaign (`bench/chaos.py`) was run again on
the 1.5 tree with a new scenario that kills `reply` at each of its 68 crash
points: 244 crash points in all, plus three 200-message SIGKILL storms, and
not one reply lost or repeated.

## Performance and reliability (1.4)

1.4 went through the bridge's foundations again: state storage, the network
layer, the daemon's main loop, crash recovery. The goal was a single one:
**external behaviour unchanged to the byte, only faster and sturdier**.
"Unchanged" is not taken on trust — it is checked by controlled experiments
(see "How it was verified" below).

### What changed

- **The send ledger and the quote cache moved to SQLite**
  (`send_ledger.db`, `quote_cache.db`; WAL + `synchronous=FULL`). 1.3 read
  the whole ledger (keys kept up to 30 days) into memory, changed one row
  and rewrote everything for every single reply, so the cost grew linearly
  with the ledger; now only the one key is read and written, a constant
  cost. The old JSON files are imported once on first use (the original is
  renamed to `.migrated`, never deleted); `ilink.py rollback` exports the
  database back to the old JSON before restoring older code;
  `ilink.py ledger-dump [--key <id>]` prints the ledger in the old JSON
  shape for inspection and rollback.
- **HTTP keep-alive connection pool**: the resident daemon's poll /
  typing / commit requests reuse one (TLS) connection instead of
  handshaking each time (new connections per request: 1.0 → 0.06).
- **"Typing…" moved off the critical path**: the indicator is decoration,
  yet 1.3 put its two network round trips (`getconfig` + `sendtyping`)
  between landing a batch and committing its cursor, so on a slow link
  every message waited for them; now one background thread sends it and
  the main loop commits as usual (at a link RTT of 40 ms the cursor commit
  went from 213.6 to 15.4 ms).
- **A daemon that reacts faster**: it resumes polling about 50 ms after a
  worker claims a batch (1.3 slept a fixed 2 s); SIGTERM / SIGINT end it
  at once even in the middle of the ~35 s long poll (that round has fetched
  nothing yet, so abandoning it loses nothing) — 1.3 waited for the poll to
  return, `systemctl restart` no longer does.
- **Every "how long" runs on a monotonic clock**: the 10-minute binding
  window, the login wait, retry budgets, the daemon's timeouts. A wall-clock
  step (NTP, a VM resume) can no longer stretch or cut the binding window —
  `AGENTS.md` says "never widen it", and the code now guarantees it.
- **Crash safety**: with the process killed before and after every fsync,
  rename, request sent and reply received, and SQLite commit, no reply is
  lost and none is repeated (a retry reuses the same `client_id`). Temp
  files `*.tmp-<pid>-*` left by a killed writer are swept when the daemon
  starts (`SWEPT_TMP` in its log).
- **Hostile input no longer crashes it**: odd-shaped JSON from the server,
  lone surrogates in a message, argv / stdin that is not valid UTF-8 — 1.3
  raised a Python traceback or silently dropped data, now each is handled
  cleanly; the send side gains `SEND_TEXT_INVALID` (same family as
  `SEND_TEXT_EMPTY` / `SEND_TEXT_LOOKS_LIKE_FLAG`: refused, never retried,
  one `refused` audit line).

### Measured

Environment: WSL2 / ext4 / Python 3.10 / 12 cores; a local mock server (the
real iLink server is never contacted); 1.3.3 and 1.4 run in turn on the same
machine with the same scripts (`bench/`). Hot state = a send ledger of
15 000 keys, a quote cache of 10 000 entries, 2000 seen ids (production scale).

| Scenario | 1.3.3 | 1.4 | Speed-up |
| --- | ---: | ---: | ---: |
| message arrives → on disk (daemon, direct link) | 61.1 ms | 5.5 ms | 11× |
| message arrives → cursor committed (link RTT 40 ms) | 213.6 ms | 15.4 ms | 14× |
| message arrives → cursor committed (direct link) | 73.6 ms | 16.5 ms | 4.5× |
| "typing…" lit (direct / RTT 40 ms) | 65.2 / 205.1 ms | 8.2 / 52.6 ms | 8× / 3.9× |
| one `poll` + `commit` round | 65–72 ms | 9.3–10.0 ms | 6.6–7.7× |
| CLI `ilink.py send`, ledger of 15 k keys | 346.5 ms | 95.0 ms | 3.6× |
| same, 100 k keys | 1504 ms | 92.6 ms | 16× |
| same, 500 k keys | 7320 ms | 100.3 ms | 73× |
| one in-process send, ledger of 15 k keys | 267 ms | 3.0 ms | 88× |
| same, 100 k keys | 1461 ms | 3.1 ms | 477× |
| same, 500 k keys | 7188 ms | 3.3 ms | 2200× |
| `ilink.py send` peak memory, 500 k keys | 656 MiB | 35 MiB | 18.6× |
| 2000-message burst landed | 80.6 ms | 58.0 ms | 1.4× |
| 32 MiB file send / receive | 241 / 212 ms | 179 / 168 ms | 1.4× / 1.3× |
| cold start (process start + imports) | 68.2 ms | 71.4 ms | on par |

Sustained load (`bench/soak.py`: 90 s, on average 4 messages/s plus one
burst of 50 at second 30, link RTT 20 ms; all 410 messages answered, zero
violations):

| Metric | 1.3.3 | 1.4 | Speed-up |
| --- | ---: | ---: | ---: |
| message → claimable by the worker, p50 / p99 | 1292 / 5592 ms | 22 / 277 ms | 58× / 20× |
| message → cursor committed, p50 / p99 | 1370 / 5668 ms | 19 / 192 ms | 73× / 30× |
| message → reply delivered, p50 / p99 | 1527 / 5840 ms | 177 / 435 ms | 8.6× / 13× |
| daemon CPU per message | 10.5 ms | 4.5 ms | 2.3× |
| worker CPU per reply | 303 ms | 84 ms | 3.6× |
| connections / requests | 214 / 214 | 327 / 977 | — |

### Where 100× was not reached, and why

What got past 100× is the **cost that grows with state size** (the bigger the
ledger the slower 1.3 gets, 1.4 stays flat: from 100 k keys the in-process
send is over 100× faster). The **daemon's reaction latency** improved
58–73× (median). Everything else ran into a floor; each one is spelled out, no
excuses invented:

- **One CLI `ilink.py send` (≈ 93 ms)**: about 70–80 ms of that is starting
  the Python interpreter, importing the standard library and compiling this
  ~9.5k-line single-file script — 1.3 pays it too (cold start 68 ms vs
  71 ms, on par). The algorithmic part went from "linear in the ledger" to
  constant, so the bigger the ledger the bigger the gain (15 k: 3.6×,
  100 k: 16×, 500 k: 73×), but at the 10–20 k keys typical in production the
  ceiling is process start-up. The hooks (`ilink-watch.sh`, `ilink-dispatch.sh`)
  now start the same single file through runpy, from the directory that
  `ILINK_CLIENT` points to. CPython caches its bytecode, so the per-call compile
  is gone. Start-up alone, for a command that exits at once (WSL): about 123 ms
  as a script, about 59 ms from the hooks. The single file and the "replaced
  whole by `update-to`" contract are unchanged. A manual `python3 ilink.py …`
  still runs as a script and compiles each time. Going further means a resident
  service.
- **Durable commit (`poll` + `commit` ≈ 10 ms)**: one durable commit needs
  at least 3 fsyncs (staging → seen ids → cursor) at 1.2–3.5 ms each. Going
  lower means giving up "write to disk first, then advance the cursor" —
  the no-message-lost guarantee — so it is not done.
- **Media transfer (1.3–1.4×)**: bound by AES-128-ECB and md5 bandwidth, not
  by Python code.
- **A 2000-message burst (1.4×)**: JSON parsing and per-batch persistence.
- **"Typing…" on a slow link (3.9×)**: the `typing_ticket` has to be fetched
  with `getconfig` before the indicator can light — one network round trip
  the protocol dictates.
- **End-to-end reply (8.6×)**: the floor is the worker's single
  `ilink.py send` process (≈ 160 ms) plus the network round trips.
- **One-time cost**: the old JSON ledger is imported on first use, about
  12 µs per key (100 k keys ≈ 1 s, 500 k ≈ 6 s; memory grows with the ledger
  size meanwhile), and only once.

### How it was verified

- **Unit tests**: 932 (`python3 -m unittest discover -s tests`), all green on
  Linux.
- **Differential testing** (`bench/differential.py`): the same scripted
  sessions — every command, every error path, assorted server faults — run
  against 1.3.3 and 1.4, comparing stdout, exit codes, the request sequence
  on the wire and the state left on disk: of 19 scenarios, 17 are
  byte-identical and 2 differ only in documented, reasoned ways (the
  `ALLOWED` list, one reason per line) — that was the comparison when 1.4
  shipped; from 1.5 on the harness also compares request headers, which
  shows one more documented 1.4 difference (the keep-alive pool no longer
  sends urllib's `Connection: close`), and the 1.5 runs are described in
  the 1.5 section above. In the hostile-input scenario 1.3.3
  breaks the contract in 32 of 53 steps (a traceback, silently dropped data,
  no audit line…); 1.4 in none.
- **Crash testing** (`bench/chaos.py`): the command is killed at every crash
  point (send 21, send on a previous release's ledger with migration 31,
  proactive 21, file send 27, commit 8, one daemon round 66 — 174 in all),
  then random SIGKILL storms (daemon and sender processes killed at random,
  the server randomly dropping / answering 500 / swallowing replies /
  answering `ret=-2`; 200 messages each, including with the machine
  saturated by CPU and synchronous disk writes): not one reply lost, not one
  repeated.
- **Soak and scaling** (`bench/soak.py`, `bench/scaling.py`): 90 s of
  sustained load, 410/410 answered, zero violations, daemon memory slope
  0 KiB/min; ledgers from 1 k to 500 k keys.
- **The tests themselves were put through the wringer**: every new test
  group and harness got mutation testing (a defect injected into a
  throwaway copy to see whether the tests catch it): all 93 defects caught.

How to run these harnesses, and the house rules for them, are in
`CONTRIBUTING.md` ("Performance and robustness harnesses").

## Quick start

```bash
pip install -r requirements.txt

# 1. QR login, in one command: prints a QR image path (scan it with
#    WeChat), then waits for the scan. If the phone shows verification
#    digits, hand them over with `ilink.py login-pin <digits>`.
python3 ilink.py login --new           # session saved to data/session.json
#    The old two steps, `qrcode` + `login <qrcode-id>`, still work, but
#    `qrcode` prints only a prefix of the id when its output is piped (the
#    id is a login credential, on purpose) — use --new in scripts.

# 2. Bind the owner (required): open the 10-minute binding window, then
#    send the bot any message. The first sender becomes the Owner and
#    gets a four-part welcome confirming the binding (the fourth asks
#    about subscribing to release reminders); on BIND_TIMEOUT
#    just run the command again to reopen the window.
python3 ilink.py bind

# 3. Start long polling (--echo is a demo handler: parrots everything back)
python3 daemon.py --echo

# Now send the bot a couple of WeChat messages in a row —
# you'll get a single merged reply
```

To have an LLM write the replies (any OpenAI-compatible API: OpenAI,
DeepSeek, Qwen, Moonshot, a local Ollama, ...), use `--llm` mode instead —
configuration is all environment variables:

```bash
LLM_API_KEY=sk-... python3 daemon.py --llm
# optional: LLM_BASE_URL (default https://api.openai.com/v1),
#           LLM_MODEL (default gpt-4o-mini), LLM_SYSTEM_PROMPT
```

`--llm` is an example handler: per-user context of the last 10 messages,
stdlib only. For an agent setup with tools and long-term memory, see
`examples/muse-hook/`.

Docker works too — this route is mainly for **self-hosting on your own
VPS / NAS**: run the standalone `daemon.py` on a server around the clock,
independent of a Muse environment. (Deploying inside Muse uses the
AGENTS.md route above — no Docker needed, and Muse sandboxes usually
don't have Docker anyway.) Session and media persist in the `./data` volume:

```bash
docker compose run --rm bot python3 ilink.py login --new   # QR login, once
docker compose run --rm bot python3 ilink.py bind          # message the bot within 10 min to bind the owner
docker compose up -d                                       # --echo by default
```

Command cheat sheet:

```bash
python3 ilink.py login --new [wait_secs]                # log in in one command: QR image, then wait for the scan (default 300 s)
python3 ilink.py login-pin <digits>                     # hand the digits the phone shows to a waiting login
python3 ilink.py bind                                   # bind the owner (10-min window, first sender wins)
python3 ilink.py poll                                   # fetch one round of new messages (JSON)
python3 ilink.py reply <user_id> --key <id> -           # answer in several bubbles at once (body via stdin; `<<<bubble>>>` splits, `<<<image:PATH>>>` sends a picture)
python3 ilink.py send <user_id> <context_token> -       # reply (body via stdin)
python3 ilink.py proactive <user_id> -                  # proactive push (body via stdin)
python3 ilink.py typing <user_id> <start|stop>          # show/cancel "typing…"
python3 ilink.py notify <start|stop>                    # the official start/stop notification (best effort; the daemon sends it only with ILINK_NOTIFY_LIFECYCLE=1)
python3 ilink.py send-image <user_id> <ctx> <image>     # reply with an image
python3 ilink.py send-file <user_id> <ctx> <file>       # reply with a file
python3 ilink.py send-video <user_id> <ctx> <video>     # reply with a video
python3 ilink.py proactive-image <user_id> <image>      # proactively push an image
python3 ilink.py proactive-file <user_id> <file>        # proactively push a file
python3 ilink.py proactive-video <user_id> <video>      # proactively push a video
python3 ilink.py version-check [--notify]              # check upstream latest Release (--notify: subscribed owners only)
python3 ilink.py subscribe <owner_id>                  # opt in to update reminders
python3 ilink.py unsubscribe <owner_id>                # opt out of update reminders
python3 ilink.py update-to <tag> [--hook-dir <dir>]    # install a Release tag (two-phase, rolls back on failure)
python3 ilink.py rollback [--hook-dir <dir>]           # restore from the newest .bak-* backup
python3 ilink.py watchdog [--max-age-mins N]           # hook heartbeat watchdog (default 30 minutes)
python3 ilink.py stats                                 # offline snapshot (no server calls)
python3 ilink.py ledger-dump [--key <id>]              # print the send ledger in the old JSON shape (inspection / rollback)
python3 ilink.py preflight                             # pre-login environment check
python3 ilink.py rotate-chatlog                        # archive past-month chatlog lines
python3 ilink.py prune-media [--dry-run]               # media retention cleanup (default 30 days + 500MB)
python3 ilink.py smoke-test [--no-send]                # end-to-end self-check
```

The data directory defaults to `./data/` and can be overridden with the
`ILINK_DATA_DIR` environment variable.

## Known limitations (the fine print, up front)

- **Outbound voice bubbles don't work (upstream limitation, awaiting
  official support)**: the bot can *receive* voice messages (with WeChat's
  transcript attached), but *sending* them is silently dropped server-side
  by the iLink channel — the API returns success, yet the message never
  renders in the client. Reproduced by this project and several
  independent SDKs. This is a limitation of Tencent's channel, not of
  this implementation; it has been requested in Tencent's official repo
  (Tencent/openclaw-weixin #91, #282) and remains unimplemented. The
  full SILK pipeline still ships in this repo (the item builder), but
  `send-voice` / `proactive-voice` are disabled: the channel silently
  drops voice while the API reports success, so leaving them open would
  be a false success; they will be re-enabled once the channel delivers
  voice. Until then, audio can still be delivered as a file or video message.
- **Tool-call progress messages don't go through (defined by the
  protocol, ignored by the channel)**: the iLink protocol does define
  these — message types 11 (`tool_call_start_item`) and 12
  (`tool_call_result_item`) — and Tencent's official plugin sends one
  each time the model calls a tool (a start message and a result message
  carrying the tool name and a completed/failed/blocked status), meant
  to render as "calling tool X…" progress in WeChat. Tested (Oct 2026):
  sending them exactly as the official `reply-progress-sender.ts`
  constructs them, with the envelope matching the official `send.ts`
  field by field (message_type=2, message_state=2, tried with and
  without run_id), the server answered HTTP 200 both times but with an
  empty body and no message_id; the same envelope carrying plain text
  returned a message_id normally. Conclusion: the server never creates
  a message for this item type, so the client has nothing to render —
  this is the channel not accepting them, not the client failing to
  display them. Unlike outbound voice (API reports success, client
  never renders), tool progress fails one step earlier: no message is
  created at all. No workaround for now; while the worker is busy, the
  "typing…" indicator remains the only progress signal.
- **Outbound quotes don't work (channel-side, tested)**: the bot can
  restore messages you quote (local quote cache), but it cannot send a
  quoted reply itself. Tested (Oct 26, 2026): adding `ref_msg` to
  sendmessage in both shapes seen on the inbound side (nested
  `message_item.msg_id` and flat `msg_id`) — the server returned a
  message_id and delivered both times, but WeChat rendered them as plain
  messages with no quoted original above. No quote field exists in the
  sendmessage structures of three independent SDKs either. Conclusion:
  the outbound message schema has no quote concept at all — this is not
  a formatting issue. Inbound and outbound are asymmetric: inbound full
  quotes carry only the quoted msg_id (svr_id is just a fallback lookup
  for refs that carry only svr_id), while outbound has no corresponding
  field. This project therefore does not implement outbound quoting, and
  does not fake it by pasting the original text into the message body.
- **Session lifetime is uncertain**: early community reports suggested
  roughly 24 hours, but in production a single login here has stayed valid
  for 60+ days (Dec 2026); it may vary by account. Expiry means a human has
  to re-scan the QR code (this repo only implements "notify once" —
  re-scanning is still manual).
- **Proactive push depends on a cached context_token that expires in about a day**: the token only arrives with inbound messages, its TTL is undocumented, and production measures about a day (not exactly 24 hours). After expiry, proactive pushes fail (`ret=-2`); the no-token fallback retry and fetching a fresh token with an empty-cursor `getupdates` have both been tested and do not work — the push only recovers after the owner sends any WeChat message and the next poll refreshes the token. No re-scan needed.
- **Bots only see messages sent to the bot**: iLink is a separate bot
  identity. It cannot see your main account's messages, contacts, or
  Moments — the official protocol simply has no such endpoints. Anyone
  claiming otherwise is using a reverse-engineered protocol (with ban risk).
- **Your egress network needs to be stable**: cross-border links
  occasionally cut long-polling connections; the client must back off and
  reconnect (handled here — `POLL_ERROR` lines in the log are regulars and
  harmless).
- **Updates: code auto-upgrades, the contract (AGENTS.md) does not**:
  after subscribing to release reminders, a new release brings a WeChat
  notification with a summary, and replying "安装更新" installs the new
  ilink.py and hook scripts in the background (verify everything first,
  then swap everything, roll back on failure, state files never
  touched). But AGENTS.md currently cannot auto-upgrade and must be
  changed manually — whenever a release changes the contract, the
  updater downloads the new AGENTS.md to AGENTS.md.new in the deployment
  directory for reference, and the post-update message says so
  explicitly. Only release tags are installed, never the latest code on
  main, and never from an arbitrary URL.
- **In-chat slash commands: mostly not implemented, with one exception
  that is off by default**: unlike Telegram, WeChat shows no command menu
  when you type `/` — a slash command is just plain text with no discovery
  entry point. The bot is an LLM, so natural language already covers the
  same intents ("how are you doing?", "forget what I said above"); actions
  that must execute exactly (subscribe/unsubscribe/install update) use
  exact keyword matching instead of slashes. The one exception is four
  optional diagnostic commands since 1.5 (`/ping`, `/status`, `/help`,
  `/echo`; only with `ILINK_INSTANT_COMMANDS=1`): their whole value is
  answering while Muse is busy or down, which an LLM cannot do. The message
  must be exactly one of them; anything with extra words, a quote or media
  goes to Muse as usual.
- **The new wire behaviour of 1.5 has not been verified against the real
  server**: the identity headers, QR login's PIN and redirects,
  `notifystart` / `notifystop`, the 4000-character cut and the 5-second typing
  refresh follow the official plugin's documentation and source and were
  tested against a scripted fake server, never the real iLink server. What the
  server does with text over 4000 characters is undocumented; whether
  `notifystart` / `notifystop` does anything server-side, and how long the phone
  keeps "typing…" on its own, are unknown too. Each item has an off switch;
  see [`docs/PROTOCOL.md`](docs/PROTOCOL.md).
- **The typing refresh exists only in daemon mode**: the hook-only driver has
  no resident process to repeat it, so there a long answer still flashes the
  indicator once (`reply` cancels it when it finishes).
- **Platform: Linux / macOS (POSIX) is the target, Windows runs only part
  of it**: the driver lock and the other file locks need `fcntl`, which
  native Windows lacks — the locks degrade, `ilink.py daemon` refuses to
  start (`DAEMON_LOCK_ERROR`), and about 50 tests in the suite need POSIX.
  On Windows use WSL, or treat it only as a place to run one-shot commands
  such as `qrcode` / `login`. `.gitattributes` pins every text file to LF, so
  a Windows clone (even with `core.autocrlf=true`) still gives shell scripts
  that bash accepts. CI runs on Linux only (Python 3.10 / 3.11 / 3.12).

## Incident log: the night the bot sent "--key"

At 00:11 on Oct 27, 2026, the owner told the bot good night before bed
("a 醇我涂完了，我要睡觉了，晚安" — night routine done, off to sleep).
The bot meant to reply "涂完就好，晚安，好好睡" (nicely done, good
night, sleep well). What actually arrived was this:

  <img src="docs/key-incident.jpg" alt="Screenshot of the bot replying '--key' to the owner's good night" width="300">

What happened: the worker dropped the `-` text placeholder while
assembling the send command, so the dedup flag `--key` slid into the
text slot — and the bridge, which validated nothing about the text,
sent it verbatim. The guard added afterwards: send/proactive now
validate the text before any API call, and empty text or text starting
with `--` is refused outright and only logged as refused. A malformed
call now fails loudly instead of delivering a flag as a message.

## Security notes

`data/session.json` is a **login credential**, equivalent to a password: keep
it local, it is already in `.gitignore`, and **never commit or share it**.
The same goes for chat logs and the contacts cache.

**Owner allowlist (enforced in code)**: `owner_ids` in `data/owner.json`
is the only set of senders that can wake the bot (`owner_id` is the
primary). Note: one bridge binds one WeChat account at a time — listing
several accounts in `owner_ids` does not bring a second one online;
scanning with a second account drops the first. Run a separate instance
per account. Anyone else's messages
are dropped at poll time: never queued, never waking the agent, never
written to the contacts cache, media never downloaded. The sender's id
is only recorded in `data/unknown_senders.json` for manual approval.
With no `owner.json` at all, **everyone is denied** — complete step 2 of
the quick start (`bind`) first. The binding window is a setup-time,
10-minute affair — never leave one open unattended.

## Acknowledgments

The human-like reply polish borrows ideas — not code — from the
following projects (what was *not* taken is noted too, so nobody
mistakes this for a copy):

- [ElmerAlan-an/human_chat_operit](https://github.com/ElmerAlan-an/human_chat_operit) — short colloquial sentences, a reply self-checklist, anti-repetition; its slash-command system and persona roleplay were not adopted
- [oaa529/zhichi](https://github.com/oaa529/zhichi) — a realism engine's message splitting, typing rhythm, and emotional continuity; its deliberate typos and take-backs were not adopted
- [huihuihenqiang/WeClone-llm](https://github.com/huihuihenqiang/WeClone-llm) — sentence-by-sentence replies; its hard punctuation splitting (which strips punctuation) was not adopted
- [Napus-BackendDev/GenieAi-ChatBOT](https://github.com/napus-backenddev/genieai-chatbot/blob/HEAD/CLAUDE.md) — separator-based bubble splitting plus length-scaled pauses in its dispatcher; the pause tiers are not implemented yet, reference only
- [freestylefly/openclaw-wechat](https://deepwiki.com/freestylefly/openclaw-wechat/4.5-reply-dispatcher) — Reply Dispatcher chunking and delivery timing
- [molang163/chinese-natural-reply](https://github.com/molang163/chinese-natural-reply) — conclusion first, plain language, no defensive hedging
- [speak-human-tw](https://www.typingmind.com/skills/raymondhou0917-speak-human-tw) — facts first, then de-AI the wording, then add human flavor
- [Treasure-hub-agent/ai-with-u](https://github.com/Treasure-hub-agent/ai-with-u) — time-gap awareness: resume naturally after a night or days away
- [kroxchan/xinyi](https://github.com/kroxchan/xinyi) — an emotion state machine (no abrupt emotional flips, negative tones fade slowly, gradual transitions) and a five-dimension authenticity self-check; its learn-a-person / decrypt-chat-history approach was not adopted

The protocol itself comes from Tencent's official iLink / openclaw-weixin
ecosystem. WeChat decryption, desktop automation, and chat-history
fine-tuning clones were all deliberately not used.

## License

MIT

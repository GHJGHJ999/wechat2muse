# 1.5 real-server verification checklist

**Status: NOT DONE.** The 1.5 wire features were implemented against Tencent's
`openclaw-weixin` reference and exercised with a scripted fake server only.
No real iLink credentials (`session.json` / `contacts.json` / `owner.json`),
no `ILINK_BASE_URL` pointing at a live server and no daemon logs were present
in the environment where this change was prepared, so **no real-server test
was run and no real-server result is claimed**. Anything below marked
"needs real server" must be executed by the owner on their bound deployment
before enabling the relevant feature in production.

All three features have a conservative off switch; keep them off until the
corresponding step passes.

## Safety rules for the manual run

- Use only the already bound owner account (`owner.json`). Never push to
  stranger ids (and note that `ILINK_SEND_ALLOWLIST` now defaults to
  `@owners`, so unintended recipients are refused anyway).
- Do not run `bind --force` or `login --new` unless you actually intend to
  re-bind or re-login: a fresh QR login invalidates the current session.
- Redact `session.json`, `contacts.json` and log tokens before sharing logs.
- Run each step once, wait for the observed evidence, then decide the switch.

## Step 0 — preconditions

```bash
python3 ilink.py health --offline     # expect OK; owners: 1 allowlisted
python3 ilink.py health               # live probe; expect OK
```

Confirm `ILINK_SEND_ALLOWLIST` is set to the owner id (or left at the
`@owners` default) and that `features:` in `health` shows the switches you
intend to test. If `context_token: expired` appears, send one short WeChat
message to the bot first to refresh it.

## Step 1 — typing 5-second renewal

Switch: `ILINK_TYPING_KEEPALIVE` (default `5`, range 2–60; `0` / `off`
disables), `ILINK_TYPING_MAX_SECS` (default `300`). On by default in daemon
mode from 1.5; this has **not** been verified against the real server.

1. Run the hybrid daemon (`ilink.py daemon` or the systemd unit) with
   `ILINK_TYPING_KEEPALIVE=5`.
2. From WeChat, ask Muse for an answer that takes > 20 seconds to compose
   (e.g. "花 30 秒写一段长点的总结").
3. Watch the chat while composing: the "正在输入…" indicator should stay
   lit continuously rather than fading after one short burst, and disappear
   when the reply arrives (or at the 300s cap).
4. Check `ilink-daemon.log` for `TYPING_KEEPALIVE:` at start and
   `TYPING_KEEPALIVE_CAP` / `TYPING_KEEPALIVE_GAVE_UP` only if applicable.

Record: whether the indicator stayed lit, how long it lasted, and any
`TYPING_ERROR` lines. **If the server rejects repeated `sendtyping`,
set `ILINK_TYPING_KEEPALIVE=off` and report the response.**

## Step 2 — 4000-character message splitting

Switch: `ILINK_REPLY_TEXT_LIMIT` (default `4000`, range 500–20000, UTF-16
code units; used by `ilink.py reply`). `send` and `proactive` never split.
Splitting is always active in `reply`; to effectively disable it for a test,
set `ILINK_REPLY_TEXT_LIMIT=20000` (not recommended on the real channel).

1. Ask Muse for a single long answer of roughly 8,000–12,000 characters
   (e.g. "把 X 完整展开成一篇长文，不要分多条回复").
2. Observe WeChat: expect two or more consecutive text bubbles whose text
   is reassembled without loss, and no rejection/truncation.
3. In the worker output expect `REPLY_SPLIT:<k> long text bubble(s) cut at
   4000 characters; <n> bubble(s) in all`, and `REPLY_OK:<n>`.

Record: number of bubbles received vs sent, whether any bubble arrived
truncated or out of order, and any server error for >4000-char pieces.
**If the server rejects or silently drops pieces, report the exact response;
the 4000 limit is from the official client's source, not documented by the
server.**

## Step 3 — `notifystart` / `notifystop`

Switch: `ILINK_NOTIFY_LIFECYCLE` — **off by default**, opt-in only.

1. Leave `ILINK_NOTIFY_LIFECYCLE` unset: restart the daemon, confirm no
   `/notifystart` or `/notifystop` call is made (baseline).
2. Set `ILINK_NOTIFY_LIFECYCLE=1` and restart the daemon once.
3. Check `ilink-daemon.log` for `NOTIFY_START: NOTIFY_OK:start`.
4. Stop the daemon cleanly (`systemctl stop`), check for
   `NOTIFY_STOP: NOTIFY_OK:stop`.
5. Optionally, observe WeChat for any notification/online-state change.

You can also send a single lifecycle call by hand:

```bash
python3 ilink.py notify start
python3 ilink.py notify stop
```

Record: the exact `NOTIFY_START` / `NOTIFY_STOP` lines and any visible
effect. **If the endpoint is unsupported or errors, unset
`ILINK_NOTIFY_LIFECYCLE` — the calls are best-effort and no feature depends
on them.**

## Step 4 — context_token expiry & queue (new in this branch)

Local-only switches: `ILINK_PROACTIVE_QUEUE` (default on),
`ILINK_CONTEXT_TOKEN_TTL` (default 86400s),
`ILINK_CONTEXT_WARN_BEFORE` (default 3600s). These do not change the wire
protocol; they only warn, merge and hold briefings locally until an inbound
message refreshes `context_token`.

1. After ~23h without sending the bot a message, trigger a briefing:
   `python3 ilink.py proactive <owner_id> -` (text via stdin). Expect
   `CONTEXT_TOKEN_EXPIRING` on stderr and `PROACTIVE_OK`.
2. After TTL has elapsed, trigger two briefings. Expect
   `CONTEXT_TOKEN_EXPIRED` on stderr, `PROACTIVE_QUEUED:1` then
   `PROACTIVE_QUEUED:2`, and no message in WeChat yet.
   `python3 ilink.py proactive-queue` shows the merged item count.
3. Send any short WeChat message to the bot. Poll refreshes the token and
   flushes one merged message containing both briefings; stderr logs
   `CONTEXT_QUEUE_FLUSHED` and `proactive-queue` becomes empty.

Record the real TTL you observed and whether the merged message arrived
once (the flush uses a deterministic send-ledger key to avoid duplicates).

## Local evidence already available (no real server)

- `python3 -m unittest discover -s tests -v` — simulated fake-server tests,
  including `tests/test_v15_verification.py` (typing 5s cadence, 4000-char
  split, `notifystart`/`notifystop`, conservative switches),
  `tests/test_typing_keepalive.py`, `tests/test_reply_split.py`,
  `tests/test_notify.py`, `tests/test_context_expiry.py` and
  `tests/test_send_allowlist.py`.
- `docs/PROTOCOL.md` section 6 has the original 1.5 real-device checklist.

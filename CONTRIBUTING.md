# Contributing

Thanks for your interest. This is a small, single-maintainer project —
contributions are welcome, and keeping them small and focused is what
gets them merged.

> 中文读者：流程就是下面这些——先跑通、提 PR 前先开 issue 聊大改动、
> 核心客户端只用标准库、绝不要提交数据目录（里面是登录凭证）。

## Set up

```bash
git clone https://github.com/gfydfhcf/wechat-ilink-muse-bridge
cd wechat-ilink-muse-bridge
pip install -r requirements.txt     # only hard dependency: cryptography
export ILINK_DATA_DIR=/tmp/ilink-dev-data
python3 ilink.py qrcode             # then: python3 ilink.py login <id>
```

Python 3.10+. For the drivers, see `AGENTS.md` (Muse hook setup) and
`daemon.py` (standalone).

## Run the tests

```bash
python3 -m unittest discover -s tests -v
```

All tests are offline — network and CDN behavior is mocked. Every
change should keep the whole suite green, and bug fixes should come
with a test that fails without the fix.

The suite is Linux-first (CI runs Ubuntu 3.10 / 3.11 / 3.12). The bridge
needs POSIX `fcntl` for its locks and `bash` for the hook scripts, so on
native Windows roughly fifty of those tests cannot pass (file locks,
signals, shell scripts) and the daemon refuses to start; develop under
WSL instead. A new test that needs `fcntl` should say so with
`@unittest.skipIf(ilink.fcntl is None, "...")` rather than fail.

Every text file is LF: `.gitattributes` enforces it, so a clone made with
`core.autocrlf=true` still has shell scripts bash accepts, and
`tests/test_repo_line_endings.py` fails if a CR sneaks into a script, a
document or a workflow.

## Ground rules

- **The core client stays dependency-free.** `ilink.py` uses only the
  Python standard library, plus `cryptography` for the media CDN's
  AES. New runtime dependencies will not be merged.
- **Never commit the data directory.** `session.json` in it is a login
  credential (see `SECURITY.md`). Strip tokens and user IDs from any
  logs or screenshots you attach.
- **The protocol traps are documented in code comments for a reason**
  (the two enum/encoding mismatches around media upload, the
  message-vs-media type tables). If you touch that code, keep the
  comments accurate.
- **One topic per pull request.** For anything larger than a small
  fix, open an issue first so the direction can be agreed before you
  write the code.
- Match the existing style: comments explain *why*, commit messages
  say what changed and why.
- **Measure durations with `time.monotonic()`**, never `time.time()`:
  VMs and NTP step the wall clock, and a bind window, a login wait or a
  retry budget must not stretch or collapse when they do. Only
  timestamps that are *persisted* (and file mtimes they are compared
  with) are wall-clock.

## Performance and robustness harnesses (`bench/`)

> 中文读者：`bench/` 是性能与可靠性的验证工具（对照参考版本的差分测试、
> 逐崩溃点的混沌测试、长时间 soak、状态规模扫描）。只连本机的 mock
> 服务器，绝不碰真实的 iLink。

`bench/` holds the tools that keep the "fast **and** correct" claim
honest. They are developer tools, not runtime code, and they only ever
talk to an in-process mock iLink server (`bench/mock_ilink.py`):
`ILINK_BASE_URL` / `ILINK_CDN_BASE_URL` aim the client at it (`https://`
for any host, plain `http://` for loopback only, a malformed value is
fatal rather than ignored), and the test-only
`ILINK_MEDIA_URL_ALLOW_LOOPBACK=1` lets the media tests fetch from it.
**Never point any of this at the real service**, and never set the
loopback switch in a deployment.

Most tools compare two checkouts: a *reference* (the release you are
measuring against) and the tree you are working on.

| Tool | The question it answers |
| --- | --- |
| `bench/differential.py --oracle <ref> --new <tree>` | Do both trees behave the same? Scripted sessions over every command, error path and injectable server fault; compares stdout, exit codes, the exact requests on the wire (path, auth, body, every header name and the protocol-fixed header values) and the resulting state files. A difference is a regression, or an entry in `ALLOWED` with its reason — never waved away. |
| `bench/chaos.py --impl <tree> [--impl <ref>]` | Is exactly-once delivery crash-proof? SIGKILLs each command at *every* crash point (each fsync, rename, request, SQLite commit — `bench/crashrun.py` arms them), then runs randomized kill storms against a faulty server, and checks the invariants: no lost or duplicated reply, a retry reuses its `client_id`, no half-written state, the cursor never ahead of durable state. |
| `bench/soak.py --impl <tree> ...` | Do the resident daemon and a worker stay correct and flat under minutes of sustained and bursty load? Latency percentiles, RSS / FD drift, CPU per message, clean `SIGTERM`. |
| `bench/scaling.py --impl <tree> ...` | How does each operation scale with state size (send ledger 1 000 → 500 000 keys)? |
| `bench/bench.py`, `bench_media.py`, `bench_aes.py`, `profile_ops.py` | CLI and daemon latency, media throughput and memory, the crypto helpers, and where a single operation spends its time. |

`bench/sync_to_wsl.sh` is the Windows + WSL convenience that copies a
checkout onto ext4 (the `/mnt/c` mount makes fsync numbers meaningless)
and builds the reference tree; on Linux or macOS just point `--impl` /
`--oracle` / `--new` at two checkouts.

House rules for changes that touch durable state, the send path or the
daemon loop:

- Run `chaos.py` (all scenarios, at least three storm seeds) and
  `differential.py` before and after; both must stay green. Since 1.5 run
  the differential **twice**: as is, and with `ILINK_CLIENT_IDENTITY=0`
  exported. The second run is the proof that the kill switch really
  restores the old wire format: none of the `identity` / `base_info`
  entries in `ALLOWED` may fire in it. Run it against the original
  release and against the previous one. A storm
  that reports a violation is either a bug in the code or a bug in the
  harness — find out which before moving on (the mock once recorded a
  client killed between its headers and its body as an empty message;
  `tests/test_bench_mock.py` pins the fix).
- Keep scenarios independent of the wall clock's behaviour. A VM's clock
  is stepped by seconds now and then (a differential scenario once
  reported a difference between two copies of the *same* tree because a
  step reordered the timestamps of consecutive sends). Stamp fixtures
  far enough from "now" that a few seconds either way cannot change an
  outcome, and never let the order of two processes' wall-clock stamps
  decide anything. A cheap check: run the scenario oracle-against-oracle
  with each child process's `time.time()` skewed by a few seconds (a
  throwaway `usercustomize.py` that subtracts 3 s in odd-pid processes);
  it must stay identical.
- Show that a new test or harness check *can* fail: break the behavior
  it guards and watch it go red (mutation-check it). Do that in a
  throwaway copy of the tree, with `python -B`, so a stale `.pyc`
  cannot hide a surviving mutant.
- Quote benchmark numbers with their floor. A fresh CLI process cannot
  beat its own start-up — the interpreter, the imports and the compile
  of the single-file `ilink.py`, about 80 ms for a keyed send on the
  reference machine — so only state-size-dependent and in-process costs
  can improve by orders of magnitude; say which kind your number is.

## Reporting bugs

Use the bug report template, and include your driver (hook / daemon /
Docker), Python version, and the relevant log lines — with tokens and
session data removed.

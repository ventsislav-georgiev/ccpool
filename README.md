# ccpool

Run Claude Code across a pool of accounts, rotating automatically when one hits
its rate limit.

Based on the idea behind [torkay/ccpool](https://github.com/torkay/ccpool), but
a standard-library Python implementation. The optional `ccpool pool` commands
also report Claude and Codex capacity, recommend an account and launch a
named or automatically selected Codex profile. They run independently of Prosper and dch.

## Install

```sh
brew install ventsislav-georgiev/tap/ccpool
```

Or just symlink it — there is nothing to build:

```sh
git clone https://github.com/ventsislav-georgiev/ccpool
ln -s "$PWD/ccpool/ccpool.py" ~/.local/bin/ccpool
```

Use Python 3.10+ and the CLI for the provider you run. Keep all Python modules
from the same release together. The Claude proxy also needs `agentpool.py`
and `pool_capacity.py`. If your Homebrew package lacks these files, use the
source checkout above until the formula is updated.

## AgentPool

The `pool` commands produce JSON for local clients. Successful launches hand the
terminal to Codex. Command errors return exit code 2. A snapshot only reads local
files. `ccpool status` remains the separate Claude command that sends quota probes.

```sh
ccpool pool status
ccpool pool pin claude SESSION_ID
ccpool pool usage --days 7
```

Claude observations come from the existing proxy's `usage.jsonl` and active
account-wide cooldowns in `state.json`. An account without a recent log entry
may be missing. The session key is the Claude session ID for the main agent,
or `SESSION_ID/AGENT_ID` for a worker. Pins are observations from the last
hour, so they can differ from live proxy assignments.

### Recommend an account

```sh
ccpool pool select claude --threshold 80
ccpool pool select codex --session THREAD_ID
```

`select` uses local observations without probing accounts, reading credentials,
reserving capacity or changing pins. It considers only accounts marked
`available` for the requested provider. If no eligible account has fresh data,
it returns a JSON error and exits with status 2.

`select claude` excludes accounts with no proxy traffic in the last 15 minutes.
It also excludes accounts with stale or reset quota windows until fresh readings
arrive. It can still recommend a recently removed label. The live proxy checks
membership and model-specific cooldowns when serving a request.

Use `--session` to prefer an eligible recent match. Claude workers can inherit
their parent session's account. Codex thread IDs are matched in full.
Without a match, the selector prefers accounts below the soft usage threshold.
Within each group it compares

```text
remaining quota fraction × estimated capacity × weekly pace / (active sessions + 1)
```

For Claude the quota fraction comes from the shared five-hour window.
For Codex the most used nonweekly window sets the fraction. If only a weekly
window exists, its remaining fraction counts once, with a neutral pace.

An account with 20% of its week left and half the week still to run has a
pace of 0.4, so it gets 40% of its otherwise available score. Pace is capped
at 1. Missing weekly data is neutral. A threshold of 80 means 80% **used**.
The default is 100. If all eligible accounts reach the threshold, the selector
still recommends one.

Ties favor the earlier reset. If those times also match, `select claude` uses
first appearance in the observed `usage.jsonl` records and `select codex` uses
profile registration order. The live Claude proxy uses vault order.

The JSON result contains `provider`, `account`, `reason` (`pinned` or `ranked`),
`score`, `active_sessions` and `weekly_pace`. Scores are relative weights for a
single decision. Claude estimates plan sizes from its usage log. Codex profiles
have equal capacity weights. Two simultaneous recommendations can return
the same account.

### Codex profiles

Register an existing, signed-in Codex home you control. The local label refers
to that directory. Use distinct directories for distinct profiles and one label
per account to avoid counting the same quota twice. Codex handles authentication.
The pool never imports its credentials.

```sh
ccpool pool register work "$HOME/.codex"
ccpool pool refresh work
ccpool pool check codex work
ccpool pool launch work
ccpool pool hold work --hours 2
ccpool pool release work
ccpool pool forget work
```

`refresh` asks the [Codex app server](https://developers.openai.com/codex/app-server/)
for `account/rateLimits/read` using the selected `CODEX_HOME`. It requires
an eligible signed-in account. `launch` refreshes and checks the named profile
before starting Codex, forwarding arguments after `--` directly. A blocked or
unverified selection fails. It never retries with a different login or moves
a running conversation. A hold affects new launches through this command.
Forgetting removes the registration and leaves the Codex home and usage history
intact. Historical totals group by label, so avoid recycling labels.

For opt-in selection at launch, first refresh each registered profile you
want considered. Then run, for example,

```sh
ccpool pool launch-auto --threshold 80
```

The command ranks local observations, refreshes the selected profile alone,
checks it again and starts Codex in that profile's home. If the check fails,
the command stops. It never silently tries a different login or changes
accounts in a running Codex process. Pass Codex arguments after `--`. Use `pool launch LABEL` for a specific
profile. The label `auto` remains an ordinary profile name.

### Live telemetry and accounting

An integration that already receives Codex app-server notifications can pipe
one live JSON message per line to `ccpool pool observe work`. It accepts
`account/rateLimits/updated` and `thread/tokenUsage/updated` and prints only
normalized samples. It timestamps events on receipt. Each malformed line produces
one JSON error on stderr with its line number, and the feed continues. A change
to the profile registration or a failed write stops observation with exit code 2.
Use a single live feed per profile. A normal interactive launch does not supply
these notifications.
Only the observation feed supplies Codex thread pins and token history.

* `pool status` groups accounts and capacity by provider. For each window,
  `known` counts usable samples and `free` adds their remaining fractions.
  Two accounts with 20% and 40% left contribute 0.6 account equivalents.
  This is an unweighted estimate. Keep providers and windows separate.
* Quota samples expire after 15 minutes or at reset, whichever comes first.
  Unknown or expired windows add no capacity. Held accounts are excluded.
  `pool check PROVIDER LABEL` validates the observed shared windows without
  reserving capacity. Model-specific Claude limits are displayed separately.
* `pool usage --days 1|7|14` returns account and session totals. Claude counts
  each response. Codex reports cumulative counts, so the first observed value
  per thread is a baseline and repeat updates add zero. Earlier usage and
  usage before the first sample are unknown. Cache reads can be part of input
  counts. These numbers measure tokens, not charges.

New local files in `CCPOOL_HOME` include `codex-profiles.json` (labels, paths,
registration and hold times), its lock file, and `codex-usage.jsonl` (quota
samples, thread IDs and token counters). The registry and usage log are created
with mode 0600. The log grows until archived. Keep it private.


## Use

Mint one token per account with `claude setup-token` while logged into that
account, then paste it on stdin (never on argv, never logged):

```sh
ccpool add work
ccpool add personal
ccpool ls
```

Two ways to run:

```sh
# one-shot: picks an eligible account, rotates on rate limits, retries
ccpool run -- -p "do the thing" --model opus

# live session: rotates underneath a running claude, no restart
ccpool proxy &
ANTHROPIC_BASE_URL=http://127.0.0.1:8790 claude
```

For a launcher that supports either CLI, choose the provider explicitly.

```sh
ccpool launch --list-providers          # {"providers": ["claude", "codex"]}
ccpool launch --provider claude -- --model opus
ccpool launch --provider codex          # same selection and checks as pool launch-auto
ccpool launch --provider codex --account work -- --model MODEL
```

Discovery lists supported commands without probing quotas or reading credentials.
Codex automatic placement needs a registered profile with a fresh observation.
It accepts the same `--session` and `--threshold` hints as `pool launch-auto`.
An explicit account skips ranking. Both paths refresh and validate before
starting Codex with the selected `CODEX_HOME`. A refusal ends the launch.
Pass CLI arguments after `--`. The proxy port and custom tool are Claude only.

For Claude, `ccpool launch` does the live-session setup in one step, the way
`ollama launch claude` does for Ollama. It starts the proxy if nothing answers on
the port, then runs `claude` with `ANTHROPIC_BASE_URL` pointed at it:

```sh
ccpool launch                          # claude
ccpool launch -- --model opus          # args after -- go to claude
ccpool launch cmux -- claude-teams     # any other tool
```

The proxy runs detached and keeps running after the session ends, so later
launches and other windows share it. Its output goes to `~/.ccpool/proxy.log`.
If the port is held by something that is not a ccpool proxy, `launch` refuses
rather than sending your session to it.

`ccpool statusline` tells you which sessions go through the pool. It prints
`ccpool <account>` while the session's `ANTHROPIC_BASE_URL` answers as a ccpool
proxy, `ccpool down` when nothing answers on that local port, and nothing when
the session goes anywhere else. Behind headroom it reads
`ANTHROPIC_TARGET_API_URL` instead, the hop that has to be ccpool. Use it as the
status line, or call it from your own status-line script:

```json
"statusLine": { "type": "command", "command": "ccpool statusline" }
```

It runs on every status refresh, so give it an interpreter that starts fast: a
pyenv shim adds about 0.3s, `/usr/bin/python3 ~/.local/bin/ccpool statusline`
does not.

Other commands: `restart` (fresh proxy on the same port, so it runs current
code; open sessions carry on), `status` (probe real quota, costs one call per
account), `ping` and `schedule` (below), `hold` (pull an account out of
rotation), `clear` (undo a bench), `rm`.

`ccpool ping` sends every account the same one-token probe as `status`. It
retries after 1, 2 and 4 s, and only while no account answers. It prints one
line per account with when its 5-hour window ends:

```
Tue 05:01:03 work: 5h window ends Tue 10:00
```

The 5-hour window starts at an account's first message, and window ends are
rounded down to 10 minutes. So a ping at 05:01 opens a window that ends 10:00.

`ccpool schedule` runs the ping at fixed times, every day:

```sh
ccpool schedule 05:01 10:01 15:01     # windows end 10:00, 15:00, 20:00
ccpool schedule                       # show the stored times and whether the job is installed
ccpool schedule off                   # remove the job
```

A time at minute 00 gets a warning that suggests `HH:01`. A ping at exactly
`HH:00` can land just before the old window ends and open nothing. Each time
costs one tiny request per account: 4 accounts x 3 times is 12 a day.

The times are stored in `vault.json` under the top-level key `schedule`. ccpool
writes the launchd plist `~/Library/LaunchAgents/ccpool.ping.plist` from them.
The job runs `ccpool ping` and exits. Nothing stays running. macOS only.

A Mac that is asleep at a scheduled time runs the missed ping once at wake.
launchd merges missed times. The window then starts at wake.

After a move or a brew upgrade, run `ccpool schedule <times>` again. Run
`ccpool schedule off` before `brew uninstall` or before you delete the clone.

## How the proxy places sessions

The prompt cache belongs to an organization, so moving a conversation to
another account rewrites its whole context to cache instead of reading it.
Placement is built around moving as little as possible.

- **One account per session.** Claude Code tags every request with its session
  id, and a subagent's with its agent id too. A new session goes to its own
  account; its subagents follow it there.
- **New placements.** The proxy uses the [selection score](#recommend-an-account)
  with live pins, five-hour headroom and the most constrained weekly window
  applicable to the model. An observed weekly window contributes until reset.
  Capacity is estimated from list-price dollars per point of five-hour usage.
  An account without enough history uses the median learned capacity. The
  soft threshold only affects placement. Existing pins stay in place.
- **Only the sessions on a spent account move.** When an account runs out, its
  sessions are placed again the same way, and the rest of the pool keeps its
  cache. The placements are kept in `state.json`, so restarting the proxy does
  not reshuffle them; one idle for an hour (the longest cache lifetime) is
  dropped.
- **No session id, one account.** Requests without one (`ccpool run`, other
  clients) use a single account until it is spent, then the one whose five-hour
  window rolls over soonest.

## How it decides an account is exhausted

Two paths, because they have different evidence available.

`run` watches Claude Code's event stream. A 429 from *anything* — a proxy, a
CDN, a local dev server — produces an event indistinguishable from real account
exhaustion, so benching on that signal alone silently walks a healthy pool down
to nothing. The stream therefore only raises a suspicion; `GET
/api/oauth/usage` against `api.anthropic.com` decides, deliberately bypassing
whatever returned the 429.

`proxy` needs no confirmation probe. It holds the upstream connection itself, so
the `anthropic-ratelimit-unified-*` headers it reads are authentic and
utilization arrives free on every response. On a rate-limit rejection it benches
the account, picks the next one, and replays the request — the session sees one
slightly slow response. Replay is only attempted before any body bytes have gone
downstream; a failure mid-stream is passed through untouched.

A hold covers only the models the spent claim limits. A weekly limit that
applies to one model family takes the account out of rotation for that family;
requests for other models keep using it.

A 429 with no spent quota is a throughput limit, not exhaustion, and benches
nothing. The proxy retries it on the same account after 1s, 2s and 4s (or a
short `Retry-After`), where the conversation's cache is. If it is still
refused, the conversation moves once to the account placement would pick; if
that one refuses too, the conversation goes back and the 429 is passed on.

Rotation works by setting `ANTHROPIC_AUTH_TOKEN` per invocation. Measured
against Claude Code 2.1.220, that variable overrides an existing keychain login
and `CLAUDE_CODE_OAUTH_TOKEN` does not.

## Security

The vault is a 0600 file. That is real protection against other users on the
machine and no protection against anything running as you.

## Files

All under `CCPOOL_HOME`:

| File | What |
| --- | --- |
| `vault.json` | tokens, 0600 |
| `state.json` | holds, window rollovers, session placements |
| `proxy.log` | the proxy's output: rotations, holds, throttles |
| `ping.log` | one line per account per scheduled ping. The job's stdout and stderr |
| `usage.jsonl` | one JSON line per response the proxy relays: account, model, session, every limit's utilization and reset, and the response's token usage. Read off the stream without touching it. About 10 MB a day, not rotated. |

## Environment

| Variable | Default |
| --- | --- |
| `CCPOOL_HOME` | `~/.ccpool` |
| `CCPOOL_CLAUDE` | `claude` |
| `CCPOOL_PROBE_BASE` | `https://api.anthropic.com` |
| `CCPOOL_PROBE_MODEL` | `claude-haiku-4-5-20251001` |
| `CCPOOL_PLACEMENT_THRESHOLD` | `100` (soft percent used, integer 50–100, overridden by `--threshold` for a single selection or automatic launch). Restart the proxy to change its setting. |
| `CCPOOL_EXHAUSTED` | `1.0` (utilization at which an account is benched) |
| `CCPOOL_UPSTREAM` | `https://api.anthropic.com` (where the proxy sends requests) |

## Tests

Standard library only, no test runner needed:

```sh
for t in test_*.py; do python3 "$t" || break; done
./e2e_test.sh
```

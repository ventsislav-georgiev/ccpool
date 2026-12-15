"""Local JSON interface for dashboards and workflow schedulers."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
from pathlib import Path

import agentpool
import pool_capacity
import pool_codex

DAY = 86400


def label(value):
    if not isinstance(value, str) or not value or value.strip() != value or len(value) > 256 or not value.isprintable():
        raise ValueError("invalid account or session label")
    return value


def claude_sample(row):
    """Adapt an existing proxy log record. Ignore URL, headers and request details."""
    limits = {}
    for key, fields in (row.get("limits") or {}).items():
        if not isinstance(fields, dict):
            limits[key] = {}
            continue
        try:
            used = float(fields["utilization"]) * 100
            if fields.get("status") == "rejected":
                used = 100
            limits[key] = {"used_percent": round(used, 6), "resets_at": int(float(fields["reset"]))}
        except (ValueError, KeyError, TypeError, OverflowError):
            limits[key] = {}
    item = {"provider": "claude", "account": label(row["acct"]), "at": row["t"],
            "limits": limits, "usage": row.get("usage")}
    if row.get("conv"):
        item["session"] = label(row["conv"].removesuffix("/"))
    return item


def records(home, since, now, claude_observed=None):
    for filename, adapt in (("usage.jsonl", claude_sample), ("codex-usage.jsonl", None)):
        try:
            stream = (home / filename).open("rb")
        except FileNotFoundError:
            continue
        with stream:
            for line in stream:
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        continue
                    at = row.get("t" if adapt else "at")
                    if type(at) not in (int, float) or not since <= at <= now:
                        continue
                    if adapt:
                        item = claude_sample(row)
                        if claude_observed is not None and at >= now - pool_capacity.HISTORY_DAYS * DAY:
                            claude_observed(row["acct"], row.get("model"),
                                            row.get("limits") or {}, row.get("usage"))
                        yield item
                    elif row.get("provider") == "codex":
                        label(row["account"])
                        if row.get("session") is not None:
                            label(row["session"])
                        yield row
                except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
                    continue  # An interrupted log append must not hide earlier samples.


def save(home, sample):
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = (json.dumps(sample, allow_nan=False, separators=(",", ":")) + "\n").encode()
    fd = os.open(home / "codex-usage.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        if os.write(fd, data) != len(data):
            raise OSError("incomplete sample write")
    finally:
        os.close(fd)


def codex_event(account, event, now):
    """Whitelist fields from app-server notifications. Never store raw RPC messages."""
    if not isinstance(event, dict):
        raise ValueError("expected a Codex notification")
    method, params = event.get("method"), event.get("params")
    if method not in ("account/rateLimits/updated", "thread/tokenUsage/updated"):
        return None
    if not isinstance(params, dict):
        raise ValueError("invalid notification params")
    item = {"at": now, "provider": "codex", "account": account, "limits": {}}
    if method == "account/rateLimits/updated":
        meter = params.get("rateLimits")
        if isinstance(meter, dict) and meter.get("limitId") not in (None, "codex"):
            return None  # Another metered product must not stop the feed.
        item["limits"] = pool_codex.limits(params)
    else:
        item["session"] = label(params.get("threadId"))
        usage = params.get("tokenUsage")
        counts = usage.get("total") if isinstance(usage, dict) else None
        if not isinstance(counts, dict):
            raise ValueError("expected cumulative thread token usage")
        item["total"] = {}
        for dest, key in (("input_tokens", "inputTokens"), ("output_tokens", "outputTokens"),
                          ("cache_read_input_tokens", "cachedInputTokens")):
            n = counts.get(key, 0 if key == "cachedInputTokens" else None)
            if type(n) is not int or n < 0:
                raise ValueError("invalid token counter")
            item["total"][dest] = n
    return item


def usage(rows, since):
    """Group usage by provider, account and session. A Codex total is cumulative."""
    groups, previous = {}, {}
    for row in rows:
        key = (row["provider"], row["account"], row.get("session"))
        counts = row.get("usage")
        if key[0] == "codex":
            if not isinstance(row.get("total"), dict) or not key[2]:
                continue
            current = row["total"]
            if any(type(n) is not int or n < 0 for n in current.values()):
                continue
            prior = previous.get(key)
            previous[key] = current
            # The first cumulative report is a baseline, possibly from a resumed thread.
            if prior is None:
                continue
            counts = {k: max(0, n - prior.get(k, n)) for k, n in current.items()}
        if row["at"] < since or not isinstance(counts, dict):
            continue
        group = groups.setdefault(key, {"provider": key[0], "account": key[1], "session": key[2],
                                       "input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
        for dest, field in (("input", "input_tokens"), ("output", "output_tokens"),
                            ("cache_read", "cache_read_input_tokens"),
                            ("cache_write", "cache_creation_input_tokens")):
            n = counts.get(field)
            if type(n) is int and n >= 0:
                group[dest] += n
    totals = {}
    for group in groups.values():
        provider, account = group["provider"], group["account"]
        total = totals.setdefault((provider, account), {"provider": provider, "account": account})
        for key in ("input", "output", "cache_read", "cache_write"):
            total[key] = total.get(key, 0) + group[key]
    return {"since": since, "accounts": list(totals.values()), "sessions": list(groups.values())}


def profiles(home):
    try:
        table = json.loads((home / "codex-profiles.json").read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(table, dict) or not all(isinstance(v, dict) for v in table.values()):
        raise ValueError("invalid Codex profile registry")
    for name, profile in table.items():
        label(name)
        if not isinstance(profile.get("home"), str) or not Path(profile["home"]).is_absolute():
            raise ValueError("invalid Codex profile directory")
        for field in ("since", "held_until"):
            n = profile.get(field, 0 if field == "held_until" else None)
            if type(n) not in (int, float) or not 0 <= n < 253402300800:
                raise ValueError("invalid Codex profile timestamp")
    return table


def edit_profile(home, args, write_atomic, now):
    name = label(args.account)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (home / "codex-profiles.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        table = profiles(home)
        if args.action == "register":
            path = args.codex_home.resolve()
            if not path.is_dir():
                raise ValueError("Codex home must be an existing directory")
            if name in table or any(v["home"] == str(path) for v in table.values()):
                raise ValueError("label or Codex home already registered")
            table[name] = {"home": str(path), "since": now}
        elif name not in table:
            raise ValueError("unknown Codex profile")
        elif args.action == "forget":
            del table[name]
        elif args.action == "hold":
            table[name]["held_until"] = now + args.hours * 3600
        else:
            table[name].pop("held_until", None)
        write_atomic(home / "codex-profiles.json", table)
    return {"action": args.action, "account": name}


def status(home, now, *, estimator=None, table=None):
    try:
        accounts = json.loads((home / "state.json").read_bytes()).get("accounts", {})
        if not isinstance(accounts, dict):
            raise ValueError("invalid account state")
    except FileNotFoundError:
        accounts = {}

    if table is None:
        table = profiles(home)

    def samples():
        # A Codex rate-limit read replaces the full view of this meter. A change
        # of plan can remove an old window. Thread usage is a separate stream.
        latest = {}
        for name, profile in table.items():
            yield {"provider": "codex", "account": name, "at": profile["since"],
                   "held_until": profile.get("held_until", 0)}
        observed = estimator.learn if estimator is not None else None
        for row in records(home, now - 14 * DAY, now, observed):
            if row["provider"] == "codex":
                profile = table.get(row["account"])
                if not profile or row["at"] < profile["since"]:
                    continue
                row["held_until"] = profile.get("held_until", 0)
                if row.get("limits"):
                    name = row["account"]
                    if name not in latest or row["at"] >= latest[name]["at"]:
                        latest[name] = row
                    continue
            else:
                cooldown = accounts.get(row["account"], {}).get("cooldown", {})
                row["held_until"] = max(cooldown.get(k, 0) for k in ("five_hour", "seven_day"))
            yield row
        yield from latest.values()

    return agentpool.build_status(samples(), now)


def _select(home, args, now, table):
    threshold = agentpool.parse_threshold(args.threshold)
    session = label(args.session) if args.session is not None else None
    estimator = pool_capacity.Estimator() if args.provider == "claude" else None
    snapshot = status(home, now, estimator=estimator, table=table)
    capacities = None
    if estimator is not None:
        capacities = {name: estimator.capacity(name) for name in snapshot["providers"]["claude"]["accounts"]}
    return agentpool.select_account(snapshot, args.provider, session=session,
                                    threshold=threshold, capacities=capacities)


def run(home, args, write_atomic):
    now = time.time()
    if args.action in ("register", "forget", "hold", "release"):
        return edit_profile(home, args, write_atomic, now)
    if args.action in ("select", "launch-auto"):
        if args.action == "launch-auto" and args.rest and args.rest[0] != "--":
            raise ValueError("launch-auto requires -- before Codex arguments")
        # Carry the exact registration used for ranking through to refresh.
        table = profiles(home)
        choice = _select(home, args, now, table)
        if args.action == "select":
            return choice
        account = choice["account"]
        if profiles(home).get(account) != table[account]:
            raise ValueError("Codex profile changed during selection")
        profile = table[account]
    elif args.action in ("refresh", "launch", "observe"):
        account = label(args.account)
        profile = profiles(home).get(account)
        if profile is None:
            raise ValueError("register a Codex profile first")
    if args.action in ("refresh", "launch", "launch-auto"):
        launching = args.action != "refresh"
        if launching and profile.get("held_until", 0) > now:
            raise ValueError("Codex profile is held")
        folder = Path(profile["home"])
        limits = pool_codex.refresh(folder)
        item = {"provider": "codex", "account": account, "limits": limits, "at": time.time()}
        live = profiles(home).get(account)
        if not live or live["since"] != profile["since"] or live["home"] != profile["home"]:
            raise ValueError("profile changed during refresh")
        save(home, item)
        if launching:
            # Validate the refreshed meter, including a hold applied during the probe.
            sample = dict(item, held_until=live.get("held_until", 0))
            agentpool.validate_selection(agentpool.build_status([sample], time.time()), "codex", account)
            rest = args.rest[1:] if args.rest[:1] == ["--"] else args.rest
            os.execvpe("codex", ["codex", *rest], {**os.environ, "CODEX_HOME": str(folder)})
        return item
    if args.action == "observe":
        for number, line in enumerate(sys.stdin.buffer, 1):
            try:
                item = codex_event(account, json.loads(line.decode("utf-8")), time.time())
            except (ValueError, RecursionError):
                # Do not expose raw notifications or decoder details on stderr.
                print(json.dumps({"error": "invalid Codex notification", "line": number}),
                      file=sys.stderr, flush=True)
                continue
            if item is not None:
                if profiles(home).get(account, {}).get("since") != profile["since"]:
                    raise ValueError("profile changed during observation")
                save(home, item)
                print(json.dumps(item), flush=True)
        return None
    if args.action == "usage":
        return usage(records(home, 0, now), now - args.days * DAY)
    snapshot = status(home, now)
    if args.action == "pin":
        entry = agentpool.account_for_session(snapshot, args.provider, label(args.session))
        return {"provider": args.provider, "session": args.session,
                "account": entry["account"] if entry else None}
    if args.action == "check":
        return agentpool.validate_selection(snapshot, args.provider, label(args.account))
    return snapshot


def default_threshold():
    return os.environ.get("CCPOOL_PLACEMENT_THRESHOLD", "100")


def register(parser, home, write_atomic):
    def selection_options(p):
        p.add_argument("--session", help="prefer a recent eligible session match")
        p.add_argument("--threshold", default=default_threshold(),
                       metavar="PERCENT", help="soft placement threshold, 50 to 100 percent used")

    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("status", help="last observed capacity by provider and account")
    p = sub.add_parser("select", help="advisory account selection from observed capacity")
    p.add_argument("provider", choices=agentpool.PROVIDERS)
    selection_options(p)
    p = sub.add_parser("pin", help="look up a recently observed session")
    p.add_argument("provider", choices=agentpool.PROVIDERS)
    p.add_argument("session")
    p = sub.add_parser("check", help="validate an explicit account choice without switching")
    p.add_argument("provider", choices=agentpool.PROVIDERS)
    p.add_argument("account")
    p = sub.add_parser("usage", help="token use per session")
    p.add_argument("--days", type=int, choices=[1, 7, 14], default=1)
    p = sub.add_parser("register", help="label an existing Codex home (no credential import)")
    p.add_argument("account")
    p.add_argument("codex_home", type=Path)
    p = sub.add_parser("launch", help="check and launch the explicitly selected Codex profile")
    p.add_argument("account")
    p.add_argument("rest", nargs=argparse.REMAINDER, metavar="[-- ARGS]")
    p = sub.add_parser("launch-auto", help="select, refresh and launch one Codex profile")
    p.set_defaults(provider="codex")
    selection_options(p)
    p.add_argument("rest", nargs=argparse.REMAINDER, metavar="-- ARGS")
    p = sub.add_parser("hold", help="exclude a Codex profile from new launches")
    p.add_argument("account")
    p.add_argument("--hours", type=int, default=24, choices=range(1, 193), metavar="1..192")
    for action in ("forget", "release"):
        sub.add_parser(action, help=action + " a Codex profile").add_argument("account")
    p = sub.add_parser("refresh", help="ask a signed-in Codex CLI for its quota")
    p.add_argument("account", help="local label for this Codex login")
    p = sub.add_parser("observe", help="consume live Codex app-server notifications from stdin")
    p.add_argument("account", help="local label for this Codex login")

    parser.set_defaults(fn=lambda args: execute(home, args, write_atomic))


def execute(home, args, write_atomic):
    try:
        result = run(home, args, write_atomic)
        if result is not None:
            print(json.dumps(result, allow_nan=False))
        return 0
    except (ValueError, OSError, RecursionError, AttributeError, TypeError) as exc:
        detail = str(exc) if type(exc) is ValueError else "invalid data or inaccessible pool files or Codex CLI"
        print(json.dumps({"error": detail}), file=sys.stderr)
        return 2

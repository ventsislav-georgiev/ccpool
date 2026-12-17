#!/usr/bin/env python3
"""Self-check for ccpool rotation. `python3 test_ccpool.py` -- no framework.

Runs the real wrapper against a fake `claude` and a fake usage API, so the
rotation logic is exercised end to end without touching a real account.

The two cases that matter, and they pull in opposite directions:

  * exhausted account  -> MUST bench and rotate, or the pool is pointless
  * forged 429 (C1)    -> MUST NOT bench, or the pool eats itself

Anything that gets one right by ignoring the other is not a fix.
"""
import http.server
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FAILURES = []
USAGE = {}          # token-substring -> percent for five_hour
HITS = {"usage": 0}
SEEN = {}           # token -> requests the stub received, dropped ones too
DROP = {"n": 0}     # close the next n connections with no reply: the network is down
SENT = {}           # the last 5h reset the stub sent, for the ping's printed window end
SANDBOX = {}        # "home": temp HOME with a stub launchctl, set in main()


def check(name, cond, detail=""):
    print(f"  {'ok  ' if cond else 'FAIL'} {name}{'' if cond else ' -- ' + str(detail)}")
    if not cond:
        FAILURES.append(name)


class Handler(http.server.BaseHTTPRequestHandler):
    """Stands in for api.anthropic.com's /v1/messages, headers and all.

    Header names and values are copied from a real 200 captured against the
    live API, including `overage-status: rejected` on a perfectly healthy
    account -- the trap that produced two wrong drafts.
    """

    def do_POST(self):
        auth = self.headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ")
        SEEN[token] = SEEN.get(token, 0) + 1
        if DROP["n"]:
            # No status line at all: urllib raises an OSError, as when the
            # network is not back yet after a wake.
            DROP["n"] -= 1
            self.close_connection = True
            return
        if "dead" in token:
            # A revoked token: a 401 with no rate-limit headers.
            body = b'{"type":"error"}'
            self.send_response(401)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        util = 0.10
        for frag, p in USAGE.items():
            if frag in auth:
                util = p
        HITS["usage"] += 1
        reset = int(time.time()) + 3600
        SENT["reset"] = reset
        body = b'{"type":"message","content":[]}'
        self.send_response(200)
        for k, v in {
            "5h-status": "rejected" if util >= 0.98 else "allowed",
            "5h-utilization": str(util),
            "5h-reset": str(reset),
            "7d-status": "allowed",
            "7d-utilization": "0.12",
            "7d-reset": str(reset + 86400),
            "7d-overage-included-status": "allowed",
            "7d-overage-included-utilization": "0.34",
            "overage-status": "rejected",
            "overage-disabled-reason": "org_level_disabled",
            "representative-claim": "five_hour",
            "status": "rejected" if util >= 0.98 else "allowed",
        }.items():
            if "no5h" in token and k.startswith("5h-"):
                continue        # an account that reports no 5h window
            self.send_header(f"anthropic-ratelimit-unified-{k}", v)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def ccpool(*args, home=None, api=None, stdin=None, claude=None, cwd=None):
    env = dict(os.environ)
    env["CCPOOL_HOME"] = str(home)
    # Every call gets a throwaway HOME and a stub launchctl first on PATH, so
    # no check can reach the real launchd or the user's ~/Library.
    env["HOME"] = str(SANDBOX["home"])
    env["PATH"] = f"{SANDBOX['home'] / 'bin'}{os.pathsep}{env.get('PATH', '')}"
    env["CCPOOL_CLAUDE"] = claude or f"{sys.executable} {HERE / 'fake_claude.py'}"
    if api:
        env["CCPOOL_PROBE_BASE"] = api
    # fake_claude is a script, so CCPOOL_CLAUDE needs to be argv-splittable
    env["CCPOOL_CLAUDE"] = str(HERE / "fake_claude_sh")
    return subprocess.run([sys.executable, str(HERE / "ccpool.py"), *args],
                          env=env, input=stdin, capture_output=True, text=True, cwd=cwd)


def add(home, name, token, api, cwd=None):
    return ccpool("add", name, home=home, api=api, stdin=token, cwd=cwd)


def main():
    # A tiny exec shim so CCPOOL_CLAUDE can be a single argv[0].
    shim = HERE / "fake_claude_sh"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{HERE}/fake_claude.py" "$@"\n')
    shim.chmod(0o755)

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    api = f"http://127.0.0.1:{srv.server_port}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    d = Path(tempfile.mkdtemp())
    home = d / "home"
    SANDBOX["home"] = d / "user"
    (SANDBOX["home"] / "bin").mkdir(parents=True)
    launchctl = SANDBOX["home"] / "bin" / "launchctl"
    # A flag file makes `bootstrap` fail, as launchd does on a bad plist.
    launchctl.write_text(
        f'#!/bin/sh\necho "$@" >> "{SANDBOX["home"]}/launchctl.log"\n'
        f'if [ "$1" = bootstrap ] && [ -e "{SANDBOX["home"]}/fail-bootstrap" ]; then\n'
        f'  echo "Bootstrap failed: 5: Input/output error" >&2; exit 5\nfi\n')
    launchctl.chmod(0o755)
    try:
        print("\nSetup")
        add(home, "alpha", "tok-quota-alpha", api)
        add(home, "beta", "tok-ok-beta", api)
        r = ccpool("ls", home=home, api=api)
        check("ls shows both accounts", "alpha" in r.stdout and "beta" in r.stdout, r.stdout)
        check("ls never prints a token",
              "tok-" not in r.stdout, r.stdout)
        vault = home / "vault.json"
        check("vault is 0600", stat.S_IMODE(vault.stat().st_mode) == 0o600,
              oct(stat.S_IMODE(vault.stat().st_mode)))

        print("\nThe goal: exhausted account benches and rotates, unattended")
        USAGE.clear(); USAGE["tok-quota-alpha"] = 0.995     # alpha genuinely out
        r = ccpool("run", "--", "-p", "hi", home=home, api=api)
        check("run exits 0 -- work continued on another account", r.returncode == 0,
              f"rc={r.returncode} err={r.stderr[-300:]}")
        check("it actually switched credentials", "ran under tok-ok-beta" in r.stdout,
              r.stdout[-200:])
        check("alpha was benched", "alpha" in r.stderr and "benched" in r.stderr,
              r.stderr[-300:])
        r2 = ccpool("ls", home=home, api=api)
        check("bench is durable across invocations",
              "benched" in r2.stdout.split("beta")[0], r2.stdout)

        print("\nC1: a forged 429 from a healthy account must NOT bench it")
        home2 = d / "home2"
        add(home2, "solo", "tok-quota-solo", api)
        USAGE.clear(); USAGE["tok-quota-solo"] = 0.10       # healthy, per Anthropic
        before = HITS["usage"]
        r = ccpool("run", "--", "-p", "hi", home=home2, api=api)
        check("the probe was actually consulted", HITS["usage"] > before)
        check("healthy account is NOT benched", "NOT out" in r.stderr, r.stderr[-300:])
        check("and no cooldown was written",
              "benched" not in ccpool("ls", home=home2, api=api).stdout)
        check("failure surfaces rather than silently rotating", r.returncode != 0)

        print("\nTransport 429: never a bench, never a rotation")
        home3 = d / "home3"
        add(home3, "t1", "tok-transport-t1", api)
        add(home3, "t2", "tok-ok-t2", api)
        before = HITS["usage"]
        r = ccpool("run", "--", "-p", "hi", home=home3, api=api)
        check("not benched", "benched" not in ccpool("ls", home=home3, api=api).stdout)
        check("no probe -- nothing to confirm", HITS["usage"] == before)
        check("did not rotate to t2", "ran under tok-ok-t2" not in r.stdout)
        check("says it is not a usage limit", "not your usage limit" in r.stderr,
              r.stderr[-200:])

        print("\nStickiness (cache cost is real: every switch is a full cache write)")
        home4 = d / "home4"
        add(home4, "s1", "tok-ok-s1", api)
        add(home4, "s2", "tok-ok-s2", api)
        first = ccpool("run", "--", "-p", "hi", home=home4, api=api).stdout
        second = ccpool("run", "--", "-p", "hi", home=home4, api=api).stdout
        check("consecutive runs stay on one account",
              first.count("ran under") == 1 and first == second, (first, second))

        print("\nExhaustion of the whole pool is reported, not hidden")
        home5 = d / "home5"
        add(home5, "e1", "tok-quota-e1", api)
        USAGE.clear(); USAGE["tok-quota-e1"] = 0.999
        r = ccpool("run", "--", "-p", "hi", home=home5, api=api)
        check("exits 75 when nothing is usable", r.returncode == 75, r.returncode)
        check("names when it comes back", "reset" in r.stderr.lower(), r.stderr[-200:])

        print("\nOperator can undo a wrong bench")
        r = ccpool("clear", "e1", home=home5, api=api)
        check("clear reports success", r.returncode == 0)
        check("account is ready again",
              "ready" in ccpool("ls", home=home5, api=api).stdout)

        print("\nProbe failure is a guess, and says so")
        home6 = d / "home6"
        add(home6, "p1", "tok-quota-p1", "http://127.0.0.1:1")   # nothing listens
        add(home6, "p2", "tok-ok-p2", "http://127.0.0.1:1")
        r = ccpool("run", "--", "-p", "hi", home=home6, api="http://127.0.0.1:1")
        check("unreachable probe still lets work continue", r.returncode == 0,
              f"rc={r.returncode} {r.stderr[-200:]}")
        check("bench is short and labelled UNCONFIRMED", "UNCONFIRMED" in r.stderr,
              r.stderr[-300:])

        print("\nOperator can pull an account out of rotation by hand")
        home8 = d / "home8"
        add(home8, "h1", "tok-ok-h1", api)
        add(home8, "h2", "tok-ok-h2", api)
        check("holding a name that does not exist is an error, not a no-op",
              ccpool("hold", "nope", home=home8, api=api).returncode == 2)
        ccpool("hold", "h1", home=home8, api=api)
        r = ccpool("run", "--", "-p", "hi", home=home8, api=api)
        check("the held account is skipped", "ran under tok-ok-h2" in r.stdout,
              r.stdout[-200:])
        ccpool("clear", "h1", home=home8, api=api)
        cd = json.loads((home8 / "state.json").read_text())["accounts"]["h1"]
        check("clear releases it", not cd.get("cooldown"), cd)

        ccpool("hold", "h1", home=home8, api=api)
        ccpool("hold", "h2", home=home8, api=api)
        r = ccpool("clear", "all", home=home8, api=api)
        cds = json.loads((home8 / "state.json").read_text())["accounts"]
        check("clear all releases every account",
              r.returncode == 0 and all(not a.get("cooldown") for a in cds.values()),
              (r.stderr, cds))

        print("\n`status` records what it already paid to learn")
        home7 = d / "home7"
        add(home7, "s-full", "tok-quota-s-full", api)
        add(home7, "s-ok", "tok-ok-s-ok", api)
        USAGE.clear(); USAGE["tok-quota-s-full"] = 0.995
        r = ccpool("status", home=home7, api=api)
        check("status still reports both", "s-full" in r.stdout and "s-ok" in r.stdout,
              r.stdout)
        check("fable percent is reported under its own name",
              "fable:34%" in r.stdout, r.stdout)
        check("5h and week carry their reset times",
              len(re.findall(r"\(\d+[dhm]", r.stdout)) >= 2, r.stdout)
        check("the full one is flagged as benched", "[benched: 5h]" in r.stdout,
              r.stdout)
        st = json.loads((home7 / "state.json").read_text())
        cd = st.get("accounts", {})
        check("and the cooldown is on disk, so no request pays to rediscover it",
              "five_hour" in cd.get("s-full", {}).get("cooldown", {}), st)
        check("the healthy one is not benched, only its rollover recorded",
              not cd.get("s-ok", {}).get("cooldown")
              and "five_hour" in cd.get("s-ok", {}).get("reset", {}), st)
        check("the reset is Anthropic's, not a 15-minute guess",
              cd["s-full"]["cooldown"]["five_hour"] > time.time() + 1800, st)

        ccpool("hold", "s-ok", home=home7, api=api)
        r = ccpool("status", home=home7, api=api)
        check("a hand-held account says so, on which claim and until when",
              re.search(r"s-ok .*\[held: 5h\(\d+h\d+m\)\]", r.stdout), r.stdout)
        check("and it stops counting toward pool headroom",
              re.search(r"All .*5h:0%", r.stdout), r.stdout)

        print("\nA hold on one model's weekly claim leaves the rest of the account")
        st = json.loads((home7 / "state.json").read_text())
        st["accounts"]["s-ok"]["cooldown"] = {
            "seven_day_overage_included": int(time.time() + 4 * 86400)}
        (home7 / "state.json").write_text(json.dumps(st))
        r = ccpool("status", home=home7, api=api)
        check("the hold names Fable, not the whole account",
              re.search(r"s-ok .*\[held: fable\(\d+d\d+h\)\]", r.stdout), r.stdout)
        check("its 5h quota still counts toward pool headroom",
              re.search(r"All .*5h:(?!0%)\d+%", r.stdout), r.stdout)
        check("but its Fable quota does not",
              re.search(r"All .*fable:0%", r.stdout), r.stdout)
        r = ccpool("run", "--", "-p", "hi", "--model", "opus", home=home7, api=api)
        check("and an Opus request still runs on it",
              "ran under tok-ok-s-ok" in r.stdout, r.stdout[-300:])

        print("\n`status` cost stays one request per account")
        home9 = d / "home9"
        add(home9, "work", "tok-ok-work9", api)
        add(home9, "personal", "tok-dead-personal9", api)
        SEEN.clear()
        ccpool("status", home=home9, api=api)
        check("status sends one request per account",
              SEEN == {"tok-ok-work9": 1, "tok-dead-personal9": 1}, SEEN)

        print("\n`ping` opens each window and says when it ends")
        home10 = d / "home10"
        add(home10, "work", "tok-ok-work10", api)
        SEEN.clear(); DROP["n"] = 1
        t0 = time.time()
        r = ccpool("ping", home=home10, api=api)
        took = time.time() - t0
        end = time.strftime("%a %H:%M", time.localtime(SENT.get("reset", 0)))
        check("ping retries after a dropped connection",
              r.returncode == 0 and took >= 1
              and re.search(rf"^\w{{3}} \d\d:\d\d:\d\d work: 5h window ends {end}$",
                            r.stdout, re.M)
              and SEEN == {"tok-ok-work10": 2} and DROP["n"] == 0,
              (r.returncode, round(took, 1), r.stdout, r.stderr[-300:], SEEN))

        home11 = d / "home11"                  # a dead token next to a live one
        add(home11, "work", "tok-ok-work11", api)
        add(home11, "personal", "tok-dead-personal11", api)
        home12 = d / "home12"                  # dead tokens only
        add(home12, "work", "tok-dead-work12", api)
        add(home12, "personal", "tok-dead-personal12", api)
        home13 = d / "home13"                  # an answer with no 5h window
        add(home13, "work", "tok-no5h-work13", api)
        add(home13, "personal", "tok-ok-personal13", api)
        home21 = d / "home21"                  # only an answer with no 5h window
        add(home21, "work", "tok-no5h-work21", api)
        SEEN.clear()
        mixed = ccpool("ping", home=home11, api=api)
        dead = ccpool("ping", home=home12, api=api)
        no5h = ccpool("ping", home=home13, api=api)
        no5h_only = ccpool("ping", home=home21, api=api)
        empty = ccpool("ping", home=d / "home14", api=api)
        parts = {
            "dead next to live": mixed.returncode == 0
            and "personal: no answer" in mixed.stdout
            and "work: 5h window ends" in mixed.stdout
            and SEEN.get("tok-dead-personal11") == 1,
            "dead only": dead.returncode == 1
            and SEEN.get("tok-dead-work12") == 4 and SEEN.get("tok-dead-personal12") == 4
            and "work: no answer" in dead.stdout and "personal: no answer" in dead.stdout,
            "no 5h window": no5h.returncode == 0
            and "work: no 5h window" in no5h.stdout
            and "personal: 5h window ends" in no5h.stdout
            and SEEN.get("tok-no5h-work13") == 1
            # Alone in the pool it must still count as an answer: no retry.
            and no5h_only.returncode == 0 and SEEN.get("tok-no5h-work21") == 1,
            "empty pool": empty.returncode == 0 and empty.stdout.strip() == "no accounts",
        }
        check("ping stops on a dead token", all(parts.values()),
              (parts, SEEN, mixed.stdout, dead.stdout, no5h.stdout, empty.stdout))
        lines = [ln for r in (mixed, dead, no5h) for ln in r.stdout.splitlines() if ln]
        check("ping lines carry a time",
              len(lines) == 6
              and all(re.match(r"^\w{3} \d\d:\d\d:\d\d ", ln) for ln in lines),
              lines)

        home15 = d / "home15"
        add(home15, "work", "tok-quota-work15", api)
        add(home15, "personal", "tok-ok-personal15", api)
        USAGE.clear(); USAGE["tok-quota-work15"] = 0.995
        r = ccpool("ping", home=home15, api=api)
        st = home15 / "state.json"
        cd = json.loads(st.read_text()).get("accounts", {}) if st.exists() else {}
        check("ping records what status records",
              re.search(r"work: 5h window ends .* \[benched: 5h\]$", r.stdout, re.M)
              and "five_hour" in cd.get("work", {}).get("cooldown", {})
              and not cd.get("personal", {}).get("cooldown")
              and "five_hour" in cd.get("personal", {}).get("reset", {}),
              (r.stdout, cd))

        print("\n`schedule` stores the times and installs one launchd job")
        plist = SANDBOX["home"] / "Library" / "LaunchAgents" / "ccpool.ping.plist"
        calls = SANDBOX["home"] / "launchctl.log"
        job = f"gui/{os.getuid()}"

        def launchctl_calls():
            return calls.read_text().splitlines() if calls.exists() else []

        home16 = d / "home16"
        add(home16, "work", "tok-ok-work16", api)
        add(home16, "personal", "tok-ok-personal16", api)
        vault16 = home16 / "vault.json"
        before = vault16.read_bytes()
        calls.unlink(missing_ok=True)
        # Out of order and with a repeat: stored sorted, once each.
        r = ccpool("schedule", "15:01", "05:01", "10:01", "05:01", home=home16, api=api)
        v = json.loads(vault16.read_text())
        pl = plistlib.loads(plist.read_bytes()) if plist.exists() else {}
        cal = pl.get("StartCalendarInterval", [])
        args = pl.get("ProgramArguments", [])
        env = pl.get("EnvironmentVariables", {})
        log = str(home16 / "ping.log")
        shown = ccpool("schedule", home=home16, api=api)
        parts = {
            "exit 0": r.returncode == 0,
            "vault key": v.get("schedule") == ["05:01", "10:01", "15:01"],
            "label": pl.get("Label") == "ccpool.ping",
            # launchd ignores a string Hour or Minute, and a Weekday key would
            # limit the job to one day of the week.
            "calendar": cal == [{"Hour": 5, "Minute": 1}, {"Hour": 10, "Minute": 1},
                                {"Hour": 15, "Minute": 1}]
            and all(type(c["Hour"]) is int and type(c["Minute"]) is int for c in cal),
            "runs ping": args[-1:] == ["ping"] and args[1:2] == [str(HERE / "ccpool.py")],
            "env": env.get("CCPOOL_HOME") == str(home16),
            "log": pl.get("StandardOutPath") == log and pl.get("StandardErrorPath") == log,
            "launchctl": launchctl_calls() == [f"bootout {job}/ccpool.ping",
                                               f"bootstrap {job} {plist}"],
            "shown": shown.returncode == 0 and "05:01 10:01 15:01" in shown.stdout
            and "every day" in shown.stdout and "installed" in shown.stdout
            and "not installed" not in shown.stdout and len(launchctl_calls()) == 2,
        }
        check("schedule writes vault key and plist", all(parts.values()),
              (parts, r.returncode, r.stderr[-300:], v.get("schedule"), pl,
               launchctl_calls(), shown.stdout))

        mode = stat.S_IMODE(vault16.stat().st_mode)
        kept = json.loads(vault16.read_text())["accounts"] == json.loads(before)["accounts"]
        calls.unlink(missing_ok=True)
        off = ccpool("schedule", "off", home=home16, api=api)
        check("schedule keeps accounts byte-identical",
              kept and mode == 0o600
              and off.returncode == 0 and vault16.read_bytes() == before
              and stat.S_IMODE(vault16.stat().st_mode) == 0o600
              and not plist.exists()
              and launchctl_calls() == [f"bootout {job}/ccpool.ping"],
              (kept, oct(mode), off.returncode, off.stdout, off.stderr[-300:],
               plist.exists(), launchctl_calls()))

        home17 = d / "home17"
        add(home17, "work", "tok-ok-work17", api)
        vault17 = home17 / "vault.json"
        before = vault17.read_bytes()
        calls.unlink(missing_ok=True)
        bad = [ccpool("schedule", t, home=home17, api=api) for t in ("25:00", "5:01")]
        empty = ccpool("schedule", "05:01", home=d / "home18", api=api)
        parts = {
            "bad times": all(b.returncode == 2 and "HH:MM" in b.stderr for b in bad)
            and vault17.read_bytes() == before,
            "empty pool": empty.returncode == 2 and "no accounts" in empty.stderr
            and not (d / "home18" / "vault.json").exists(),
            "nothing installed": not plist.exists() and not launchctl_calls(),
        }
        warn = ccpool("schedule", "05:00", home=home17, api=api)
        parts["HH:00 warns"] = warn.returncode == 0 and "05:01" in warn.stderr
        check("schedule rejects bad input", all(parts.values()),
              (parts, [(b.returncode, b.stderr) for b in bad], empty.returncode,
               empty.stderr, warn.returncode, warn.stderr, launchctl_calls()))
        plist.unlink(missing_ok=True)

        # A plist left by another CCPOOL_HOME, or by a deleted ~/.ccpool.
        home19 = d / "home19"
        add(home19, "work", "tok-ok-work19", api)
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(plistlib.dumps({"Label": "ccpool.ping"}))
        calls.unlink(missing_ok=True)
        stray = ccpool("schedule", "off", home=home19, api=api)
        again = ccpool("schedule", "off", home=home19, api=api)
        check("schedule off removes a plist with no key",
              stray.returncode == 0 and stray.stdout.strip() == "schedule off"
              and not plist.exists()
              and launchctl_calls()[:1] == [f"bootout {job}/ccpool.ping"]
              and again.returncode == 0 and again.stdout.strip() == "no schedule",
              (stray.returncode, stray.stdout, again.returncode, again.stdout,
               plist.exists(), launchctl_calls()))

        home20 = d / "home20"
        add(home20, "work", "tok-ok-work20", api)
        SEEN.clear()
        r = ccpool("schedule", "05:01", home=home20, api=api)
        check("schedule sends no request", r.returncode == 0 and SEEN == {},
              (r.returncode, r.stderr[-300:], SEEN))
        plist.unlink(missing_ok=True)

        # The plist says what runs, even when another CCPOOL_HOME wrote it.
        home22 = d / "home22"
        add(home22, "personal", "tok-ok-personal22", api)
        ccpool("schedule", "05:01", "10:01", home=home16, api=api)
        ccpool("schedule", "22:01", home=home22, api=api)
        shown = ccpool("schedule", home=home16, api=api)
        check("schedule show reports the installed job",
              shown.returncode == 0 and "22:01" in shown.stdout
              and f"another CCPOOL_HOME: {home22}" in shown.stdout
              and "05:01 10:01, every day" in shown.stdout,
              (shown.returncode, shown.stdout))
        plist.unlink(missing_ok=True)

        home23 = d / "home23"
        add(home23, "work", "tok-ok-work23", api)
        flag = SANDBOX["home"] / "fail-bootstrap"
        flag.touch()
        r = ccpool("schedule", "05:01", home=home23, api=api)
        v = json.loads((home23 / "vault.json").read_text())
        check("schedule reports a failed bootstrap",
              r.returncode == 1 and "Bootstrap failed: 5" in r.stderr
              and "next login" in r.stderr and "ccpool schedule 05:01" in r.stderr
              and v.get("schedule") == ["05:01"],
              (r.returncode, r.stderr[-400:], v.get("schedule")))
        flag.unlink()
        plist.unlink(missing_ok=True)

        # launchd starts the job in `/`: a relative home must be written absolute.
        rel = d / "relcwd"
        rel.mkdir()
        add("relhome", "work", "tok-ok-work24", api, cwd=rel)
        r = ccpool("schedule", "05:01", home="relhome", api=api, cwd=rel)
        try:
            pl = plistlib.loads(plist.read_bytes())
            env_home = pl["EnvironmentVariables"]["CCPOOL_HOME"]
            out = pl["StandardOutPath"]
            ok = (Path(env_home).is_absolute() and Path(out).is_absolute()
                  and Path(env_home).resolve() == (rel / "relhome").resolve()
                  and Path(out).resolve() == (rel / "relhome" / "ping.log").resolve())
        except Exception as e:
            env_home = out = repr(e)
            ok = False
        shown = ccpool("schedule", home="relhome", api=api, cwd=rel)
        check("schedule writes an absolute home",
              ok and f": installed for {env_home}, ping at 05:01" in shown.stdout
              and "another CCPOOL_HOME" not in shown.stdout,
              (r.returncode, env_home, out, shown.stdout))
        plist.unlink(missing_ok=True)
    finally:
        srv.shutdown()
        shutil.rmtree(d, ignore_errors=True)
        shim.unlink(missing_ok=True)

    print(f"\n{'FAILED: ' + ', '.join(FAILURES) if FAILURES else 'all checks passed'}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())

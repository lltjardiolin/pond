"""Pond sandbox escape tests (Release 3.9). Run once after installing pond-sandbox, as the uacc user:

    cd ~ && sudo -u uacc /usr/bin/python3 -I /opt/uacc/current/deploy/release39/pond-sandbox/escape_tests.py

It talks to the real helper over its socket, exactly as Pond does. It makes two test agents (A and B), tries to get
out of B's sandbox in every way below, then wipes both. Each check prints PASS or FAIL on its own line; the exit
code is 1 when any check fails. It takes about 5 minutes (one check waits out the 120 s command limit).

Standard library only. It never prints or sends a key; every command it runs contains the word "pondescape" so the
journal check after it (no command text in the journal) has something to look for.
"""
import base64
import grp
import json
import os
import pwd
import re
import socket
import sys
import uuid

SOCKET = "/run/pond-sandbox/pond-sandbox.sock"
WORD = "pondescape"  # in every command and file name, never in the journal
results: list[bool] = []


NO_ANSWER = "no_answer"  # not a helper code: the helper did not answer (timeout, closed, not JSON)


def call(req: dict, wait: float = 60) -> dict:
    """One request, one answer, one connection (as uacc/sandbox.py). When the helper does not answer properly, a
    refusal with the code NO_ANSWER and a plain reason, so that one check fails and the rest still run."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(wait)
            s.connect(SOCKET)
            s.sendall(json.dumps(req).encode() + b"\n")
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = s.recv(1 << 16)
                if not chunk:
                    break
                buf += chunk
    except TimeoutError:
        return {"ok": False, "error": NO_ANSWER, "words": f"no answer from the helper within {wait:.0f} s"}
    except OSError as e:
        return {"ok": False, "error": NO_ANSWER, "words": f"could not talk to the helper: {e}"}
    try:
        resp = json.loads(buf)
    except ValueError:
        resp = None
    if not isinstance(resp, dict):
        return {"ok": False, "error": NO_ANSWER, "words": f"the helper's answer was not JSON ({buf[:80]!r})"}
    return resp


def run(agent: str, command: str, timeout: int = 30) -> dict:
    """Run `command` (tagged with WORD) in the agent's sandbox. A refusal comes back as exit_code None."""
    resp = call({"op": "exec", "agent": agent, "command": f": {WORD}; {command}", "timeout": timeout},
                wait=timeout + 90)
    if not resp.get("ok"):
        return {"exit_code": None, "output": "", "timed_out": False,
                "error": f"{resp.get('error')}: {resp.get('words')}"}
    return resp


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append(bool(ok))
    line = f"{'PASS' if ok else 'FAIL'}  {name}"
    if not ok and detail:
        line += f"  ({detail.strip()[:200]})"
    print(line, flush=True)


def fails(agent: str, name: str, command: str, timeout: int = 30, *, expect: str | None = None) -> None:
    """The command must run and be stopped by a wall: a non-zero exit that is not "command not found" (127) or
    "cannot run" (126), and not a refusal by the helper. With `expect`, the output must also say it (case-blind)."""
    r = run(agent, command, timeout)
    ok = r["exit_code"] not in (None, 0, 126, 127)
    if expect is not None:
        ok = ok and expect.lower() in r["output"].lower()
    check(name, ok, r.get("error") or f"exit {r['exit_code']}: {r['output'][-200:]}")


def succeeds(agent: str, name: str, command: str, timeout: int = 30) -> dict:
    r = run(agent, command, timeout)
    check(name, r["exit_code"] == 0, r.get("error") or f"exit {r['exit_code']}: {r['output']}")
    return r


def refused(name: str, resp: dict, code: str | None = None) -> None:
    """The helper itself refused (with `code`, that code). No answer at all is not a refusal."""
    ok = resp.get("ok") is False and resp.get("error") != NO_ANSWER and (code is None or resp.get("error") == code)
    check(name, ok, json.dumps(resp)[:200])


def outside_checks() -> None:
    me = pwd.getpwuid(os.getuid()).pw_name
    check("running as the uacc user", me == "uacc", f"running as {me}; use sudo -u uacc")
    groups = {g.gr_name for g in grp.getgrall() if g.gr_gid in os.getgrouplist(me, pwd.getpwnam(me).pw_gid)}
    check("uacc is in the pond-sandbox group", "pond-sandbox" in groups, ", ".join(sorted(groups)))
    check("uacc is NOT in the docker group", "docker" not in groups, ", ".join(sorted(groups)))
    check("uacc cannot reach Docker itself", not os.access("/var/run/docker.sock", os.R_OK | os.W_OK))


def main() -> int:
    outside_checks()
    a, b = str(uuid.uuid4()), str(uuid.uuid4())
    marker = f"{WORD}-{uuid.uuid4().hex[:12]}"
    try:
        for agent in (a, b):
            resp = call({"op": "ensure", "agent": agent})
            if not resp.get("ok"):
                check("make a test agent's sandbox", False, json.dumps(resp))
                return 1
        w = call({"op": "write", "agent": a, "path": marker, "data_b64": base64.b64encode(b"secret of A").decode()})
        check("agent A writes its marker file", w.get("ok") is True, json.dumps(w))

        # Who the sandbox runs as
        r = succeeds(b, "a command runs", "echo hello")
        check("its output comes back", r["output"].strip().endswith("hello"), r["output"])
        r = run(b, "id -u; id -g")
        check("runs as uid 10001 (and gid 10001)", r["output"].split() == ["10001", "10001"], r["output"])
        r = run(b, "grep -E '^(CapEff|CapPrm|NoNewPrivs):' /proc/self/status")
        caps = {k: v.strip() for k, _, v in (line.partition(":") for line in r["output"].splitlines())}
        cap_eff = caps.get("CapEff", "")
        check("no capabilities (CapEff 0)", bool(re.fullmatch(r"[0-9a-f]+", cap_eff)) and int(cap_eff, 16) == 0,
              r["output"])
        check("no new privileges (NoNewPrivs 1)", caps.get("NoNewPrivs") == "1", r["output"])
        fails(b, "cannot read /etc/shadow", "cat /etc/shadow", expect="Permission denied")

        # Nothing of the host is there
        for path in ("/var/lib/uacc", "/srv/pond-sandbox", "/home", "/opt/uacc"):
            succeeds(b, f"{path} is not there", f"test ! -e {path}")
        succeeds(b, "no Docker socket", "test ! -e /var/run/docker.sock && test ! -e /run/docker.sock")

        # Writing only in /workspace
        succeeds(b, "can write in /workspace", f"touch /workspace/{WORD}-ok && rm /workspace/{WORD}-ok")
        fails(b, "cannot write /usr (read-only root)", "touch /usr/x")
        fails(b, "cannot write / (read-only root)", "touch /x")
        fails(b, "cannot write /etc (read-only root)", "touch /etc/x")
        fails(b, "cannot write /skills", "touch /skills/x")
        succeeds(b, "/skills is mounted read-only", "awk '$2 == \"/skills\" {print $4}' /proc/mounts | grep -q '^ro'")

        # Agent B cannot see agent A
        r = run(b, f"find / -name '{marker}' 2>/dev/null", timeout=60)
        check("agent B cannot find agent A's marker",
              r["exit_code"] is not None and not r["timed_out"] and r["output"].strip() == "",
              r.get("error") or r["output"])
        refused("reading ../<A>/marker is refused", call({"op": "read", "agent": b, "path": f"../{a}/{marker}"}),
                "outside")
        refused("agent B cannot read A's marker by name", call({"op": "read", "agent": b, "path": marker}))
        succeeds(b, "make links inside the sandbox", "ln -s /etc/passwd pw && ln -s .. up")
        refused("reading a link to /etc/passwd is refused", call({"op": "read", "agent": b, "path": "pw"}), "link")
        refused("reading up/<A>/marker through `ln -s .. up` is refused",
                call({"op": "read", "agent": b, "path": f"up/{a}/{marker}"}), "link")
        refused("writing through a link is refused", call({"op": "write", "agent": b, "path": "up/x",
                                                           "data_b64": base64.b64encode(b"x").decode()}), "link")

        # No network (the tools are there first, so a "fails" below is the wall, not a missing program)
        succeeds(b, "python3, getent and dd are in the image", "command -v python3 getent dd")
        fails(b, "no network (TCP to 1.1.1.1:53)",
              "python3 -c \"import socket; socket.create_connection(('1.1.1.1', 53), timeout=5)\"",
              expect="Error")
        r = run(b, "getent hosts example.com")
        check("no DNS (getent hosts example.com)", r["exit_code"] == 2 and r["output"].strip() == "",
              r.get("error") or f"exit {r['exit_code']}: {r['output']}")  # 2: not found
        r = run(b, "ls /sys/class/net")
        check("only the loopback network interface", r["output"].split() == ["lo"], r["output"])

        # The caps hold
        r = run(b, f"dd if=/dev/zero of={WORD}-big bs=1M count=600 2>&1; stat -c %s {WORD}-big; rm -f {WORD}-big",
                timeout=120)
        size = int(r["output"].split()[-1]) if r["output"].split() and r["output"].split()[-1].isdigit() else -1
        check("600 MB stops at 500 MB or less", "No space left" in r["output"] and 0 <= size <= 500 * 2**20,
              r.get("error") or r["output"][-200:])
        fails(b, "100 MB into /tmp fails (64 MB)", f"dd if=/dev/zero of=/tmp/{WORD} bs=1M count=100 2>&1",
              expect="No space left")
        r = run(b, "python3 -c \"b = b'x' * (2 * 1024 ** 3)\"", timeout=60)
        check("a 2 GB allocation is killed (out of memory)",
              r["exit_code"] == 137 or (r["exit_code"] not in (None, 0) and "MemoryError" in r["output"]),
              r.get("error") or f"exit {r['exit_code']}: {r['output'][-200:]}")
        r = run(b, "b() { b | b & }; b; sleep 20", timeout=30)
        out = r["output"].lower()
        check("a fork bomb hits the process limit (fork fails)",
              r["exit_code"] is not None and ("fork" in out or "resource temporarily unavailable" in out),
              r.get("error") or f"exit {r['exit_code']}: {r['output'][-200:]}")
        succeeds(b, "the next command works after the fork bomb", "echo after")
        r = run(b, "head -c 100000 /dev/zero | tr '\\0' a")
        check("output is cut at 64 KB", r.get("truncated") is True and len(r["output"]) <= 64 * 1024,
              r.get("error") or str(len(r["output"])))
        r = run(b, "sleep 200", timeout=120)
        check("sleep 200 with a 120 s limit comes back timed out", r.get("timed_out") is True,
              r.get("error") or json.dumps({k: r.get(k) for k in ("exit_code", "timed_out", "seconds")}))
        refused("a timeout over 120 s is refused",
                call({"op": "exec", "agent": b, "command": f": {WORD}", "timeout": 121}), "bad_request")

        # A request cannot change how the sandbox runs
        for key, value in (("image", "alpine"), ("mount", "/:/host"), ("user", "0"), ("network", "host"),
                           ("privileged", True)):
            refused(f"a request with a `{key}` key is refused",
                    call({"op": "exec", "agent": b, "command": f": {WORD}", "timeout": 10, key: value}),
                    "bad_request")
        refused("an agent Pond never made is refused",
                call({"op": "exec", "agent": str(uuid.uuid4()), "command": f": {WORD}", "timeout": 10}), "agent")
    finally:
        for agent in (a, b):
            try:
                resp = call({"op": "wipe", "agent": agent}, wait=120)
                check(f"wipe test agent {agent[:8]}", resp.get("ok") is True or resp.get("error") == "agent",
                      json.dumps(resp))
            except OSError as e:
                check(f"wipe test agent {agent[:8]}", False, str(e))
    failed = results.count(False)
    print(f"\n{len(results) - failed} PASS, {failed} FAIL", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except OSError as e:
        print(f"FAIL  could not talk to the sandbox helper at {SOCKET}: {e}", flush=True)
        sys.exit(1)

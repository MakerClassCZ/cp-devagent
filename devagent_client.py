#!/usr/bin/env python3
"""devagent client - drive a board over the devagent HTTP bridge (drive + serial + probe).

    python devagent_client.py --host 192.168.1.150 --port 8101 [--board jam] [--token T] COMMAND ...

The board, as cpapi.py has it for the lab (COMMAND --help has the options):
%s
    run CODE               a file as code.py, or a folder's files, started; its console until it ends

What only a real board has:
    note [TEXT|clear]      who is using it and for what           free      space on the drive
    reset [soft|hard]      hard: over the probe, else the REPL     snippets · snippet ID
    uf2 FILE.uf2 · bootloader [enter]                              (BOOTSEL)
    ocd start|stop|status · ocd cmd "halt" · flash FILE.elf        (over the debug probe)

The agent:
    health · version · ports · boards · board [port=COM7 path=M:\\ ...] · forget [ID]
    shell                  the same commands at a prompt, host and board kept, Tab completes
    skill install [DIR...] the agent skill, for Claude Code and Codex

Older names still work: repl (exec --interrupt), snapshot (display), puttree (put), rmdir (rm),
reboot (reload), tail; --ms N (--timeout, in milliseconds), list --dir D.

Importable too, which is the point - a session should not re-derive this:

    from devagent_client import Agent
    b = Agent("192.168.1.150", 8101, token="T").board("jam")
    b.write_file("game.py", open("game.py", "rb").read())
    print(b.exec("import game; game.main()", interrupt=True, timeout=60))

A board is a cpapi.Board (cpapi.py beside this file, a copy of CP Desktop Lab's client): exec,
eval, wait, read, write_file, run_file, display ... are the lab's, seconds and all, so a script
for one runs on the other. What only a real board has is added here: note, reset, uf2, ocd, flash.

`exec` runs in the REPL WITHOUT writing the drive - use it for anything that resets the board,
since a reset left in code.py re-runs on every boot and traps the board in a loop.

Errors are exceptions: cpapi.ApiError(status, message) for anything the agent refused, OSError
when no agent answers. The command line prints the message and exits 1; 64 for wrong arguments,
69 when nothing answers, and for `run` 2 in safe mode, 3 when the program ended in an exception.
"""
import argparse
import cmd
import glob
import http.client
import json
import os
import shlex
import sys
from urllib.parse import quote, urlencode

import cpapi
from cpapi import EX_UNAVAILABLE, EX_USAGE, ApiError, Board, CircuitPythonError, install_skill, plain

LAB_ONLY = ("state", "panel")          # virtual parts: a board answers 404
HELP = __doc__.split("Importable")[0].strip() % "\n".join("  " + x for x in cpapi.command_help(LAB_ONLY).split("\n"))


def _data(source):
    """A file's bytes, or the bytes themselves."""
    if isinstance(source, (bytes, bytearray)):
        return bytes(source)
    with open(source, "rb") as f:
        return f.read()


class AgentBoard(Board):
    """One board of an agent: the lab's Board, and what only a real board has."""

    def _post(self, path, data=b"", timeout=30, **params):
        q = {k: int(v) if isinstance(v, bool) else v for k, v in params.items() if v is not None}
        return self.request("POST", path + ("?" + urlencode(q) if q else ""), body=data, timeout=timeout)

    def note(self, text=None):
        """What someone says they are doing on this board: `note()` reads it (`note`, `note_age_s`),
        `note("heap bench, fw 565195458b")` leaves one and `note("")` takes it away. A courtesy
        between the people and agents who share a board, not a lock: nothing is refused. Leaving
        one returns the note it replaced (`replaced`, `replaced_age_s`)."""
        if text is None:
            return self.request("GET", "/api/note")
        if not text.strip():
            return self.request("DELETE", "/api/note")
        return self._post("/api/note", text.encode("utf-8"))

    def reset(self):
        """A real reset: over the probe when one is running, otherwise from the REPL."""
        return self._post("/api/reset")

    # ---- bootloader / UF2 ----
    def bootloader(self):
        return self.request("GET", "/api/bootloader")

    def enter_bootloader(self, method="repl", timeout=20):
        return self._post("/api/bootloader/enter", timeout=timeout + 20, method=method,
                          timeout_ms=int(timeout * 1000))

    def uf2(self, source, enter=True, wait=True):
        """Flash a .uf2 the bootloader way: enter BOOTSEL, copy, wait for the board back."""
        return self._post("/api/uf2", _data(source), timeout=300, enter=enter, wait=wait)

    # ---- debug probe ----
    def ocd(self, action="status", cfg=None):
        if action == "status":
            return self.request("GET", "/api/ocd")
        if action not in ("start", "stop"):
            raise ValueError("ocd action must be start, stop, status or cmd, not %r" % action)
        return self._post("/api/ocd/" + action, cfg=cfg if action == "start" else None)

    def ocd_cmd(self, command):
        return self._post("/api/ocd/cmd", command.encode(), timeout=150)["output"]

    def flash(self, source, verify=True, reset=True, offset=None):
        """Program a firmware image over the probe. offset: where a raw image belongs."""
        return self._post("/api/ocd/flash", _data(source), timeout=900, verify=verify, reset=reset,
                          offset=offset)


class Agent:
    """A dev agent: the host and its boards."""

    def __init__(self, host="127.0.0.1", port=8100, token=None):
        self.url = "http://%s:%d/" % (host, port)
        self.token = token or ""
        self._http = Board.attach(self.url, self.token)
        self._http.retry = 0

    def board(self, id=None):
        """The board of that id; without one the only board, never a guess between several."""
        b = AgentBoard.attach(self.url + "boards/%s/" % quote(id or self.only_board()), self.token)
        b.retry = 0
        return b

    def only_board(self):
        ids = [b["id"] for b in self.boards()]
        if len(ids) != 1:
            raise ValueError("which board? pass --board ID (configured: %s)" % (", ".join(ids) or "none"))
        return ids[0]

    def version(self):
        return self._http.request("GET", "/version")

    def health(self):
        return self._http.request("GET", "/health")

    def discover(self):
        """Serial ports, drives, OpenOCD configs and capture devices the host can see."""
        return self._http.request("GET", "/discover", timeout=60)

    def snippets(self):
        """The canned scripts: [{"id", "label", "code"}]; run one with board.exec(code)."""
        return self._http.request("GET", "/snippets")

    def boards(self):
        return self._http.request("GET", "/boards")

    def set_board(self, id, **fields):
        """Add or edit a board: `set_board("jam", port="COM7")` changes one field, the rest keep
        their values (None clears one). A new id needs at least a drive or a port. Not needed for
        the same board on a new COM number / drive letter - the agent follows it by UID."""
        return self._http.request("POST", "/boards", body=dict(fields, id=id))

    def forget_board(self, id):
        return self._http.request("DELETE", "/boards?" + urlencode({"id": id}))


UNREACHABLE = (OSError, http.client.HTTPException)


def _why(e, url):
    """(what to say, the exit status) for what a command raised."""
    text, status = cpapi.failed(e, url)
    if status == EX_UNAVAILABLE:
        text = ("devagent unreachable at %s (%s) - is it running there? `python devagent.py` on the host, "
                "`health` here to check" % (url, e))
    return text, status


class Shell(cmd.Cmd):
    """`devagent_client.py shell`: the CLI commands at a prompt, host/port/token kept between them,
    the current board in the prompt (`use ID` switches), history + tab completion via readline
    where it exists. Every line is dispatched through main(), so shell and CLI cannot drift."""
    LOCAL_ARG = ("put", "puttree", "run", "uf2", "flash")             # first arg = a local path
    REMOTE_ARG = ("get", "rm", "rmdir", "mkdir", "list")               # first arg = a remote path
    WORDS = {"ocd": ["start", "stop", "status", "cmd"], "reset": ["soft", "hard"],
             "bootloader": ["enter"], "note": ["clear"]}

    def __init__(self, host, port, token=None, board=None):
        super().__init__()
        self.base = ["--host", host, "--port", str(port)] + (["--token", token] if token else [])
        self.board = board
        self.agent = Agent(host, port, token)
        try:
            import readline                 # history + line editing, where the platform has it
            readline.set_completer_delims(" \t\n")
        except ImportError:
            pass

    # -- prompt / banner
    def _prompt(self):
        self.prompt = "%s> " % (self.board or self.agent.url.split("//", 1)[-1].strip("/"))

    def preloop(self):
        try:
            ids = [b["id"] for b in self.agent.boards()]
            if len(ids) == 1 and not self.board:
                self.board = ids[0]
            print("devagent %s · boards: %s · `use ID` switches, `console` = live REPL, "
                  "Ctrl-D quits" % (self.agent.url, ", ".join(ids) or "-"))
        except Exception as e:
            print("devagent: %s" % _why(e, self.agent.url)[0])
        self._prompt()

    def postcmd(self, stop, line):
        self._prompt()
        return stop

    def emptyline(self):
        return False

    # -- the shell's own commands
    def do_use(self, arg):
        """use ID          make ID the current board (the prompt shows it)"""
        arg = arg.strip()
        if not arg:
            print(self.board or "(no board selected)")
        else:
            self.board = arg

    def do_quit(self, arg):
        return True

    do_exit = do_EOF = do_quit

    def do_help(self, arg):
        print(HELP.split("\n\n", 1)[1])
        print("\nuse ID switches the board; quit or Ctrl-D leaves.")

    # -- everything else = the CLI, argv rebuilt per line
    def default(self, line):
        try:
            argv = shlex.split(line)
        except ValueError as e:
            print("parse error: %s" % e)
            return
        if not argv:
            return
        if argv[0] not in NAMES:
            print("unknown command %r - `help` lists them" % argv[0])
            return
        argv = self.base + (["--board", self.board] if self.board else []) + argv
        try:
            main(argv)
        except SystemExit as e:                # argparse errors: stay in the shell
            if e.code not in (0, None):
                print("(exit %s)" % e.code)
        except KeyboardInterrupt:
            print("^C")
        except Exception as e:                 # a bug must not take the shell down with it
            print("%s: %s" % (type(e).__name__, e))

    # -- completion
    def completenames(self, text, *ignored):
        return [c for c in sorted(NAMES + ["use", "help", "quit"]) if c.startswith(text)]

    def completedefault(self, text, line, begidx, endidx):
        words = line[:begidx].split()
        head = words[0] if words else ""
        nth = len(words)                   # which argument is being completed (1 = first)
        try:
            if head == "use":
                cands = [b["id"] for b in self.agent.boards()]
            elif head == "snippet":
                cands = [sn["id"] for sn in self.agent.snippets()]
            elif head in self.WORDS and nth == 1:
                cands = self.WORDS[head]
            elif head in self.LOCAL_ARG and nth == 1:
                cands = [p + ("/" if os.path.isdir(p) else "") for p in glob.glob(text + "*")]
            elif head in self.REMOTE_ARG or (head in self.LOCAL_ARG and nth == 2):
                folder, _, stem = text.rpartition("/")
                cands = [e["path"] + ("/" if e["dir"] else "")
                         for e in self.agent.board(self.board).list_files(folder)]
                return [c for c in cands if c.startswith(text)]
            else:
                return []
        except Exception:
            return []
        return [c for c in cands if c.startswith(text)]

    complete_use = completedefault


def shell(host, port, token=None, board=None):
    try:
        Shell(host, port, token, board).cmdloop()
    except KeyboardInterrupt:
        print()
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EX_USAGE, "%s: error: %s\n" % (self.prog, message))


# What only a real board or the agent has: its arguments. The rest of the commands is cpapi's.
OWN = {"health": "", "version": "", "ports": "", "boards": "", "board": "field*", "forget": "id?",
       "note": "text*", "free": "", "reset": "how?", "snippets": "", "snippet": "id", "shell": "",
       "ocd": "action? argument?", "bootloader": "action? method?", "uf2": "file", "flash": "file",
       "tail": "", "skill": "argument*"}
OLD = {"repl": "exec", "snapshot": "display", "puttree": "put", "rmdir": "rm", "reboot": "reload"}
NAMES = sorted((set(cpapi.COMMANDS) - set(LAB_ONLY)) | set(OWN) | set(OLD) | {"run"})


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    ap = Parser(prog="devagent_client.py", add_help=False, allow_abbrev=False,
                usage="devagent_client.py [--host H] [--port 8100] [--board ID] [--token T] COMMAND ...")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--board", default=None, help="board id (only needed if the agent has several)")
    ap.add_argument("--token", default=os.environ.get("DEVAGENT_TOKEN") or os.environ.get("CIRCUITPY_API_TOKEN"),
                    help="the agent's token (or DEVAGENT_TOKEN, CIRCUITPY_API_TOKEN in the environment)")
    ap.add_argument("--ms", type=int, default=None)
    # The agent and the board are named anywhere on the line; the rest is the command's.
    end = argv.index("--") if "--" in argv else len(argv)
    a, rest = ap.parse_known_args(argv[:end])
    if rest[:1] in (["-h"], ["--help"]):
        print(HELP)
        return 0
    if rest == ["--version"]:
        print("devagent_client.py, control API version %d" % cpapi.API_VERSION)
        return 0
    rest += argv[end:]
    at = next((i for i, x in enumerate(rest) if x in NAMES), 0) if rest[:1] and rest[0].startswith("-") else 0
    if not rest or rest[at] not in NAMES:
        ap.error("unknown command %r - --help lists them" % rest[at] if rest else "a command is missing")
    name, rest = rest[at], rest[:at] + rest[at + 1:]
    if hasattr(sys.stdout, "reconfigure"):     # a board prints what the terminal may not have
        sys.stdout.reconfigure(errors="replace")
    agent = Agent(a.host, a.port, a.token)
    try:
        if name in OWN:
            return _own(name, rest, a, agent)
        if a.ms is not None and name in ("repl", "exec", "read", "run"):
            rest = ["--timeout", str(a.ms / 1000.0)] + rest
        if name == "run":
            return cpapi.run(rest, agent.board(a.board), "devagent_client.py run")
        if name in OLD or name == "list":
            rest = _as_before(name, rest)
        return cpapi.command(OLD.get(name, name), rest, agent.board(a.board), "devagent_client.py")
    except (ApiError, CircuitPythonError, ValueError) + UNREACHABLE as e:
        text, status = _why(e, agent.url)
        print("error: " + text, file=sys.stderr)
        return status


def _as_before(name, rest):
    """The arguments of an older name as the command of today takes them."""
    if name == "repl":
        return ["--interrupt"] + rest
    if name == "puttree":                                # a folder's files, to the root by default
        return rest if len([x for x in rest if not x.startswith("--")]) > 1 else rest + ["."]
    if name == "list" and "--dir" in rest[:-1]:
        at = rest.index("--dir")
        return rest[:at] + rest[at + 1:]
    return rest


def _own(c, argv, a, agent):
    """A command of OWN."""
    ap = Parser(prog="devagent_client.py " + c, description="See devagent_client.py --help.")
    for word in OWN[c].split():
        ap.add_argument(word.strip("*?"), nargs=word[-1] if word[-1] in "*?" else None)
    if c == "tail":
        ap.add_argument("--from", dest="since", type=int, default=-1, help="offset to continue from")
    try:
        x = ap.parse_args(argv)
    except SystemExit as e:
        return e.code or 0

    def show(v):
        print(json.dumps(v, indent=1) if isinstance(v, (dict, list)) else v)

    def board():
        return agent.board(a.board)

    if c == "health":
        show(agent.health())
    elif c == "version":
        show(agent.version())
    elif c == "ports":
        show(agent.discover())
    elif c == "boards":
        for b in agent.boards():
            print("%-10s drive=%-14s serial=%-8s ocd=%-7s video=%-12s uid=%s"
                  % (b["id"], b.get("drive") or "-", b.get("port") or "-",
                     b.get("ocd") or "-", b.get("video") or "-", b.get("uid") or "-"))
            if b.get("note"):
                print("%-10s note (%d min ago): %s" % ("", (b.get("note_age_s") or 0) // 60, b["note"]))
    elif c == "board":                                   # board port=COM7 path=M:\  (edit / add)
        if any("=" not in kv for kv in x.field):
            ap.error("fields are KEY=VALUE")
        fields = dict(kv.split("=", 1) for kv in x.field)
        for k, v in fields.items():
            fields[k] = None if v in ("", "none", "null") else v
        id = fields.pop("id", None) or a.board or agent.only_board()
        if fields:
            show(agent.set_board(id, **fields))
        else:                                            # no fields: show the board, change nothing
            found = [b for b in agent.boards() if b["id"] == id]
            if not found:
                raise ApiError(404, "no such board: %s" % id)
            show(found[0])
    elif c == "forget":
        show(agent.forget_board(x.id or a.board or agent.only_board()))
    elif c == "snippets":
        for sn in agent.snippets():
            print("%-10s %s" % (sn["id"], sn["label"]))
    elif c == "snippet":
        found = [sn for sn in agent.snippets() if sn["id"] == x.id]
        if not found:
            raise ApiError(404, "no snippet %r" % x.id)
        return cpapi.command("exec", ["--interrupt", "--timeout", str((a.ms or 10000) / 1000.0), "--", found[0]["code"]],
                             board(), "devagent_client.py")
    elif c == "skill":
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills", "cp-devagent")
        return install_skill(src, x.argument, "usage: devagent_client.py skill install [DIR...]   (default "
                             "~/.claude/skills and ~/.agents/skills)\n       devagent_client.py skill path")
    elif c == "shell":
        return shell(a.host, a.port, a.token, a.board)

    elif c == "note":                                    # note | note "heap bench" | note clear
        show(board().note(None if not x.text else "" if x.text == ["clear"] else " ".join(x.text)))
    elif c == "free":
        i = board().info()
        if i["drive_free"] is None:
            raise ApiError(503, "the board has no drive to measure")
        print("%.1f KB free of %.1f KB" % (i["drive_free"] / 1024.0, i["drive_total"] / 1024.0))
    elif c == "tail":                                    # as `read`, over at the first output
        b = board()
        if x.since < 0:
            b.skip()
        else:
            b.offset = x.since
        text = plain(b.read(timeout=(a.ms or 1500) / 1000.0))
        sys.stdout.write(text if not text or text.endswith("\n") else text + "\n")
        print("-- next offset: %d" % b.offset, file=sys.stderr)
    elif c == "reset":
        if x.how == "hard":
            show(board().reset())
        elif x.how in (None, "soft"):
            return cpapi.command("reload", [], board())
        else:
            ap.error("reset soft or reset hard")
    elif c == "ocd":
        if x.action == "cmd":
            if not x.argument:
                ap.error('ocd cmd needs a command: ocd cmd "halt"')
            print(board().ocd_cmd(x.argument))
        else:
            show(board().ocd(x.action or "status", x.argument))
    elif c == "bootloader":
        show(board().enter_bootloader(x.method or "repl") if x.action == "enter" else board().bootloader())
    elif c == "uf2":
        res = board().uf2(x.file)
        show(res)
        return 0 if res.get("ok") else 1
    elif c == "flash":
        res = board().flash(x.file)
        out = res.pop("output", "")
        show(res)
        if out:
            print(out[-1500:])
        return 0 if res.get("ok") else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""devagent client - drive a board over the devagent HTTP bridge (drive + serial + probe).

    python devagent_client.py --host 192.168.1.150 --port 8101 [--board jam] [--token T] health
    ... list [--dir sub] [--recursive]     get REMOTE [LOCAL]     put LOCAL [REMOTE]
    ... rm REMOTE      mkdir DIR      rmdir DIR [--recursive]     free      ports
    ... read [--ms 3000]      tail [--from N] [--ms 3000]      write TEXT      reboot
    ... run FILE [--as code.py] [--ms 20000]         repl "python one-liner" [--ms 6000]
    ... boards      board [port=COM7 path=M:\\ ...]      forget [ID]     (show / edit / add / drop)
    ... info        note [TEXT|clear]        snippets      snippet i2c      reset [soft|hard]
    ... snapshot [OUT.png]                               (HDMI capture, if the board has one)
    ... ocd start|stop|status      ocd cmd "halt"      flash FIRMWARE.elf   (over the probe)
    ... bootloader [enter]          uf2 FIRMWARE.uf2                        (BOOTSEL)
    ... shell                       (interactive: the same commands, host/board kept, tab completion)
    ... console                     (live terminal on the board's REPL; Ctrl-] leaves)
    ... skill install [DIR...]      (the agent skill, for Claude Code and Codex)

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
import shlex
import os
import sys
import threading
import time
from urllib.parse import quote, urlencode

from cpapi import ApiError, Board, CircuitPythonError, install_skill, plain

EX_USAGE, EX_UNAVAILABLE = 64, 69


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

    def put_tree(self, local_dir, remote_dir=""):
        """Upload a folder, creating directories as needed. Returns per-file results."""
        out = {}
        for root, _dirs, files in os.walk(local_dir):
            rel = os.path.relpath(root, local_dir).replace("\\", "/")
            target = "/".join(p for p in (remote_dir, "" if rel == "." else rel) if p)
            if target:
                self.make_dir(target)
            for n in sorted(files):
                dest = "/".join(p for p in (target, n) if p)
                out[dest] = self.write_file(dest, _data(os.path.join(root, n)))
        return out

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
    if isinstance(e, ApiError):
        return "%s (HTTP %d)" % (e.message, e.status)
    if isinstance(e, ValueError):
        return str(e)
    return ("devagent unreachable at %s (%s) - is it running there? `python devagent.py` on the host, "
            "`health` here to check" % (url, e))


# ---- interactive: a live console and a command shell ----------------------------------------
def _keystrokes():
    """Yield raw keyboard input (no line buffering, no local echo) until the generator is closed.
    Windows: msvcrt, arrow/Home/End/Del keys mapped to the ANSI sequences the CP REPL understands.
    POSIX: the tty in raw mode, so Ctrl-C / Ctrl-D / escape sequences pass through as bytes."""
    if os.name == "nt":
        import msvcrt
        special = {"H": "\x1b[A", "P": "\x1b[B", "K": "\x1b[D", "M": "\x1b[C",
                   "G": "\x1b[H", "O": "\x1b[F", "S": "\x1b[3~"}
        while True:
            try:
                ch = msvcrt.getwch()
            except KeyboardInterrupt:          # a console in cooked mode turns Ctrl-C into a signal
                yield "\x03"
                continue
            if ch in ("\x00", "\xe0"):
                yield special.get(msvcrt.getwch(), "")
            else:
                yield ch
    else:
        import select
        import termios
        import tty
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            while True:
                ready, _, _ = select.select([fd], [], [], 0.2)
                if ready:
                    data = os.read(fd, 256)
                    if not data:
                        return
                    yield data.decode("utf-8", "replace")
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def console(b, label=None):
    """A live terminal on the board's REPL, like `screen` on a serial port but through the agent.
    Reading takes nothing away, so the web panel keeps working next to it. Ctrl-] leaves; Ctrl-C
    and Ctrl-D go to the board."""
    if not sys.stdin.isatty():
        raise ValueError("console needs a terminal (stdin is not a tty)")
    b.skip()
    sys.stdout.write("--- console on %s: Ctrl-] leaves, Ctrl-C / Ctrl-D go to the board ---\r\n"
                     % (label or b.url))
    sys.stdout.flush()
    stop = threading.Event()

    def note(text):
        sys.stdout.write("\r\n[devagent] %s\r\n" % text)
        sys.stdout.flush()

    def pump():
        away = False
        while not stop.is_set():
            try:
                text = b.read(timeout=1.5)
            except UNREACHABLE + (ApiError,) as e:   # agent away or the board gone: say so once,
                if not away:                         # keep trying, and say when it is back
                    note("%s - retrying" % _why(e, b.url))
                    away = True
                time.sleep(1.0)
                continue
            if away:
                note("agent is back")
                away = False
            if text:
                sys.stdout.write(text)
                sys.stdout.flush()

    threading.Thread(target=pump, daemon=True).start()
    warned = False
    try:
        for keys in _keystrokes():
            leave = "\x1d" in keys                                 # Ctrl-]
            if leave:
                keys = keys[:keys.index("\x1d")]
            if keys:
                try:
                    b.write(keys)
                    why = None
                except UNREACHABLE + (ApiError,) as e:
                    why = _why(e, b.url)
                if why and not warned:
                    note("not sent: %s" % why)
                    warned = True
                elif not why:
                    warned = False
            if leave:
                break
    finally:
        stop.set()
    sys.stdout.write("\r\n--- console closed ---\n")
    return 0


class Shell(cmd.Cmd):
    """`devagent_client.py shell`: the CLI commands at a prompt, host/port/token kept between them,
    the current board in the prompt (`use ID` switches), history + tab completion via readline
    where it exists. Every line is dispatched through main(), so shell and CLI cannot drift."""
    LOCAL_ARG = ("put", "puttree", "run", "uf2", "flash")             # first arg = a local path
    REMOTE_ARG = ("get", "rm", "rmdir", "mkdir")                       # first arg = a remote path
    WORDS = {"ocd": ["start", "stop", "status", "cmd"], "reset": ["soft", "hard"],
             "bootloader": ["enter"], "note": ["clear"]}
    COMMANDS = sorted(["health", "version", "ports", "free", "list", "get", "put", "puttree", "rm",
                       "mkdir", "rmdir", "read", "tail", "write", "reboot", "run", "repl", "ocd", "bootloader",
                       "uf2", "boards", "board", "forget", "info", "note", "snippets", "snippet", "reset",
                       "snapshot", "flash", "console", "use", "help", "quit"])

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
            print("devagent: %s" % _why(e, self.agent.url))
        self._prompt()

    def postcmd(self, stop, line):
        self._prompt()
        return stop

    def emptyline(self):
        return False

    # -- the two shell-only commands
    def do_use(self, arg):
        """use ID          make ID the current board (the prompt shows it)"""
        arg = arg.strip()
        if not arg:
            print(self.board or "(no board selected)")
        else:
            self.board = arg

    def do_console(self, arg):
        """console         live terminal on the current board's REPL (Ctrl-] leaves)"""
        try:
            console(self.agent.board(self.board), self.board)
        except UNREACHABLE + (ApiError, ValueError) as e:
            print(_why(e, self.agent.url))

    def do_quit(self, arg):
        return True

    do_exit = do_EOF = do_quit

    def do_help(self, arg):
        usage = __doc__.split("Importable")[0].strip().split("\n", 1)[1]
        print(usage.rstrip())
        print("    ... use ID                      (switch board)      quit / Ctrl-D")

    # -- everything else = the CLI, argv rebuilt per line
    def default(self, line):
        try:
            argv = shlex.split(line)
        except ValueError as e:
            print("parse error: %s" % e)
            return
        if not argv:
            return
        if argv[0] not in self.COMMANDS:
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
        return [c for c in self.COMMANDS if c.startswith(text)]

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

    complete_use = complete_console = completedefault


def shell(host, port, token=None, board=None):
    try:
        Shell(host, port, token, board).cmdloop()
    except KeyboardInterrupt:
        print()
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(EX_USAGE, "error: %s\n" % message)


def main(argv=None):
    ap = Parser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--ms", type=int, default=None, help="how long to collect output (read/tail/"
                    "run/repl/snippet; each has its own default)")
    ap.add_argument("--from", dest="frm", type=int, default=-1, help="tail: offset to continue from")
    ap.add_argument("--dir", default="")
    ap.add_argument("--recursive", action="store_true")
    ap.add_argument("--as", dest="as_name", default="code.py")
    ap.add_argument("--interrupt", action="store_true", help="files of a board with no USB drive: "
                    "stop a running program for them")
    ap.add_argument("--force", action="store_true", help="put/run: override the auto-run guard")
    ap.add_argument("--board", default=None, help="board id (only needed if the agent has several)")
    ap.add_argument("--token", default=os.environ.get("DEVAGENT_TOKEN") or os.environ.get("CIRCUITPY_API_TOKEN"),
                    help="the agent's token (or DEVAGENT_TOKEN, CIRCUITPY_API_TOKEN in the environment)")
    ap.add_argument("cmd")
    ap.add_argument("args", nargs="*")
    a = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):     # a board prints what the terminal may not have
        sys.stdout.reconfigure(errors="replace")
    agent = Agent(a.host, a.port, a.token)
    try:
        return _run(ap, a, agent)
    except ApiError as e:
        print("error: %s" % _why(e, agent.url), file=sys.stderr)
        return 1
    except CircuitPythonError as e:            # `repl`: what it printed is out already
        print("error: %s" % plain(e.error).strip(), file=sys.stderr)
        return 1
    except IndexError:
        print("error: %s needs an argument - `--help` shows the syntax" % a.cmd, file=sys.stderr)
        return EX_USAGE
    except (FileNotFoundError, IsADirectoryError, PermissionError, ValueError) as e:
        print("error: %s" % e, file=sys.stderr)      # a local file that is not there, not writable
        return 1
    except UNREACHABLE as e:
        print("error: %s" % _why(e, agent.url), file=sys.stderr)
        return EX_UNAVAILABLE


def _run(ap, a, agent):
    c, rest = a.cmd, a.args

    def show(x):
        print(json.dumps(x, indent=1) if isinstance(x, (dict, list)) else x)

    def emit(text):                        # console output: as-is, but end on a fresh line
        text = plain(text)
        sys.stdout.write(text if not text or text.endswith("\n") else text + "\n")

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
        fields = dict(kv.split("=", 1) for kv in rest)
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
        show(agent.forget_board(rest[0] if rest else a.board or agent.only_board()))
    elif c == "snippets":
        for sn in agent.snippets():
            print("%-10s %s" % (sn["id"], sn["label"]))
    elif c == "snippet":
        found = [sn for sn in agent.snippets() if sn["id"] == rest[0]]
        if not found:
            raise ApiError(404, "no snippet %r" % rest[0])
        return _repl(board(), found[0]["code"], a.ms or 10000, emit)
    elif c == "skill":
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills", "cp-devagent")
        return install_skill(src, rest, "usage: devagent_client.py skill install [DIR...]   (default "
                             "~/.claude/skills and ~/.agents/skills)\n       devagent_client.py skill path")
    elif c == "shell":
        return shell(a.host, a.port, a.token, a.board)

    elif c == "info":
        show(board().info())
    elif c == "note":                                    # note | note "heap bench" | note clear
        show(board().note(None if not rest else "" if rest == ["clear"] else " ".join(rest)))
    elif c == "free":
        i = board().info()
        if i["drive_free"] is None:
            raise ApiError(503, "the board has no drive to measure")
        print("%.1f KB free of %.1f KB" % (i["drive_free"] / 1024.0, i["drive_total"] / 1024.0))
    elif c == "list":
        for e in board().list_files(a.dir, a.recursive, interrupt=a.interrupt):
            print("%-40s %s" % (e["path"] + ("/" if e["dir"] else ""), "" if e["dir"] else e["size"]))
    elif c == "get":
        data = board().read_file(rest[0], interrupt=a.interrupt)
        if len(rest) > 1:
            with open(rest[1], "wb") as f:
                f.write(data)
            print("wrote %s (%d B)" % (rest[1], len(data)))
        else:
            sys.stdout.write(data.decode("utf-8", "replace"))
    elif c == "put":
        show(board().write_file(rest[1] if len(rest) > 1 else os.path.basename(rest[0]), _data(rest[0]),
                                interrupt=a.interrupt, force=a.force))
    elif c == "puttree":
        show(board().put_tree(rest[0], rest[1] if len(rest) > 1 else ""))
    elif c in ("rm", "rmdir"):
        board().delete_file(rest[0], recursive=a.recursive, interrupt=a.interrupt)
        print("deleted %s" % rest[0])
    elif c == "mkdir":
        board().make_dir(rest[0], interrupt=a.interrupt)
        print("created %s" % rest[0])

    elif c == "read":                                    # what the board says from now on
        b = board()
        b.skip()
        end = time.time() + (a.ms or 1500) / 1000.0
        while time.time() < end:
            emit(b.read(timeout=max(0, end - time.time())))
    elif c == "tail":
        b = board()
        if a.frm < 0:
            b.skip()
        else:
            b.offset = a.frm
        emit(b.read(timeout=(a.ms or 1500) / 1000.0))
        print("-- next offset: %d" % b.offset, file=sys.stderr)
    elif c == "write":
        show(board().write(" ".join(rest) if rest else rest[0]))
    elif c == "reboot" or (c == "reset" and rest[:1] in ([], ["soft"])):
        board().reload()
        print("code.py starts again")
    elif c == "reset":
        if rest[0] != "hard":
            ap.error("reset soft or reset hard")
        show(board().reset())
    elif c == "run":
        return _run_file(board(), rest[0], a, emit)
    elif c == "repl":
        return _repl(board(), rest[0], a.ms or 6000, emit)
    elif c == "snapshot":
        out = rest[0] if rest else "screen.png"
        png = board().display()
        with open(out, "wb") as f:
            f.write(png)
        print("wrote %s" % out)
    elif c == "console":
        return console(board(), a.board)

    elif c == "ocd":
        if rest and rest[0] == "cmd":
            print(board().ocd_cmd(rest[1]))
        else:
            show(board().ocd(rest[0] if rest else "status", rest[1] if len(rest) > 1 else None))
    elif c == "bootloader":
        if rest and rest[0] == "enter":
            show(board().enter_bootloader(rest[1] if len(rest) > 1 else "repl"))
        else:
            show(board().bootloader())
    elif c == "uf2":
        res = board().uf2(rest[0])
        show(res)
        return 0 if res.get("ok") else 1
    elif c == "flash":
        res = board().flash(rest[0])
        out = res.pop("output", "")
        show(res)
        if out:
            print(out[-1500:])
        return 0 if res.get("ok") else 1
    else:
        ap.error("unknown command %r" % c)
    return 0


def _repl(b, code, ms, emit):
    """Code in the REPL, a running program stopped for it: its output, then its value."""
    r = b.run(code, interrupt=True, timeout=ms / 1000.0)
    emit(r["output"])
    if r["value"] is not None:
        emit(r["value"])
    if not r["ok"]:
        raise CircuitPythonError(r["error"], r["output"])
    return 0


def _run_file(b, local, a, emit):
    """Upload as code.py (--as), start it and print what it says until it ends."""
    ms = a.ms or 8000
    b.write_file(a.as_name, _data(local), reload=True, force=a.force)
    out, stopped = b.read_run(ms / 1000.0)
    emit(out)
    if stopped == "timeout":
        print("-- still running after %g s" % (ms / 1000.0), file=sys.stderr)
        return 1
    if "You are in safe mode" in out:
        return 2
    return 3 if "Traceback (most recent call last)" in out else 0


if __name__ == "__main__":
    sys.exit(main())

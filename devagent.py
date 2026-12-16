#!/usr/bin/env python3
"""devagent - every dev board on this host, over HTTP: drives, serial consoles, probes, screens.

Start it with no arguments and add boards from the web panel at http://HOST:8100/ :

    python devagent.py                       # panel on http://127.0.0.1:8100/, boards added in the UI
    python devagent.py --bind 0.0.0.0 --token secret   # serve the network; the token is required
    python devagent.py --add 'jam path=O:\\ port=COM4 ocd=rp2350'   # or define a board on the CLI

Boards live in devagent.json next to this file, so a restart brings them back. Each board keeps
its own serial reader, rolling console buffer and (optionally) its own OpenOCD instance on its
own ports, so several boards are served at once and the panel just switches tabs.

Needs `pyserial` for the console half. `cpfs.py` from MakerClassCZ/circuitpython-filesystem is
optional and enables file access over the REPL for boards with no USB drive at all. `ffmpeg` is
optional too: give a board a capture device and its display returns what its HDMI output is showing,
which is how a script (or an agent) can SEE the board instead of inferring from serial text.

The API of one board is the control API of CP Desktop Lab (MakerClassCZ/cp-desktop-lab,
docs/automation.md): the same addresses, answers and Python client (cpapi.py), so a script or an
MCP server written for the lab drives a real board.

Design notes (learned the hard way, keep them):
  * Nothing is cached. A drive is re-checked and a port re-opened per request, because a board
    reset re-enumerates USB and invalidates long-lived handles - the classic way bridges wedge.
  * Every write is open -> write -> flush -> fsync -> close, then re-read, so the reply carries
    the sha256 of what is ACTUALLY on disk. Never trust an echo.
  * OpenOCD runs on THIS host and sees THIS host's filesystem, so firmware arrives as a request
    BODY and is staged locally - a remote caller's path means nothing here.
  * The TCL port swallows OpenOCD's log; telnet echoes it. Anything whose failure reason matters
    (flashing) goes through telnet.
  * A UF2 copy "fails" on success: the board reboots mid-write and the volume vanishes.
  * Bootloader entry NEVER goes through a file. See autorun_guard.

Endpoints of the agent
    GET    /                            the web panel
    GET    /health /version /discover   status · agent version · serial ports + drives on this host
    GET    /boards                      configured boards        POST /boards   add or update (JSON)
    DELETE /boards?id=                  forget a board
    GET    /snippets                    canned REPL scripts, with their code
    POST   /shutdown                    clean exit

Endpoints of a board, under /boards/<id> (without it when one board is configured)
    GET    /api/info                    identity, drive, status, and `can`: what this board answers
    GET    /api/console?since=&wait=&timeout_ms=   what it prints, by offset; nothing is consumed
    POST   /api/console                 type into it
    POST   /api/exec                    {"code", "timeout_ms", "interrupt"}: run in the REPL
    POST   /api/interrupt /api/reload   Ctrl-C · code.py from the start
    GET    /api/files?path=&recursive=  a folder of the drive
    GET    /api/file?path=              PUT (verified; &reload=1 starts it) · DELETE (&recursive=1)
    POST   /api/dir?path=               make a folder
    GET    /api/display                 the HDMI capture as a PNG
  and what the lab has no use for:
    POST   /api/reset                   a real reset (over the probe when one is up)
    GET    /api/video?w=&fps=           the capture as live MJPEG
    GET    /api/note                    who is working on the board; POST (text) · DELETE
    GET    /api/bootloader              POST /api/bootloader/enter?method=repl|touch|auto
    POST   /api/uf2?enter=&wait=        body is a .uf2
    GET    /api/ocd                     POST /api/ocd/start · /stop · /cmd · /flash
"""
import argparse
import atexit
import collections
import errno
import glob
import hashlib
import hmac
import ipaddress
import json
import os
import posixpath
import re
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

AGENT_VERSION = 12
API_VERSION = 1                    # of the lab's control API (its CONTROL_API_VERSION)
CONSOLE_KEEP = 1 << 20             # bytes of console history kept for /api/console
BOOT = secrets.token_hex(8)        # this run of the agent: the console's offsets count through it
RELINK_EVERY = 2.0                 # s between looks for a board's port/drive under a new name
STARTED = time.time()
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "devagent.json")
ARGS = None
TOKEN = None
TOKEN_FROM = None                             # where the token came from, for the startup line
BOARDS = {}                                   # id -> Board
BOARDS_LOCK = threading.Lock()                # held while BOARDS is read or changed (never nested)
SAVE_LOCK = threading.Lock()                  # one config writer at a time

try:
    import serial                             # pyserial
except ImportError:
    serial = None
try:
    import cpfs                               # MakerClassCZ/circuitpython-filesystem
except ImportError:
    cpfs = None

PRESS_ANY_KEY = b"Press any key to enter the REPL"   # what a finished/interrupted code.py shows
PROMPT = b"\n>>> "                                   # on a line of its own: an echo has no newline
START, VALUE, ERROR, DONE = b"\x1eS", b"\x1eV", b"\x1eE", b"\x1eD"

# Pasted into the REPL once a VM; each exec is then a short call. A board with a display draws
# every character it echoes, so the code of a helper sent each time cost seconds on an RP2040.
# The marks around the output are the lab's (host/control_api.c), and so is what it returns.
RUNNER = """def __api(c):
    print('\\x1eS')
    try:
        h, n, t = c.rstrip().rpartition('\\n')
        try:
            h, v = None, compile(c, '<api>', 'eval')
        except SyntaxError:
            try:
                if not n or t[:1] in ' \\t':
                    raise SyntaxError
                h, v = compile(h, '<api>', 'exec'), compile(t, '<api>', 'eval')
            except SyntaxError:
                h, v = compile(c, '<api>', 'exec'), None
        if h is not None:
            exec(h, globals())
        if v is not None:
            v = eval(v, globals())
            if v is not None:
                print('\\x1eV' + repr(v))
    except BaseException as e:
        print('\\x1eE', end='')
        import traceback
        traceback.print_exception(e)
    print('\\x1eD')
"""


def py_literal(s):
    """s as an ASCII Python literal with no control characters: one line of paste mode."""
    out = []
    for c in s:
        o = ord(c)
        out.append("\\" + c if c in "\\'" else "\\x%02x" % o if o < 0x20 or o == 0x7F
                   else c if o < 0x80 else "\\u%04x" % o if o < 0x10000 else "\\U%08x" % o)
    return "'" + "".join(out) + "'"


def whole_utf8(data):
    """How much of data to hand out so that it does not end inside a character."""
    for k in range(1, min(3, len(data)) + 1):
        c = data[-k]
        if c & 0xC0 != 0x80:
            need = 2 if c >> 5 == 6 else 3 if c >> 4 == 14 else 4 if c >> 3 == 30 else 1
            return len(data) - k if need > k else len(data)
    return len(data)


class Refused(Exception):
    """Not now, or not on this board: status and the reason."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class Stream:
    """What a board prints, as bytes with offsets that only grow. Every reader keeps its own
    offset, so the panel, a script and an exec all see the whole of it. The terminal title
    CircuitPython writes says what it runs: `status` is "code.py", "REPL", "Done" ..., None
    when that is not known (the agent came after the last title, or a program cleared it), and
    "starting" from a Ctrl-D to the next run: a board with Wi-Fi takes seconds over that, and
    says "Done" first."""
    SAID = re.compile(rb"\x1b\]0;(.*?)(?:\x1b\\|\x07)|(?<=[\n\\])soft reboot\r\n", re.S)

    def __init__(self):
        self.data, self.base = bytearray(), 0
        self.grew = threading.Condition()
        self.status = self.version = None
        self.seen = 0                        # titles are parsed up to here
        self.helper = False                  # __api is defined in the REPL's VM
        self.restart = None                  # "asked": a Ctrl-D went out; "reboot": the board said so
        self.quiet = []                      # [from, to]: an exec's own traffic, for the panel to skip

    @property
    def end(self):
        return self.base + len(self.data)

    def feed(self, chunk):
        with self.grew:
            self.data += chunk
            if len(self.data) > CONSOLE_KEEP:
                drop = len(self.data) - CONSOLE_KEEP
                del self.data[:drop]
                self.base += drop
                self.quiet = [x for x in self.quiet if x[1] is None or x[1] > self.base]
            for m in self.SAID.finditer(self.data, max(0, self.seen - self.base)):
                self.seen = self.base + m.end()
                if m.group(1) is not None:
                    self._title(m.group(1).decode("utf-8", "replace"))
                elif self.status is not None and not self.running():   # else the program printed it
                    self.status, self.restart, self.helper = "starting", "reboot", False
            self.grew.notify_all()

    def restarting(self):
        """A Ctrl-D is on its way: what the titles say until the reboot is about the old run."""
        with self.grew:
            if self.status is not None:
                self.status, self.restart = "starting", "asked"
            self.helper = False

    def started(self, ms):
        """Waits for a restart under way to reach the next run."""
        deadline = time.time() + ms / 1000.0
        with self.grew:
            while self.status == "starting" and time.time() < deadline:
                self.grew.wait(0.25)
            if self.status == "starting":
                self.status = self.restart = None

    def _title(self, title):
        if self.restart == "asked" and title:
            return
        self.restart = None
        title = title.lstrip("\U0001f40d ")
        fields = title.split(" | ")
        if len(fields) > 1:
            self.status, self.version = fields[-2], fields[-1]
        elif title:                          # single spaces (adafruit/circuitpython#11717)
            head, _, self.version = title.rpartition(" ")
            # before it an IP, "Wi-Fi: off" (in the firmware's language), "BLE:name": read from the end
            m = re.search(r"(\d+@\S+ \S+|\S+)$", head)
            self.status = m.group(1) if m else None
        else:
            self.status = None               # supervisor.status_bar.console = False clears it
        if self.status != "REPL":
            self.helper = False              # another VM

    def forget(self):
        """The board went through something the console did not show."""
        self.status, self.restart, self.helper = None, None, False

    def running(self):
        s = self.status
        return bool(s) and s.endswith(".py") and "@" not in s

    def find(self, since, texts, ms, gone=None):
        """The first of texts to appear after since, within ms: (offset, text), else None."""
        deadline = time.time() + ms / 1000.0
        with self.grew:
            while True:
                at = max(0, since - self.base)
                hits = [(self.data.find(x, at), x) for x in texts]
                hits = [(self.base + i, x) for i, x in hits if i >= 0]
                if hits:
                    return min(hits)
                left = deadline - time.time()
                if left <= 0 or (gone and gone()):
                    return None
                self.grew.wait(min(0.25, left))

    def wait(self, since, text, ms):
        return self.find(since, [text], ms) is not None

    def read(self, since, wait=None, timeout_ms=0, most=CONSOLE_KEEP, gone=None):
        """GET /api/console: what came since an offset; with wait, up to that text."""
        with self.grew:
            since = self.base if since > self.end else since
        if wait:
            hit = self.find(since, [wait], timeout_ms, gone)
        else:
            hit, deadline, waited = None, time.time() + timeout_ms / 1000.0, False
            with self.grew:
                while self.end <= since and not (gone and gone()):
                    left = deadline - time.time()
                    if left <= 0:
                        break
                    waited = True
                    self.grew.wait(min(0.25, left))
            if waited and self.end > since:
                time.sleep(0.015)            # the rest of the burst, not a reply a character
        with self.grew:
            at = max(since, self.base)
            got = bytes(self.data[at - self.base:at - self.base + most])
            got = got[:whole_utf8(got)]
            end = at + len(got)
            after = hit[0] + len(wait) if hit else end
            return {"boot": BOOT, "start": at, "end": end, "next": min(after, end),
                    "lost": since < self.base, "matched": hit is not None and after <= end,
                    "data": got.decode("utf-8", "replace"),
                    "quiet": [list(x) for x in self.quiet if x[1] is None or x[1] > at]}

    def since(self, at):
        with self.grew:
            return bytes(self.data[max(0, at - self.base):])


_FFMPEG_OK = None                                    # ffmpeg present? probed once
# What OpenOCD needs for a board family: its interface and target config, the speed to ask
# for, and which OpenOCD build knows the target. "arm" is --openocd (for the RP2 chips, the
# Raspberry Pi build); "esp" is Espressif's, installed with the ESP-IDF. A host with both
# kinds of board needs both binaries, so the choice belongs to the config, not to one flag.
OcdCfg = collections.namedtuple("OcdCfg", "interface target speed build")
OCD_CFGS = {
    "rp2350": OcdCfg("interface/cmsis-dap.cfg", "target/rp2350.cfg", 5000, "arm"),
    "rp2040": OcdCfg("interface/cmsis-dap.cfg", "target/rp2040.cfg", 5000, "arm"),
    # These ESP chips carry the JTAG inside the chip, on the same USB device as the console:
    # the board's own cable is the probe, there is nothing to wire. The ESP32-S3 is the
    # exception - that USB peripheral and the native-USB one share the chip's single USB PHY,
    # so a CircuitPython that shows a CIRCUITPY drive holds the PHY and the JTAG is not on
    # the bus at all. An S3 built with CIRCUITPY_ESP_USB_SERIAL_JTAG = 1 (console on the JTAG
    # device, files over the web workflow) debugs; a stock S3 build does not.
    "esp32c3": OcdCfg("interface/esp_usb_jtag.cfg", "target/esp32c3.cfg", 40000, "esp"),
    "esp32c6": OcdCfg("interface/esp_usb_jtag.cfg", "target/esp32c6.cfg", 40000, "esp"),
    "esp32c61": OcdCfg("interface/esp_usb_jtag.cfg", "target/esp32c61.cfg", 40000, "esp"),
    "esp32h2": OcdCfg("interface/esp_usb_jtag.cfg", "target/esp32h2.cfg", 40000, "esp"),
    "esp32p4": OcdCfg("interface/esp_usb_jtag.cfg", "target/esp32p4.cfg", 40000, "esp"),
    "esp32s3": OcdCfg("interface/esp_usb_jtag.cfg", "target/esp32s3.cfg", 40000, "esp"),
    # The ESP32 and the ESP32-S2 have no such USB peripheral, and an S3 that keeps its drive
    # has given it away: those are debugged over a wired adapter on the JTAG pins - an
    # ESP-Prog, or any FT2232 board. The S3 also needs its DIS_USB_JTAG eFuse burnt first,
    # which moves JTAG to GPIO39-42 for good.
    "esp32-ftdi": OcdCfg("interface/ftdi/esp_ftdi.cfg", "target/esp32.cfg", 20000, "esp"),
    "esp32s2-ftdi": OcdCfg("interface/ftdi/esp_ftdi.cfg", "target/esp32s2.cfg", 20000, "esp"),
    "esp32s3-ftdi": OcdCfg("interface/ftdi/esp_ftdi.cfg", "target/esp32s3.cfg", 20000, "esp"),
}
_OPENOCD_ESP = ()                                    # find_openocd_esp() result; () = not looked

AUTORUN = ("code.py", "main.py", "code.txt", "main.txt", "boot.py")
BOOTLOADER_MARKERS = ("RunMode.BOOTLOADER", "on_next_reset", "reset_to_bootloader")


def find_openocd_esp():
    """Espressif's OpenOCD build, the one that knows the ESP targets. The IDF installer puts
    it under IDF_TOOLS_PATH (~/.espressif unless set), and `. export.sh` points
    OPENOCD_SCRIPTS at the same install. None when neither is there."""
    global _OPENOCD_ESP
    if _OPENOCD_ESP != ():
        return _OPENOCD_ESP
    name = "openocd.exe" if os.name == "nt" else "openocd"
    found = None
    scripts = os.environ.get("OPENOCD_SCRIPTS")      # <install>/share/openocd/scripts
    if scripts:
        binary = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(scripts))),
                              "bin", name)
        if os.path.isfile(binary):
            found = binary
    if not found:
        root = os.environ.get("IDF_TOOLS_PATH") or os.path.expanduser("~/.espressif")
        # versions sit side by side and their directory names end in the build date, so the
        # last one sorted is the newest
        installed = sorted(glob.glob(os.path.join(root, "tools", "openocd-esp32", "*",
                                                  "openocd-esp32", "bin", name)))
        found = installed[-1] if installed else None
    _OPENOCD_ESP = found
    return found


def openocd_bin(build):
    """The OpenOCD to run for a config. It may not exist - ocd_missing() says so."""
    if build != "esp":
        return ARGS.openocd
    return ARGS.openocd_esp or find_openocd_esp() or ARGS.openocd


def ocd_missing(binary, build):
    """Why that OpenOCD cannot be run, or None."""
    if shutil.which(binary) is not None:
        return None
    if build == "esp":
        return ("openocd for the ESP targets not found (%s): install it with the ESP-IDF "
                "(python tools/idf_tools.py install openocd-esp32), or pass --openocd-esp PATH"
                % binary)
    return "openocd not found on PATH (%s)" % binary


def openocd_builds():
    """The binary behind each kind of config, and whether it is really there."""
    builds = {}
    for cfg in OCD_CFGS.values():
        if cfg.build not in builds:
            binary = openocd_bin(cfg.build)
            builds[cfg.build] = {"bin": binary, "found": shutil.which(binary) is not None}
    return builds


def esp_jtag_serials():
    """Serial numbers of the ESP built-in JTAG devices on this host, so a board can be given
    the right one: they are all 303a:1001, and with two attached OpenOCD takes whichever it
    sees first. The JTAG and the console are one USB device, so the port list has them (OpenOCD's
    own list_devs came back empty on Windows, with the chip there)."""
    return sorted({p.serial_number for p in comports()
                   if (p.vid, p.pid) == (0x303A, 0x1001) and p.serial_number})


def autorun_guard(name, body):
    """Refuse the boot loop: an auto-run file that asks for the bootloader re-enters it on
    every boot, and only a flash-erase UF2 gets you out. Returns why, or None if safe."""
    # the name the write will actually use: "code.py/" and "x/../code.py" are code.py too
    base = posixpath.basename(posixpath.normpath("/" + (name or "").replace("\\", "/")))
    if base.lower() not in AUTORUN:
        return None
    hits = [m for m in BOOTLOADER_MARKERS if m in body.decode("utf-8", "ignore")]
    if not hits:
        return None
    return ("refusing to write %s: it contains %s. On the next boot this drops the board into "
            "the bootloader, and because the file survives the flash it does so again every "
            "time - recoverable only with a flash-erase UF2. Use POST /bootloader/enter (REPL, "
            "nothing persisted), or pass force=1 if you really mean it." % (name, " + ".join(hits)))


# Small REPL programs kept at hand. They run through the console in paste mode and never
# touch the filesystem, so they are safe on a board mid-experiment. Drop your own *.py into
# a `snippets/` folder next to this file and they appear in the panel automatically.
# Every body is CircuitPython SOURCE, so the strings are raw: a plain "\n" in here would become a
# real newline and reach the board as an unterminated string literal (it did, in "info").
BUILTIN_SNIPPETS = {
    "info": ("Board info", r"""
import sys, os, gc, binascii
try:
    import microcontroller as mc
except ImportError:
    mc = None
import board as _b
d = {}
d["impl"] = "%s %s" % (sys.implementation.name,
                       ".".join(str(x) for x in sys.implementation.version if str(x)))
try: d["board"] = os.uname().machine
except Exception: pass
try: d["uid"] = binascii.hexlify(mc.cpu.uid).decode().upper()
except Exception: pass
try: d["cpu_mhz"] = round(mc.cpu.frequency / 1e6, 1)
except Exception: pass
try: d["temp_c"] = round(mc.cpu.temperature, 1)
except Exception: pass
try: d["reset"] = str(mc.cpu.reset_reason).split(".")[-1]
except Exception: pass
gc.collect()
d["heap_free"] = gc.mem_free()
try:
    st = os.statvfs("/")
    d["fs_free_kb"] = st[0] * st[3] // 1024
    d["fs_total_kb"] = st[0] * st[2] // 1024
except Exception: pass
try:
    with open("/boot_out.txt") as f: d["boot_out"] = f.read().strip().split("\n")[0].strip()
except Exception: pass
d["pins"] = len([p for p in dir(_b) if not p.startswith("_")])
try:
    import supervisor
    disp = supervisor.runtime.display
    d["display"] = "%dx%d" % (disp.width, disp.height) if disp else None
except Exception: pass
for k in d: print("%-11s %s" % (k, d[k]))
"""),
    "i2c": ("I2C scan", r"""
import board, busio, time
tried = []
for name, mk in (("board.I2C()", lambda: board.I2C()),
                 ("STEMMA_I2C", lambda: board.STEMMA_I2C())):
    try:
        i2c = mk()
    except Exception as e:
        tried.append("%s -> %s" % (name, e)); continue
    while not i2c.try_lock():
        time.sleep(0.01)
    try:
        found = i2c.scan()
        print("%s: %d device(s): %s" % (name, len(found), ", ".join(hex(a) for a in found)))
    finally:
        i2c.unlock()
        try: i2c.deinit()
        except Exception: pass
    break
else:
    print("no I2C bus: " + " | ".join(tried))
"""),
    "modules": ("Frozen modules", "help('modules')\n"),
    "pins": ("Board pins", r"""
import board
names = sorted(p for p in dir(board) if not p.startswith("_"))
print("%d entries" % len(names))
print(", ".join(names))
"""),
    "mem": ("Memory", r"""
import gc
gc.collect()
free = gc.mem_free()
try: alloc = gc.mem_alloc()
except Exception: alloc = None
print("free %d B (%.1f KB)%s" % (free, free / 1024.0,
      "" if alloc is None else ", allocated %d B" % alloc))
"""),
    "storage": ("Storage", r"""
import os, storage
st = os.statvfs("/")
print("/ : %d KB free of %d KB, block %d" % (st[0]*st[3]//1024, st[0]*st[2]//1024, st[0]))
try:
    print("writable by CircuitPython:", not storage.getmount("/").readonly)
except Exception as e:
    print("mount info:", e)
print("root:", ", ".join(sorted(os.listdir("/"))))
"""),
}


def snippets():
    """Built-ins plus anything in ./snippets/*.py, so the user can add their own."""
    out = {k: {"id": k, "label": v[0], "code": v[1], "builtin": True}
           for k, v in BUILTIN_SNIPPETS.items()}
    d = os.path.join(HERE, "snippets")
    if os.path.isdir(d):
        for n in sorted(os.listdir(d)):
            if n.endswith(".py"):
                try:
                    with open(os.path.join(d, n)) as f:
                        code = f.read()
                except Exception:
                    continue
                sid = n[:-3]
                out[sid] = {"id": sid, "label": sid.replace("_", " "), "code": code,
                            "builtin": False}
    return out


class BadRequest(ValueError):
    """A request the caller got wrong (bad or missing parameter) - answered with 400."""


def qstr(q, key, default=None):
    """?key=value; required when no default is given."""
    v = (q.get(key) or [None])[0]
    if v is None or v == "":
        if default is None:
            raise BadRequest("?%s is required" % key)
        return default
    return v


def qint(q, key, default, lo=0, hi=None):
    """?key= as an int within lo..hi (a bad one used to be a traceback and no reply)."""
    raw = (q.get(key) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        raise BadRequest("?%s must be an integer, not %r" % (key, raw))
    if v < lo or (hi is not None and v > hi):
        raise BadRequest("?%s must be %d..%s" % (key, lo, "" if hi is None else hi))
    return v


def qclamp(q, key, default, lo, hi=None):
    """An integer ?key= brought into [lo, hi], as the lab does: a client may ask for any wait."""
    v = qint(q, key, default, -(1 << 62))
    return max(lo, v if hi is None else min(hi, v))


def qpath(q):
    path = (q.get("path") or [""])[0]
    if not path:
        raise BadRequest("?path= is needed")
    return path


def qaddr(q, key, default):
    """?key= as a flash address: 0x10000 and 65536 both work."""
    raw = (q.get(key) or [None])[0]
    if raw is None or raw == "":
        return default
    try:
        v = int(raw, 0)
    except ValueError:
        raise BadRequest("?%s must be an address, e.g. 0x10000" % key)
    if not 0 <= v < (1 << 32):
        raise BadRequest("?%s is out of range" % key)
    return v


def qflag(q, key, default=False):
    """?key=1 / ?key=0; an absent key is `default`, a present empty one is False."""
    v = (q.get(key) or [None])[0]
    return default if v is None else v not in ("0", "", "false", "no")


MS_MAX = 60000                                       # longest wait a console poll may ask for
RUN_MS_MAX = 300000                                  # a scripted run: a sensor test can take minutes


class OcdError(RuntimeError):
    """OpenOCD is not there to talk to (not started, died, port refused) - answered with 503."""


class ConsoleError(RuntimeError):
    """The board's REPL cannot be reached: no port, port busy, or the write failed."""


NOT_EMPTY = "%s is not empty (recursive=1 deletes it with what is in it)"


def clean_path(name, need=False):
    """A path on the drive, from its root: one separator, no "..", nothing at its ends."""
    parts = [p for p in (name or "").replace("\\", "/").split("/") if p not in ("", ".")]
    if ".." in parts:
        raise BadRequest("the path leads out of the drive")
    if need and not parts:
        raise BadRequest("?path= is needed")
    return "/".join(parts)


class DriveMissing(Exception):
    """The board's drive is not there (unplugged, resetting, not mounted) or was refused."""


def drive_check(path):
    """Why `path` may not serve as a board's drive, or None when it may. POST /boards is
    reachable by anything that can reach the agent, so the drive must be a CircuitPython
    volume (boot_out.txt at its root, as circuitpy_drives() requires) and never a directory
    that holds the host's own files - the home directory, this program, Python, a root."""
    real = os.path.normcase(os.path.realpath(path))
    guarded = [os.path.expanduser("~"), HERE, sys.prefix]
    guarded.append(os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else "/")
    for g in guarded:
        g = os.path.normcase(os.path.realpath(g))
        try:
            if os.path.commonpath([real, g]) == real:
                return "%s contains the host's own files (%s) - not a board drive" % (path, g)
        except ValueError:                           # different Windows drives
            continue
    if not (ARGS and ARGS.any_path) and not os.path.isfile(os.path.join(path, "boot_out.txt")):
        return ("%s has no boot_out.txt, so it is not a CircuitPython drive "
                "(start with --any-path to serve a plain directory)" % path)
    return None


def normalize_drive_path(path):
    """`O:` means "the current directory on O:" to Windows; a drive is `O:\\`."""
    path = (path or "").strip()
    if not path:
        return None
    if os.name == "nt" and re.fullmatch(r"[A-Za-z]:", path):
        path += "\\"
    return os.path.normpath(path)


class Board:
    """One board: its drive, its console, its probe. All per-board state lives here so the
    agent can serve several at once without them stepping on each other."""

    def __init__(self, id, label=None, path=None, port=None, baud=115200,
                 ocd=None, index=0, fs="auto", video=None, video_size=None, uid=None,
                 ocd_serial=None):
        if not isinstance(id, str) or not id.strip():
            raise ValueError("board id is required")
        self.id = id.strip()
        if not re.fullmatch(r"[\w.-]{1,40}", self.id):    # it lives in URLs and the config
            raise ValueError("board id %r: letters, digits, . _ - only" % self.id)
        self.label = str(label or self.id)
        self.path = str(path) if path else None
        self.port = str(port) if port else None
        try:
            self.baud = int(baud or 115200)
            self.index = int(index or 0)             # decides this board's OpenOCD ports
        except (TypeError, ValueError):
            raise ValueError("baud and index must be integers")
        if not 300 <= self.baud <= 4000000:
            raise ValueError("baud %d is not a serial speed" % self.baud)
        if not 0 <= self.index < 64:
            raise ValueError("index must be 0..63 (it picks the OpenOCD ports)")
        self.ocd = ocd or None                       # a key of OCD_CFGS
        if self.ocd is not None and self.ocd not in OCD_CFGS:
            raise ValueError("ocd must be one of %s" % sorted(OCD_CFGS))
        # Which probe, when more than one answers to that config: every ESP built-in JTAG is
        # 303a:1001, so with two boards attached OpenOCD takes whichever it saw first. The
        # panel lists the serials it can see (discover: esp_jtag).
        self.ocd_serial = str(ocd_serial).strip() if ocd_serial else None
        if self.ocd_serial and not re.fullmatch(r"[\w.:-]{1,64}", self.ocd_serial):
            raise ValueError("ocd_serial: letters, digits and . : _ - only")
        self.fs = fs or "auto"
        if self.fs not in ("auto", "msc", "repl"):
            raise ValueError("fs must be auto, msc or repl")
        self.video = str(video) if video else None   # HDMI capture: dshow name / /dev/videoN / "test"
        self.video_size = str(video_size) if video_size else None   # capture mode, e.g. "640x480"
        if self.video_size and not re.fullmatch(r"\d+x\d+", self.video_size):
            raise ValueError("video_size must look like 640x480")
        self.uid = (str(uid).upper() or None) if uid else None   # boot_out.txt UID == USB serial
        self.dead = False                            # replaced or removed: reader exits, no reopen
        self._uid_seen = (None, 0.0, None)           # (path, when, uid on it) - see drive_uid()
        self.port_present = None                     # last relink() verdict: None = not checked yet
        self._relink_at = 0.0
        self._relink_lock = threading.Lock()
        self.stream = Stream()
        self.repl_lock = threading.RLock()
        self.ser = None
        self.ser_error = None                  # why the last open failed (serial_open_error)
        self.ser_lock = threading.RLock()
        self.ocd_proc = None
        self._reader = None
        # NB: the reader is NOT started here. __init__ runs while `BOARDS[id] = Board(...)` is
        # still evaluating, so the board is not registered yet and the thread would see itself
        # as forgotten and exit. Callers start it after registering - see add_board().

    # ---- serialisation ----
    def to_json(self):
        return {"id": self.id, "label": self.label, "path": self.path, "port": self.port,
                "baud": self.baud, "ocd": self.ocd, "ocd_serial": self.ocd_serial,
                "fs": self.fs, "video": self.video, "video_size": self.video_size,
                "index": self.index, "uid": self.uid}

    def status(self):
        self.relink()
        return dict(self.to_json(), drive=self.drive(), serial_open=self.serial_ok(),
                    serial_error=self.ser_error,
                    drive_problem=None if self.drive() else self.drive_problem(),
                    port_present=self.port_present, reader_alive=self.reader_alive(),
                    openocd=self.ocd_running(), ocd_ports=self.ocd_ports(),
                    fs_mode=self.fs_mode(), in_bootloader=uf2_volume() is not None,
                    ffmpeg=have_ffmpeg(), **note_of(self.id))

    # ---- drive ----
    def drive(self):
        """The board's drive when it is there, is something a board may be pointed at
        (drive_check - never the host's own directories, whatever a request named), and
        still carries THIS board's UID: after a re-plug the same letter can be another board,
        and a write must not land there."""
        if not self.path or not os.path.isdir(self.path) or drive_check(self.path):
            return None
        if self.uid and self.drive_uid() not in (None, self.uid):
            return None
        return self.path

    def drive_uid(self):
        """UID in boot_out.txt on self.path (None when it has none), re-read at most once a
        second - drive() is asked per file operation."""
        now = time.time()
        if self._uid_seen[0] != self.path or now - self._uid_seen[1] > 1.0:
            self._uid_seen = (self.path, now, (drive_identity(self.path) or {}).get("uid"))
        return self._uid_seen[2]

    def drive_problem(self):
        """Why drive() is None right now: absent, or refused (with the reason)."""
        if not self.path:
            return "no drive configured"
        if not os.path.isdir(self.path):
            return unmounted_label("CIRCUITPY") or "drive not found: %s" % self.path
        why = drive_check(self.path)
        if why:
            return why
        if self.uid and self.drive_uid() not in (None, self.uid):
            return "%s now belongs to another board (UID %s, this one is %s)" % (
                self.path, self.drive_uid(), self.uid)
        return None

    def fs_mode(self):
        if self.fs in ("msc", "repl"):
            return self.fs
        return "msc" if self.drive() else ("repl" if (cpfs and self.port) else "msc")

    def join(self, name):
        """Host path of a file on the drive. Confined twice: lexically (no `..` out of the
        drive) and through symlinks (the real path must stay under the real drive)."""
        drive = self.drive()
        if drive is None:
            raise DriveMissing(self.drive_problem())
        root = os.path.realpath(drive)
        name = (name or "").replace("\\", "/").lstrip("/")
        full = os.path.normpath(os.path.join(root, name))
        for candidate in (full, os.path.realpath(full)):
            try:
                inside = os.path.commonpath([os.path.normcase(candidate),
                                             os.path.normcase(root)]) == os.path.normcase(root)
            except ValueError:                       # different Windows drives
                inside = False
            if not inside:
                raise ValueError("path escapes the drive")
        return full

    # ---- identity ----
    def relink(self):
        """Follow the board across a COM-port / drive-letter change.

        The UID CircuitPython prints in boot_out.txt is also the board's USB serial number, so
        the board is recognised on whatever port and drive the host handed out this time (another
        USB socket, a second CIRCUITPY plugged in first, a reboot). The UID is learnt on first
        contact and saved; a port or drive that later vanishes - or whose name the OS gave to a
        different board - is re-pointed at the one carrying our UID. Runs from status() and the
        console reader, at most every RELINK_EVERY seconds; the port list is asked of the OS only
        while the console is not open (an open port cannot have been renamed under us)."""
        now = time.time()
        if now - self._relink_at < RELINK_EVERY or not self._relink_lock.acquire(False):
            return []
        try:
            self._relink_at = now
            moved, changed = [], False
            self._uid_seen = (None, 0.0, None)                     # look afresh, not at the cache
            drive_uid = self.drive_uid() if self.path and os.path.isdir(self.path) else None
            ports = None
            if self.port and serial is not None and (self.ser is None or self.uid is None):
                ports = {p.device: p for p in comports()}
            if self.uid is None:                                   # first contact: learn who this is
                here = port_lookup(ports, self.port) if ports else None
                learnt = drive_uid or (here.serial_number if here else None)
                if learnt:
                    self.uid, changed = learnt.upper(), True
            if self.uid:
                with BOARDS_LOCK:
                    others = [b for b in BOARDS.values() if b is not self]
                if self.path and drive_uid != self.uid:            # gone, or the letter went elsewhere
                    taken = {b.path for b in others if b.drive()}   # not one it only used to have
                    for cand in circuitpy_drives():
                        if cand != self.path and cand not in taken \
                                and (drive_identity(cand) or {}).get("uid") == self.uid:
                            moved.append("drive %s -> %s" % (self.path, cand))
                            self.path = cand
                            break
                if ports is not None:
                    here = port_lookup(ports, self.port)
                    here_uid = (here.serial_number or "").upper() if here else None
                    if here_uid != self.uid:                       # gone, or the name went elsewhere
                        taken = {port_path(b.port) for b in others if b.port and b.ser is not None}
                        for dev, p in ports.items():
                            if dev != self.port and port_path(dev) not in taken \
                                    and (p.serial_number or "").upper() == self.uid:
                                dev = stable_port_name(dev)
                                moved.append("serial %s -> %s" % (self.port, dev))
                                self.close_serial()
                                self.port = dev
                                break
            if ports is not None:                                  # present = there AND ours
                here = port_lookup(ports, self.port)
                here_uid = (here.serial_number or "").upper() if here else None
                self.port_present = here is not None and (not self.uid or not here_uid
                                                          or here_uid == self.uid)
            elif self.ser is not None:
                self.port_present = True
            if moved or changed:
                try:
                    save_config()
                except OSError as e:
                    self.note("could not save devagent.json: %s" % e)
            for m in moved:
                self.note("%s (same board, UID %s)" % (m, self.uid))
                print("[%s] %s" % (self.id, m))
            return moved
        finally:
            self._relink_lock.release()

    def note(self, msg):
        """A grey line from the agent in the console history."""
        self.stream.feed(("\x1b[90m[devagent] %s\x1b[0m\r\n" % msg).encode("utf-8", "replace"))

    # ---- serial ----
    def serial_ok(self):
        with self.ser_lock:
            return self.open_serial() is not None

    def open_serial(self):
        if serial is None or not self.port or self.dead:
            return None
        if self.ser is not None and getattr(self.ser, "is_open", False):
            return self.ser
        # The host hands port names out anew: after a restart COM4 can be another board, and a
        # command for this one must not land there. relink() then finds where this one went.
        here = port_lookup({p.device: p for p in comports()}, self.port) if self.uid else None
        if here is not None and here.serial_number and here.serial_number.upper() != self.uid:
            self.ser_error = "%s now belongs to another board (UID %s, this one is %s)" % (
                self.port, here.serial_number.upper(), self.uid)
            return None
        try:
            # short timeout on purpose: the read holds the port lock, so a long one makes every
            # keystroke wait for it - that is felt directly as typing lag in the web console.
            # exclusive: an flock on POSIX, so a second agent (or Thonny next to this one)
            # gets a clear refusal instead of both silently stealing bytes from the board
            self.ser = serial.Serial(self.port, self.baud, timeout=0.02, write_timeout=2,
                                     exclusive=True)
            self.ser_error = None
        except Exception as e:
            self.ser = None
            self.ser_error = serial_open_error(self.port, e)
        return self.ser

    def close_serial(self):
        with self.ser_lock:
            if self.ser is not None:
                try:
                    # RTS first: a close that drops DTR while RTS is up resets an ESP chip on its
                    # own USB (and through the usual auto-reset circuit)
                    self.ser.rts = False
                    self.ser.dtr = False
                except Exception:
                    pass
                try:
                    self.ser.close()
                except Exception:
                    pass
                self.ser = None

    def start_reader(self):
        if self._reader is None and self.port and serial is not None:
            self._reader = threading.Thread(target=self._read_loop, daemon=True)
            self._reader.start()

    def _read_loop(self):
        """A board prints whether or not anyone is listening; keep the tail."""
        while not self.dead:
            try:
                self._read_once()
            except Exception as e:                   # broad on purpose: unplugging raises
                self.note("console reader: %r" % e)  # OSError 5, SerialException or
                time.sleep(0.5)                      # termios.error - log it and carry on
                time.sleep(0.5)

    def _read_once(self):
        with self.ser_lock:
            s = self.open_serial()
            data = b""
            if s is not None:
                try:
                    n = s.in_waiting
                    data = s.read(n if n else 1)
                except Exception:
                    self.close_serial()          # close it: dropping the reference alone can
                                                 # leave the handle open and the port unopenable
        if data:
            self.stream.feed(data)
        elif s is None:
            self.relink()                        # the port may be back under another name
            time.sleep(0.5)                      # no port: don't spin on a failing open()
        else:
            time.sleep(0.005)                    # the blocking read above does the pacing

    def reader_alive(self):
        return self._reader is not None and self._reader.is_alive()

    def send(self, data):
        with self.ser_lock:
            s = self.open_serial()
            if s is None:
                return False
            try:
                s.write(data)
                if os.name == "nt":       # POSIX flush() is tcdrain(): it waits for the board to
                    s.flush()             # take the bytes - forever when it is halted under
                return True               # OpenOCD, with every console request behind the lock
            except serial.SerialTimeoutException:
                return False              # the board takes nothing just now; the port is fine
            except Exception:
                self.close_serial()       # not just dropped: an open handle keeps the port refused
                return False

    def send_or_raise(self, data, slice_size=256):
        """send() for scripted runs: a failure is an error, not a silent half-paste. Written in
        slices with the port lock released in between, so the reader can take the echo the
        board sends back - a board whose echo nobody reads stops reading itself."""
        until = time.time() + 10
        for at in range(0, len(data), slice_size):
            while not self.send(data[at:at + slice_size]):
                # A board just back on USB takes nothing for a few seconds. One key can go again;
                # of more, some may have arrived.
                if len(data) > 1 or time.time() > until:
                    raise ConsoleError(self.ocd_halted() or
                                       "console write to %s failed (port gone, or the board hangs)" % self.port)
                if self.ocd_halted():
                    raise ConsoleError(self.ocd_halted())
                time.sleep(0.5)
            if at + slice_size < len(data):
                time.sleep(0.005)

    # ---- running code in the REPL (never touches the filesystem) ----
    def console_error(self):
        """Why the REPL is unreachable, or None. Every REPL-driven action asks first, so a
        board without a console says so instead of silently doing nothing."""
        if serial is None:
            return "pyserial is not installed on the agent host (pip install pyserial)"
        if not self.port:
            return "no serial console configured for board %r" % self.id
        with self.ser_lock:
            if self.open_serial() is None:
                return self.ser_error or "cannot open %s" % self.port
        return None

    def need_console(self):
        err = self.console_error()
        if err:
            raise ConsoleError(err)

    def stop_program(self):
        """Ctrl-C to a running code.py, until it has stopped: at "press any key", or at the REPL's
        prompt when a key was waiting in the board's input. The title names code.py a moment
        before Ctrl-C interrupts it; one that came too early was a key, so it is sent again."""
        at, done = self.stream.end, b"Code done running."
        for _ in range(3):
            self.send_or_raise(b"\x03")
            if self.stream.find(at, [done, PRESS_ANY_KEY, PROMPT], 1500):
                break
        else:
            raise Refused(503, "the program did not stop for Ctrl-C")
        self.stream.find(at, [PRESS_ANY_KEY, PROMPT], 10000)

    def to_repl(self, interrupt):
        """To the REPL's prompt; Refused 409 when a program runs and may not be interrupted.

        A board running code.py answers Ctrl-C with "Press any key to enter the REPL", and the
        next byte, whatever it is, only enters the REPL: sent blind, Ctrl-E was that byte and
        the script went line by line into the plain prompt. So every step waits for its answer."""
        s = self.stream
        s.started(20000)
        unknown = s.status is None
        if unknown:                          # Enter tells: a REPL answers with a prompt
            at = s.end
            self.send_or_raise(b"\r")
            if s.wait(at, b">>> ", 2500):
                return
        if unknown or s.running():
            if not interrupt:
                raise Refused(409, "program running")
            if not unknown:
                self.stop_program()
            else:                            # that Enter may go past "press any key" at once
                at = s.end
                self.send_or_raise(b"\x03")
                hit = s.find(at, [b">>> ", PRESS_ANY_KEY], 3000)
                if hit and hit[1] == b">>> ":
                    return
        if s.status != "REPL":
            at = s.end
            self.send_or_raise(b"\r")
            if not s.wait(at, b">>> ", 8000):
                raise Refused(503, "the REPL did not start")

    def paste(self, source):
        """source through paste mode, which keeps indentation and does no line editing. Returns
        the offset its echo begins at."""
        s = self.stream
        at = s.end
        self.send_or_raise(b"\x05")
        hit = s.find(at, [b"=== "], 700)
        if not hit:                          # someone's half-typed line is there: drop it
            at = s.end
            self.send_or_raise(b"\x03")
            s.wait(at, PROMPT, 2000)
            self.send_or_raise(b"\x05")
            hit = s.find(at, [b"=== "], 3000)
        if not hit:
            raise Refused(503, "the REPL did not enter paste mode")
        self.send_or_raise(source.replace("\n", "\r").encode() + b"\x04")
        return hit[0] + 4

    def exec(self, code, timeout_ms=10000, interrupt=False):
        """Runs code in the REPL's variables: {"ok", "output", "value", "error"}, as the lab."""
        self.need_console()
        s = self.stream
        with self.repl_lock:                 # two scripts at once would interleave
            self.to_repl(interrupt)
            quiet = [s.end, None]
            s.quiet.append(quiet)
            try:
                for attempt in (1, 2):
                    if not s.helper:
                        s.wait(self.paste(RUNNER), PROMPT, 15000)
                        s.helper = True
                    call = "__api(%s)\n" % py_literal(code)
                    at = self.paste(call)    # (a Pico drawing the echo takes about 1 ms a character)
                    hit = s.find(at, [START, PROMPT], 10000 + 4 * len(call))
                    if hit and hit[1] == START:
                        break
                    s.helper = False         # a new VM no title told of - or no memory for it
                else:
                    said = s.since(at).decode("utf-8", "replace")
                    said = said[said.rfind("Traceback"):] if "Traceback" in said else said[-300:]
                    return {"ok": False, "output": "", "value": None,
                            "error": said.replace(">>> ", "").strip() or "the REPL did not answer"}
                quiet[1] = hit[0] + len(START) + 2
            finally:
                quiet[1] = quiet[1] or s.end
            at = hit[0]
            finished = s.wait(at, DONE, timeout_ms)
            if not finished:
                self.send_or_raise(b"\x03")
                s.wait(at, DONE, 3000)
            s.wait(at, PROMPT, 3000)
            out = s.since(at)
        out = out[out.find(b"\n") + 1:].partition(DONE)[0]
        out, raised, error = out.partition(ERROR)
        out, has, value = out.partition(VALUE)
        text = lambda x: x.decode("utf-8", "replace")
        return {"ok": finished and not raised, "output": text(out),
                "value": text(value).splitlines()[0] if has else None,
                "error": "timeout" if not finished else text(error) if raised else None}

    def reload(self):
        """code.py from the start, in a fresh VM."""
        self.need_console()
        with self.repl_lock:
            self.stream.started(20000)
            if self.stream.status is None:
                self.to_repl(True)
            elif self.stream.running():
                self.stop_program()
            self.stream.restarting()
            self.send_or_raise(b"\x04")

    def reset(self):
        """A real reset: over the probe when one is running, otherwise from the REPL."""
        if self.ocd_running():
            try:
                return {"via": "probe", "output": self.ocd_tcl("reset run")}
            finally:
                self.stream.forget()
        self.need_console()
        with self.repl_lock:
            self.to_repl(True)
            self.send_or_raise(b"import microcontroller; microcontroller.reset()\r\n")
            self.stream.forget()
        return {"via": "repl"}

    # ---- what it is ----
    def can(self):
        """The parts of the API this board has, from its settings: a part stays listed while the
        board is unplugged (and answers 503), so a client need not ask again."""
        out = []
        if self.port:
            out += ["console", "exec", "interrupt", "reload"]
        if self.path or (self.port and cpfs):
            out.append("files")
        if self.video:
            out += ["display", "video"]
        if self.port or self.ocd:
            out.append("reset")
        if self.port:
            out.append("bootloader")
        out.append("uf2")
        if self.ocd:
            out.append("ocd")
        return out + ["note"]

    def info(self):
        """GET /api/info: from the drive's boot_out.txt and the console, so nothing is interrupted."""
        drive = self.drive()
        ident = (drive_identity(drive) if drive else None) or {}
        m = re.search(r"CircuitPython (\S+) on ", ident.get("name") or "")
        out = {"api_version": API_VERSION, "target": "board",
               "version": self.stream.version or (m.group(1) if m else None),
               "machine": ident.get("board"), "board": ident.get("board_id"),
               "id": self.id, "label": self.label, "port": self.port, "drive": drive,
               "drive_free": None, "drive_total": None, "uid": self.uid, "boot": BOOT,
               "status": self.stream.status, "can": self.can()}
        if drive:
            try:
                st = shutil.disk_usage(drive)
                out["drive_free"], out["drive_total"] = st.free, st.total
            except OSError:
                pass
        return out

    # ---- files: one API, two backends ----
    def _repl_fs(self):
        return ReplFs(self)

    def list(self, sub, recursive):
        """[{"path" from the drive's root, "dir", "size"}], sorted, a folder before what is in it."""
        sub = clean_path(sub)
        out = []
        if self.fs_mode() == "repl":
            with self._repl_fs() as f:
                if sub and not f.isdir("/" + sub):
                    raise FileNotFoundError("no such folder: %s" % sub)

                def walk(d):
                    for name in sorted(f.listdir("/" + d)):
                        p = d + "/" + name if d else name
                        folder = f.isdir("/" + p)
                        out.append({"path": p, "dir": folder, "size": 0 if folder else f.getsize("/" + p)})
                        if folder and recursive:
                            walk(p)
                walk(sub)
            return out
        root = self.join(sub)
        if not os.path.isdir(root):
            raise FileNotFoundError("no such folder: %s" % sub)

        def walk(full, d):
            for name in sorted(os.listdir(full)):
                here, p = os.path.join(full, name), d + "/" + name if d else name
                folder = os.path.isdir(here)
                try:
                    out.append({"path": p, "dir": folder, "size": 0 if folder else os.path.getsize(here)})
                    if folder and recursive and not os.path.islink(here):
                        walk(here, p)
                except OSError:              # the host's own folders ("System Volume Information")
                    pass
        walk(root, sub)
        return out

    def read(self, name):
        name = clean_path(name, need=True)
        if self.fs_mode() == "repl":
            with self._repl_fs() as f:
                if not f.isfile("/" + name):
                    raise FileNotFoundError("no such file: %s" % name)
                return f.read_file("/" + name)
        p = self.join(name)
        if not os.path.isfile(p):
            raise FileNotFoundError("no such file: %s" % name)
        with open(p, "rb") as fh:
            return fh.read()

    def write(self, name, body):
        """Written, flushed, closed and read back: the reply is about what is on the drive."""
        name = clean_path(name, need=True)
        if self.fs_mode() == "repl":
            with self._repl_fs() as f:
                if f.isdir("/" + name):
                    raise IsADirectoryError("a folder of that name is there")
                if "/" in name:
                    f.makedirs("/" + name.rsplit("/", 1)[0])
                f.write_file("/" + name, body)
                ondisk = f.read_file("/" + name)
        else:
            p = self.join(name)
            if os.path.isdir(p):
                raise IsADirectoryError("a folder of that name is there")
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(body)
                f.flush()
                os.fsync(f.fileno())
            with open(p, "rb") as f:
                ondisk = f.read()
            sync_drive()
        return {"size": len(ondisk), "sha256": hashlib.sha256(ondisk).hexdigest(),
                "matches_sent": ondisk == body}

    def write_and_run(self, name, body):
        """The program stopped, the file written at the REPL, then Ctrl-D: code.py starts once.

        Written into a running board, code.py starts by auto-reload before the Ctrl-D, and the
        interrupted program's "Code done running." passes for the new one's. At the prompt
        auto-reload is off. `next` is where the new run begins on the console."""
        self.need_console()
        with self.repl_lock:
            self.to_repl(True)
            try:
                res = self.write(name, body)
                time.sleep(0.4)              # let the drive settle before the reload
            finally:                         # after a failed write the stopped program runs again
                if self.fs_mode() == "repl":
                    self.to_repl(True)       # cpfs had the port: to a prompt we have seen
                at = self.stream.end
                self.stream.restarting()
                self.send_or_raise(b"\x04")
        return dict(res, next=at)

    def delete(self, name, recursive):
        name = clean_path(name, need=True)
        if self.fs_mode() == "repl":
            with self._repl_fs() as f:
                if f.isdir("/" + name):
                    if f.listdir("/" + name) and not recursive:
                        raise FileExistsError(NOT_EMPTY % name)
                    (f.rmtree if recursive else f.rmdir)("/" + name)
                elif f.isfile("/" + name):
                    f.remove("/" + name)
                else:
                    raise FileNotFoundError("no such file: %s" % name)
            return
        p = self.join(name)
        if os.path.isdir(p):
            if os.listdir(p) and not recursive:
                raise FileExistsError(NOT_EMPTY % name)
            shutil.rmtree(p)
        elif os.path.isfile(p):
            os.remove(p)
        else:
            raise FileNotFoundError("no such file: %s" % name)
        sync_drive()

    def mkdir(self, name):
        name = clean_path(name, need=True)
        if self.fs_mode() == "repl":
            with self._repl_fs() as f:
                f.makedirs("/" + name)
            return
        p = self.join(name)
        if os.path.isfile(p):
            raise FileExistsError("a file of that name is there")
        os.makedirs(p, exist_ok=True)
        sync_drive()

    # ---- debug probe (own ports, so boards do not collide) ----
    def ocd_ports(self):
        return {"gdb": 3333 + self.index * 10, "telnet": 4444 + self.index * 10,
                "tcl": 6666 + self.index * 10}

    def ocd_running(self):
        return self.ocd_proc is not None and self.ocd_proc.poll() is None

    def ocd_start(self, cfg=None):
        if self.ocd_running():
            return {"running": True, "pid": self.ocd_proc.pid, "already": True,
                    "ports": self.ocd_ports()}
        name = cfg or self.ocd
        spec = OCD_CFGS.get(name or "")
        if spec is None:
            return {"error": "no OpenOCD config for this board (set one: %s)" % sorted(OCD_CFGS)}
        binary = openocd_bin(spec.build)
        why = ocd_missing(binary, spec.build)
        if why:
            return {"error": why}
        p = self.ocd_ports()
        cmd = ([binary, "-f", spec.interface] + self.ocd_select()
               + ["-f", spec.target, "-c", "adapter speed %d" % spec.speed,
                  "-c", "bindto %s" % ARGS.ocd_bind,
                  "-c", "gdb_port %d" % p["gdb"], "-c", "telnet_port %d" % p["telnet"],
                  "-c", "tcl_port %d" % p["tcl"]])
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL)
        except Exception as e:
            return {"error": "cannot start %s: %s" % (binary, e)}
        # its output is kept (last lines) instead of thrown away: "Can't find target/rp2350.cfg"
        # and "unable to open CMSIS-DAP device" are the two real reasons it dies on Linux
        self.ocd_tail = collections.deque(maxlen=40)
        threading.Thread(target=self._ocd_drain, args=(proc, self.ocd_tail), daemon=True).start()
        time.sleep(1.2)
        if proc.poll() is not None:
            return {"error": "openocd exited immediately (rc=%s): %s"
                    % (proc.returncode, self.ocd_hint(self.ocd_log())), "log": self.ocd_log(),
                    "bin": binary}
        self.ocd_proc = proc
        return {"running": True, "pid": proc.pid, "cfg": name, "ports": p, "bin": binary}

    def ocd_select(self):
        """The -c that picks THIS board's probe. It goes after the interface config: the
        driver has to be chosen before its serial can be set."""
        return ["-c", "adapter serial %s" % self.ocd_serial] if self.ocd_serial else []

    @staticmethod
    def _ocd_drain(proc, tail):
        for line in iter(proc.stdout.readline, b""):
            tail.append(line.decode("utf-8", "replace").rstrip())

    def ocd_halted(self):
        """Why the console is dead while a debugger holds the chip, or None. GDB that detaches or
        is killed leaves it stopped."""
        try:
            if self.ocd_running() and re.search(r"\bhalted\b", self.ocd_tcl("targets", timeout=3)):
                return "the debugger holds the chip: let it run with `resume` (ocd cmd)"
        except Exception:
            pass
        return None

    def ocd_log(self):
        return "\n".join(getattr(self, "ocd_tail", ()))

    @staticmethod
    def ocd_hint(log):
        low = log.lower()
        if "can't find" in low and ".cfg" in low:
            return ("this OpenOCD lacks the config file (see the log) - for RP2040/RP2350 use "
                    "the Raspberry Pi build: https://github.com/raspberrypi/openocd")
        if "could not find or open device" in low or "device not found" in low:
            return ("no ESP USB JTAG on the bus: the cable has to go to the board's own USB "
                    "port (not a UART adapter), and on an ESP32-S3 a CircuitPython build with "
                    "a CIRCUITPY drive holds that USB peripheral - it needs a build with "
                    "CIRCUITPY_ESP_USB_SERIAL_JTAG = 1. On Linux, add the udev rules.")
        if "unable to open" in low or "libusb_open" in low or "permission" in low:
            return ("cannot open the debug probe - on Linux add the udev rules "
                    "(udev/99-circuitpython.rules here, or OpenOCD's contrib/60-openocd.rules)")
        if "scan chain interrogation failed" in low or "idcode" in low:
            return "the chip did not answer as this target: is the ocd config its chip?"
        if "address already in use" in low:
            return "its ports are held by another OpenOCD (an orphan from before?)"
        return log.strip().splitlines()[-1] if log.strip() else "probe attached? target powered?"

    def ocd_stop(self):
        p, self.ocd_proc = self.ocd_proc, None
        if p is None or p.poll() is not None:
            return {"running": False}
        p.terminate()
        try:
            p.wait(timeout=5)
        except Exception:
            p.kill()
        return {"stopped": True}

    def ocd_tcl(self, cmd, timeout=120):
        try:
            s = socket.create_connection(("127.0.0.1", self.ocd_ports()["tcl"]), timeout=timeout)
        except OSError as e:
            raise OcdError("openocd is not answering on its tcl port %d: %s%s"
                           % (self.ocd_ports()["tcl"], e,
                              ("\n" + self.ocd_log()) if self.ocd_log() else ""))
        s.settimeout(timeout)
        try:
            s.sendall(cmd.encode() + b"\x1a")
            buf = b""
            while not buf.endswith(b"\x1a"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
            return buf[:-1].decode("utf-8", "replace")
        finally:
            s.close()

    def ocd_telnet(self, cmds, timeout=300):
        s = socket.create_connection(("127.0.0.1", self.ocd_ports()["telnet"]), timeout=timeout)
        s.settimeout(timeout)
        out = b""
        time.sleep(1.0)
        try:
            try:
                out += s.recv(65536)
            except Exception:
                pass
            for c in cmds:
                s.sendall(c.encode() + b"\n")
                deadline = time.time() + timeout
                while time.time() < deadline:
                    try:
                        chunk = s.recv(65536)
                    except socket.timeout:
                        break
                    if not chunk:
                        break
                    out += chunk
                    if out.rstrip().endswith(b">"):
                        break
        finally:
            s.close()
        return out.decode("utf-8", "replace")

    def ocd_flash(self, body, verify=True, reset=True, offset=0):
        """Firmware arrives over HTTP because OpenOCD cannot see the caller's filesystem."""
        is_elf = body[:4] == b"\x7fELF"
        suffix = ".elf" if is_elf else ".bin"
        fd, path = tempfile.mkstemp(prefix="devagent-fw-", suffix=suffix)
        with os.fdopen(fd, "wb") as f:
            f.write(body)
        spec = OCD_CFGS.get(self.ocd or "")
        try:
            if spec is not None and spec.build == "esp":
                # Espressif's own command, the one that knows the flash of every ESP chip. A
                # raw image needs the address it goes to: CircuitPython's firmware.bin is a
                # whole-flash image and belongs at 0, its circuitpython-firmware.bin is the
                # application alone and belongs at 0x10000 (?offset=).
                verb = "program_esp {%s}%s%s%s" % (path.replace("\\", "/"),
                                                   "" if is_elf else " 0x%x" % offset,
                                                   " verify" if verify else "",
                                                   " reset" if reset else "")
            else:
                verb = "program {%s}%s%s" % (path.replace("\\", "/"), " verify" if verify else "",
                                             " reset" if reset else "")   # {}: a path with a space
            if self.ocd_running():
                out = self.ocd_telnet(["halt", verb])
            else:
                if spec is None:
                    return {"error": "no OpenOCD config for this board, and none running"}
                binary = openocd_bin(spec.build)
                why = ocd_missing(binary, spec.build)
                if why:
                    return {"error": why}
                r = subprocess.run([binary, "-f", spec.interface] + self.ocd_select()
                                   + ["-f", spec.target, "-c", "adapter speed %d" % spec.speed,
                                      "-c", "%s exit" % verb], capture_output=True, timeout=600,
                                   stdin=subprocess.DEVNULL)
                out = (r.stdout + r.stderr).decode("utf-8", "replace")
            # "Verified OK" is the generic command's word for it; program_esp says "Verify OK",
            # times its "Programming Finished", and skips a flash that already holds the image.
            ok = any(word in out for word in ("Verified OK", "** Verify OK **",
                                              "** Programming Finished",
                                              "** Existing flash content matches **"))
            return {"ok": ok, "bytes": len(body), "output": out[-4000:],
                    "error": None if ok else self.ocd_hint(out)}
        except subprocess.TimeoutExpired:
            return {"error": "openocd did not finish within 10 minutes"}
        except OSError as e:
            return {"error": "cannot run openocd: %s" % e}
        finally:
            try:
                os.unlink(path)
            except Exception:
                pass

    # ---- bootloader ----
    def bootloader_enter(self, method="repl", timeout=20.0):
        vol = uf2_volume()
        if vol:
            return {"already": True, "volume": vol, "info": uf2_info(vol)}
        sync_drive()
        if method in ("repl", "auto"):
            self.send(b"\x03")
            time.sleep(0.3)
            self.send(b"\r\n")
            time.sleep(0.2)
            self.send(b"import microcontroller\r\n")
            time.sleep(0.2)
            # On an ESP32-S2/S3, BOOTLOADER is the ROM's DFU mode, which drops off USB with no
            # drive; TinyUF2 is RunMode.UF2. Everywhere else BOOTLOADER is the UF2 drive (or the
            # only bootloader), and some ports ignore UF2, so ask for it only on those two chips.
            self.send(b"microcontroller.on_next_reset(microcontroller.RunMode.UF2 if any("
                      b"c in __import__('os').uname().machine for c in ('ESP32S2', 'ESP32S3')) "
                      b"else microcontroller.RunMode.BOOTLOADER)\r\n")
            time.sleep(0.2)
            self.send(b"microcontroller.reset()\r\n")
            # The board is about to leave the bus. Let go of the port the same way the touch
            # route below does: a handle kept across the disconnect goes stale, and on Windows
            # the device coming back under the SAME name is then refused with "access denied"
            # (which reads as "held by another program") until the agent restarts.
            time.sleep(0.2)
            with self.ser_lock:
                self.close_serial()
            self.stream.forget()
        touch_error = None
        if method in ("touch", "auto") and serial is not None and self.port:
            with self.ser_lock:                       # keeps the reader from reopening the port
                self.close_serial()                   # in between: ours must be the LAST close,
                try:                                  # or DTR never drops and nothing happens
                    s = serial.Serial(self.port, 1200)
                    s.dtr = False
                    time.sleep(0.2)
                    s.close()
                except Exception as e:
                    touch_error = repr(e)
        vol = wait_for(uf2_volume, timeout)
        return {"volume": vol, "info": uf2_info(vol) if vol else [],
                "touch_error": touch_error,
                "error": None if vol else (unmounted_label("RPI-RP2", "RP2350", "FTHR840BOOT")
                                           or "no UF2 volume appeared within %.0fs" % timeout)}


class ReplFs:
    """cpfs over a board's console port, which stays open: an ESP chip on its own USB may reset
    when it is opened again."""

    def __init__(self, board):
        self.board = board

    def __enter__(self):
        if cpfs is None:
            raise RuntimeError("cpfs.py not found - needed for REPL file access "
                               "(MakerClassCZ/circuitpython-filesystem)")
        self.board.ser_lock.acquire()
        try:
            self.repl = cpfs.SerialREPL(self.board.port, self.board.baud)
            self.repl.serial = self.board.open_serial()
            if self.repl.serial is None:
                raise ConsoleError(self.board.ser_error or "cannot open %s" % self.board.port)
            self.repl._enter_raw_repl()
            return cpfs.CircuitPythonFS(self.repl)
        except BaseException:                         # a lock left held here froze every later
            self.board.ser_lock.release()             # console read and write
            raise

    def __exit__(self, *exc):
        try:
            self.repl._exit_raw_repl()
        except Exception:
            pass
        finally:
            self.board.stream.forget()
            self.board.ser_lock.release()
        return False


# ------------------------------------------------------------- bootloader ----
def host_volumes():
    """Where a board's drive can show up: drive letters on Windows; /Volumes/X on macOS;
    /media/X, /run/media/X and one level below them (/media/<user>/CIRCUITPY) on Linux."""
    if os.name == "nt":
        import string
        return [r for r in ("%s:\\" % c for c in string.ascii_uppercase) if os.path.isdir(r)]
    vols = []
    if sys.platform == "darwin":                     # one level only: /Volumes/X, never into it
        try:
            vols = [os.path.join("/Volumes", n) for n in sorted(os.listdir("/Volumes"))]
        except OSError:
            pass
        return [v for v in vols if os.path.isdir(v)]
    # Linux: every mounted FAT volume, wherever udisks, a manual mount or an fstab line put it -
    # a fixed list of directories missed a headless box, where nothing mounts under /media
    for mnt in mounted_fat():
        vols.append(mnt)
    for base in ("/media", "/run/media", os.path.expanduser("~/media")):
        if not os.path.isdir(base):
            continue
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            p = os.path.join(base, name)
            if not os.path.isdir(p):
                continue
            vols.append(p)
            try:
                vols.extend(os.path.join(p, sub) for sub in sorted(os.listdir(p))
                            if os.path.isdir(os.path.join(p, sub)))
            except OSError:
                pass
    seen, out = set(), []
    for v in vols:
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


FAT_TYPES = ("vfat", "exfat", "msdos", "fat", "fuseblk")   # fuseblk: exfat through FUSE


def mounted_fat(mounts_file="/proc/mounts"):
    """Mount points of FAT volumes from /proc/mounts (a board is always one). Octal escapes
    (\\040 for a space) are what the kernel writes for odd characters in a path."""
    out = []
    try:
        with open(mounts_file, "r", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        return out
    for line in lines:
        parts = line.split()
        if len(parts) >= 3 and parts[2] in FAT_TYPES:
            out.append(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), parts[1]))
    return out


def unmounted_label(*labels):
    """A plugged-in volume that nobody mounted (a headless Linux box has no udisks): the
    /dev/disk/by-label/ node exists, the mount does not. The hint to give, or None."""
    if os.name == "nt" or sys.platform == "darwin":
        return None
    for label in labels:
        node = "/dev/disk/by-label/" + label
        if os.path.exists(node):
            return ("%s is plugged in but not mounted - mount it first, e.g. "
                    "udisksctl mount -b %s" % (label, node))
    return None


def drive_identity(root):
    """What boot_out.txt says about the board on a drive - {"name", "board", "board_id", "uid"} -
    or None when it is not a CircuitPython drive. The UID is the string CircuitPython also uses
    as its USB serial number, which is what lets a board be recognised after a port or drive
    letter change (Board.relink)."""
    try:
        with open(os.path.join(root, "boot_out.txt"), "r", errors="replace") as f:
            lines = [ln.strip() for ln in f.read(1024).splitlines() if ln.strip()]
    except OSError:
        return None
    name = lines[0] if lines else ""
    ident = {"name": name, "board": name.split(";", 1)[1].strip() if ";" in name else name,
             "board_id": None, "uid": None}
    for ln in lines[1:]:
        key, _, val = ln.partition(":")
        if key == "Board ID":
            ident["board_id"] = val.strip()
        elif key == "UID":
            ident["uid"] = val.strip().upper() or None
    return ident


def sync_drive():
    """Push the page cache to the card. A manual `mount` of a FAT volume (no `flush` option)
    keeps a delete or mkdir in memory; a reset right after it left the old file - or a
    dirty FAT - on the board. os.sync() is host-wide but cheap when nothing else is dirty."""
    if hasattr(os, "sync"):
        try:
            os.sync()
        except OSError:
            pass


def circuitpy_drives():
    return [v for v in host_volumes() if os.path.isfile(os.path.join(v, "boot_out.txt"))]


def serial_open_error(port, exc):
    """A reason a person can act on. Every failure used to read 'in use by another program?',
    which on Linux is usually wrong: it is EACCES (not in the dialout group) or ENOENT."""
    text = str(exc)
    err = getattr(exc, "errno", None)
    if not isinstance(err, int):
        m = re.search(r"\[Errno (\d+)\]", text)
        err = int(m.group(1)) if m else None
    low = text.lower()
    if os.name != "nt":
        if err == errno.EACCES:
            return ("permission denied on %s - add yourself to the group that owns it "
                    "(usually: sudo usermod -aG dialout $USER, then log in again)" % port)
        if err == errno.ENOENT:
            return "%s does not exist (unplugged, or a different name now)" % port
        if err in (errno.EBUSY, errno.EAGAIN) or "exclusively lock" in low:
            return "%s is held by another program (Thonny, mu, screen, another devagent?)" % port
    else:
        if "winerror 5" in low or "access is denied" in low or "permissionerror" in low:
            return "%s is held by another program (Thonny, mu, PuTTY, another devagent?)" % port
        if "winerror 2" in low or "cannot find the file" in low or "filenotfounderror" in low:
            return "%s does not exist (unplugged, or a different COM number now)" % port
    return "cannot open %s: %s" % (port, text.strip() or type(exc).__name__)


def port_path(name):
    """A port's name with its links resolved. Not on Windows: there realpath opens the device, and
    a Bluetooth COM port nobody answers on takes seconds and then raises."""
    return name if os.name == "nt" else os.path.realpath(name)


def port_lookup(ports, name):
    """The comports() entry for a configured port name: by name, by what a symlink such as
    /dev/serial/by-id/... resolves to, or the macOS tty./cu. twin of the same device."""
    if not name:
        return None
    p = ports.get(name)
    if p is not None:
        return p
    try:
        real = port_path(name)
    except OSError:
        return None
    for dev, p in ports.items():
        if dev != name and port_path(dev) == real:
            return p
    if sys.platform == "darwin":
        twin = name.replace("/dev/tty.", "/dev/cu.", 1) if name.startswith("/dev/tty.") \
            else name.replace("/dev/cu.", "/dev/tty.", 1)
        return ports.get(twin)
    return None


def stable_port_name(dev):
    """A name for `dev` that survives re-enumeration: its /dev/serial/by-id/ link on Linux
    (ttyACM0 becomes ttyACM1 after a re-plug next to another board), else `dev` itself."""
    try:
        for link in sorted(glob.glob("/dev/serial/by-id/*")):
            if port_path(link) == port_path(dev):
                return link
    except OSError:
        pass
    return dev


def comports():
    """pyserial's port list, or nothing when pyserial is missing - never an exception."""
    try:
        from serial.tools import list_ports
        return list(list_ports.comports())
    except Exception:
        return []


def uf2_volume():
    """The mounted UF2 bootloader volume, identified by INFO_UF2.TXT (host-wide, not per board:
    only one board can sit in the bootloader at a time anyway)."""
    for root in host_volumes():
        try:
            if os.path.isfile(os.path.join(root, "INFO_UF2.TXT")):
                return root
        except Exception:
            continue
    return None


def uf2_info(vol):
    try:
        with open(os.path.join(vol, "INFO_UF2.TXT"), "r", errors="replace") as f:
            return [ln.strip() for ln in f if ln.strip()][:6]
    except Exception:
        return []


def wait_for(fn, timeout=20.0, step=0.4):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


def uf2_write(body, vol):
    """The board reboots the moment the last block lands, so the volume disappears under us:
    a write error after a full write is the normal ending, not a failure."""
    dest = os.path.join(vol, "firmware.uf2")
    written = 0
    try:
        with open(dest, "wb") as f:
            f.write(body)
            written = len(body)
            f.flush()
            try:
                os.fsync(f.fileno())
            except Exception:
                pass
    except Exception as e:
        if written:
            return {"ok": True, "bytes": written,
                    "note": "volume vanished mid-copy (%s) - that is what a successful UF2 "
                            "flash looks like" % type(e).__name__}
        return {"ok": False, "error": repr(e)}
    return {"ok": True, "bytes": written}


# --------------------------------------------------------------- registry ----
def load_config():
    global TOKEN, TOKEN_FROM
    cfg = {}
    if os.path.isfile(CONFIG):
        try:
            with open(CONFIG) as f:
                cfg = json.load(f)
        except Exception as e:
            print("config unreadable (%r) - starting empty" % e)
    # --token wins, and an explicit empty one (--token "") clears a persisted token
    TOKEN = ARGS.token if ARGS.token is not None else cfg.get("token")
    TOKEN = TOKEN or None
    TOKEN_FROM = "--token / DEVAGENT_TOKEN" if ARGS.token else "devagent.json"
    for i, b in enumerate(cfg.get("boards", [])):
        b.setdefault("index", i)
        try:
            BOARDS[b["id"]] = Board(**b)
            BOARDS[b["id"]].start_reader()
        except Exception as e:
            print("skipping board %r: %r" % (b.get("id"), e))
    if ARGS.token is not None and TOKEN != (cfg.get("token") or None):
        save_config()                            # a new or cleared token replaces the remembered one;
    return cfg                                   # only now: the file is written with its boards


def save_config():
    """Atomic rewrite of devagent.json. Serialised: every board's first relink() saves, and
    two writers sharing one temp name lost the file (FileNotFoundError on the replace)."""
    with SAVE_LOCK:
        with BOARDS_LOCK:
            data = {"token": TOKEN, "boards": [b.to_json() for b in BOARDS.values()]}
        fd, tmp = tempfile.mkstemp(prefix="devagent.json.", dir=HERE)   # mode 600: the token
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, CONFIG)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


def add_board(spec):
    """spec: dict from the UI/CLI. Re-adding an id edits it in place: keys left out keep their
    value, an explicit null clears one - so {"id": "jam", "port": "COM7"} is a complete edit.
    A real change rebuilds the board (its console reopens, its openocd stops); a spec that
    changes nothing leaves it alone - {"id": "jam"} used to restart everything for no reason."""
    bid = (spec.get("id") or "").strip()
    if not bid:
        raise ValueError("board id is required")
    if spec.get("path") is not None:
        spec["path"] = normalize_drive_path(spec["path"])
        if spec["path"] and os.path.isdir(spec["path"]):
            why = drive_check(spec["path"])
            if why:
                raise ValueError(why)
    with BOARDS_LOCK:
        old = BOARDS.get(bid)
        if old:
            spec = dict(old.to_json(), **spec)
            if spec.get("port") != old.port or spec.get("path") != old.path:
                spec["uid"] = None                   # pointed at other hardware: learn its UID afresh
        idx = spec.get("index")
        if idx is None:
            used = {b.index for b in BOARDS.values() if b is not old}
            idx = next(i for i in range(64) if i not in used)
        new = Board(id=bid, label=spec.get("label"), path=spec.get("path"),
                    port=spec.get("port"), baud=spec.get("baud", 115200),
                    ocd=spec.get("ocd"), ocd_serial=spec.get("ocd_serial"),
                    fs=spec.get("fs", "auto"),
                    video=spec.get("video"), video_size=spec.get("video_size"),
                    index=idx, uid=spec.get("uid"))   # raises on a bad value: old stays as it was
        if old and new.to_json() == old.to_json():
            return old                               # nothing changed: keep the console and openocd
        BOARDS[bid] = new
    if old:
        retire(old)
    new.start_reader()                               # only now: the board is registered
    save_config()
    return new


def shutdown_all():
    """Leave nothing behind: every openocd, every console, every ffmpeg. Runs on /shutdown,
    SIGTERM, Ctrl-C and at exit - a killed agent used to leave openocd holding the probe
    and ffmpeg holding the capture card until someone found them in the process list."""
    with BOARDS_LOCK:
        boards = list(BOARDS.values())
    for b in boards:
        try:
            b.ocd_stop()
            b.close_serial()
        except Exception:
            pass
    with CAPTURES_LOCK:
        caps = list(CAPTURES.values())
    for cap in caps:
        cap.kill()


def retire(board):
    """A board taken out of BOARDS: its reader must stop and never reopen the port."""
    board.dead = True
    board.close_serial()
    board.ocd_stop()


NOTE_MAX = 200                     # chars of a board's note
NOTES = {}                         # board id -> (text, time.time() when left); guarded by BOARDS_LOCK


def note_of(bid):
    """A board's note: free text someone left to say what they are doing on it ("heap bench,
    fw 565195458b"), with its age. It is a courtesy between the people and agents who share the
    board, not a lock - nothing is refused because of it. It lives in memory only: a note that
    outlived an agent restart would say nothing true."""
    with BOARDS_LOCK:
        text, at = NOTES.get(bid, (None, None))
    return {"note": text, "note_at": at, "note_age_s": None if at is None else int(time.time() - at)}


def set_note(bid, text):
    """Leave (or, with an empty text, remove) a board's note. Returns the one it replaced, so the
    caller sees whose work it has just walked into."""
    text = " ".join((text or "").split())[:NOTE_MAX]
    before = note_of(bid)
    with BOARDS_LOCK:
        if text:
            NOTES[bid] = (text, time.time())
        else:
            NOTES.pop(bid, None)
    return dict(note_of(bid), replaced=before["note"], replaced_age_s=before["note_age_s"])


def drop_board(bid):
    with BOARDS_LOCK:
        b = BOARDS.pop(bid, None)
        NOTES.pop(bid, None)
    if b:
        retire(b)
    save_config()
    return b is not None


def boards_ordered():
    with BOARDS_LOCK:
        return sorted(BOARDS.values(), key=lambda b: (b.index, b.id))


def have_ffmpeg():
    global _FFMPEG_OK
    if _FFMPEG_OK is None:
        try:
            subprocess.run([ARGS.ffmpeg, "-version"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=5)
            _FFMPEG_OK = True
        except Exception:
            _FFMPEG_OK = False
    return _FFMPEG_OK


def parse_dshow(text):
    """Device names out of `ffmpeg -list_devices`. TWO formats have to work: up to ffmpeg 6 the
    list is grouped under 'DirectShow video devices' headers, from ffmpeg 7 each line carries its
    own '(video)' / '(audio)' tag and the headers are gone. Parsing only the old one is why a
    perfectly good capture card showed up as 'no devices'.

    Windows can also give two cards the SAME friendly name; the alternative name is unique, so it
    becomes the value whenever a name is not."""
    devs, video_section, last = [], False, None
    for line in (text or "").splitlines():
        m = re.search(r'Alternative name\s+"([^"]+)"', line)
        if m:
            if last is not None:
                last["alt"] = m.group(1)
            continue
        m = re.search(r'"([^"]+)"\s*\((video|audio)\)', line)          # ffmpeg >= 7
        if m:
            last = {"name": m.group(1), "alt": None} if m.group(2) == "video" else None
            if last:
                devs.append(last)
            continue
        if "video devices" in line:
            video_section, last = True, None
            continue
        if "audio devices" in line:
            video_section, last = False, None
            continue
        m = re.search(r'"([^"]+)"', line)                                # ffmpeg <= 6, in a section
        if m and video_section:
            last = {"name": m.group(1), "alt": None}
            devs.append(last)
        elif not m:
            last = None
    seen = [d["name"] for d in devs]
    out = []
    for d in devs:
        dup = seen.count(d["name"]) > 1
        out.append(d["alt"] if (dup and d["alt"]) else d["name"])
    return out


def video_probe():
    """Capture devices plus WHY the list is empty - 'nothing offered' with no reason is the
    single most confusing thing this panel can do."""
    global _FFMPEG_OK
    _FFMPEG_OK = None                                # re-probe: ffmpeg may have been installed
    if not have_ffmpeg():
        return {"devices": [], "ffmpeg": False,
                "error": "ffmpeg not found (looked for %r) - install it, or start the agent with "
                         "--ffmpeg <full path>" % ARGS.ffmpeg}
    if sys.platform == "darwin":
        return video_probe_avfoundation()
    if os.name != "nt":
        return video_probe_v4l2()
    try:
        r = subprocess.run([ARGS.ffmpeg, "-hide_banner", "-list_devices", "true",
                            "-f", "dshow", "-i", "dummy"],
                           capture_output=True, timeout=20,
                           stdin=subprocess.DEVNULL)
    except Exception as e:
        return {"devices": [], "ffmpeg": True, "error": "ffmpeg failed: %r" % (e,)}
    text = (r.stderr or b"").decode("utf-8", "replace")
    devs = parse_dshow(text)
    return {"devices": devs, "ffmpeg": True,
            "error": None if devs else "ffmpeg listed no DirectShow video device",
            "raw": text[-1200:] if not devs else None}


def video_probe_v4l2():
    """Linux capture nodes. /dev/v4l/by-id/*-video-index0 first: one entry per card, by a name
    that survives a re-plug, and never the card's second (metadata) node that only fails with
    'Inappropriate ioctl'. Bare /dev/videoN in numeric order otherwise (video10 < video2)."""
    devs = sorted(glob.glob("/dev/v4l/by-id/*-video-index0"))
    if not devs:
        devs = sorted(glob.glob("/dev/video*"),
                      key=lambda p: int(re.sub(r"\D", "", p) or 0))
    if not devs:
        return {"devices": [], "ffmpeg": True, "error": "no /dev/video* devices on this host"}
    denied = [d for d in devs if not os.access(d, os.R_OK | os.W_OK)]
    return {"devices": devs, "ffmpeg": True,
            "error": ("no permission on %s - add yourself to the 'video' group "
                      "(sudo usermod -aG video $USER, then log in again)" % denied[0])
            if len(denied) == len(devs) else None}


def video_probe_avfoundation():
    """macOS: ffmpeg lists AVFoundation devices as '[N] Name' lines; the device value is the
    index, used as '-i N:none'. (Untested on real hardware - reports welcome.)"""
    try:
        r = subprocess.run([ARGS.ffmpeg, "-hide_banner", "-f", "avfoundation",
                            "-list_devices", "true", "-i", ""],
                           capture_output=True, timeout=20, stdin=subprocess.DEVNULL)
    except Exception as e:
        return {"devices": [], "ffmpeg": True, "error": "ffmpeg failed: %r" % (e,)}
    text = (r.stderr or b"").decode("utf-8", "replace")
    devs, in_video = [], False
    for line in text.splitlines():
        if "AVFoundation video devices" in line:
            in_video = True
            continue
        if "AVFoundation audio devices" in line:
            in_video = False
            continue
        m = re.search(r"\[(\d+)\]\s+(.+?)\s*$", line) if in_video else None
        if m:
            devs.append({"name": m.group(2), "value": m.group(1)})
    return {"devices": devs, "ffmpeg": True,
            "error": None if devs else "ffmpeg listed no AVFoundation video device",
            "raw": text[-1200:] if not devs else None}


def video_devices():
    return video_probe()["devices"]


def video_input(dev, size=None):
    """ffmpeg input arguments for a capture device. `size` picks the capture MODE (e.g. 640x480):
    an HDMI grabber will happily hand you a 16:9 frame with a 4:3 source stretched into it, so
    asking for the mode the board actually outputs is what keeps pixels square and 1:1.
    'test' is a synthetic source - it checks the plumbing without a capture card plugged in."""
    if dev == "test":
        # -re: a synthetic source runs as fast as the pipe drains it, which is nothing like a
        # capture card and turns a test into a CPU burner
        return ["-re", "-f", "lavfi", "-i", "testsrc=size=%s:rate=15" % (size or "640x480")]
    if os.name == "nt":
        return ["-f", "dshow", "-rtbufsize", "64M"] + \
               (["-video_size", size] if size else []) + ["-i", "video=%s" % dev]
    if sys.platform == "darwin":
        return ["-f", "avfoundation", "-framerate", "30"] + \
               (["-video_size", size] if size else []) + ["-i", "%s:none" % dev]
    return ["-f", "v4l2"] + (["-video_size", size] if size else []) + ["-i", dev]


def video_proc(dev, width=0, fps=0, frames=0, size=None):
    """An ffmpeg writing MJPEG to stdout: one frame for a snapshot, a stream otherwise.
    width=0 means native - no scaling at all, which is what you want for pixel art."""
    cmd = [ARGS.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error"] + video_input(dev, size)
    if frames:
        cmd += ["-frames:v", str(frames)]
    vf = []
    if width and not (size and size.split("x")[0] == str(width)):
        vf.append("scale=%d:-2" % width)
    if vf:
        cmd += ["-vf", ",".join(vf)]
    if fps:
        cmd += ["-r", str(fps)]
    cmd += ["-f", "mjpeg", "-q:v", "5", "-"]
    # never the agent's stdin: ffmpeg puts a tty into raw mode and a kill leaves it so,
    # which is why the shell needed a `reset` after every snapshot
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL)


class Capture:
    """One ffmpeg per capture device, many consumers.

    A capture card can only be opened once, so a snapshot taken while the panel is streaming
    used to fail with 'device already in use' - which is exactly when you want one. The device
    is opened once here and every viewer (and every snapshot) reads the latest frame."""

    def __init__(self, dev, width, fps, size=None):
        self.dev, self.width, self.fps, self.size = dev, width, fps, size
        self.proc = None
        self.frame = None
        self.seq = 0
        self.err = None
        self.users = 0
        self.cond = threading.Condition()

    def _pump(self, proc):
        # ffmpeg's stderr is read by its own thread: a chatty ffmpeg (a v4l2 warning per
        # frame) used to fill the pipe, block, and the stream froze after a few seconds.
        stderr_tail = collections.deque(maxlen=20)

        def drain():
            for line in iter(proc.stderr.readline, b""):
                stderr_tail.append(line)
        drainer = threading.Thread(target=drain, daemon=True)
        drainer.start()
        try:
            for jpg in jpeg_frames(proc):
                with self.cond:
                    self.frame, self.seq = jpg, self.seq + 1
                    self.cond.notify_all()
        finally:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass
            drainer.join(timeout=2)
            tail = b"".join(stderr_tail).decode("utf-8", "replace").strip()[-400:]
            with self.cond:
                if proc is self.proc:
                    self.proc = None
                    if self.frame is None:
                        self.err = tail or "ffmpeg stopped"
                    self.cond.notify_all()

    def acquire(self):
        with self.cond:
            if self.proc is None:
                self.err = None
                self.frame = None          # a frame from the last run must not pass as live
                try:
                    self.proc = video_proc(self.dev, self.width, self.fps, size=self.size)
                except OSError as e:       # no ffmpeg binary after all, or it cannot spawn
                    self.err = "cannot start ffmpeg: %s" % e
                    raise
                threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
            self.users += 1

    def kill(self):
        """Stop ffmpeg regardless of viewers (agent shutdown)."""
        with self.cond:
            proc, self.proc = self.proc, None
            self.cond.notify_all()
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except Exception:
                pass

    def release(self):
        with self.cond:
            self.users = max(0, self.users - 1)
            if self.users == 0 and self.proc is not None:
                proc, self.proc = self.proc, None
            else:
                proc = None
        if proc is not None:
            try:
                proc.kill()                              # frees the card for OBS and friends
                proc.wait(timeout=3)
            except Exception:
                pass

    def wait_frame(self, after_seq, timeout):
        """The next frame newer than after_seq, or (None, seq) on timeout/failure."""
        deadline = time.time() + timeout
        with self.cond:
            # after_seq = -1 means "whatever you have, even a frame already in hand" - so the
            # test is "is there a frame NEWER than after_seq", not "is seq past after_seq"
            while (self.frame is None or self.seq <= after_seq) and self.err is None:
                left = deadline - time.time()
                if left <= 0:
                    break
                self.cond.wait(left)
            fresh = self.frame is not None and self.seq > after_seq
            return (self.frame if fresh else None), self.seq


def jpeg_to_png(jpg):
    """A frame as the PNG the lab's display gives: 8-bit RGB, unfiltered, which cpapi reads
    without a library. It has been through JPEG: exact colours are not to be expected."""
    r = subprocess.run([ARGS.ffmpeg, "-v", "error", "-f", "mjpeg", "-i", "-", "-frames:v", "1",
                        "-pix_fmt", "rgb24", "-c:v", "png", "-pred", "none", "-f", "image2pipe", "-"],
                       input=jpg, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
    if not r.stdout:
        raise Refused(502, "ffmpeg made no PNG: %s" % r.stderr.decode("utf-8", "replace")[-300:])
    return r.stdout


CAPTURES = {}
CAPTURES_LOCK = threading.Lock()


def capture_for(dev, width, fps, size=None):
    """The shared capture for a device. Width/fps come from whoever opened it first - a second
    viewer joins the running stream instead of fighting for the card."""
    with CAPTURES_LOCK:
        cap = CAPTURES.get(dev)
        if cap is None or (cap.proc is None and (cap.size, cap.width) != (size, width)):
            cap = CAPTURES[dev] = Capture(dev, width, fps, size)
        return cap


def jpeg_frames(proc):
    """Split ffmpeg's MJPEG stdout into whole JPEGs (SOI ffd8 .. EOI ffd9)."""
    buf = b""
    while True:
        chunk = proc.stdout.read1(16384)   # read(): blocks until 16 KB - a frame's worth of lag
        if not chunk:
            if buf.startswith(b"\xff\xd8"):
                yield buf
            return
        buf += chunk
        while True:
            end = buf.find(b"\xff\xd9", 2)
            if end < 0:
                break
            yield buf[:end + 2]
            buf = buf[end + 2:]
            start = buf.find(b"\xff\xd8")
            buf = buf[start:] if start > 0 else buf


def discover():
    """What the host can see. Ports and drives carry the board's UID (USB serial number /
    boot_out.txt) so the panel can say WHICH board sits on COM7, not just that one does."""
    ports = [{"device": p.device, "description": p.description, "hwid": p.hwid,
              "serial_number": (p.serial_number or "").upper() or None,
              "vid": p.vid, "pid": p.pid} for p in comports()]
    drives = []
    for root in host_volumes():
        ident = drive_identity(root)
        drives.append(dict({"path": root, "circuitpy": ident is not None}, **(ident or {})))
    vid = video_probe()
    return {"serial": ports, "drives": drives, "openocd_cfgs": sorted(OCD_CFGS),
            "openocd": openocd_builds(), "esp_jtag": esp_jtag_serials(),
            "video": vid["devices"], "ffmpeg": vid["ffmpeg"],
            "video_error": vid.get("error"), "video_raw": vid.get("raw")}


# ---------------------------------------------------------------- server ----
# A board's endpoints: (method, path under /boards/<id>) -> the Handler method, and those whose
# token may come in the URL: an <img> and a download link cannot send a header.
API = {
    ("GET", "/api/info"): "api_info",
    ("GET", "/api/console"): "api_console", ("POST", "/api/console"): "api_type",
    ("POST", "/api/exec"): "api_exec",
    ("POST", "/api/interrupt"): "api_interrupt", ("POST", "/api/reload"): "api_reload",
    ("GET", "/api/files"): "api_files", ("GET", "/api/file"): "api_read",
    ("PUT", "/api/file"): "api_write", ("DELETE", "/api/file"): "api_delete",
    ("POST", "/api/dir"): "api_mkdir",
    ("GET", "/api/display"): "api_display", ("GET", "/api/video"): "api_video",
    ("POST", "/api/reset"): "api_reset",
    ("GET", "/api/note"): "api_note", ("POST", "/api/note"): "api_note",
    ("DELETE", "/api/note"): "api_note",
    ("GET", "/api/bootloader"): "api_bootloader",
    ("POST", "/api/bootloader/enter"): "api_bootloader_enter", ("POST", "/api/uf2"): "api_uf2",
    ("GET", "/api/ocd"): "api_ocd", ("POST", "/api/ocd/start"): "api_ocd_start",
    ("POST", "/api/ocd/stop"): "api_ocd_stop", ("POST", "/api/ocd/cmd"): "api_ocd_cmd",
    ("POST", "/api/ocd/flash"): "api_ocd_flash",
}
URL_TOKEN = ("/api/display", "/api/video", "/api/file")
BODY_REQUIRED = ("/boards", "/api/console", "/api/exec", "/api/file", "/api/uf2", "/api/ocd/cmd",
                 "/api/ocd/flash")
# The rest of the lab's API: what only a virtual board can answer.
LAB_ONLY = ("state", "panel", "trace", "heap", "claimed", "faults", "after-run", "audio", "ble", "i2c",
            "quit")
# The API before version 12 and what does its work now (%s: the board's address).
GONE = {
    "/list": "GET %s/api/files?path=", "/file": "GET, PUT or DELETE %s/api/file?path=",
    "/mkdir": "POST %s/api/dir?path=", "/dir": "DELETE %s/api/file?path=&recursive=1",
    "/free": "GET %s/api/info", "/info": "GET %s/api/info",
    "/serial/read": "GET %s/api/console?since=", "/serial/tail": "GET %s/api/console?since=",
    "/serial/write": "POST %s/api/console", "/serial/reboot": "POST %s/api/reload",
    "/repl": "POST %s/api/exec", "/snippet": "GET /snippets, then POST %s/api/exec",
    "/run": "PUT %s/api/file?path=code.py&reload=1, then GET %s/api/console",
    "/reset": "POST %s/api/reload, or %s/api/reset", "/video": "GET %s/api/video",
    "/snapshot": "GET %s/api/display", "/note": "%s/api/note",
    "/bootloader/status": "GET %s/api/bootloader",
    "/bootloader/enter": "POST %s/api/bootloader/enter", "/uf2": "POST %s/api/uf2",
    "/ocd/status": "GET %s/api/ocd", "/ocd/start": "POST %s/api/ocd/start",
    "/ocd/stop": "POST %s/api/ocd/stop", "/ocd/cmd": "POST %s/api/ocd/cmd",
    "/ocd/flash": "POST %s/api/ocd/flash",
}
ALLOWED_HOSTS = set()                         # lower-case names this agent answers to (host_allowed)
ALLOWED_ORIGINS = set()                       # lower-case foreign origins allowed to call the API


def host_name(host):
    """`Host: name:port` / `[v6]:port` -> the name."""
    host = (host or "").strip()
    if host.startswith("["):
        return host[1:host.find("]")]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def host_allowed(host):
    """A web page cannot pick the Host it sends unless its own name resolves to this machine
    (DNS rebinding), so only names that are ours are answered: IP literals, localhost, this
    machine's hostname / .local name and --allow-host extras. No Host at all is an HTTP/1.0
    client, not a browser."""
    name = host_name(host).lower().rstrip(".")
    if not name or name in ALLOWED_HOSTS:
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


def local_names():
    names = {"localhost"}
    try:
        h = socket.gethostname().lower()
        names.update((h, h + ".local", h.split(".")[0], h.split(".")[0] + ".local"))
        names.add(socket.getfqdn().lower())
    except Exception:
        pass
    return names


def is_loopback(bind):
    try:
        return bind in ("localhost", "") or ipaddress.ip_address(bind).is_loopback
    except ValueError:
        return False


SERVER = None


def stop_server():
    """Let the reply go out, stop accepting, clean up; and if serve_forever does not return
    in time (a streaming /video holding on), leave the hard way."""
    time.sleep(0.2)
    if SERVER is not None:
        SERVER.shutdown()
    time.sleep(3)
    shutdown_all()
    os._exit(0)


class Server(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # The browser aborts long-polls (tab switch), closes the snapshot tab mid-write, stops the
        # video stream: the handler's write then fails with a ConnectionError - BrokenPipe /
        # ConnectionReset, or ConnectionAborted (WinError 10053) on Windows. Not worth the
        # traceback socketserver prints by default; everything else still gets one.
        if isinstance(sys.exc_info()[1], ConnectionError):
            return
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    cors_origin = None                            # set by _gate() when a foreign origin is allowed

    replied = False                               # a reply has started: an error can only be logged

    def _dispatch(self, method):
        """Every verb goes through here: the gate, then the handler, and whatever it raises
        becomes a status - 400 for a caller's mistake, 404 for a missing file, 503 when the
        board's drive or console is not there, 500 for the rest. Handlers used to wrap
        each branch in its own try/except, and the ones they forgot (PUT to an unplugged
        board, a bad ?ms=) ended as a traceback with no reply at all."""
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if self._gate(u, q):
                self._route(method, u.path, q)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, socket.timeout):
            return                                # the client left; nothing to tell it
        except Exception as e:
            if self.replied:                      # mid-stream (video): only the log can know
                print("[%s] %s: %r" % (self.path.split("?")[0], type(e).__name__, e))
                return
            if isinstance(e, Refused):
                code, msg = e.status, str(e)
            elif isinstance(e, BadRequest):
                code, msg = 400, str(e)
            elif isinstance(e, DriveMissing):
                code, msg = 503, str(e)
            elif isinstance(e, (ConsoleError, OcdError)):
                code, msg = 503, str(e)
            elif isinstance(e, FileNotFoundError):
                code, msg = 404, str(e) or "not found"
            elif isinstance(e, PermissionError):
                code, msg = 403, "permission denied: %s" % (e.filename or e)
            elif isinstance(e, (FileExistsError, IsADirectoryError, NotADirectoryError)):
                code, msg = 409, str(e)
            elif isinstance(e, (ValueError, UnicodeDecodeError, json.JSONDecodeError)):
                code, msg = 400, str(e) or type(e).__name__
            else:
                code, msg = 500, "%s: %s" % (type(e).__name__, e)
            self._json(code, {"error": msg})

    def _start(self, code, ctype, length=None, cache=None):
        """Status + headers for every reply, so the CORS headers never get forgotten."""
        self.replied = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        if cache:
            self.send_header("Cache-Control", cache)
        if self.cors_origin:
            self.send_header("Access-Control-Allow-Origin", self.cors_origin)
            self.send_header("Vary", "Origin")
        self.end_headers()

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self._start(code, "application/json", len(body))
        self.wfile.write(body)

    def _bytes(self, data, ctype, cache=None):
        self._start(200, ctype, len(data), cache)
        self.wfile.write(data)

    def _result(self, res, failed=503):
        """A board operation's result dict: 200, or `failed` when it reports an error - so a
        caller that only looks at the status still learns that nothing happened."""
        return self._json(failed if res.get("error") else 200, res)

    def _text(self, code, s):
        body = s.encode("utf-8", "replace")
        self._start(code, "text/plain; charset=utf-8", len(body))
        self.wfile.write(body)

    def _client_gone(self):
        """True once the browser has dropped this connection. Long-polls ask it while they wait,
        so a request the panel aborted (every tab switch does that) ends within a quarter second
        instead of holding a thread - and the console text - until its 15 s window runs out.
        The request line is fully read by now, so anything readable is EOF or a reset."""
        try:
            if not select.select([self.connection], [], [], 0)[0]:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def log_message(self, *a):
        pass

    def _body(self, need=False):
        """The request body, or None after an error reply has been sent. Only a body whose
        length is declared is accepted: a chunked one would be read as empty and, for a PUT
        of a file, written as an empty file and reported as verified."""
        if self.headers.get("Transfer-Encoding"):
            self._json(411, {"error": "chunked request bodies are not supported - "
                                      "send a Content-Length"})
            return None
        length = self.headers.get("Content-Length")
        if length is None:
            if need:
                self._json(411, {"error": "Content-Length required"})
                return None
            return b""
        try:
            n = int(length)
            if n < 0:
                raise ValueError
        except ValueError:
            self._json(400, {"error": "bad Content-Length"})
            return None
        if n > ARGS.max_body * 1024 * 1024:
            self._json(413, {"error": "body larger than --max-body (%d MB)" % ARGS.max_body})
            return None
        data = self.rfile.read(n)
        if len(data) != n:
            self._json(400, {"error": "body shorter than Content-Length"})
            return None
        return data

    def _gate(self, u, q):
        """Every request passes here first: is the Host one of ours (DNS rebinding), is the
        Origin ours or allowed (a web page in the developer's browser must not be able to
        write code.py or flash), and does it carry the token when one is set. The panel
        page and /version are served without the token so a browser can ask for it."""
        host = (self.headers.get("Host") or "").strip()
        if not host_allowed(host):
            self._json(403, {"error": "Host %r is not this agent - reach it by IP, localhost "
                                      "or its hostname, or start with --allow-host %s"
                                      % (host, host_name(host))})
            return False
        origin = self.headers.get("Origin")
        if origin is not None:
            o = origin.rstrip("/").lower()
            if o in ALLOWED_ORIGINS:
                self.cors_origin = origin
            elif o != "http://" + host.lower():
                self._json(403, {"error": "cross-origin request from %s refused; start with "
                                          "--allow-origin %s to permit it" % (origin, origin)})
                return False
        if not TOKEN or u.path in ("/", "/ui.html", "/version"):
            return True
        scheme, _, given = (self.headers.get("Authorization") or "").partition(" ")
        if scheme.lower() != "bearer":
            given = ""
        if not given and self.command == "GET" and u.path.endswith(URL_TOKEN):
            given = (q.get("token") or [""])[0]
        if hmac.compare_digest(given.strip().encode("utf-8"), TOKEN.encode("utf-8")):
            return True
        self._json(401, {"error": "X-Token is gone in v12: send Authorization: Bearer TOKEN"
                         if self.headers.get("X-Token") else "token required"})
        return False

    def do_OPTIONS(self):
        """CORS preflight for an --allow-origin page (Authorization / PUT trigger one)."""
        origin = (self.headers.get("Origin") or "").rstrip("/").lower()
        if origin not in ALLOWED_ORIGINS:
            return self._json(403, {"error": "origin not allowed"})
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin"))
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Vary", "Origin")
        self.end_headers()

    def do_GET(self):
        self._dispatch("GET")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_POST(self):
        self._dispatch("POST")

    def _route(self, method, path, q):
        m = re.match(r"/boards/([^/]+)(/api/.*)$", path)
        if not m and not path.startswith("/api/"):
            return self._agent(method, path, q)
        with BOARDS_LOCK:
            known = sorted(BOARDS)
            if m:
                b, path = BOARDS.get(unquote(m.group(1))), m.group(2)
            else:                                    # the only one; never a guess between several
                b = BOARDS[known[0]] if len(known) == 1 else None
        if b is None:
            raise Refused(404, "no such board; the address is /boards/ID/api/... (configured: %s)"
                          % (", ".join(known) or "none"))
        name = API.get((method, path))
        if name is None:
            part = path.split("/")[2]
            if part in LAB_ONLY:
                raise Refused(404, "%s: only CP Desktop Lab has this, not a real board" % path)
            raise Refused(404, "no such endpoint")
        body = b""
        if method in ("PUT", "POST"):
            body = self._body(need=path in BODY_REQUIRED)
            if body is None:
                return
        getattr(self, name)(b, q, body)

    # ---- the agent ----
    def _agent(self, method, path, q):
        if method == "GET":
            if path in ("/", "/ui.html"):
                try:
                    with open(os.path.join(HERE, "ui.html"), "rb") as f:
                        page = f.read()
                except Exception as e:
                    return self._text(500, "ui.html not found next to devagent.py (%r)" % e)
                return self._bytes(page, "text/html; charset=utf-8")
            if path == "/version":
                return self._json(200, {"agent": AGENT_VERSION, "auth": bool(TOKEN)})
            if path == "/health":
                return self._json(200, {
                    "agent": AGENT_VERSION, "uptime_s": int(time.time() - STARTED),
                    "pyserial": serial is not None, "cpfs": cpfs is not None,
                    "auth": bool(TOKEN), "boards": [b.status() for b in boards_ordered()],
                })
            if path == "/discover":
                return self._json(200, discover())
            if path == "/snippets":
                return self._json(200, list(snippets().values()))
            if path == "/boards":
                return self._json(200, [b.status() for b in boards_ordered()])
        if method == "DELETE" and path == "/boards":
            bid = (q.get("id") or [None])[0]
            return self._json(200, {"removed": bool(bid and drop_board(bid))})
        if method == "POST" and path in ("/boards", "/shutdown"):
            body = self._body(need=path in BODY_REQUIRED)
            if body is None:
                return
            if path == "/shutdown":
                threading.Thread(target=stop_server, daemon=True).start()
                return self._json(200, {"shutdown": True})
            spec = json.loads(body.decode("utf-8") or "{}")
            if not isinstance(spec, dict):
                raise BadRequest("the body must be a JSON object")
            return self._json(200, add_board(spec).status())
        if path in GONE:
            base = "/boards/" + quote((q.get("board") or ["ID"])[0])
            raise Refused(404, "%s is gone in v12: %s" % (path, GONE[path].replace("%s", base)))
        raise Refused(404, "unknown path")

    # ---- a board: what CP Desktop Lab answers too ----
    def api_info(self, b, q, body):
        self._json(200, b.info())

    def api_console(self, b, q, body):
        since = qclamp(q, "since", 0, 0)
        if (q.get("boot") or [BOOT])[0] != BOOT:
            since = 0                                # an offset of another run of the agent
        wait = (q.get("wait") or [""])[0]
        self._json(200, b.stream.read(
            since, wait.encode("utf-8") or None, qclamp(q, "timeout_ms", 0, 0, MS_MAX),
            qclamp(q, "max", CONSOLE_KEEP, 1, CONSOLE_KEEP), self._client_gone))

    def api_type(self, b, q, body):
        b.need_console()
        b.send_or_raise(body)
        self._json(200, {"written": len(body)})

    def api_exec(self, b, q, body):
        spec = json.loads(body.decode("utf-8") or "{}")
        if not isinstance(spec, dict) or not isinstance(spec.get("code"), str):
            raise BadRequest('the body needs "code", a string')
        ms = spec.get("timeout_ms", 10000)
        if isinstance(ms, bool) or not isinstance(ms, (int, float)):
            raise BadRequest("timeout_ms must be a number")
        self._json(200, b.exec(spec["code"], min(RUN_MS_MAX, max(1, ms)), bool(spec.get("interrupt"))))

    def api_interrupt(self, b, q, body):
        b.need_console()
        b.send_or_raise(b"\x03")
        self._json(200, {})

    def api_reload(self, b, q, body):
        b.reload()
        self._json(200, {})

    def _files(self, b, q, call):
        """A file operation. On a board with no drive it goes through the REPL, so a running
        program is asked about first, as for exec."""
        if b.fs_mode() != "repl":
            return call()
        b.need_console()
        with b.repl_lock:
            b.to_repl(qflag(q, "interrupt"))
            return call()

    def api_files(self, b, q, body):
        path, recursive = (q.get("path") or [""])[0], qflag(q, "recursive")
        self._json(200, self._files(b, q, lambda: b.list(path, recursive)))

    def api_read(self, b, q, body):
        self._bytes(self._files(b, q, lambda: b.read(qpath(q))), "application/octet-stream")

    def api_write(self, b, q, body):
        name = qpath(q)
        if not qflag(q, "force"):
            why = autorun_guard(name, body)
            if why:
                raise Refused(409, why)
        if qflag(q, "reload"):
            return self._json(200, b.write_and_run(name, body))
        at = b.stream.end
        self._json(200, dict(self._files(b, q, lambda: b.write(name, body)), next=at))

    def api_delete(self, b, q, body):
        self._files(b, q, lambda: b.delete(qpath(q), qflag(q, "recursive")))
        self._json(200, {})

    def api_mkdir(self, b, q, body):
        self._files(b, q, lambda: b.mkdir(qpath(q)))
        self._json(200, {})

    def _capture(self, b, q):
        """The board's capture, opened (the caller releases it)."""
        dev = (q.get("device") or [b.video])[0]
        if not dev:
            raise Refused(404, "no capture device set for board %r" % b.id)
        if not have_ffmpeg():
            raise Refused(503, "ffmpeg not found on the agent host (install it, or pass --ffmpeg <path>)")
        size = qstr(q, "size", b.video_size or "")
        if size and not re.fullmatch(r"\d+x\d+", size):
            raise BadRequest("?size must look like 640x480")
        cap = capture_for(dev, qint(q, "w", 0, 0, 7680), qint(q, "fps", 12, 1, 60), size or None)
        cap.acquire()
        return cap

    def api_display(self, b, q, body):
        if (q.get("name") or ["DISPLAY"])[0] != "DISPLAY":
            raise Refused(404, "no such display")
        cap = self._capture(b, q)
        try:
            jpg, _ = cap.wait_frame(-1, 12)          # -1: the frame already in hand will do
        finally:
            cap.release()
        if not jpg:
            raise Refused(502, "no frame from %r: %s%s" % (
                cap.dev, cap.err or "timed out",
                " (capture size %s - clear it if the card cannot do that mode)" % cap.size
                if cap.size else ""))
        self._bytes(jpeg_to_png(jpg), "image/png", cache="no-store")

    # ---- a board: what only a real one has ----
    def api_video(self, b, q, body):
        """MJPEG: the browser shows this straight in an <img>, no player needed."""
        cap = self._capture(b, q)
        try:
            self._start(200, "multipart/x-mixed-replace; boundary=frame", cache="no-store")
            seq = -1
            while True:
                jpg, seq = cap.wait_frame(seq, 15)
                if jpg is None:
                    return
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\n"
                                 b"Content-Length: %d\r\n\r\n" % len(jpg))
                self.wfile.write(jpg)
                self.wfile.write(b"\r\n")
        except ConnectionError:
            return                        # the tab closed (WinError 10053 on Windows) - just stop
        finally:
            cap.release()

    def api_reset(self, b, q, body):
        self._json(200, b.reset())

    def api_note(self, b, q, body):
        if self.command == "GET":
            return self._json(200, note_of(b.id))
        self._json(200, set_note(b.id, body.decode("utf-8", "replace")))

    def api_bootloader(self, b, q, body):
        vol = uf2_volume()
        self._json(200, {"volume": vol, "in_bootloader": vol is not None,
                         "info": uf2_info(vol) if vol else []})

    def api_bootloader_enter(self, b, q, body):
        self._result(b.bootloader_enter(bl_method(q), qint(q, "timeout_ms", 20000, 0, RUN_MS_MAX) / 1000))

    def api_uf2(self, b, q, body):
        if body[:4] != b"UF2\n":
            raise BadRequest("body is not a UF2 image (bad magic)")
        enter_s = qint(q, "enter_timeout_ms", 20000, 0, RUN_MS_MAX) / 1000
        back_s = qint(q, "wait_timeout_ms", 25000, 0, RUN_MS_MAX) / 1000
        vol = uf2_volume()
        if vol is None and qflag(q, "enter", True):
            res = b.bootloader_enter(bl_method(q), enter_s)
            vol = res.get("volume")
            if vol is None:
                return self._json(503, {"error": "could not enter the bootloader: %s"
                                        % res.get("error"), "detail": res})
        if vol is None:
            raise Refused(503, unmounted_label("RPI-RP2", "RP2350")
                          or "no UF2 volume; enter the bootloader first")
        res = uf2_write(body, vol)
        b.stream.forget()
        if res.get("ok") and qflag(q, "wait", True):
            res["drive_back"] = wait_for(b.drive, back_s)
        self._json(200, res)

    def api_ocd(self, b, q, body):
        self._json(200, {"running": b.ocd_running(), "ports": b.ocd_ports(), "cfg": b.ocd})

    def api_ocd_start(self, b, q, body):
        self._result(b.ocd_start(qstr(q, "cfg", "") or None))

    def api_ocd_stop(self, b, q, body):
        self._json(200, b.ocd_stop())

    def api_ocd_cmd(self, b, q, body):
        if not b.ocd_running():
            return self._json(503, {"error": "openocd is not running for this board",
                                    "log": b.ocd_log() or None})
        self._json(200, {"output": b.ocd_tcl(body.decode("utf-8", "replace"))})

    def api_ocd_flash(self, b, q, body):
        if not body:
            raise BadRequest("body must be the firmware image")
        res = b.ocd_flash(body, qflag(q, "verify", True), qflag(q, "reset", True), qaddr(q, "offset", 0))
        b.stream.forget()
        self._result(res, failed=502)


def parse_add(spec):
    """'ID key=value key=value' (whitespace- or comma-separated) -> a board spec dict."""
    words = [w for w in re.split(r"[\s,]+", spec.strip()) if w]
    if not words:
        raise ValueError("empty")
    if "=" not in words[0]:
        words[0] = "id=" + words[0]
    keys = ("id", "label", "path", "port", "baud", "ocd", "ocd_serial", "fs", "index",
            "video", "video_size")
    d = {}
    for w in words:
        key, eq, val = w.partition("=")
        if not eq or key not in keys:
            raise ValueError("expected key=value with a key from %s, got %r" % (keys, w))
        d[key] = val
    if not re.fullmatch(r"[\w.-]{1,40}", d.get("id", "")):
        raise ValueError("%r is not a board id (letters, digits, . _ -); the form is "
                         "'ID path=... port=...'" % d.get("id", ""))
    return d


def bl_method(q):
    m = qstr(q, "method", "repl")
    if m not in ("repl", "touch", "auto"):
        raise BadRequest("?method must be repl, touch or auto")
    return m


def probe_existing(port):
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:%d/version" % port, timeout=2) as r:
            v = json.loads(r.read().decode())
        return "another devagent (v%s)" % v.get("agent")
    except Exception:
        pass
    s = socket.socket()
    try:
        s.settimeout(1.0)
        s.connect(("127.0.0.1", port))
        return "something that is not a devagent"
    except Exception:
        return None
    finally:
        s.close()


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        self.exit(64, "%s: error: %s\n" % (self.prog, message))


def main():
    global ARGS
    try:
        sys.stdout.reconfigure(line_buffering=True)   # so a redirected log is live, not buffered
    except Exception:
        pass
    if sys.version_info < (3, 7):
        print("devagent needs Python 3.7 or newer (this is %s)" % sys.version.split()[0])
        return 1
    ap = Parser()
    ap.add_argument("--version", action="version", version="devagent %d, control API version %d"
                    % (AGENT_VERSION, API_VERSION))
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--bind", default="127.0.0.1",
                    help="address to listen on (default: this machine only; 0.0.0.0 = the "
                         "network, which needs --token)")
    ap.add_argument("--token", default=os.environ.get("DEVAGENT_TOKEN"),
                    help="require this token on every data request (also $DEVAGENT_TOKEN; "
                         "remembered in devagent.json, --token '' forgets it)")
    ap.add_argument("--open", action="store_true",
                    help="serve the network WITHOUT a token - only on a network you trust")
    ap.add_argument("--allow-origin", action="append", default=[], metavar="URL",
                    help="a web origin (https://site.example) allowed to call the API from "
                         "the browser, besides the panel itself; repeatable")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="an extra hostname this agent answers to (a DNS alias); repeatable")
    ap.add_argument("--any-path", action="store_true",
                    help="let a board's drive be a plain directory (no boot_out.txt), for "
                         "testing without hardware")
    ap.add_argument("--max-body", type=int, default=64, metavar="MB",
                    help="largest request body accepted (files, firmware); default 64")
    ap.add_argument("--ocd-bind", default="127.0.0.1", metavar="ADDR",
                    help="address OpenOCD's gdb/telnet/tcl ports listen on (default: local)")
    ap.add_argument("--openocd", default="openocd",
                    help="OpenOCD for the rp2040/rp2350 configs (the Raspberry Pi build)")
    ap.add_argument("--openocd-esp", default=None, metavar="PATH",
                    help="OpenOCD for the esp* configs; by default the one the ESP-IDF "
                         "installed under IDF_TOOLS_PATH (~/.espressif)")
    ap.add_argument("--ffmpeg", default="ffmpeg",
                    help="ffmpeg used for HDMI-capture video (a board's 'video' device)")
    ap.add_argument("--add", action="append", default=[], metavar="SPEC",
                    help="add or edit a board from the command line: 'ID key=value ...' with "
                         "the keys of the panel form (path, port, baud, ocd, ocd_serial, fs, "
                         "index, video, video_size, label), e.g. 'jam path=O:\\ port=COM4 "
                         "ocd=rp2350'; repeatable")
    ap.add_argument("--replace", action="store_true",
                    help="if another devagent holds the port, ask it to exit and take over")
    ARGS = ap.parse_args()
    ALLOWED_HOSTS.update(local_names())
    ALLOWED_HOSTS.update(h.lower() for h in ARGS.allow_host)
    ALLOWED_ORIGINS.update(o.rstrip("/").lower() for o in ARGS.allow_origin)

    who = probe_existing(ARGS.port)
    if who:
        if ARGS.replace and who.startswith("another devagent"):
            print("port %d held by %s - asking it to shut down" % (ARGS.port, who))
            try:
                import urllib.request
                urllib.request.urlopen(urllib.request.Request(
                    "http://127.0.0.1:%d/shutdown" % ARGS.port, data=b"", method="POST",
                    headers={"Authorization": "Bearer " + (ARGS.token or ""),
                             "X-Token": ARGS.token or ""}), timeout=3)     # (before v12)
            except Exception:
                pass
            time.sleep(1.0)
            if probe_existing(ARGS.port):
                print("ERROR: it is still there; stop it by hand")
                return 1
        else:
            print("ERROR: port %d is already in use by %s." % (ARGS.port, who))
            print("       Use a different --port, or --replace to take it over.")
            return 1

    ARGS.openocd = os.path.expanduser(ARGS.openocd)
    if ARGS.openocd_esp:
        ARGS.openocd_esp = os.path.expanduser(ARGS.openocd_esp)
    ARGS.ffmpeg = os.path.expanduser(ARGS.ffmpeg)
    load_config()
    if not is_loopback(ARGS.bind) and not TOKEN and not ARGS.open:
        print("ERROR: --bind %s serves the network, and there is no token: anyone who can reach "
              "this machine could write files and flash firmware." % ARGS.bind)
        print("       Add --token SECRET (or DEVAGENT_TOKEN), or --open on a network you trust.")
        return 1
    for spec in ARGS.add:
        try:
            add_board(parse_add(spec))
        except ValueError as e:
            print("ERROR: --add %r: %s" % (spec, e))
            return 1

    print("devagent v%d on %s:%d  (%d board%s configured)"
          % (AGENT_VERSION, ARGS.bind, ARGS.port, len(BOARDS), "" if len(BOARDS) == 1 else "s"))
    if is_loopback(ARGS.bind):
        print("  reachable from THIS machine only - --bind 0.0.0.0 serves the network "
              "(with --token, or --open)")
    for b in boards_ordered():
        print("  %-10s drive=%-12s serial=%-8s ocd=%-7s ports=%s"
              % (b.id, b.drive() or "-", b.port or "-", b.ocd or "-", b.ocd_ports()["tcl"]))
    if not BOARDS:
        print("  none yet - open http://localhost:%d/ and add one" % ARGS.port)
    if serial is None:
        print("  (pyserial missing - consoles disabled; pip install pyserial)")
    if cpfs is None:
        print("  (cpfs.py missing - REPL file access unavailable for boards without a drive)")
    if TOKEN:
        print("  auth: token required (%s)" % TOKEN_FROM)
    elif is_loopback(ARGS.bind):
        print("  auth: none - reachable from this machine only")
    else:
        print("  auth: OPEN (--open) - anyone on this network can write files and flash firmware")
    global SERVER
    try:
        SERVER = Server((ARGS.bind, ARGS.port), Handler)
    except OSError as e:
        if e.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", 10048)):
            print("ERROR: %s:%d is already in use." % (ARGS.bind, ARGS.port))
            return 1
        raise
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    atexit.register(shutdown_all)
    try:
        SERVER.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        shutdown_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())

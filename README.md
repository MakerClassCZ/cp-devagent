# devagent — your CircuitPython boards over HTTP

<img width="2560" height="1313" alt="image" src="https://github.com/user-attachments/assets/a64ec220-4f6c-49e4-babf-fa136a46c2ad" />


One Python file on the machine the boards are plugged into. It serves each board's **drive**,
**serial console**, **debug probe** and — through a capture card — its **screen** over plain
HTTP, so `curl` works, any language can drive it, and a script, a CI job or an AI agent can put
a file on the board, run it, read what it printed and *look at what it drew*. A web panel
(`ui.html`, no CDNs), a Python client/CLI, an MCP server and an agent skill come with it.

A board's API is the control API of [CP Desktop Lab](https://github.com/MakerClassCZ/cp-desktop-lab),
which runs CircuitPython on a computer: a script, a test or an AI agent written for the lab's
virtual board drives a real one behind devagent, and the other way round.

| Question | Tool |
|---|---|
| does it work on a real board: files, REPL, screen, flashing, a debug probe, over the network | devagent |
| does a program work, without a board | [CP Desktop Lab](https://github.com/MakerClassCZ/cp-desktop-lab) |
| where the flash and RAM of a CircuitPython build go, which line a crash address is | [circsnug](https://github.com/MakerClassCZ/circsnug) |

    host with the boards                       anywhere on the network
    ┌────────────────────────────────┐         ┌─────────────────────────────┐
    │ devagent.py  :8100             │◀──HTTP──▶│ browser  → the panel        │
    │   pico   drive + serial        │         │ devagent_client.py / curl   │
    │   jam    drive + serial + SWD  │         │ your script, your agent     │
    │          + HDMI capture        │         └─────────────────────────────┘
    └────────────────────────────────┘

**One agent, every board on the host.** Each board is a tab in the panel and an address,
`/boards/<id>`, on the API. Boards are kept in `devagent.json` next to the script, so a restart brings them
back — and a board that comes back on another COM port or drive letter is found again by its
USB serial number, without an edit.

## Quick start

    pip install pyserial
    python devagent.py                       # panel on http://127.0.0.1:8100/  — add boards there

Or define the board on the command line (it is saved too):

    python devagent.py --add 'pico path=/media/you/CIRCUITPY port=/dev/ttyACM0'     # Linux
    python devagent.py --add 'pico path=/Volumes/CIRCUITPY port=/dev/cu.usbmodem1101' # macOS
    python devagent.py --add "pico path=E:\ port=COM4"                               # Windows

To reach it from other machines, bind the network and set a token (the agent refuses to serve
a network without one — `--open` is the deliberate exception for a network you trust):

    python devagent.py --bind 0.0.0.0 --token SECRET        # or DEVAGENT_TOKEN=SECRET

Then, from anywhere:

    python devagent_client.py --host 192.168.1.50 --token SECRET list
    python devagent_client.py --host 192.168.1.50 --token SECRET run game.py --timeout 10
    curl -H 'Authorization: Bearer SECRET' http://192.168.1.50:8100/boards/jam/api/display -o screen.png

No hardware at hand? `python tests/fakeboard.py` prints a port and a drive to `--add`: a pty
that answers like the REPL and a directory that looks like CIRCUITPY. `python tests/labboard.py`
does the same with CP Desktop Lab, whose REPL is CircuitPython's own.

### Requirements

* Python 3.7+ and `pyserial` (the console half; without it the file half still works).
* Linux: your user in the `dialout` group and ModemManager told to leave the board alone —
  `udev/99-circuitpython.rules` does both, install steps are in the file.
* Optional: `ffmpeg` for the screen (`--ffmpeg PATH` if it is not on `PATH`), `openocd` for a
  debug probe (`--openocd PATH` for the RP2 configs, `--openocd-esp PATH` for the ESP ones —
  see [Debug probes](#debug-probes)), and `cpfs.py` from
  [MakerClassCZ/circuitpython-filesystem](https://github.com/MakerClassCZ/circuitpython-filesystem)
  next to `devagent.py` for boards that have no USB drive at all.

Windows, Linux and macOS are supported; the capture path is tested on Windows and Linux, reports
from macOS are welcome.

## The panel

Open `http://HOST:PORT/`. With a token set the page asks for it once and keeps it in that
browser.

* **Console** — a real terminal, not a text box. The agent holds the serial port exclusively,
  so this is how you reach the board while it runs. Keys go straight through (REPL history,
  Tab completion and line editing behave; Ctrl-C interrupts, Ctrl-D reboots, Ctrl-] and the
  other control codes exist); a multi-line paste is wrapped in the REPL's paste mode so
  indentation survives. It understands the escape subset CircuitPython emits — colours, `\r`
  overwrite, erase-to-end-of-line, the OSC title. The board you are looking at is long-polled,
  so an echo arrives in ~25 ms and an idle console makes no requests; the other tabs get an
  occasional non-blocking read, so their output is there when you switch back. Reading takes
  nothing away: two panels and a script all see the whole console. If the agent
  goes away the console says so once and picks up where it left off when it is back.
* **Board** — its identity, read without touching the running program; *Ask the board* adds free
  RAM, temperature, pins and display from the REPL. One-click **scripts** (I²C
  scan, pins, frozen modules, memory, storage — drop your own `.py` in `snippets/` and it
  appears next to them), soft/hard reset (hard goes over SWD when a probe is running), enter the
  bootloader through the REPL and drop a `.uf2` on it, start/stop OpenOCD, run a probe command,
  flash an `.elf`.
* **Screen** — the board's HDMI output through a capture card, live in the page (MJPEG into an
  `<img>`); click it for a full-size still. The card is opened only while someone watches.
* **Files** — browse, upload, download, delete, mkdir; a write mismatch and the bootloader-loop
  guard are dialogs, not silent failures.
* **＋ board / Edit / Forget** — the form is filled from what the host can see (ports, drives,
  OpenOCD configs, capture devices), each labelled with the board that sits on it; a port or
  drive the host cannot see right now can be typed in.

## The client

`devagent_client.py` is the CLI, an interactive shell, a live console and an importable module.
It needs `cpapi.py` beside it, the lab's client.

    devagent_client.py --host H [--port 8100] [--board ID] [--token T] COMMAND ...

The same commands as the lab's `cpapi.py` has (there with the program's or the board's URL first):

    info · list [FOLDER] [--recursive] · get FILE [LOCAL] · rm PATH [--recursive] · mkdir FOLDER
    put LOCAL [REMOTE] [--reload]            a file or a folder; REMOTE is its name there, or FOLDER/
    run CODE [--timeout 30] [--wait TEXT]    a file as code.py (--as NAME) or a folder, started once; its console
        [--png FILE] [--runs N]              until it ends; --png saves the display after
    exec CODE [--interrupt] [--timeout 10]   run in the REPL, nothing written; --interrupt stops a running program
    read [--timeout 1.5] [--wait TEXT]       the console from now on; --since N from a run's start (`reload` prints N)
    write TEXT · interrupt · reload · display [FILE.png]
    console                                  a raw terminal on the board's REPL; Ctrl-] leaves

What only a real board and the agent have:

    health · version · ports · boards · board [KEY=VALUE ...] · forget [ID] · free · reset [soft|hard]
    note · note "what I am doing" · note clear        (a courtesy note on the board, shown with its age)
    snippets · snippet ID · bootloader [enter [repl|touch|auto]] · uf2 FILE
    ocd start [CFG]|status|stop · ocd cmd "halt" · flash FILE.elf
    shell                                    the same commands at a prompt (Tab completion, history)
    skill install [DIR...]                   the agent skill, for Claude Code and Codex

`COMMAND --help` has the options. The older names still work: `repl` (`exec --interrupt`), `snapshot`
(`display`), `puttree` (`put`), `rmdir` (`rm`), `reboot` (`reload`), `tail`, `list --dir D`, and `--ms N` for
`--timeout` in milliseconds.

`--board` is optional while one board is configured. `DEVAGENT_TOKEN` stands in for `--token`.

| exit status | |
|---|---|
| 0 | done |
| 1 | the agent refused (`error: <what> (HTTP <status>)`), `exec`: the code raised, `read --wait`: the text did not come, or `run`: the program still ran when the time was up |
| 2 | `run`: the board is in safe mode |
| 3 | `run`: the program ended in an exception |
| 64 | wrong arguments |
| 69 | no agent answers there |

```python
from devagent_client import Agent
b = Agent("192.168.1.50", 8100, token="SECRET").board("jam")
b.write_file("game.py", open("game.py", "rb").read())
print(b.exec("import game; game.main()", interrupt=True, timeout=60))
open("screen.png", "wb").write(b.display())     # what the board is drawing right now
out, why = b.run_file("print('hello')")          # as code.py, until it ends
try:
    b.read_file("missing.py")
except cpapi.ApiError as e:
    print(e.status, e.message)                   # 404 no such file: missing.py
```

A board is the lab's `cpapi.Board` (`help(cpapi.Board)`), times in seconds, with `note`, `reset`,
`uf2`, `ocd`, `ocd_cmd`, `flash` and the bootloader added. Without this module,
`cpapi.Board.attach("http://192.168.1.50:8100/boards/jam/", "SECRET")` is enough, and
`cpapi.py run http://192.168.1.50:8100/boards/jam/ game.py` runs a script once (the token in
`CIRCUITPY_API_TOKEN`).

`console` is what `screen`/`tio` are on a local serial port, through the agent. It is a terminal,
not a recorder — to capture a run use `run`/`exec`, or `read --wait` from a script.

## For AI agents

`cp_mcp.py` is the lab's MCP server (stdio, nothing to install). Started with `--attach` it has one
board and the tools for it: `write_file`, `console`, `exec`, `display` and the rest.

```json
{"mcpServers": {"jam": {"command": "python3",
  "args": ["path/to/devagent/cp_mcp.py", "--attach", "http://192.168.1.50:8100/boards/jam/"],
  "env": {"CIRCUITPY_API_TOKEN": "SECRET"}}}}
```

Whoever starts the server names the board; the agent cannot go elsewhere. Flashing is not among the
tools: an agent with a shell has `devagent_client.py` for it, and `skill install` teaches it how.

## The HTTP API

Everything about a board is under its address, `/boards/<id>/api/...`; with one board configured
`/api/...` is enough. With a token set, every request except `/` and `/version` carries
`Authorization: Bearer T`; only a `GET` of `display`, `video` and `file` takes it as `?token=T`, for
an `<img>` and a download link. Replies are JSON unless noted, times are milliseconds.

These are the lab's ([its description](https://github.com/MakerClassCZ/cp-desktop-lab/blob/desktop/ports/desktop/docs/automation.md#controlling-the-program---api)
holds here too):

| | |
|---|---|
| `GET /api/info` | `version`, `machine`, `board`, `uid`, `drive`, `drive_free`, `drive_total`, `port`, `status` and `can`, the parts this board has. Nothing on the board is interrupted. `status` is what the terminal title says (`code.py`, `REPL`, `Done` ...), `starting` during a reload, null when not known: until the board writes its next title after the agent started, or after a program cleared it |
| `GET /api/console?since=N&wait=TEXT&timeout_ms=MS` | what the board printed from offset N, waiting for TEXT (`matched`) or for anything; read on from `next`. Nothing is consumed. `boot` names the agent's run the offsets count in: give it back as `&boot=`. `quiet` lists the stretches an `exec` typed |
| `POST /api/console` | raw bytes to the board |
| `POST /api/exec` | `{"code", "timeout_ms": 10000, "interrupt": false}` → `{ok, output, value, error}`, run in the REPL with its variables; 409 while a program runs, unless `interrupt` |
| `POST /api/interrupt` · `POST /api/reload` | Ctrl-C · `code.py` from the start |
| `GET /api/files?path=&recursive=1` | `[{path, dir, size}]`, the paths from the drive's root |
| `GET /api/file?path=` · `PUT` · `DELETE` | read (bytes) · write, verified: the reply has `matches_sent` and the `sha256` of what is on disk · delete (a folder that is not empty: `&recursive=1`) |
| `PUT /api/file?path=code.py&reload=1` | stop the program, write, start it once; `next` is where its output begins |
| `POST /api/dir?path=` | make a folder and those above it |
| `GET /api/display` | the board's capture device, one PNG (`device=test` is a colour-bar generator) |

What only a real board has:

| | |
|---|---|
| `POST /api/reset` | a real reset: over the probe when one is up, else from the REPL |
| `GET /api/video?w=&fps=` | the capture as live MJPEG |
| `GET /api/note` · `POST` · `DELETE` | a board's note: free text saying who is working on it, with its age (`note`, `note_age_s`). POST takes the text as the body and returns the note it replaced. A courtesy, not a lock; lost when the agent restarts |
| `GET /api/bootloader` · `POST /api/bootloader/enter?method=repl\|touch\|auto&timeout_ms=` | is a UF2 volume mounted · enter it (REPL, or the 1200-baud touch) |
| `POST /api/uf2?enter=&wait=&enter_timeout_ms=&wait_timeout_ms=` | body is a `.uf2`; copied to the bootloader volume |
| `GET /api/ocd` · `POST /api/ocd/start?cfg=` `/stop` `/cmd` · `POST /api/ocd/flash?verify=&reset=&offset=` | OpenOCD per board on its own ports; body of `/flash` is the image |

And the agent's own:

| | |
|---|---|
| `GET /health` `/version` | agent version, uptime, pyserial/cpfs present, every board's status |
| `GET /discover` | what the host can see: serial ports (with USB serial number), drives (with the `boot_out.txt` board name / UID), OpenOCD configs, capture devices |
| `GET /boards` · `POST /boards` · `DELETE /boards?id=` | list · add-or-edit (JSON body: `id` + only the fields to change; `null` clears one) · forget |
| `GET /snippets` | the canned REPL scripts, with their code for `exec` |
| `POST /shutdown` | clean exit (also what `--replace` asks a previous instance for) |

The addresses of version 11 and before are gone; each answers 404 with what replaced it.

**Status codes mean what they say.** `400` a bad parameter (the message names it), `401` no or
wrong token, `403` a Host or Origin that is not this agent, `404` no such board / file / path, or a
part of the lab's API a board does not have, `409` refused on purpose (a program is running, the
bootloader-loop guard, a non-empty directory), `503` the board is
not available for that (drive unplugged, port busy, no console, OpenOCD not running — the
message says which), `502` a flash or capture that ran and failed, with ffmpeg's/OpenOCD's own
words. A board operation that reports an error never comes back as `200`.

## Boards

`devagent.json` holds the list; the panel, `POST /boards`, `board key=value` in the client and
`--add 'ID key=value ...'` all edit the same entries. Fields: `label`, `path` (the drive),
`port`, `baud`, `fs` (`auto` / `msc` / `repl`), `ocd` (an OpenOCD config such as `rp2040` or
`esp32c6`, giving that board its own OpenOCD instance on its own ports) and `ocd_serial` (which
probe, when several answer to that config), `video` (a capture
device) and `video_size` (its native mode, `640x480` — ask for the mode the board outputs, or
the grabber stretches 4:3 into 16:9), `index` (tab order).

**A port or drive change needs no edit.** The UID CircuitPython prints in `boot_out.txt` is the
board's USB serial number too, so the agent learns it on first contact (from either) and, when the configured
port or drive vanishes or the OS hands its name to a different board, re-points the entry at
wherever that UID turned up (a grey `[devagent] serial COM3 -> COM7` line in the console says
so). A drive that carries *another* board's UID is not written to — the write answers 503
instead of landing on the wrong board. The header pill says why a port is silent: `missing`
(not on the host) or `busy` (another program — Mu, Thonny, a terminal — holds it).

**Boards without a drive** — `fs=repl` (or `auto`, which prefers a mounted drive) serves the
same file API over the REPL with `cpfs.py`. A running program is in the way there: file requests
answer 409 until it ends, or stop it with `&interrupt=1` (`--interrupt`). Free space is not known.

**Two ways to flash.** With a probe, `flash firmware.elf` programs over the probe — no bootloader, no
volume juggling, and it works on a board wedged in a hard fault. Without one, `bootloader enter`
drives the REPL into BOOTSEL (nothing is persisted) and `uf2 firmware.uf2` copies the image and
waits for the board to come back. Asking for the bootloader **from `code.py`** is the trap: the
flash lands, `code.py` runs, it requests BOOTSEL again, and only a flash-erase UF2 gets you out.
So an auto-run file (`code.py`, `main.py`, `boot.py`, `.txt` variants) that mentions
`RunMode.BOOTLOADER`, `on_next_reset` or `reset_to_bootloader` is refused with an explanation;
`?force=1` (`--force`) overrides it when you mean it.

### Debug probes

`ocd` names both what to talk to and which OpenOCD build runs it: `rp2040` / `rp2350` over a
CMSIS-DAP probe (the Raspberry Pi build, `--openocd`), `esp32c3` / `esp32c6` / `esp32c61` /
`esp32h2` / `esp32p4` / `esp32s3` over the chip's own USB JTAG, and `esp32-ftdi` /
`esp32s2-ftdi` / `esp32s3-ftdi` over a wired adapter (those from Espressif's build,
`--openocd-esp`; without the flag the agent takes the one the ESP-IDF installed under
`~/.espressif`). `/discover` says which of the two it found, and the panel shows it under the
config you pick.

**On these ESP chips the probe is inside the chip.** One USB peripheral carries the console and
the JTAG on the same cable, so a C3, C6, C61, H2 or P4 needs no probe and no wiring: point `ocd`
at the chip and `ocd start` works while CircuitPython is running.

**The S3 is the exception; the S2 and the classic ESP32 have nothing.** On the ESP32-S3 that
peripheral and the native-USB one share the chip's single USB PHY, and a CircuitPython that
shows a CIRCUITPY drive holds it — the JTAG device is not on the bus at all. An S3 built with
`CIRCUITPY_ESP_USB_SERIAL_JTAG = 1` (console on the JTAG device, files over the web workflow)
debugs; a stock build does not. The ESP32-S2 and the ESP32 have no such peripheral at all and
want a wired adapter — an ESP-Prog, or any FT2232 board — on their JTAG pins. An S3 that keeps
its drive can be wired up too, but only after burning its `DIS_USB_JTAG` eFuse, which moves JTAG
onto GPIO39–42 for good.

**Two boards of the same kind need `ocd_serial`.** Every ESP built-in JTAG is `303a:1001`, so
with two attached OpenOCD takes whichever it saw first. `/discover` lists the serials it can see
(the panel offers them next to the config), and `ocd_serial` pins a board to one — it works for
CMSIS-DAP probes just the same.

**GDB.** `ocd status` shows the board's `gdb` port, open on the agent's computer only. With the
`firmware.elf` of the build the board runs:

    riscv32-esp-elf-gdb firmware.elf -ex "target remote localhost:3333"
    (gdb) hbreak common_hal_digitalio_digitalinout_set_value
    (gdb) continue

A normal CircuitPython build gives function names; one made with `make DEBUG=1` also lines, arguments
and variables. Before leaving GDB say `delete` and `monitor resume`: it leaves the chip stopped, and
a GDB that was killed its breakpoints too (`ocd cmd "rbp all"`, `ocd cmd resume`).

**Flashing** goes through Espressif's `program_esp` for the ESP configs. CircuitPython's
`firmware.bin` is a whole-flash image and belongs at 0, which is the default;
`circuitpython-firmware.bin` is the application alone — `POST .../api/ocd/flash?offset=0x10000`.

## Security

The agent writes files and flashes firmware, so it treats the network as hostile:

* It listens on `127.0.0.1` by default. `--bind 0.0.0.0` without `--token` is refused; `--open`
  is the explicit override for a trusted network.
* The token is compared in constant time and taken from the `Authorization` header; the panel
  stores it in the browser only. Rotate it with `--token NEW` (`--token ''` forgets it).
* A browser tab on some other site cannot use your agent: requests must carry a Host that is
  this machine (IP, `localhost`, its hostname or `--allow-host NAME`) and an Origin that is the
  panel itself or an `--allow-origin URL` you listed (CORS with preflight for those).
* File names are confined to the board's drive (`..` and absolute paths answer 400/404), the
  drive must carry the board's own `boot_out.txt` (`--any-path` relaxes that for a plain
  directory), request bodies are capped (`--max-body MB`, default 64), OpenOCD's ports bind to
  `127.0.0.1` (`--ocd-bind`).

It is still an HTTP service with write access to hardware — put it behind a VPN or an SSH tunnel
rather than on the open internet.

## Troubleshooting

* **`serial /dev/ttyACM0 busy` right after plugging in (Linux)** — ModemManager is probing the
  port; the udev rule in `udev/` stops it. **Permission denied** — add yourself to `dialout`
  (or the rule's group) and log in again.
* **Console empty, REPL commands time out** — the board is running `code.py` and not at a
  prompt: Ctrl-C in the console, or `reset`. A board that prints nothing at all after Ctrl-C may
  be in the bootloader (`bootloader` says).
* **A big `repl` takes seconds** — a board with a display draws every character that goes into its
  REPL (about a millisecond each on an RP2040). For anything that size use `run` (a file).
* **`program running` (409)** — `exec` and `repl` run in the REPL, and something else does now: pass
  `interrupt`, which stops it.
* **`status` is null** — the agent has not seen a terminal title since it started; a reload or any key
  in the console brings one.
* **Nothing appears in the panel from another machine** — `403` in the browser console means
  the Host or Origin check: reach the agent by IP or hostname, or add `--allow-host`.
* **`pip install pyserial` says it is installed but the agent says it is missing** — a different
  Python; start the agent with the interpreter you installed into.
* **`ocd start` on an ESP says "could not find or open device"** — the cable has to go to the
  board's own USB port, not to a UART adapter, and on an S3 the CircuitPython build has to be
  one that leaves the JTAG alone (above). On Linux the `303a` rules in `udev/` make the device
  openable without root.
* **A board that came back on another port is still `missing`** — the follow works from the
  UID the agent learnt on first contact (`boards` shows it); a board it never saw is only the
  name you typed. Edit the port once, and from then on it is found by UID.

## Tests

    pip install pyserial
    python tests/test_agent.py                      # ~30 s: the agent end to end on a fake board

Needs no hardware: `tests/fakeboard.py` is a pty that answers like the REPL plus a temp drive.
The suite starts the agent in a temp directory, so your `devagent.json` is untouched.

    CP_DESKTOP_LAB=/path/to/cp-desktop-lab python tests/test_repl.py      # ~40 s, Linux

has [CP Desktop Lab](https://github.com/MakerClassCZ/cp-desktop-lab/releases) as the board, so code
really runs: `exec`, `run`, the command line, the recipes runner, and `tests/test_contract.py`, the
lab's own test of the API both answer. That one takes a real board too (it replaces its `code.py`):

    CIRCUITPY_API_TOKEN=SECRET python tests/test_contract.py http://127.0.0.1:8100/boards/jam/

`cpapi.py`, `cp_mcp.py` and `tests/test_contract.py` are copies from the lab's repository;
`python tools/sync_lab.py check LAB` compares them. The
capture tests run when `ffmpeg` is installed. `tests/test_panel.mjs` drives the panel in a
headless browser (Playwright) against a running agent — see its header.

    python tests/authprobe.py 192.168.1.50:8100      # your deployment, from another machine

is the black-box check of the gate on an agent that has a token: ~2000 requests — every
endpoint with every method, a wrong token in every place it could go, path tricks, a foreign
Host and Origin, a body announced before the token — and it prints only what got through.

## Adafruit LLM-Recipes hardware tests

[adafruit/LLM-Recipes](https://github.com/adafruit/LLM-Recipes) runs CircuitPython hardware
tests from pytest: a script per test that prints `PASS: …` / `FAIL: …` lines and `~~END~~` when it
is done, a `circuitpython_runner.py` that copies it to CIRCUITPY, soft-reboots and reads the
serial port, and `test_hw_circuitpython.py` that parses the output. devagent speaks the same
conventions — `run` stops at `~~END~~`, and the output reaches you line for line — and
`tools/circuitpython_runner.py` is that runner with the board behind an agent:

    cp tools/circuitpython_runner.py <driver-repo>/circuitpython_runner.py
    DEVAGENT_URL=http://192.168.1.50:8100 DEVAGENT_TOKEN=SECRET DEVAGENT_BOARD=jam \
        pytest test_hw_circuitpython.py -v

Same command line (`--port`/`--path` are accepted and ignored), same stdout, so the pytest
file and the skills are used unchanged; the difference is that the drive and the serial port
live where the agent runs. One `run` waits at most 300 s (`--duration 300`).

## Things it knows that cost time to learn

* **Nothing is cached.** A reset re-enumerates USB and invalidates handles; the drive is
  re-resolved and the port re-opened per request. That is what a normal file server gets wrong —
  it caches a handle and then returns errors forever.
* **Writes are verified.** Every write is open → write → flush → fsync → close, then re-read, so
  the reply carries the sha256 of what is *actually* on disk. A stale-cache "success" is how a
  FAT got corrupted once.
* **Firmware is uploaded, not path-referenced.** OpenOCD runs on the agent's host and cannot see
  your filesystem — `flash` sends the image as the request body and stages it there.
* **The TCL port swallows OpenOCD's log; telnet echoes it.** Anything whose failure reason
  matters goes through telnet, which is why `flash` reports a real error.
* **A dropped client is not an error.** The panel aborts its long-poll on every tab switch and
  closes a stream mid-write; the server swallows the resulting `ConnectionError` instead of a
  traceback, and a long-poll checks every quarter second whether its client is still there — an
  abandoned read used to keep consuming the console for the rest of its window.
* **`repl` beats `run` for anything that resets the board.** A reset left in `code.py` re-runs
  on every boot; `repl` never touches the drive.
* **`run` goes to the REPL prompt *before* it writes the file.** Written into a running board,
  `code.py` starts by auto-reload before the agent sends Ctrl-D — and interrupting the program
  that was running prints "Code done running." too, which ended the capture before the new
  program had said a word. At the prompt auto-reload is off; the capture starts at the Ctrl-D.
* **A board running `code.py` answers Ctrl-C with "Press any key to enter the REPL"**, and the
  next byte only enters the REPL — it is not typed. Sent blind, Ctrl-E was that byte, and the
  script went line by line into the plain prompt (a SyntaxError at the first indented line). A
  scripted run now waits for the prompt, answers the question with a bare Enter, and waits for
  the paste-mode prompt before it sends anything.
* **An edit that changes nothing must change nothing.** Re-posting a board's own spec used to
  rebuild it — console closed and reopened, OpenOCD stopped — for a no-op.
* **A UF2 copy "fails" on success.** The board reboots the instant the last block lands, so the
  volume disappears mid-write; a vanished volume after a full write is the normal ending.
* **One stream, many readers.** The panel polls the console while a script runs over the same port.
  A read that empties a buffer gives the output to whoever asks first, so there is none: the console
  is kept with offsets, and each reader has its own.
* **The same code typed again costs its length again.** A display draws the REPL's echo, so on a
  PicoPad a 1 KB helper around each `exec` took 2.7 s. It is pasted once for each VM, and found
  missing by the prompt that comes back instead of its first mark.
* **A Ctrl-D is not a running program.** A board with Wi-Fi says "Done", thinks for four seconds and
  then reboots. Until the next title the status is `starting`, and what is asked meanwhile waits.
* **A console read must return when data arrives, not when its window expires.** Waiting out the
  window put a quarter second between a keypress and its echo; returning on the first byte plus
  15 ms to gather the burst puts it at ~25 ms.
* **Keystrokes must go out on one chain.** Sending each key as its own request lets them race:
  `print(6*7)` arrived as `print(6)*7`. The panel queues and batches.
* **Snippet bodies are raw strings.** A `"\n"` inside one is CircuitPython source, not a
  newline — unescaped it reached the board as an unterminated string literal.
* **ffmpeg 7 changed `-list_devices` output**, so a parser written for ffmpeg 6 reports "no
  capture devices" next to a working card. Both formats are parsed, and an empty list always
  comes with a reason.
* **In the bootloader the CIRCUITPY drive is gone**, so `/api/bootloader` is answered before
  the drive check — otherwise the one endpoint you need during recovery would 503.
* **Serial ports are opened exclusively.** Two agents (or an agent and Thonny) on one port
  silently split the bytes; an exclusive open makes the second one fail with a name instead.

## Changelog

See [CHANGELOG.md](CHANGELOG.md).

## License

MIT — see [LICENSE](LICENSE).

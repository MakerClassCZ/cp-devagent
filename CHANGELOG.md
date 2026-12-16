# Changelog

Versions are the `AGENT_VERSION` the agent reports in `/version` and `/health` (the panel
checks it matches its own). Older versions were internal.

## 12 — the API of CP Desktop Lab

A board now answers the control API of [CP Desktop Lab](https://github.com/MakerClassCZ/cp-desktop-lab),
so one script, client and MCP server drive a virtual board and a real one. **The old API is gone**,
without a transition: an old address answers 404 with its replacement, and `X-Token` 401 with what to
send instead.

* **Addresses.** A board is `/boards/<id>/api/...` (or `/api/...` when it is the only one) in place of
  `?board=`. The token goes in `Authorization: Bearer`; in the URL only for `display`, `video` and
  `file`. The table is in the README.
* **The console** has offsets and is never consumed: `/api/console` waits for a text, and two panels
  no longer take each other's output.
* **`/api/exec`** replaces `/repl`: the value and the exception come back apart from the output, the
  REPL's variables last, and a running program is stopped only when `interrupt` says so. A short call
  on a PicoPad takes 0.5 s.
* **Files** are one endpoint for files and folders. `PUT ...&reload=1` writes and starts `code.py` once,
  and says where its output begins; it replaces `/run`. On a board with no USB drive, file requests no
  longer stop a running program unasked.
* **`/api/info`** comes from `boot_out.txt` and the terminal title. Looking at a board in the panel no
  longer interrupts its program.
* **`/api/display`** is a PNG, in place of the JPEG of `/snapshot`.
* **Client.** `Agent` and its boards replace the class `Dev`; a board is the lab's `cpapi.Board`. The
  commands are the same. Exit status: 64 wrong arguments, 69 no agent (was 2); `run` 1 when the time
  was up, 2 safe mode, 3 an exception.
* **`cp_mcp.py --attach URL`**, the lab's MCP server on one board, and an agent skill
  (`devagent_client.py skill install`).
* **The commands are the lab's.** `exec`, `display`, `put` of a folder, `read --wait TEXT`, `interrupt` and
  `reload` are the same words, options and exit status as in the lab's `cpapi.py`, and `--timeout` is in
  seconds. The older names and `--ms` still work. `run` has the options of `cpapi.py run` (`--wait`, `--png`,
  `--runs`, a folder in place of a file), and waits 30 s, not 8. `devagent.py` and the client have `--version`;
  `devagent.py` ends with 64 for wrong arguments.
* **ESP boards on their own USB (C3, C6 ...).** Closing the port reset the chip, so each file request on a
  board with no drive did, and the next write failed. The port now stays open for files and is closed
  without a reset. `/discover` lists the built-in JTAGs also on Windows. A console that is dead because
  a debugger holds the chip says so.
* **A new `--token` no longer loses the boards.** `devagent.json` was written with the token before the
  boards were read from it, so the next start had none.
* **A port is checked before it is opened.** After a restart of the computer the saved COM number may be
  another board's; the agent opened it and sent it what was meant for the first. Now it follows the UID,
  also to a port or drive letter that another board on the list used to have.
* **A board that left comes back sooner (Windows).** Looking for it under another COM number opened
  every other port, a Bluetooth one for seconds, and could end in a 500.
* **A reload takes its time.** From a Ctrl-D to the next run the status is `starting`, and what is asked
  meanwhile waits: a board with Wi-Fi needs seconds for it.

## 11 — a note on a board

* **`/note`.** Several people and agents share the same boards and flash them minutes apart. A
  board now carries a note: free text ("heap bench, fw 565195458b") with its age. `POST /note`
  leaves one and returns the note it replaced, `GET /note` reads it, `DELETE /note` takes it
  away; `/boards` and the panel's tabs show it. It is a courtesy, not a lock: nothing is refused
  because of a note, and it is kept in memory only, so it does not outlive the agent.
  Client: `Dev.note()`, `note "text"`, `note clear`.

## 10 — ESP boards over their own USB JTAG

* **`ocd` configs for the ESP chips.** `esp32c3`, `esp32c6`, `esp32c61`, `esp32h2`, `esp32p4`
  and `esp32s3` drive the JTAG that sits inside the chip, on the same USB cable as the console:
  a C3, C6, C61, H2 or P4 is debugged with no probe and no wiring. `esp32-ftdi`, `esp32s2-ftdi`
  and `esp32s3-ftdi` are the wired-adapter (ESP-Prog / FT2232) configs for the chips that have
  no such peripheral. An ESP32-S3 only offers its JTAG to a CircuitPython built with
  `CIRCUITPY_ESP_USB_SERIAL_JTAG = 1` — a build with a CIRCUITPY drive holds the chip's single
  USB PHY. See "Debug probes" in the README.
* **Two OpenOCD builds.** A config says which one it needs; the ESP ones use `--openocd-esp`,
  and without the flag the agent takes the build the ESP-IDF installed under `~/.espressif`
  (`OPENOCD_SCRIPTS` and `IDF_TOOLS_PATH` are honoured). `/discover` reports both binaries and
  whether they are there, so a missing one is visible before a start fails.
* **`ocd_serial` on a board.** Every ESP built-in JTAG is `303a:1001` and OpenOCD would take
  whichever it saw first; a board can now name its own probe (`adapter serial`), which works for
  CMSIS-DAP probes too. `/discover` lists the ESP JTAG serials it can see.
* **Flashing knows the ESP flash.** The ESP configs go through `program_esp`, and
  `POST /ocd/flash?offset=` says where a raw image belongs (0 for CircuitPython's
  `firmware.bin`, `0x10000` for `circuitpython-firmware.bin`).
* `udev/99-circuitpython.rules` covers Espressif (`303a`), including the built-in JTAG and the
  ESP-USB-Bridge. A hard reset over a probe now reports `"via": "probe"`, not `"via": "swd"`.
* **`bootloader enter` on an ESP32-S2/S3 asks for `RunMode.UF2`.** `RunMode.BOOTLOADER` is the
  ROM's DFU mode there: the board left USB with no drive and needed a double-tap of reset.

## 9 — first public release

The hardening pass before publishing. Behaviour that changed:

* **Security.** Listens on `127.0.0.1` by default; a network bind without `--token` is refused
  unless `--open`. Host and Origin are checked on every request (`--allow-host`,
  `--allow-origin` with CORS preflight); the token is compared in constant time; `?token=` works
  next to `X-Token`. File names are confined to the board's drive; request bodies are capped
  (`--max-body`); OpenOCD's ports bind locally (`--ocd-bind`). `devagent.json` is written with
  mode 600.
* **Status codes mean something.** A board operation that fails answers 503 (502 for a flash or
  capture that ran and failed), a bad parameter 400, a missing file or board 404, a refusal 409.
  Every request is answered, including the ones that used to leak a traceback or hang.
* **Console/REPL.** Scripted runs (`/run`, `/repl`, `/snippet`) read through their own tap and
  fail loudly when the console is unusable, instead of returning an empty string. A long-poll
  returns on the first byte and notices a client that went away. Pastes go out in slices so the
  board's echo can be read while it is sent. A scripted run waits for the REPL prompt after
  Ctrl-C (and answers "Press any key to enter the REPL" when `code.py` was running) before it
  enters paste mode — sent blind, the script landed in the plain prompt. `/run` does the same
  before it writes the file (written into a running board, `code.py` started by auto-reload,
  and the interrupted program's "Code done running." ended the capture at once); it reports
  why the capture stopped (`stopped`) and, like `/repl`, stops at a printed `~~END~~` line —
  the Adafruit LLM-Recipes sentinel. A scripted run may wait up to 300 s.
* **LLM-Recipes.** `tools/circuitpython_runner.py` is a drop-in for the hw-tests-runner skill's
  `circuitpython_runner.py`: same command line and stdout, the board behind an agent.
* **Board registry.** Adds and edits from the panel, the client and `--add` are serialised and
  written atomically; `--add` takes `'ID key=value ...'` (the old `id:drive:port[:ocd]` form is
  refused with a hint) and validates the id. An edit that changes nothing leaves the board alone
  (its console and OpenOCD used to be restarted); the client's bare `board` shows the board.
* **Linux and macOS.** Drives are found under `/media/<user>`, `/run/media/<user>` and
  `/Volumes`; `/dev/ttyACM*`, `/dev/cu.*`; capture through v4l2/avfoundation; serial ports are
  opened exclusively. `udev/99-circuitpython.rules` for the ModemManager and permission problems.
* **Processes.** ffmpeg and OpenOCD children are stopped with the agent and on `/shutdown`; a
  snapshot never returns a frame from a previous device.
* **Client.** `DevError(status, message)` / `DevUnreachable` instead of `SystemExit` from
  library code; every value is URL-quoted; request deadlines follow `ms`; exit codes 1 (refused)
  and 2 (unreachable); `--board` optional with one board configured.
* **Panel.** Survives an agent restart (backoff, one dim note, then picks up), file names with
  spaces/quotes/markup, a 20000-character line, a 2000-line burst; AltGr and Ctrl-punctuation
  reach the board; the add form validates the id, accepts a typed port or path, and says when an
  id is taken; the header pill says why a port is `missing` or `busy` and when the panel and
  agent versions differ.
* **Tests.** `tests/test_agent.py` runs the agent against a fake board (pty REPL + temp drive);
  `tests/test_panel.mjs` drives the panel headlessly.

## 8

* A client that drops mid-request (a tab switch aborts the panel's long-poll every time) is no
  longer an error and no longer keeps consuming the console for the rest of its window.
* Scripted runs read through a *tap* — their own copy of the stream — so the panel's poll cannot
  take their output first.
* ffmpeg 7's `-list_devices` output is parsed next to ffmpeg 6's; an empty device list always
  carries the reason.

## 7

* A board is followed by its UID: the `UID:` line of `boot_out.txt` is the USB serial number,
  learnt on first contact and saved, so a port or drive that vanishes or gets its name handed to
  a different board is re-pointed without an edit. A drive with another board's UID is never
  written to.
* `POST /boards` merges: send only the fields to change, `null` clears one.
* `/health` and `/boards` report `uid` and `port_present`; `/discover` says which board sits on
  each port and drive.
* Client: `board key=value`, `forget`.
* Linux: drives under `/media/<user>/…` are found.

## 6

* `/serial/tail?from=&ms=` — console output by cursor, consuming nothing, so a script and the
  panel can both read the whole stream.
* The console is long-polled: a read returns when the board says something (plus 15 ms to
  gather the burst), which puts a keystroke's echo at ~25 ms; an idle console makes no requests.
* Keystrokes from the panel go out on one serialised chain (they used to race).
* REPL-driven actions say why the console is unreachable (no pyserial, no port, port busy)
  instead of returning nothing.

## 5

* One agent for every board on the host: `?board=<id>` on every endpoint, boards defined in the
  panel from what `/discover` sees, saved in `devagent.json`, each with its own reader thread,
  scrollback and OpenOCD ports.
* `/info` (identity, probed once and cached), `/snippets` + `/snippet` (with user `.py` files in
  `snippets/`), `/reset?mode=soft|hard`.
* HDMI capture: `/video` (MJPEG) and `/snapshot` (JPEG) through ffmpeg, one process per device
  shared by every viewer, opened only while someone watches; `video_size` for cards that report
  16:9 for a 4:3 board.
* Token auth (`--token`, `X-Token`).

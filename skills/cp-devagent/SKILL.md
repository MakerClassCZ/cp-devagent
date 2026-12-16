---
name: cp-devagent
description: Drives real CircuitPython boards through devagent (MakerClassCZ/cp-devagent), an HTTP agent on the computer the boards are plugged into, with files, the REPL, the console, the screen through a capture card, UF2 and probe flashing. Use when the user mentions devagent or a dev agent, or wants code run, tested, debugged or looked at on a real board that an agent serves, here or on another computer.
---

# devagent

One agent serves every board plugged into its computer. A board's API is the control API of CP Desktop Lab: the same client
(`cpapi.py`), the same MCP server (`cp_mcp.py`), the same commands and scripts drive a virtual board there and a real one here.

| Question | Tool |
|---|---|
| does it work on this real board; flashing, a debug probe | devagent (this) |
| does a program work; a library, a screen, a sensor, without a board or before one is needed | [CP Desktop Lab](https://github.com/MakerClassCZ/cp-desktop-lab), skill `cp-desktop-lab`: quicker |
| how much RAM a library's import takes on a board | the lab's `measure.py` |
| the firmware's size, why a C function is in it, which line a crash address is | [circsnug](https://github.com/MakerClassCZ/circsnug), skill `circsnug`, command `csnug` |

## Find the agent and the board

1. MCP tools whose server was started with `--attach .../boards/ID/`: use them, they are that board.
2. Else the client: `python devagent_client.py --host HOST boards`. The default is `127.0.0.1:8100`; the token comes from `DEVAGENT_TOKEN`
   or `--token`. Ask the user for the host and the token when they are not in the environment; never print or store the token.
3. Nothing answers (exit status 69): the agent is not running there. The user starts it on the computer with the boards:
   `python devagent.py`.

With several boards every command needs `--board ID`. Before longer work look at the board's note (`note`): someone may be using it.
Leave yours (`note "what I do"`) and take it away after (`note clear`). A note refuses nothing.

## The loop

1. Libraries first: `put LOCAL lib/`, a file or `put FOLDER lib/NAME`. The board has only what is in its `lib/` (`list lib`). Use the `.mpy`
   files for its CircuitPython version (`info`) when memory is short.
2. `run FILE --timeout 20` writes it as `code.py`, starts it once and prints its console until it ends, prints `~~END~~` on a line, or the time
   is up. It replaces the board's `code.py`: `get code.py` first when that may matter.
3. Read the output, look at the screen (`display out.png`) when the board has a capture card, fix, run again.

| To | Command |
|---|---|
| run a few lines, nothing written to the drive | `exec "CODE"`, `exec -` from stdin; `--interrupt` stops a running program first |
| watch what it prints | `read --timeout 5`, or `read --wait TEXT`; after `reload`, with the `--since N` it printed |
| stop or restart `code.py`, or restart the chip | `interrupt`, `reload`; `reset hard` |
| know the board | `info`; memory, pins and temperature: `snippet info`; I2C: `snippet i2c` |
| flash firmware | `uf2 FILE.uf2` through the bootloader; `flash FILE.elf` over a debug probe |

`run` ends with 0; 1 still running when the time was up; 2 safe mode; 3 an exception. Other commands: 1 refused, 64 wrong arguments, 69 no agent.

## From Python

```python
from devagent_client import Agent            # beside cpapi.py, in the devagent folder
b = Agent("192.168.1.50", token=TOKEN).board("jam")

b.write_file("code.py", source, reload=True)     # stops the program, writes, starts it once
b.wait("ready", timeout=20)                      # TimeoutError, with the output, when it does not come
print(b.eval("6 * 7", interrupt=True))           # '42'
out, why = b.run_file(source, timeout=30)        # all of it in one call
open("screen.png", "wb").write(b.display())
```

`b` is a `cpapi.Board`, so a test written for the lab takes the board in its place. `b.info()["can"]` lists what this one has.

## What surprises on a real board

- It is slow where the lab is not. Restarting takes seconds on a board with Wi-Fi, and an RP2040 draws every character that goes
  into its REPL on the display: 4 KB of code through `exec` is about 5 s. Long code goes into a file. Give waits 20 s, not 2.
- `exec` answers 409 while `code.py` runs: pass `interrupt=True`, which stops the program for good.
- `status` is null when the agent has not seen the board say it: after the agent's start, a hard reset, or when a program cleared
  the title. It is no error.
- Never put `microcontroller.reset()`, `on_next_reset` or a bootloader call into `code.py`: it runs again at every start. Use `exec` or
  `reset hard`. The agent refuses a `code.py` that enters the bootloader (409); do not force it.
- A picture is a capture card's: colours are near, not exact. Look at it, do not compare pixels.
- A board with no USB drive has its files through the REPL: file commands answer 409 while a program runs, unless `--interrupt`.

## What to tell the user

Name the board and its firmware (`info`: `version`) with every result. Firmware on a test board may have been changed by someone else since
you last looked.

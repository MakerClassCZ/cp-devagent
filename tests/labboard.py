"""CP Desktop Lab as a board for the agent: a real CircuitPython REPL on a pty and a folder as its
drive, where fakeboard.py only plays one. Linux; the lab's program is named by CP_DESKTOP_LAB (its
folder or the file), from github.com/MakerClassCZ/cp-desktop-lab.

    CP_DESKTOP_LAB=/opt/cp-desktop-lab python tests/labboard.py     prints {"port", "drive"}, stays up
"""
import json, os, pty, signal, subprocess, sys, tempfile, threading, time, tty


def program():
    """The lab's program, or None."""
    path = os.environ.get("CP_DESKTOP_LAB", "")
    if os.path.isdir(path):
        path = os.path.join(path, "circuitpython")
    return path if os.path.isfile(path) and os.name == "posix" else None


class LabBoard:
    def __init__(self, code='print("Hello World!")\n', boot=None):
        self.drive = os.path.join(tempfile.mkdtemp(prefix="labboard-"), "CIRCUITPY")
        os.mkdir(self.drive)
        with open(os.path.join(self.drive, "code.py"), "w") as f:
            f.write(code)
        if boot:
            with open(os.path.join(self.drive, "boot.py"), "w") as f:
                f.write(boot)
        # Two ptys and a relay: the agent opens a port by name and closes it, and the lab must not
        # see its terminal hang up for that.
        lab_master, lab_slave = pty.openpty()
        self.master, slave = pty.openpty()
        tty.setraw(slave)
        self.port = os.ttyname(slave)
        self.slave = slave
        self.lab = subprocess.Popen(
            [program(), "--drive", self.drive], stdin=lab_slave, stdout=lab_slave,
            stderr=subprocess.DEVNULL, start_new_session=True,
            env=dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy"))
        for a, b in ((lab_master, self.master), (self.master, lab_master)):
            threading.Thread(target=self._relay, args=(a, b), daemon=True).start()
        end = time.time() + 10                # boot_out.txt is what makes the folder a board's drive
        while time.time() < end and not os.path.exists(os.path.join(self.drive, "boot_out.txt")):
            time.sleep(0.05)

    @staticmethod
    def _relay(a, b):
        while True:
            try:
                os.write(b, os.read(a, 4096))
            except OSError:
                return

    def close(self):
        self.lab.terminate()
        self.lab.wait(timeout=10)


if __name__ == "__main__":
    if program() is None:
        sys.exit("CP_DESKTOP_LAB names no lab (its folder, or the circuitpython program)")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    board = LabBoard()
    print(json.dumps({"port": board.port, "drive": board.drive}), flush=True)
    try:
        board.lab.wait()
    except KeyboardInterrupt:
        pass
    finally:
        board.close()

"""devagent on a real REPL: CP Desktop Lab as the board (labboard.py), so what is pasted is run.

    CP_DESKTOP_LAB=/path/to/the/lab python tests/test_repl.py      Linux; skipped without the lab

The first test is the lab's own test_contract.py, unchanged: what it checks on the lab must hold
for a board behind the agent. The rest is the agent's: what the panel does not show of an exec,
the command line, the LLM-Recipes runner."""
import os, shutil, subprocess, sys, tempfile, threading, time, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE); sys.path.insert(0, REPO)
try:
    import serial  # noqa: F401
    import labboard
    LAB = labboard.program()
except ImportError:                       # no pyserial, or no pty (Windows)
    LAB = None
import cpapi                              # noqa: E402
from devagent_client import Agent         # noqa: E402

TOKEN = "t0ken"
AGENT = LABBOARD = PORT = WORK = None
LOOP = 'import time\nprint("Hello")\nwhile True:\n    time.sleep(0.05)\n'


def setUpModule():
    global AGENT, LABBOARD, PORT, WORK
    if LAB is None:
        raise unittest.SkipTest("CP_DESKTOP_LAB names no lab")
    from test_agent import free_port
    WORK = tempfile.mkdtemp(prefix="devagent-repl-")
    for name in ("devagent.py", "ui.html", "cpfs.py"):
        if os.path.exists(os.path.join(REPO, name)):
            shutil.copy(os.path.join(REPO, name), WORK)
    LABBOARD = labboard.LabBoard()
    PORT = free_port()
    with open(os.path.join(WORK, "agent.log"), "w") as log:
        AGENT = subprocess.Popen(
            [sys.executable, os.path.join(WORK, "devagent.py"), "--port", str(PORT), "--token", TOKEN,
             "--add", "lab path=%s port=%s" % (LABBOARD.drive, LABBOARD.port)],
            stdout=log, stderr=subprocess.STDOUT, cwd=WORK)
    for _ in range(50):
        time.sleep(0.2)
        try:
            if Agent(port=PORT, token=TOKEN).health()["boards"][0]["serial_open"]:
                return
        except OSError:
            pass
    raise RuntimeError("the agent did not come up; see %s/agent.log" % WORK)


def tearDownModule():
    if AGENT is None:
        return
    AGENT.terminate()
    AGENT.wait(timeout=10)
    LABBOARD.close()
    shutil.rmtree(os.path.dirname(LABBOARD.drive), ignore_errors=True)
    shutil.rmtree(WORK, ignore_errors=True)


def contract(id):
    """The lab's test of the shared API on a board: (exit status, the FAIL lines, all it said)."""
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_contract.py"),
                        "http://127.0.0.1:%d/boards/%s/" % (PORT, id)], capture_output=True, timeout=300,
                       env=dict(os.environ, CIRCUITPY_API_TOKEN=TOKEN, PYTHONIOENCODING="utf-8"))
    out = r.stdout.decode("utf-8") + r.stderr.decode("utf-8")
    return r.returncode, [x for x in out.splitlines() if x.startswith("FAIL")], out


def board():
    return Agent(port=PORT, token=TOKEN).board("lab")


class Contract(unittest.TestCase):
    def test_what_the_lab_answers_a_board_answers(self):
        status, failed, out = contract("lab")
        self.assertEqual((status, failed), (0, []), out[-2000:])
        self.assertIn("DONE", out)


@unittest.skipUnless(os.path.exists(os.path.join(REPO, "cpfs.py")), "no cpfs.py beside devagent.py")
class NoDrive(unittest.TestCase):
    """A board with no USB drive: the same files, through the REPL (cpfs)."""
    @classmethod
    def setUpClass(cls):
        cls.lab = labboard.LabBoard(boot='import storage\nstorage.remount("/", readonly=False)\n')
        cls.agent = Agent(port=PORT, token=TOKEN)
        cls.agent.set_board("nodrive", fs="repl", port=cls.lab.port)
        cls.board = cls.agent.board("nodrive")

    @classmethod
    def tearDownClass(cls):
        cls.agent.forget_board("nodrive")
        cls.lab.close()
        shutil.rmtree(os.path.dirname(cls.lab.drive), ignore_errors=True)

    def test_the_contract(self):
        status, failed, out = contract("nodrive")
        self.assertEqual((status, failed), (0, []), out[-2000:])

    def test_a_running_program_is_asked_about(self):
        b = self.board
        b.write_file("code.py", LOOP, reload=True)
        b.wait("Hello")
        for call in (b.list_files, lambda: b.read_file("code.py"), lambda: b.write_file("x.txt", "x"),
                     lambda: b.make_dir("d"), lambda: b.delete_file("code.py")):
            with self.assertRaises(cpapi.ApiError) as cm:
                call()
            self.assertEqual(cm.exception.status, 409)
        self.assertEqual(b.info()["status"], "code.py", "and it still runs")
        self.assertIn("code.py", [e["path"] for e in b.list_files(interrupt=True)])


class Exec(unittest.TestCase):
    def test_the_panel_is_told_what_an_exec_typed(self):
        """`quiet` covers the pasted code and its echo, not what the code printed."""
        b = board()
        b.exec("1", interrupt=True)
        b.skip()
        at = b.offset
        b.exec("print('shown')\n'a secret' and None")
        r = b.console(since=at)
        data, shown, pos = r["data"].encode(), b"", 0
        self.assertIn(b"a secret", data)
        for start, end in r["quiet"]:
            shown += data[pos:max(pos, start - r["start"])]
            pos = max(pos, end - r["start"])
        shown += data[pos:]
        self.assertIn(b"shown", shown); self.assertNotIn(b"secret", shown); self.assertNotIn(b"__api", shown)

    def test_two_at_once_take_turns(self):
        board().exec("import time", interrupt=True)
        got = {}

        def one(i):
            got[i] = board().eval("time.sleep(0.3)\n%d * 2" % i)
        ts = [threading.Thread(target=one, args=(i,)) for i in range(4)]
        for x in ts: x.start()
        for x in ts: x.join()
        self.assertEqual(got, {i: str(i * 2) for i in range(4)})

    def test_every_snippet_runs(self):
        b = board()
        for s in Agent(port=PORT, token=TOKEN).snippets():
            r = b.run(s["code"], interrupt=True, timeout=20)
            self.assertTrue(r["ok"], (s["id"], r["error"])); self.assertTrue(r["output"].strip(), s["id"])

    def test_a_half_typed_line_is_no_obstacle(self):
        b = board()
        b.exec("1", interrupt=True)
        b.write("print('never")
        time.sleep(0.3)
        self.assertEqual(b.eval("2 * 3"), "6")

    def test_a_program_typed_over_is_not_mistaken_for_the_repl(self):
        """Ctrl-D typed by a person: the agent sees the restart on the console."""
        b = board()
        b.write_file("code.py", LOOP, reload=True)
        b.wait("Hello")
        b.exec("1", interrupt=True)
        b.write("\x04")
        b.wait("Hello")
        with self.assertRaises(cpapi.ApiError) as cm:
            b.run("1")
        self.assertEqual(cm.exception.status, 409)


class CommandLine(unittest.TestCase):
    def cli(self, *args):
        return subprocess.run([sys.executable, os.path.join(REPO, "devagent_client.py"), "--port", str(PORT),
                               "--token", TOKEN] + list(args), capture_output=True, text=True, timeout=60)

    def script(self, text):
        path = os.path.join(WORK, "prog.py")
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_repl(self):
        r = self.cli("repl", "print('a')\n6 * 7")
        self.assertEqual((r.returncode, r.stdout), (0, "a\n42\n"), r.stderr)
        r = self.cli("exec", "6 * 7", "--timeout", "8")
        self.assertEqual((r.returncode, r.stdout), (0, "42\n"), r.stderr)
        r = self.cli("repl", "1/0")
        self.assertEqual(r.returncode, 1); self.assertIn("ZeroDivisionError", r.stderr)

    def test_run_and_its_status(self):
        for text, ms, want, says in (("print('fine')\n", "8000", 0, "fine"), ("1/0\n", "8000", 3, "ZeroDivisionError"),
                                     (LOOP, "1000", 1, "Hello"), (LOOP.replace("Hello", "~~END~~"), "20000", 0, "~~END~~")):
            r = self.cli("run", self.script(text), "--timeout", "%g" % (int(ms) / 1000)) if want else \
                self.cli("run", self.script(text), "--ms", ms)
            self.assertEqual(r.returncode, want, (text, r.stdout, r.stderr)); self.assertIn(says, r.stdout)

    def test_the_labs_own_command_line(self):
        """cpapi.py run takes the board's URL where it takes the lab's program."""
        r = subprocess.run([sys.executable, os.path.join(REPO, "cpapi.py"), "run",
                            "http://127.0.0.1:%d/boards/lab/" % PORT, self.script("print('by url')\n")],
                           capture_output=True, text=True, timeout=60, env=dict(os.environ, CIRCUITPY_API_TOKEN=TOKEN))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr); self.assertIn("by url", r.stdout)


class RecipesRunner(unittest.TestCase):
    """tools/circuitpython_runner.py stands in for the LLM-Recipes runner: pytest's
    test_hw_circuitpython.py must find the PASS:/FAIL: lines and the ~~END~~ sentinel in its
    stdout, and nothing of the boot chatter before "code.py output:"."""
    def runner(self, script, duration=20, **env):
        local = os.path.join(WORK, "hw_test.py")
        with open(local, "w") as f:
            f.write(script)
        cmd = [sys.executable, os.path.join(REPO, "tools", "circuitpython_runner.py"), local,
               "--port", "/dev/ttyACM0", "--path", "/media/x/CIRCUITPY/", "--duration", str(duration)]
        full = dict(os.environ, DEVAGENT_URL="http://127.0.0.1:%d" % PORT, DEVAGENT_TOKEN=TOKEN)
        full.update(env)
        t0 = time.time()
        return subprocess.run(cmd, capture_output=True, text=True, timeout=duration + 40, env=full), time.time() - t0

    def test_pass_lines_and_sentinel_come_through(self):
        r, took = self.runner("import time\nprint('PASS: sensor found')\nprint('Upper 10.0 -> 11.25: OK')\n"
                              "print('~~END~~')\ntime.sleep(4)\nprint('late')\n")
        self.assertEqual((r.returncode, r.stdout), (0, "PASS: sensor found\nUpper 10.0 -> 11.25: OK\n~~END~~\n"), r.stderr)
        self.assertLess(took, 4)

    def test_a_hang_is_reported_not_hidden(self):
        r, _ = self.runner("import time\nprint('FAIL: never ends')\ntime.sleep(30)\n", duration=2)
        self.assertEqual((r.returncode, r.stdout), (0, "FAIL: never ends\n"))
        self.assertIn("no ~~END~~", r.stderr)

    def test_agent_errors_exit_nonzero(self):
        from test_agent import free_port
        r, _ = self.runner("print(1)", DEVAGENT_TOKEN="wrong")
        self.assertNotEqual(r.returncode, 0); self.assertIn("HTTP 401", r.stderr)
        r, _ = self.runner("print(1)", DEVAGENT_URL="http://127.0.0.1:%d" % free_port())
        self.assertNotEqual(r.returncode, 0); self.assertIn("unreachable", r.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)

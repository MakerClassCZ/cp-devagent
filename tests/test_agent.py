"""devagent end to end, without hardware: a fake board on a pty (fakeboard.py) and the agent as
a subprocess in a temp directory (so the repo's devagent.json is never touched).

    python -m unittest tests.test_agent -v          # from the repo root; needs pyserial
    python tests/test_agent.py                      # the same

What the suite checks: the token gate, file operations with verified writes, parameter
validation and the status of a failed operation, the console's offsets and long-poll, the
registry under concurrent edits and a drive whose UID changed, the ffmpeg capture (when ffmpeg
is installed), the Python client, and that a shutdown leaves nothing behind. What needs a REPL
that runs Python (exec, run, the recipes runner) is in test_repl.py, on CP Desktop Lab."""
import hashlib, json, os, shutil, socket, subprocess, sys, tempfile, threading, time, unittest
import urllib.request, urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE); sys.path.insert(0, REPO)
from fakeboard import FakeBoard, BOOT_OUT, UID      # noqa: E402

TOKEN = "t0ken"
AGENT = None          # the subprocess
BOARD = None          # the FakeBoard
PORT = None
WORK = None


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def req(method, path, body=None, token=TOKEN, timeout=30, raw=False):
    """(status, json-or-text). A non-2xx answer is returned, not raised."""
    r = urllib.request.Request("http://127.0.0.1:%d%s" % (PORT, path), data=body, method=method)
    if token is not None:
        r.add_header("Authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            data, status, ctype = resp.read(), resp.status, resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        data, status, ctype = e.read(), e.code, e.headers.get("Content-Type", "")
    if raw:
        return status, data
    if ctype.startswith("application/json"):
        return status, json.loads(data.decode("utf-8") or "null")
    return status, data.decode("utf-8", "replace")


def setUpModule():
    global AGENT, BOARD, PORT, WORK
    try:
        import serial  # noqa: F401
    except ImportError:
        raise unittest.SkipTest("pyserial is not installed (pip install pyserial)")
    WORK = tempfile.mkdtemp(prefix="devagent-test-")
    for name in ("devagent.py", "ui.html"):
        shutil.copy(os.path.join(REPO, name), WORK)
    BOARD = FakeBoard()
    PORT = free_port()
    log = open(os.path.join(WORK, "agent.log"), "w")
    AGENT = subprocess.Popen(
        [sys.executable, os.path.join(WORK, "devagent.py"), "--port", str(PORT), "--token", TOKEN,
         "--add", "fake path=%s port=%s" % (BOARD.drive, BOARD.port)],
        stdout=log, stderr=subprocess.STDOUT, cwd=WORK)
    log.close()
    for _ in range(50):
        time.sleep(0.2)
        try:
            status, h = req("GET", "/health")
            if status == 200 and h["boards"] and h["boards"][0]["serial_open"]:
                return
        except (OSError, urllib.error.URLError):
            pass
    raise RuntimeError("the agent did not come up; see %s/agent.log" % WORK)


def tearDownModule():
    if AGENT is None:
        return
    status, j = req("POST", "/shutdown", b"")
    assert status == 200 and j.get("shutdown"), (status, j)
    try:
        AGENT.wait(timeout=6)
    except subprocess.TimeoutExpired:
        AGENT.kill()
        raise AssertionError("the agent did not exit within 6 s of POST /shutdown")
    assert AGENT.returncode == 0, "agent exit code %s (see %s/agent.log)" % (AGENT.returncode, WORK)
    shutil.rmtree(BOARD.drive, ignore_errors=True)
    shutil.rmtree(WORK, ignore_errors=True)


API = "/boards/fake/api"


class Auth(unittest.TestCase):
    def test_no_token_is_401(self):
        self.assertEqual(req("GET", "/health", token=None)[0], 401)
        self.assertEqual(req("GET", "/boards", token="wrong")[0], 401)

    def test_panel_is_public_but_data_is_not(self):
        status, page = req("GET", "/", token=None)
        self.assertEqual(status, 200); self.assertIn("<title>", page)
        self.assertEqual(req("GET", API + "/files", token=None)[0], 401)

    def test_token_in_the_url_only_where_a_header_is_impossible(self):
        """An <img> and a download link cannot send a header; everything else must."""
        q = "token=" + TOKEN
        self.assertEqual(req("GET", API + "/file?path=boot_out.txt&" + q, token=None)[0], 200)
        self.assertEqual(req("GET", API + "/display?" + q, token=None)[0], 404)   # past the gate: no capture
        for method, path in (("GET", "/health?"), ("GET", API + "/info?"), ("GET", API + "/files?"),
                             ("PUT", API + "/file?path=x&"), ("DELETE", API + "/file?path=x&")):
            self.assertEqual(req(method, path + q, b"" if method == "PUT" else None, token=None)[0], 401, path)

    def test_the_old_header_is_told_what_to_send(self):
        r = urllib.request.Request("http://127.0.0.1:%d/health" % PORT, headers={"X-Token": TOKEN})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(r, timeout=10)
        self.assertEqual(cm.exception.code, 401)
        self.assertIn("Bearer", cm.exception.read().decode())

    def test_an_old_address_names_the_new_one(self):
        for method, path, want in (("GET", "/list?board=fake", "/boards/fake/api/files"),
                                   ("POST", "/repl?board=fake", "/boards/fake/api/exec"),
                                   ("POST", "/run?board=fake&name=code.py", "reload=1"),
                                   ("PUT", "/file?board=fake&name=x", "/boards/fake/api/file"),
                                   ("GET", "/serial/tail?board=fake", "/boards/fake/api/console")):
            status, j = req(method, path, b"x" if method != "GET" else None)
            self.assertEqual(status, 404, path); self.assertIn(want, j["error"])

    def test_health_shape(self):
        status, h = req("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(h["auth"], True); self.assertTrue(h["pyserial"])
        b = h["boards"][0]
        self.assertEqual((b["id"], b["uid"], b["fs_mode"]), ("fake", UID, "msc"))
        self.assertTrue(b["serial_open"]); self.assertTrue(b["reader_alive"])   # (a pty is not an enumerable port)
        self.assertEqual(b["drive"], BOARD.drive)


class Files(unittest.TestCase):
    def test_put_is_verified_then_readable(self):
        body = b"print('hello')\n" * 100
        status, j = req("PUT", API + "/file?path=t.py", body)
        self.assertEqual(status, 200)
        self.assertTrue(j["matches_sent"]); self.assertEqual(j["sha256"], hashlib.sha256(body).hexdigest())
        self.assertEqual(req("GET", API + "/file?path=t.py", raw=True), (200, body))
        self.assertEqual(req("GET", "/api/file?path=t.py", raw=True), (200, body))     # the only board
        self.assertEqual(req("DELETE", API + "/file?path=t.py")[0], 200)
        self.assertEqual(req("DELETE", API + "/file?path=t.py")[0], 404)

    def test_odd_names_and_directories(self):
        req("POST", API + "/dir?path=sub%20dir", b"")
        req("PUT", API + "/file?path=sub%20dir/it%27s%20%3Cb%3E.py", b"x")
        status, rows = req("GET", API + "/files?path=sub%20dir")
        self.assertEqual([(r["path"], r["dir"]) for r in rows], [("sub dir/it's <b>.py", False)])
        status, rows = req("GET", API + "/files?recursive=1")
        self.assertIn("sub dir/it's <b>.py", [r["path"] for r in rows])
        self.assertEqual(req("POST", API + "/dir?path=sub%20dir", b"")[0], 200)        # idempotent
        self.assertEqual(req("DELETE", API + "/file?path=sub%20dir")[0], 409)          # not empty
        self.assertEqual(req("DELETE", API + "/file?path=sub%20dir&recursive=1")[0], 200)
        self.assertEqual(req("GET", API + "/files?path=sub%20dir")[0], 404)

    def test_paths_stay_inside_the_drive(self):
        for name in ("../x", "%2e%2e/x", "a/../../x", "a/..%5C..%5Cx"):
            for method in ("GET", "PUT", "DELETE"):
                self.assertEqual(req(method, API + "/file?path=" + name, b"x" if method == "PUT" else None)[0],
                                 400, (method, name))
        status, body = req("GET", API + "/file?path=/etc/passwd")      # absolute = drive-relative
        self.assertEqual(status, 404); self.assertNotIn("root:", str(body))
        self.assertEqual(req("GET", API + "/file")[0], 400)              # ?path missing
        self.assertEqual(req("PUT", API + "/file", b"x")[0], 400)
        self.assertEqual(req("DELETE", API + "/file?path=/")[0], 400)    # never the drive itself
        self.assertEqual(req("GET", API + "/file?path=nope.py")[0], 404)

    def test_a_link_out_of_the_drive_is_not_followed(self):
        os.symlink("/etc", os.path.join(BOARD.drive, "out"))
        try:
            self.assertEqual(req("GET", API + "/file?path=out/passwd")[0], 400)
            self.assertNotIn("out/passwd", [r["path"] for r in req("GET", API + "/files?recursive=1")[1]])
        finally:
            os.remove(os.path.join(BOARD.drive, "out"))

    def test_bootloader_loop_guard(self):
        body = b"import microcontroller\nmicrocontroller.on_next_reset(microcontroller.RunMode.BOOTLOADER)\n"
        for extra in ("", "&reload=1"):
            status, j = req("PUT", API + "/file?path=code.py" + extra, body)
            self.assertEqual(status, 409); self.assertIn("bootloader", j["error"])
        self.assertEqual(req("PUT", API + "/file?path=code.py&force=1", body)[0], 200)
        req("DELETE", API + "/file?path=code.py")

    def test_info_without_touching_the_board(self):
        """Identity comes from boot_out.txt and the console: nothing is typed, a program runs on."""
        at = req("GET", API + "/console?since=0")[1]["end"]
        status, i = req("GET", API + "/info")
        self.assertEqual(status, 200)
        self.assertEqual((i["api_version"], i["target"], i["id"], i["version"], i["board"], i["uid"]),
                         (1, "board", "fake", "10.0.0", "fake_board", UID))
        self.assertGreater(i["drive_total"], 0); self.assertIsNone(i["status"])
        self.assertTrue({"console", "exec", "files", "note", "uf2"} <= set(i["can"]))
        self.assertFalse({"display", "ocd", "state"} & set(i["can"]))
        self.assertEqual(req("GET", API + "/console?since=0")[1]["end"], at)


class Validation(unittest.TestCase):
    CASES = [
        ("GET", API + "/console?since=x", 400), ("GET", API + "/console?timeout_ms=x", 400),
        ("POST", API + "/bootloader/enter?method=zzz", 400), ("GET", "/nope", 404),
        ("POST", API + "/exec", 400), ("GET", API + "/nope", 404), ("POST", API + "/info", 404),
        ("GET", "/boards/other/api/files", 404), ("GET", API + "/files?path=nope", 404),
        ("GET", API + "/state", 404), ("GET", API + "/ble/bonds", 404), ("GET", API + "/display", 404),
        ("POST", API + "/uf2", 400), ("POST", API + "/ocd/cmd", 503),
    ]

    def test_status_codes(self):
        for method, path, want in self.CASES:
            status, j = req(method, path, b"" if method == "POST" else None)
            self.assertEqual(status, want, path); self.assertIn("error", j)
        self.assertIn("only CP Desktop Lab", req("GET", API + "/state")[1]["error"])

    def test_a_long_wait_is_shortened_not_refused(self):
        """A client asks for the time it has left, any number of it: cpapi relies on that."""
        BOARD.say("there\r\n")
        self.assertEqual(req("GET", API + "/console?since=0&timeout_ms=9999999&max=99999999")[0], 200)
        self.assertEqual(req("GET", API + "/console?since=-5")[0], 200)

    def test_registry_input(self):
        for body in ('{x', '[1]', '{"id":"b2","baud":"fast"}', '{"id":"fake","fs":"bad"}',
                     '{"id":"fake","ocd":"foo"}', '{"id":"fake","video_size":"big"}', '{"id":"","port":"x"}',
                     '{"id":"bad id!","port":"x"}'):
            status, j = req("POST", "/boards", body.encode())
            self.assertEqual(status, 400, body); self.assertIn("error", j)
        status, b = req("GET", "/boards")
        self.assertTrue(b[0]["serial_open"], "a rejected edit must not touch the board")

    def test_failed_operation_is_not_200(self):
        status, j = req("POST", API + "/ocd/start", b"")
        self.assertEqual(status, 503); self.assertIn("error", j)

    def test_exec_on_a_repl_that_runs_nothing(self):
        """The fake board takes the paste and gives a prompt back: an answer, not a long wait."""
        t = time.time()
        status, j = req("POST", API + "/exec", b'{"code": "6*7", "interrupt": true}', timeout=60)
        self.assertEqual((status, j["ok"]), (200, False), j); self.assertTrue(j["error"])
        self.assertLess(time.time() - t, 12)


class Console(unittest.TestCase):
    def end(self):
        return req("GET", API + "/console?since=0")[1]["end"]

    def test_a_read_returns_when_the_board_prints(self):
        at = self.end()
        t = time.time()
        threading.Timer(0.5, BOARD.say, ["ping\r\n"]).start()
        status, r = req("GET", API + "/console?since=%d&timeout_ms=5000" % at)
        self.assertEqual(status, 200); self.assertIn("ping", r["data"])
        self.assertLess(time.time() - t, 2.5)

    def test_wait_is_for_a_text(self):
        at = self.end()
        BOARD.say("first\r\n")
        threading.Timer(0.5, BOARD.say, ["second third\r\n"]).start()
        r = req("GET", API + "/console?since=%d&wait=second&timeout_ms=5000" % at)[1]
        self.assertTrue(r["matched"]); self.assertIn("first", r["data"])
        rest = req("GET", API + "/console?since=%d&timeout_ms=500" % r["next"])[1]
        self.assertTrue(rest["data"].startswith(" third"), rest)
        r = req("GET", API + "/console?since=%d&wait=never&timeout_ms=200" % at)[1]
        self.assertFalse(r["matched"])

    def test_reading_takes_nothing_away(self):
        at = self.end()
        BOARD.say("tailed\r\n")
        a = req("GET", API + "/console?since=%d&wait=tailed&timeout_ms=2000" % at)[1]
        b = req("GET", API + "/console?since=%d" % at)[1]
        self.assertIn("tailed", a["data"]); self.assertEqual(a["data"], b["data"])
        self.assertFalse(a["lost"])

    def test_an_offset_of_another_run_of_the_agent_starts_over(self):
        BOARD.say("x\r\n")
        r = req("GET", API + "/console?since=999999999&boot=other")[1]
        self.assertEqual(r["start"], 0)
        self.assertEqual(req("GET", API + "/console?since=999999999&boot=" + r["boot"])[1]["start"], 0)

    def test_a_character_is_never_cut_in_half(self):
        at = self.end()
        os.write(BOARD.master, b"\xc5"); time.sleep(0.3)
        self.assertEqual(req("GET", API + "/console?since=%d" % at)[1]["data"], "")
        os.write(BOARD.master, b"\xbe\r\n")
        r = req("GET", API + "/console?since=%d&wait=%%C5%%BE&timeout_ms=2000" % at)[1]
        self.assertTrue(r["matched"]); self.assertEqual(r["data"][0], "\u017e")

    def test_typing_reaches_the_board(self):
        at = self.end()
        status, j = req("POST", API + "/console", b"\x03")
        self.assertEqual((status, j["written"]), (200, 1))
        self.assertTrue(req("GET", API + "/console?since=%d&wait=%%3E%%3E%%3E&timeout_ms=2000" % at)[1]["matched"])

    def test_the_title_is_the_status(self):
        def status(title):
            BOARD.say("\x1b]0;%s\x1b\\" % title); time.sleep(0.3)
            return req("GET", API + "/info")[1]["status"]
        try:
            self.assertEqual(status("\U0001f40d192.168.1.5 code.py 11.0.0"), "code.py")
            self.assertEqual(req("GET", API + "/info")[1]["version"], "11.0.0")
            BOARD.say("\r\nsoft reboot\r\n"); time.sleep(0.3)
            self.assertEqual(req("GET", API + "/info")[1]["status"], "code.py", "a program may print those words")
            self.assertEqual(status("\U0001f40d192.168.1.5 | 3@code.py ValueError | 10.0.0"), "3@code.py ValueError")
            BOARD.say("\r\nsoft reboot\r\n"); time.sleep(0.3)
            self.assertEqual(req("GET", API + "/info")[1]["status"], "starting")
            self.assertEqual(status("\U0001f40dREPL 10.0.0"), "REPL")
            self.assertEqual(status("\U0001f40dWi-Fi: off BLE:Off code.py 10.0.0"), "code.py")
            self.assertEqual(status("\U0001f40dWi-Fi: No IP BLE:Off 7@code.py OSError 10.0.0"), "7@code.py OSError")
        finally:
            self.assertIsNone(status(""), "a cleared title: not known")

    def test_a_write_with_reload_starts_the_program(self):
        status, j = req("PUT", API + "/file?path=code.py&reload=1", b"OUT hello\nSLEEP 0.2\nOUT bye", timeout=60)
        self.assertEqual(status, 200, j); self.assertTrue(j["matches_sent"])
        r = req("GET", API + "/console?since=%d&wait=Code%%20done&timeout_ms=8000" % j["next"])[1]
        self.assertTrue(r["matched"], r)
        self.assertEqual(r["data"].count("soft reboot"), 1); self.assertIn("hello", r["data"])
        req("DELETE", API + "/file?path=code.py")


class Registry(unittest.TestCase):
    def test_concurrent_adds_keep_the_config_valid(self):
        results = []
        def add(i):
            results.append(req("POST", "/boards", ('{"id":"b%d","path":"/nonexistent/%d"}' % (i, i)).encode())[0])
        ts = [threading.Thread(target=add, args=(i,)) for i in range(8)]
        for t in ts: t.start()
        for t in ts: t.join()
        self.assertEqual(results, [200] * 8)
        with open(os.path.join(WORK, "devagent.json")) as f:
            cfg = json.load(f)
        self.assertEqual(len(cfg["boards"]), 9)
        self.assertEqual([n for n in os.listdir(WORK) if n.startswith("devagent.json.")], [], "temp files left")
        for i in range(8):
            self.assertEqual(req("DELETE", "/boards?id=b%d" % i)[1], {"removed": True})
        self.assertEqual(len(req("GET", "/boards")[1]), 1)

    def test_editing_nothing_changes_nothing(self):
        """POST /boards with just the id (the client's bare `board`) must not rebuild the board:
        it used to close the console and stop openocd for a no-op edit."""
        status, before = req("GET", "/boards")
        fake = next(b for b in before if b["id"] == "fake")
        req("POST", API + "/console", b"\x03")
        time.sleep(0.3)
        status, tail = req("GET", API + "/console?since=0")
        status, j = req("POST", "/boards", json.dumps({"id": "fake"}).encode())
        self.assertEqual(status, 200)
        self.assertEqual({k: j[k] for k in fake if k in j}, {k: fake[k] for k in fake if k in j})
        status, again = req("GET", API + "/console?since=0")
        self.assertGreaterEqual(again["end"], tail["end"], "a rebuilt board restarts its "
                                "console at 0 - the offsets must not go backwards")

    def test_note_is_left_read_replaced_and_removed(self):
        """A board's note says who is working on it. It is free text with an age: leaving one
        returns the note it replaced, it shows in /boards, and it refuses nothing."""
        self.assertEqual(req("GET", API + "/note")[1]["note"], None)
        status, j = req("POST", API + "/note", "  heap bench,\n fw 565195458b ".encode())
        self.assertEqual((status, j["note"], j["replaced"]), (200, "heap bench, fw 565195458b", None))
        status, j = req("GET", API + "/note")
        self.assertEqual(j["note"], "heap bench, fw 565195458b")
        self.assertLess(j["note_age_s"], 5)
        fake = next(b for b in req("GET", "/boards")[1] if b["id"] == "fake")
        self.assertEqual(fake["note"], "heap bench, fw 565195458b")
        status, j = req("POST", API + "/note", b"x" * 500)
        self.assertEqual((len(j["note"]), j["replaced"]), (200, "heap bench, fw 565195458b"))
        self.assertEqual(req("POST", "/boards", json.dumps({"id": "fake"}).encode())[1]["note"], "x" * 200,
                         "an edit that changes nothing keeps the note")
        self.assertEqual(req("GET", API + "/files")[0], 200, "a note refuses nothing")
        status, j = req("DELETE", API + "/note")
        self.assertEqual((status, j["note"], j["replaced"]), (200, None, "x" * 200))
        self.assertEqual(req("GET", "/boards/nosuch/api/note")[0], 404)

    def test_a_new_token_keeps_the_boards(self):
        """The file used to be written with the new token before its boards were read: gone at the
        next start."""
        with tempfile.TemporaryDirectory() as d:
            for name in ("devagent.py", "ui.html"):
                shutil.copy(os.path.join(REPO, name), d)
            config = os.path.join(d, "devagent.json")
            with open(config, "w") as f:
                json.dump({"token": "old", "boards": [{"id": "kept", "path": "/nonexistent"}]}, f)
            port = free_port()
            p = subprocess.Popen([sys.executable, os.path.join(d, "devagent.py"), "--port", str(port), "--token", "new"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, cwd=d)
            try:
                for _ in range(50):
                    time.sleep(0.2)
                    with open(config) as f:
                        c = json.load(f)
                    if c["token"] == "new":
                        break
            finally:
                p.terminate(); p.wait(timeout=10)
            self.assertEqual((c["token"], [b["id"] for b in c["boards"]]), ("new", ["kept"]))

    def test_two_boards_need_a_name(self):
        req("POST", "/boards", b'{"id":"b2","path":"/nonexistent/b2"}')
        try:
            status, j = req("GET", "/api/info")
            self.assertEqual(status, 404); self.assertIn("b2, fake", j["error"])
            self.assertEqual(req("GET", API + "/info")[1]["id"], "fake")
            self.assertEqual(req("GET", "/boards/b2/api/files")[0], 503)      # its drive is not there
            self.assertIn("files", req("GET", "/boards/b2/api/info")[1]["can"], "can is what is set up")
        finally:
            req("DELETE", "/boards?id=b2")

    def test_index_as_digit_string(self):
        status, j = req("POST", "/boards", b'{"id":"fake","index":"3"}')
        self.assertEqual((status, j["index"]), (200, 3))
        req("POST", "/boards", b'{"id":"fake","index":0}')

    def test_drive_with_another_uid_is_not_ours(self):
        boot = os.path.join(BOARD.drive, "boot_out.txt")
        with open(boot, "w") as f:
            f.write(BOOT_OUT % "0BADF00D99")
        try:
            for _ in range(30):
                time.sleep(0.2)
                if req("GET", "/boards")[1][0]["drive"] is None:
                    break
            status, b = req("GET", "/boards")
            self.assertIsNone(b[0]["drive"]); self.assertTrue(b[0]["drive_problem"])
            self.assertEqual(req("PUT", API + "/file?path=x.txt", b"hi")[0], 503)
            self.assertEqual(req("GET", API + "/files")[0], 503)
        finally:
            with open(boot, "w") as f:
                f.write(BOOT_OUT % UID)
        for _ in range(30):
            time.sleep(0.2)
            if req("GET", "/boards")[1][0]["drive"]:
                break
        self.assertEqual(req("GET", API + "/files")[0], 200)

    def test_a_drive_letter_another_board_used_to_have(self):
        import devagent
        with tempfile.TemporaryDirectory() as d:
            x, y = os.path.join(d, "x"), os.path.join(d, "y")
            for path, uid in ((x, "BBB"), (y, "AAA")):
                os.mkdir(path)
                with open(os.path.join(path, "boot_out.txt"), "w") as f:
                    f.write(BOOT_OUT % uid)
            saved = devagent.circuitpy_drives, devagent.save_config, devagent.drive_check, dict(devagent.BOARDS)
            devagent.circuitpy_drives, devagent.save_config = lambda: [x, y], lambda: None
            devagent.drive_check = lambda path: None
            a, b = devagent.Board(id="a", path=x, uid="AAA"), devagent.Board(id="b", path=y, uid="BBB")
            devagent.BOARDS.clear(); devagent.BOARDS.update(a=a, b=b)
            try:
                a.relink(); b.relink()
                self.assertEqual((a.path, b.path), (y, x))
            finally:
                devagent.circuitpy_drives, devagent.save_config, devagent.drive_check = saved[:3]
                devagent.BOARDS.clear(); devagent.BOARDS.update(saved[3])

    def test_a_port_that_is_another_board_now_is_not_opened(self):
        """After a restart the host numbers its ports anew: two boards may find each other's."""
        import devagent
        from types import SimpleNamespace as Port
        opened = []
        saved = devagent.comports, devagent.save_config, devagent.serial, dict(devagent.BOARDS)
        devagent.comports = lambda: [Port(device="P1", serial_number="BBB"), Port(device="P2", serial_number="AAA")]
        devagent.save_config = lambda: None
        devagent.serial = Port(Serial=lambda port, *a, **k: opened.append(port) or Port(is_open=True, close=lambda: None))
        a, b = devagent.Board(id="a", port="P1", uid="AAA"), devagent.Board(id="b", port="P2", uid="BBB")
        devagent.BOARDS.clear(); devagent.BOARDS.update(a=a, b=b)
        try:
            self.assertIsNone(a.open_serial()); self.assertIn("another board", a.ser_error)
            self.assertEqual(opened, [])
            a.relink(); b.relink()
            self.assertEqual((a.port, b.port), ("P2", "P1"), "each follows its own UID")
            self.assertIsNotNone(a.open_serial()); self.assertIsNotNone(b.open_serial())
            self.assertEqual(opened, ["P2", "P1"])
        finally:
            devagent.comports, devagent.save_config, devagent.serial = saved[:3]
            devagent.BOARDS.clear(); devagent.BOARDS.update(saved[3])

    def test_parse_add(self):
        import devagent
        self.assertEqual(devagent.parse_add(r"jam path=O:\ port=COM4 ocd=rp2350")["ocd"], "rp2350")
        self.assertEqual(devagent.parse_add("pico port=/dev/ttyACM0")["port"], "/dev/ttyACM0")
        for bad in (r"jam:O:\:COM4", "jam foo=1", "path=x"):
            with self.assertRaises(ValueError, msg=bad):
                devagent.parse_add(bad)


class Probe(unittest.TestCase):
    """The OpenOCD half with nothing plugged in: which build a config asks for, where the ESP
    one is found, and how a board says WHICH probe is its own."""

    def test_a_config_names_the_openocd_that_knows_it(self):
        import devagent
        self.assertEqual(devagent.OCD_CFGS["rp2040"].build, "arm")
        self.assertEqual(devagent.OCD_CFGS["esp32s3"].build, "esp")
        self.assertIn("esp_usb_jtag", devagent.OCD_CFGS["esp32c6"].interface)

    def test_the_esp_openocd_is_found_where_the_idf_puts_it(self):
        import devagent
        name = "openocd.exe" if os.name == "nt" else "openocd"
        with tempfile.TemporaryDirectory() as root:
            binary = os.path.join(root, "tools", "openocd-esp32", "v0.12.0-esp32-20260304",
                                  "openocd-esp32", "bin", name)
            os.makedirs(os.path.dirname(binary))
            open(binary, "w").close()
            cached, tools, scripts = (devagent._OPENOCD_ESP, os.environ.get("IDF_TOOLS_PATH"),
                                      os.environ.pop("OPENOCD_SCRIPTS", None))
            devagent._OPENOCD_ESP = ()
            os.environ["IDF_TOOLS_PATH"] = root
            try:
                self.assertEqual(devagent.find_openocd_esp(), binary)
            finally:
                devagent._OPENOCD_ESP = cached
                os.environ.pop("IDF_TOOLS_PATH", None)
                if tools is not None:
                    os.environ["IDF_TOOLS_PATH"] = tools
                if scripts is not None:
                    os.environ["OPENOCD_SCRIPTS"] = scripts

    def test_missing_openocd_says_how_to_get_it(self):
        import devagent
        self.assertIn("idf_tools", devagent.ocd_missing(os.path.join(WORK, "nope"), "esp"))
        self.assertIsNone(devagent.ocd_missing(sys.executable, "arm"))

    def test_a_board_can_say_which_probe_is_its_own(self):
        import devagent
        board = devagent.Board(id="x", ocd="esp32s3", ocd_serial="30:30:F9:01:02:03")
        self.assertEqual(board.ocd_select(), ["-c", "adapter serial 30:30:F9:01:02:03"])
        self.assertEqual(devagent.Board(id="x", ocd="esp32s3").ocd_select(), [])
        with self.assertRaises(ValueError):
            devagent.Board(id="x", ocd_serial="two words")

    def test_the_built_in_jtags_come_from_the_port_list(self):
        import devagent
        from types import SimpleNamespace as Port
        saved, devagent.comports = devagent.comports, lambda: [
            Port(vid=0x303A, pid=0x1001, serial_number="60:55:F9:57:FE:A8"),
            Port(vid=0x239A, pid=0x811E, serial_number="F412FA596AD4"), Port(vid=None, pid=None, serial_number=None)]
        try:
            self.assertEqual(devagent.esp_jtag_serials(), ["60:55:F9:57:FE:A8"])
        finally:
            devagent.comports = saved

    def test_the_registry_takes_an_esp_config(self):
        body = b'{"id":"espx","path":"/nonexistent/espx","ocd":"esp32c6","ocd_serial":"30:30:F9:01"}'
        status, j = req("POST", "/boards", body)
        self.assertEqual((status, j["ocd"], j["ocd_serial"]), (200, "esp32c6", "30:30:F9:01"))
        self.assertEqual(req("DELETE", "/boards?id=espx")[0], 200)

    def test_discover_says_which_openocd_each_kind_would_run(self):
        status, d = req("GET", "/discover", timeout=60)
        self.assertEqual(status, 200)
        self.assertIn("esp32s3", d["openocd_cfgs"])
        for build in ("arm", "esp"):
            self.assertIn("bin", d["openocd"][build])
            self.assertIn("found", d["openocd"][build])
        self.assertIsInstance(d["esp_jtag"], list)


@unittest.skipIf(shutil.which("ffmpeg") is None, "ffmpeg not installed")
class Capture(unittest.TestCase):
    def ffmpeg_children(self):
        if shutil.which("pgrep") is None:
            return None
        r = subprocess.run(["pgrep", "-P", str(AGENT.pid), "ffmpeg"], capture_output=True, text=True)
        return r.stdout.split()

    def test_display_is_the_labs_kind_of_png(self):
        """cpapi reads it with no library: 8-bit RGB, unfiltered."""
        import cpapi
        status, data = req("GET", API + "/display?device=test", raw=True, timeout=60)
        self.assertEqual(status, 200)
        p = cpapi.Picture.from_png(data)
        self.assertEqual((p.width, p.height), (640, 480)); self.assertGreater(len(p.count_colors()), 4)
        time.sleep(1.0)
        self.assertFalse(self.ffmpeg_children(), "ffmpeg still running after the picture")
        self.assertEqual(req("GET", API + "/display?device=test", raw=True, timeout=60)[0], 200)
        self.assertEqual(req("GET", API + "/display?device=test&name=OLED")[0], 404)

    def test_bad_device_is_502(self):
        status, j = req("GET", API + "/display?device=/dev/video99", timeout=60)
        self.assertEqual(status, 502); self.assertIn("error", j)


class Client(unittest.TestCase):
    def setUp(self):
        import cpapi, devagent_client
        self.cpapi = cpapi
        self.agent = devagent_client.Agent("127.0.0.1", PORT, TOKEN)
        self.board = self.agent.board()

    def test_round_trip(self):
        self.board.write_file("a b&c.py", "OUT from file\n")
        self.assertEqual(self.board.read_file("a b&c.py"), b"OUT from file\n")
        self.assertIn("a b&c.py", [r["path"] for r in self.board.list_files()])
        self.board.delete_file("a b&c.py")
        self.assertEqual(self.board.info()["id"], "fake")
        self.assertIn("i2c", [s["id"] for s in self.agent.snippets()])

    def test_put_tree(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "lib"))
            for n in ("code.txt", "lib/x.py"):
                open(os.path.join(d, n), "w").close()
            self.assertEqual(sorted(self.board.put_tree(d, "up")), ["up/code.txt", "up/lib/x.py"])
        self.assertEqual([r["path"] for r in self.board.list_files("up", recursive=True)],
                         ["up/code.txt", "up/lib", "up/lib/x.py"])
        self.board.delete_file("up", recursive=True)

    def test_errors_are_exceptions_with_status(self):
        with self.assertRaises(self.cpapi.ApiError) as cm:
            self.board.read_file("nope.py")
        self.assertEqual(cm.exception.status, 404)
        import devagent_client
        with self.assertRaises(OSError):
            devagent_client.Agent("127.0.0.1", free_port()).boards()

    def test_cli(self):
        cli = [sys.executable, os.path.join(REPO, "devagent_client.py"), "--port", str(PORT), "--token", TOKEN]
        def run(*args):
            return subprocess.run(cli + list(args), capture_output=True, text=True, timeout=30)
        r = run("list")
        self.assertEqual(r.returncode, 0, r.stderr); self.assertIn("boot_out.txt", r.stdout)
        r = run("get", "nope.py")
        self.assertEqual(r.returncode, 1); self.assertIn("404", r.stderr)
        r = run("--port", str(free_port()), "health")
        self.assertEqual(r.returncode, 69); self.assertIn("unreachable", r.stderr)
        self.assertEqual(run("frobnicate").returncode, 64)
        self.assertEqual(run("get").returncode, 64)
        self.assertEqual(run("--version").returncode, 0)
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "x.txt"), "wb") as f:
                f.write(b"one")
            for put, at in ((["put", os.path.join(d, "x.txt"), "cli/"], "cli/x.txt"),
                            (["puttree", d, "cli/old"], "cli/old/x.txt"), (["puttree", d], "x.txt")):
                r = run(*put)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(run("get", at).stdout, "one", put)
        new, old = run("list", "cli", "--recursive"), run("list", "--dir", "cli", "--recursive")
        self.assertIn("cli/old/x.txt", new.stdout); self.assertEqual(new.stdout, old.stdout)
        self.assertEqual(run("rmdir", "cli").returncode, 1)
        self.assertEqual((run("rmdir", "cli", "--recursive").returncode, run("rm", "x.txt").returncode), (0, 0))
        r = run("read", "--ms", "300")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = run("tail", "--from", "0")
        self.assertIn("next offset", r.stderr)
        r = run("note", "a test"); self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("a test", run("boards").stdout); self.assertEqual(run("note", "clear").returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

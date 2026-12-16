"""The part of the control API that the lab and a real board behind a dev agent answer alike: the
same checks on both, through cpapi.

    python3 test_contract.py /path/to/circuitpython
    CIRCUITPY_API_TOKEN=... python3 test_contract.py http://HOST:8100/boards/ID/

On a board it writes code.py and the folder contract/ and deletes the folder at the end. cp-devagent
has a copy of this file: it needs only cpapi.py, beside it or in ../tools.
"""

import hashlib, os, sys, tempfile, time

T = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [T, os.path.join(T, "..", "tools"), os.path.join(T, "..")]
from cpapi import ApiError, Board, CircuitPythonError

TARGET = sys.argv[1]
LAB = not TARGET.startswith("http://")
LOOP = 'import time\nprint("Hello")\nwhile True:\n    time.sleep(0.05)\n'


def check(name, ok, detail=""):
    print(
        ("PASS " if ok else "FAIL ") + name + ("" if ok else "  " + ascii(detail)[-500:]),
        flush=True,
    )


def status_of(call, *args, **kw):
    """The HTTP status call is refused with, or what it returned."""
    try:
        return call(*args, **kw)
    except ApiError as e:
        return e.status


def error_of(code, **kw):
    try:
        return b.exec(code, **kw)
    except CircuitPythonError as e:
        return e.error


def seen(text, timeout=20):
    try:
        b.wait(text, timeout)
        return True
    except TimeoutError as e:
        return str(e)


if LAB:
    drive = os.path.join(tempfile.mkdtemp(), "CIRCUITPY")
    os.makedirs(drive)
    open(os.path.join(drive, "code.py"), "w").write(LOOP)
    b = Board.launch(os.path.abspath(TARGET), drive)
    # A reload asked for before code.py runs starts it once, with nothing left over for later.
    b.reload()
    b.wait("Hello", 10)
    time.sleep(1)
    b.skip()
    b.interrupt()
    b.wait("Press any key", 10)
    check("a reload at the start leaves no Ctrl-D behind", seen("soft reboot", 1.5) is not True)
else:
    b = Board.attach(TARGET, os.environ.get("CIRCUITPY_API_TOKEN", ""))

try:
    info = b.info()
    can = info.get("can") or []
    check(
        "info: the API's version, the target and what it can",
        info.get("api_version") == 1
        and info.get("target") == ("lab" if LAB else "board")
        and {"console", "exec", "interrupt", "reload", "files"} <= set(can)
        and "boot" in info
        and "drive" in info,
        info,
    )
    for part, path in (
        ("state", "/api/state"),
        ("heap", "/api/heap"),
        ("display", "/api/display"),
    ):
        if part not in can:
            check("%s is not in can: 404" % part, status_of(b.request, "GET", path) == 404)

    # A file written and started
    r = b.write_file("code.py", LOOP, reload=True)
    check(
        "write_file: the size and the hash of what is on the drive",
        r["size"] == len(LOOP) and r["sha256"] == hashlib.sha256(LOOP.encode()).hexdigest(),
        r,
    )
    ran = seen("Hello")
    check("reload=True starts it", ran is True, ran)
    time.sleep(2.5)
    out = b.read()
    check("reload=True starts it once", "soft reboot" not in out and "Hello" not in out, out)
    check("status while it runs", b.info()["status"] == "code.py", b.info())
    check("exec while it runs: 409", status_of(b.run, "1") == 409)

    # The REPL
    check("interrupt=True stops it", b.eval("6 * 7", interrupt=True) == "42")
    check("status in the REPL", b.info()["status"] == "REPL", b.info())
    out = b.exec("print('a'); print('b')")
    check("what it printed", out.split() == ["a", "b"], out)
    b.exec("x = [1, 2]")
    check("variables last", b.eval("x") == "[1, 2]")
    check("the last line's value", b.eval("y = 5\nfor _ in range(3):\n    y += 1\ny") == "8")
    text = "'it\\'s \"žluť\" \\n\\\\'"
    check(
        "quotes, unicode and a newline", "lu" in b.eval(text) and b.eval(text).endswith("\\n\\\\'")
    )
    out = b.exec("print('žluť \U0001f40d')").strip()
    check("printed unicode", out == "žluť \U0001f40d", out)
    out = error_of("def f():\n    return 1/0\nf()")
    check(
        "an exception, with its traceback", "ZeroDivisionError" in out and "Traceback" in out, out
    )
    out = error_of("import time\nwhile True:\n    time.sleep(0.05)", timeout=1)
    check("a timeout stops it", out == "timeout", out)
    check("and the variables are still there", b.eval("x") == "[1, 2]")
    for size in (1000, 4000):
        source = "".join("v%d = %d\n" % (k % 10, k) for k in range(size // 9)) + "v1 + 0"
        want = str(max(k for k in range(size // 9) if k % 10 == 1))
        out = b.eval(source, timeout=30)
        check("%d characters of code" % len(source), out == want, out)
    out = b.exec("for i in range(300):\n    print('%03d' % i + 'x' * 47)", timeout=60)
    check(
        "15 kB of output",
        len(out.split()) == 300 and out.split()[-1] == "299" + "x" * 47,
        len(out),
    )
    b.skip()
    b.write("print('typed', 1 + 1)\r")
    out = seen("typed 2")
    check("console input, and a wait for the answer", out is True, out)
    out = b.console(since=b.offset, wait="never there", timeout=0.5)
    check("a wait that ends without the text", out["matched"] is False, out)

    # Files
    b.write_file("contract/deep/data.bin", bytes(range(256)) * 20)
    check(
        "a file's bytes come back",
        b.read_file("contract/deep/data.bin") == bytes(range(256)) * 20,
    )
    b.write_file("contract/a b.txt", "žluť")
    check("text goes as UTF-8", b.read_file("contract/a b.txt") == "žluť".encode())
    b.write_file("contract/empty.txt", b"")
    check("an empty file", b.read_file("contract/empty.txt") == b"")
    check(
        "the program sees it",
        b.eval("len(open('/contract/deep/data.bin', 'rb').read())", interrupt=True) == "5120",
    )
    flat = [(e["path"], e["dir"], e["size"]) for e in b.list_files("contract")]
    check(
        "a folder's list, sorted, the paths from the root",
        flat
        == [
            ("contract/a b.txt", False, 6),
            ("contract/deep", True, 0),
            ("contract/empty.txt", False, 0),
        ],
        flat,
    )
    deep = [e["path"] for e in b.list_files("contract", recursive=True)]
    check("recursive: what is in its folders too", "contract/deep/data.bin" in deep, deep)
    check("the root's list", "code.py" in [e["path"] for e in b.list_files()])
    b.make_dir("contract/one/two")
    b.make_dir("contract/one/two")
    check(
        "make_dir, with the folders above",
        "contract/one/two" in [e["path"] for e in b.list_files("contract/one")],
    )
    check("a missing file: 404", status_of(b.read_file, "contract/none.txt") == 404)
    check("a missing folder: 404", status_of(b.list_files, "contract/none") == 404)
    check("deleting what is not there: 404", status_of(b.delete_file, "contract/none.txt") == 404)
    check("a file over a folder: 409", status_of(b.write_file, "contract/deep", "x") == 409)
    check("out of the drive: 400", status_of(b.read_file, "../secret") == 400)
    check(
        "out of the drive, a write: 400", status_of(b.write_file, "contract/../../x", "x") == 400
    )
    check("no path: 400", status_of(b.write_file, "", "x") == 400)
    check("a folder that is not empty: 409", status_of(b.delete_file, "contract") == 409)
    b.delete_file("contract/empty.txt")
    check("a deleted file is gone", status_of(b.read_file, "contract/empty.txt") == 404)

    # run_file
    out, stopped = b.run_file("print('one')\nprint('two')\n", timeout=30)
    check(
        "run_file to its end",
        stopped == "Code done running." and "one\r\ntwo" in out,
        (out, stopped),
    )
    out, stopped = b.run_file(
        "import time\nprint('say ~~END~~ here')\nprint('~~END~~')\nwhile True:\n    time.sleep(1)\n",
        timeout=30,
    )
    check(
        "run_file to ~~END~~ on a line of its own",
        stopped == "~~END~~" and "here" in out,
        (out, stopped),
    )
    out, stopped = b.run_file(
        "import time\nprint('on')\ntime.sleep(60)\n", timeout=4 if LAB else 12
    )
    check("run_file that does not end", stopped == "timeout" and "on" in out, (out, stopped))

    # Asked for while the last reload is still under way
    b.write_file("code.py", LOOP, reload=True)
    check("exec right after a write with reload", b.eval("5 * 5", interrupt=True) == "25")
    b.reload()
    check("exec right after a reload", b.eval("5 * 6", interrupt=True) == "30")
    b.reload()
    b.skip()
    b.reload()
    ran = seen("Hello")
    check("a reload right after a reload", ran is True, ran)

    # A program that takes the title away: the status is not known, exec finds out itself
    b.run_file(
        "import supervisor, time\nsupervisor.status_bar.console = False\nprint('~~END~~')\n"
        "while True:\n    time.sleep(0.05)\n",
        timeout=30,
    )
    time.sleep(0.5)
    check("no title: status is None", b.info()["status"] is None, b.info())
    check("no title, a program running: 409", status_of(b.run, "1") == 409)
    check("no title, interrupt=True", b.eval("6 * 7", interrupt=True) == "42")
    check("no title, at the REPL", b.eval("7 * 7") == "49")
    b.reload()
    ran = seen("~~END~~\r")
    check("no title, reload", ran is True, ran)
    check("no title, exec in a new VM", b.eval("8 * 8", interrupt=True) == "64")
    b.exec("import supervisor\nsupervisor.status_bar.console = True")
    time.sleep(0.5)
    check("the title back, the status too", b.info()["status"] == "REPL", b.info())
finally:
    try:
        b.run("None", interrupt=True)
        b.delete_file("contract", recursive=True)
        check("a folder deleted with its files", status_of(b.list_files, "contract") == 404)
        b.write_file("code.py", 'print("Hello World!")\n', reload=True)
    finally:
        b.close()
print("DONE")

#!/usr/bin/env python3
"""The files devagent shares with CP Desktop Lab: the client, the MCP server and the test of the
API both answer. The lab's repository is their source; here are exact copies, so that devagent
works on its own. Never edit them here.

    python tools/sync_lab.py check LAB       LAB: a clone of MakerClassCZ/cp-desktop-lab
    python tools/sync_lab.py apply LAB

check says which copies differ and exits 1. apply copies them and writes the lab's commit into
tools/lab.commit; the lab's working tree must have them committed."""
import os
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = {"tools/cpapi.py": "cpapi.py", "tools/cp_mcp.py": "cp_mcp.py",
         "tests/test_contract.py": "tests/test_contract.py"}


def read(path):
    with open(path, "rb") as f:
        return f.read().replace(b"\r\n", b"\n")


def main(argv):
    if len(argv) != 2 or argv[0] not in ("check", "apply"):
        sys.stderr.write(__doc__ + "\n")
        return 64
    port = os.path.join(argv[1], "ports", "desktop")
    if not os.path.isdir(port):
        sys.stderr.write("no ports/desktop in %s\n" % argv[1])
        return 64
    differ = [(a, b) for a, b in FILES.items()
              if not os.path.exists(os.path.join(REPO, b)) or read(os.path.join(port, a)) != read(os.path.join(REPO, b))]
    if argv[0] == "check":
        for a, b in differ:
            print("%s differs from the lab's %s" % (b, a))
        print("%d of %d differ" % (len(differ), len(FILES)) if differ else "all the same")
        return 1 if differ else 0

    def git(*args):
        return subprocess.run(["git", "-C", port] + list(args), stdout=subprocess.PIPE, check=True).stdout.decode().strip()
    if git("status", "--porcelain", "--", *FILES):
        sys.stderr.write("the lab has uncommitted changes in these files: commit them first\n")
        return 1
    for a, b in FILES.items():
        with open(os.path.join(REPO, b), "wb") as f:
            f.write(read(os.path.join(port, a)))
    with open(os.path.join(REPO, "tools", "lab.commit"), "w", newline="\n") as f:
        f.write(git("log", "-1", "--format=%H", "--", *FILES) + "\n")
    print("copied %d files, %d of them changed" % (len(FILES), len(differ)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

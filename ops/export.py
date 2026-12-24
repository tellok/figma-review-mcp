"""Stream one verified private comparison export to a new file on the workstation."""

import argparse
import getpass
import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path

READER = """
import http.client, socket, sys, shutil
class IPC(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(60)
        self.sock.connect('/ipc/snapshot.sock')
conn=IPC('localhost')
conn.request('GET','/snapshot',headers={'Authorization':'Bearer '+sys.stdin.readline().strip()})
r=conn.getresponse()
if r.status!=200:sys.exit('Expired or invalid ticket')
shutil.copyfileobj(r,sys.stdout.buffer)
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    parser.add_argument("sha256")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.host):
        parser.error("Expected an SSH alias")
    if not re.fullmatch(r"[0-9a-f]{64}", args.sha256):
        parser.error("Expected export SHA256")
    import shlex

    cmd = shlex.join(
        ["docker", "exec", "-i", "figma-snapshot-worker", "python", "-c", READER]
    )
    ticket = getpass.getpass("Private export ticket: ")
    with tempfile.NamedTemporaryFile(dir=args.output.parent) as f:
        subprocess.run(
            ["ssh", "-o", "BatchMode=yes", args.host, cmd],
            input=ticket.encode(),
            stdout=f,
            check=True,
        )
        f.seek(0)
        if hashlib.file_digest(f, "sha256").hexdigest() != args.sha256:
            raise ValueError("Export verification failed")
        os.link(f.name, args.output)


if __name__ == "__main__":
    main()

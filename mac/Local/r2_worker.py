"""Credential-free pipe relay launched by the desktop Blood engine."""

import os
import select
import socket
import sys


def relay(uri):
    if not uri.startswith("s3://") or "\n" in uri or "\r" in uri:
        return 1
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.connect(os.environ["ASTRA_R2_SOCKET"])
        peer.sendall(uri.encode("ascii") + b"\n")
        if peer.recv(1) != b"+":
            return 1
        # Forward the original binary protocol without buffering whole packs.
        # Also notice gateway shutdown while Blood is idle with a pinned reader.
        inputs = [0, peer]
        while True:
            ready, _, _ = select.select(inputs, [], [])
            if peer in ready:
                data = peer.recv(65536)
                if not data:
                    return 0
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            if 0 in ready:
                data = os.read(0, 65536)
                if data:
                    peer.sendall(data)
                else:
                    inputs.remove(0)
                    peer.shutdown(socket.SHUT_WR)


if __name__ == "__main__":
    try:
        sys.exit(relay(sys.argv[1]))
    except (OSError, ValueError, LookupError):
        sys.exit(1)

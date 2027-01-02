"""Run a helper program with a limit on its time and on the output kept in memory."""

from __future__ import annotations

import os
import signal
import subprocess
import threading

MAX_OUTPUT = 16 * 1024 * 1024


class OutputTooLarge(subprocess.SubprocessError):
    """The program wrote more than the limit and was stopped."""


def run(argv, *, input="", timeout, limit=MAX_OUTPUT, check=False):
    """Like subprocess.run(capture_output=True, text=True), but never holds more than `limit` bytes.

    Its error output is dropped. At the limit or the timeout the program is killed together with the
    children it started.
    """
    expired = threading.Event()
    with subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    ) as child:

        def kill():
            if child.returncode is None:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass

        def expire():
            expired.set()
            kill()

        def feed():
            try:
                with child.stdin as pipe:
                    pipe.write(input.encode("utf-8", "replace"))
            except OSError:  # the program ended or does not read its input
                pass

        timer = threading.Timer(timeout, expire)
        writer = threading.Thread(target=feed, daemon=True)
        timer.daemon = True
        timer.start()
        writer.start()
        try:
            output = child.stdout.read(limit + 1)
            if len(output) > limit:
                raise OutputTooLarge(f"more than {limit} bytes of output")
            writer.join()  # before wait(): until then the time limit can still end the whole group
            child.wait()
        finally:
            kill()
            timer.cancel()
            writer.join()
    if expired.is_set():
        raise subprocess.TimeoutExpired(argv, timeout)
    done = subprocess.CompletedProcess(argv, child.returncode, output.decode("utf-8", "replace"))
    if check:
        done.check_returncode()
    return done

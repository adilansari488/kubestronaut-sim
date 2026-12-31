"""Bound host CLI work, including commands that never print a newline."""

import os
import selectors
import signal
import subprocess
import time

MAX_OUTPUT = 512 * 1024
COMMAND_TIMEOUT = 120


class CommandLimit(Exception):
    pass


def run(cmd, *, client=None, stdin=subprocess.DEVNULL, on_line=None,
        timeout=None, env=None, stopping=None):
    """Capture both pipes under one budget. Stream merged lines for exec."""
    deadline = time.monotonic() + (COMMAND_TIMEOUT if timeout is None else timeout)
    stderr = subprocess.STDOUT if on_line else subprocess.PIPE
    # A resource script launched inside a managed shell must stay in
    # that shell's process group so a disconnect also stops its CLI.
    nested = os.environ.get("SIM_KIAC_MANAGED") == "1" and client is None
    with selectors.DefaultSelector() as events, subprocess.Popen(
        cmd, stdin=stdin, stdout=subprocess.PIPE, stderr=stderr, env=env,
        start_new_session=not nested,
    ) as proc:
        try:
            if client is not None:
                # One request per connection. After the body, EOF or extra
                # input both mean we should stop work for this connection.
                events.register(client, selectors.EVENT_READ)
            out, err = bytearray(), bytearray()
            events.register(proc.stdout, selectors.EVENT_READ, out)
            if proc.stderr:
                events.register(proc.stderr, selectors.EVENT_READ, err)
            line_start = 0
            pipes = 2 if proc.stderr else 1
            while pipes or proc.poll() is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise CommandLimit("command timed out")
                if stopping is not None and stopping.is_set():
                    raise ConnectionAbortedError()
                for key, _ in events.select(min(remaining, 0.1)):
                    if key.fileobj is client:
                        raise ConnectionAbortedError()
                    chunk = os.read(key.fd, 16384)
                    if not chunk:
                        events.unregister(key.fileobj)
                        key.fileobj.close()
                        pipes -= 1
                        continue
                    if len(out) + len(err) + len(chunk) > MAX_OUTPUT:
                        raise CommandLimit("command output limit exceeded")
                    offset = len(out)
                    key.data.extend(chunk)
                    if on_line:
                        end = out.find(b"\n", offset)
                        while end != -1:
                            if time.monotonic() >= deadline:
                                raise CommandLimit("command timed out")
                            on_line(out[line_start:end].rstrip(b"\r").decode(errors="replace"))
                            line_start = end + 1
                            end = out.find(b"\n", line_start)
            if on_line and line_start < len(out):
                on_line(out[line_start:].decode(errors="replace"))
            return subprocess.CompletedProcess(cmd, proc.returncode,
                                               out.decode(errors="replace"),
                                               err.decode(errors="replace"))
        except BaseException:
            # A CLI can leave helpers holding its pipes. Reap the leader
            # via Popen's context manager even on a failed socket write.
            try:
                if nested:
                    proc.kill()
                elif proc.returncode is None:
                    os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise

"""Standard streams for unprivileged commands inside the UML guest."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
import subprocess


def install_links(dev):
    # A fresh devtmpfs has no udev. Resolve streams in the opening process.
    os.symlink('/proc/self/fd', dev / 'fd')
    for fd, stream in enumerate(('stdin', 'stdout', 'stderr')):
        os.symlink(f'/proc/self/fd/{fd}', dev / stream)


def run_command(args, *, uid, payload, merged, cwd, env):
    # PID 1 creates the pipes before setpriv. Only change ownership on these
    # new, private pipes so the command can reopen its streams via /dev/fd.
    with ExitStack() as files:
        def pipe():
            r, w = os.pipe()
            reader = files.enter_context(os.fdopen(r, 'rb'))
            writer = files.enter_context(os.fdopen(w, 'wb'))
            os.fchown(r, uid, uid)
            return reader, writer

        stdin, feed = pipe()
        output, stdout = pipe()
        errors, stderr = (None, stdout) if merged else pipe()
        with subprocess.Popen(args, stdin=stdin, stdout=stdout, stderr=stderr,
                              cwd=cwd, env=env, start_new_session=True) as child:
            stdin.close()
            stdout.close()
            if not merged:
                stderr.close()
            # Drain both streams while writing input, including payloads
            # larger than the kernel pipe buffer.
            with ThreadPoolExecutor(max_workers=2) as pool:
                out = pool.submit(output.read)
                err = pool.submit(errors.read) if errors else None
                try:
                    with feed:
                        feed.write(payload)
                except BrokenPipeError:
                    pass
                return subprocess.CompletedProcess(args, child.wait(), out.result(), err.result() if err else None)

"""Run a local writer and keep the inherited lock of its flow until it ends, also when dispatch is killed meanwhile.

dispatch.py starts this file as: python -I holder.py SOCKET COMMAND... with the lock as another open descriptor. The
writer gets neither of the two: a program it leaves behind would keep the flow locked."""

import json
import os
import resource
import signal
import socket
import subprocess
import sys

def main():
    with socket.socket(fileno=int(sys.argv[1])) as dispatch:
        # A dispatch killed while sending leaves broken JSON: then nothing is started.
        environment = {name.encode("latin-1"): value.encode("latin-1")
                       for name, value in json.loads(dispatch.makefile("rb").read()).items()}
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):  # sent to the group: only the writer reacts
            # A function, not SIG_IGN, which the writer would inherit; what is ignored already stays ignored for it.
            if signal.getsignal(number) != signal.SIG_IGN: signal.signal(number, lambda *_: None)
        try:
            writer = subprocess.Popen(sys.argv[2:], env=environment)
        except OSError as error:
            dispatch.sendall(json.dumps([error.errno, error.strerror, error.filename]).encode())
            return 1
    os.close(0)  # only the writer decides how long its prompt has a reader
    status = writer.wait()
    if status < 0:  # end by the same signal, without a second core file
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        if -status != signal.SIGKILL: signal.signal(-status, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_SETMASK, ())
        os.kill(os.getpid(), -status)
    return status if status >= 0 else 128 - status

if __name__ == "__main__":
    sys.exit(main())

"""
Runs the full pytest suite repeatedly, each run bounded by a hard timeout,
to look for intermittent hangs. Every run's complete output is kept; a test
that takes longer than pytest.ini's faulthandler_timeout gets all thread
stacks dumped into that output, and a run over the timeout is killed.

Usage: python tools/stress_pytest.py RUNS LOG_DIR [TIMEOUT_S] [-- extra pytest args]
Only the synthetic test fixtures are used.
"""

import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    args = sys.argv[1:]
    extra = []
    if '--' in args:
        extra = args[args.index('--') + 1:]
        args = args[:args.index('--')]
    runs, log_dir = int(args[0]), args[1]
    limit = float(args[2]) if len(args) > 2 else 150
    os.makedirs(log_dir, exist_ok=True)
    summary = []
    for run in range(1, runs + 1):
        log = os.path.join(log_dir, f'run_{run:03d}.txt')
        start = time.monotonic()
        with open(log, 'w') as out:
            proc = subprocess.Popen([sys.executable, '-X', 'faulthandler', '-m', 'pytest', '-v',
                                     '-p', 'no:cacheprovider', *extra],
                                    cwd=ROOT, stdout=out, stderr=subprocess.STDOUT)
            try:
                code = proc.wait(timeout=limit)
                result = 'ok' if code == 0 else f'exit {code}'
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                result = 'HUNG (killed)'
        line = f'run {run:3d}: {result:14s} {time.monotonic() - start:6.1f}s  {log}'
        print(line, flush=True)
        summary.append(line)
    with open(os.path.join(log_dir, 'summary.txt'), 'w') as fh:
        fh.write('\n'.join(summary) + '\n')


if __name__ == '__main__':
    main()

import argparse
import asyncio
import json
import os
import pathlib
import re
import signal
import sys

from test_guard import test_guard
from test_process import RunFailed, supervise

ROOT = pathlib.Path(__file__).resolve().parent.parent


async def run(args, directory):
    cancelled = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, 'SIGBREAK'):
        signals.append(signal.SIGBREAK)
    for sig in signals:
        signal.signal(sig, lambda *_: loop.call_soon_threadsafe(cancelled.set))
    journal = directory / 'active-run'
    if journal.exists():
        raise RunFailed(f'previous cleanup was not verified; inspect {journal} before removing it')

    # A managed run must not read the host's Hermes profile. The live
    # models.dev cache and fx rates change which rates exist, so "missing rate"
    # and provider-pricing expectations differ between CI (no profile) and a
    # machine that has one. Isolate to a scratch home unless the caller asks
    # for the live profile explicitly.
    if not os.environ.get('SPENDSENSE_TEST_LIVE_HOME'):
        home = directory / 'home'
        home.mkdir(exist_ok=True)
        os.environ['HERMES_HOME'] = str(home)
        os.environ['HERMES_MODELS_DEV_CACHE'] = str(home / 'models-dev-cache.json')

    if args.suite in ('python', 'all') and not args.test:
        # The full discovery needs the API test dependencies; a single-file run
        # (the macOS safety job runs two harness files with no requirements)
        # must not be blocked by them.
        try:
            import fastapi  # noqa: F401
            import httpx  # noqa: F401
            import jsonschema  # noqa: F401
            import cmarkgfm  # noqa: F401
        except ImportError as error:
            raise RunFailed(f'missing test dependency {error.name}; install requirements-ci.txt')

    async def execute(command, **options):
        return await supervise(command, cwd=ROOT, journal=journal, cancelled=cancelled, **options)

    if args.suite in ('python', 'all'):
        pattern = args.test or 'test_*.py'
        # Full Windows runs can exceed five minutes on hosted runners.
        # Keep the shorter limit for individual files and other platforms.
        timeout = 480 if sys.platform == 'win32' and not args.test else 300
        await execute([sys.executable, '-m', 'unittest', 'discover', '-s', 'test', '-p', pattern],
                      timeout=timeout)
    if args.suite == 'python':
        return
    for mode in ('browserless', 'browser') if args.suite == 'all' else (args.suite,):
        runner = [os.environ.get('SPENDSENSE_NODE', 'node'), 'scripts/node-tests.mjs']
        names = json.loads(await execute([*runner, '--plan', mode, *([args.test] if args.test else [])],
                                         timeout=15, capture=True))
        for name in names:
            print(f'Running {name}', flush=True)
            await execute([*runner, '--run', mode, name])
        print(f'{mode}: {len(names)} files passed', flush=True)


def main():
    parser = argparse.ArgumentParser(description='Run managed SpendSense tests')
    parser.add_argument('suite', choices=['browserless', 'browser', 'python', 'all'])
    parser.add_argument('test', nargs='?', help='exact test filename, with optional test/ prefix')
    args = parser.parse_args()
    if args.test:
        args.test = args.test.removeprefix('test/')
        pattern = r'test_\w+\.py' if args.suite == 'python' else r'[\w.-]+\.test\.mjs'
        if args.suite == 'all' or not re.fullmatch(pattern, args.test) or not (ROOT / 'test' / args.test).is_file():
            parser.error('supply an existing test filename for its suite')
    try:
        with test_guard() as directory:
            asyncio.run(run(args, directory))
    except (OSError, RuntimeError, ValueError) as error:
        print(f'SpendSense tests: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

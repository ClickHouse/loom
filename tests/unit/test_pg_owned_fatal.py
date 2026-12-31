"""Owned child tasks preserve native failures until their supervisor cleans up."""

from __future__ import annotations

import textwrap

from tests._inner_run import run_inner_cases


def test_native_failure_reaches_the_owner_after_cleanup(tmp_path) -> None:
    program = textwrap.dedent(
        """
        import asyncio
        import contextlib
        import sys
        from pathlib import Path
        from server.core import pg
        from server.core.schema import pg_migrate
        from tests._inner_run import run_each
        from tests.unit.clock_fake import ManualClock, idle_time

        path = sys.argv[1]

        def one(kind, phase):
            fatal_type = SystemExit if kind == 'SystemExit' else KeyboardInterrupt
            original = ValueError('original') if 'ordinary' in phase else fatal_type('original')
            secondary = fatal_type('cleanup')
            events = []

            class Connection:
                async def close(self, **kwargs):
                    events.append('close')
                    if phase == 'close':
                        raise original
                    if phase in {'migration_exit', 'migration_ordinary_exit'}:
                        raise secondary
                def terminate(self):
                    events.append('abort')

            conn = Connection()

            @contextlib.asynccontextmanager
            async def connect():
                try:
                    yield conn
                finally:
                    events.append('exit')
                    if phase == 'migration_exit_stall':
                        await asyncio.Future()
                    if phase in {'migration_exit', 'migration_ordinary_exit'}:
                        raise secondary

            async def fail(*args):
                events.append('work')
                raise original

            # A manual clock that moves only while every task waits: a paused process
            # cannot spend the cleanup's time before it starts. The migration cases get the
            # 50 ms release end; the close case, given 1 s, must fail at once.
            clock = ManualClock()
            pg.time = pg_migrate.time = clock

            async def main():
                pg_migrate._migrate = fail
                pg._RELEASE_TIMEOUT_S = 0.05
                started = clock()
                try:
                    if phase == 'close':
                        await pg.close_owned(conn, end=clock() + 1)
                    else:
                        await pg_migrate.migrate(Path(path), connect=connect, schema='test')
                except BaseException as error:
                    assert error is original, (type(error).__name__, events)
                    assert clock() - started <= (0 if phase == 'close' else 0.05), events
                    assert 'close' in events, events
                    if phase != 'close':
                        assert 'exit' in events, events
                        assert events.index('close') < events.index('exit'), events
                    else:
                        assert 'abort' in events, events
                    await asyncio.sleep(0)
                    return
                raise AssertionError('native failure was swallowed')

            async def on_clock():
                with idle_time(asyncio.get_running_loop(), clock):
                    await main()

            asyncio.run(on_clock())

        run_each(one, sys.argv[2:])
        """
    )
    phases = [
        "close",
        "migration",
        "migration_exit",
        "migration_ordinary_exit",
        "migration_exit_stall",
    ]
    cases = [f"{kind}-{phase}" for kind in ("SystemExit", "KeyboardInterrupt") for phase in phases]
    run_inner_cases(program, cases, str(tmp_path))


def test_actual_connection_context_keeps_first_failure_and_cleanup_end(tmp_path) -> None:
    program = textwrap.dedent(
        """
        import asyncio
        import sys
        from pathlib import Path
        import asyncpg
        from server.core import pg
        from server.core.schema import pg_migrate
        from server.router import directory
        from tests._inner_run import run_each
        from tests.unit.clock_fake import ManualClock, idle_time

        path = sys.argv[1]

        def one(context, kind, exit_behavior):
            original = {'SystemExit': SystemExit, 'KeyboardInterrupt': KeyboardInterrupt,
                        'ValueError': ValueError}[kind]('original')
            secondary = SystemExit('context failed')
            events = []

            class Connection:
                async def close(self, **kwargs):
                    events.append('close')
                    if events.count('close') > 1:
                        if exit_behavior == 'stalled':
                            await asyncio.Future()
                        raise secondary
                def terminate(self):
                    events.append('abort')

            conn = Connection()
            async def raw(*args, **kwargs):
                return conn
            async def checked(*args):
                pass
            async def fail(*args):
                raise original

            clock = ManualClock()  # as in the test above
            pg.time = pg_migrate.time = clock

            async def main():
                pg.settings.pg_dsn = "postgresql://unused/test"
                pg._check_deployment = checked
                pg.init_connection = checked
                asyncpg.connect = raw
                directory._require_dsn = lambda: 'unused-test-dsn'
                pg._RELEASE_TIMEOUT_S = 0.05
                pg_migrate._migrate = fail
                connect = None if context == 'cell' else directory._dedicated
                started = clock()
                try:
                    await pg_migrate.migrate(Path(path), connect=connect, schema='test')
                except BaseException as error:
                    assert error is original, (type(error).__name__, events)
                    assert clock() - started <= 0.05, events
                    assert events.count('close') == 2, events
                    if exit_behavior == 'stalled':
                        assert 'abort' in events, events
                    await asyncio.sleep(0)
                    return
                raise AssertionError('first migration failure was swallowed')
            async def on_clock():
                with idle_time(asyncio.get_running_loop(), clock):
                    await main()
            asyncio.run(on_clock())

        run_each(one, sys.argv[2:])
        """
    )
    kinds = ["SystemExit", "KeyboardInterrupt", "ValueError"]
    cases = [
        f"{context}-{kind}-{exit_behavior}"
        for context in ("cell", "router")
        for kind in kinds
        for exit_behavior in ("fatal", "stalled")
    ]
    run_inner_cases(program, cases, str(tmp_path))


def test_synchronous_context_exit_failure_keeps_original_migration_error(tmp_path) -> None:
    program = textwrap.dedent(
        """
        import asyncio
        import sys
        from pathlib import Path
        from server.core import pg
        from server.core.schema import pg_migrate
        from tests._inner_run import run_each
        from tests.unit.clock_fake import ManualClock, idle_time

        path = sys.argv[1]

        def one(kind):
            original = ValueError('original migration error')
            secondary = {'RuntimeError': RuntimeError, 'SystemExit': SystemExit,
                         'KeyboardInterrupt': KeyboardInterrupt}[kind]('context factory failed')
            events = []
            closes = []
            class Connection:
                async def close(self, **kwargs):
                    events.append('close')
                    closes.append(kwargs)
                def terminate(self):
                    events.append('abort')
            class Context:
                async def __aenter__(self):
                    return Connection()
                def __aexit__(self, kind, value, traceback):
                    assert value is original
                    events.append('exit')
                    raise secondary
            async def fail(*args):
                raise original

            clock = ManualClock()  # as in the tests above
            pg.time = pg_migrate.time = clock

            async def main():
                pg_migrate._migrate = fail
                pg._RELEASE_TIMEOUT_S = 0.05
                try:
                    await pg_migrate.migrate(Path(path), connect=Context, schema='test')
                except BaseException as error:
                    assert error is original, (type(error).__name__, events)
                    assert events[:2] == ['close', 'exit'], events
                    # The close gets the whole release end: none of it is spent before.
                    assert closes == [{'timeout': 0.05}], closes
                    await asyncio.sleep(0)
                    return
                raise AssertionError('migration failure was swallowed')
            async def on_clock():
                with idle_time(asyncio.get_running_loop(), clock):
                    await main()
            asyncio.run(on_clock())

        run_each(one, sys.argv[2:])
        """
    )
    run_inner_cases(program, ["RuntimeError", "SystemExit", "KeyboardInterrupt"], str(tmp_path))

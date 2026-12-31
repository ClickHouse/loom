"""Fallback abort cannot replace the owner's selected first error."""

import textwrap

from tests._inner_run import run_inner_cases


def test_actual_attach_owner_preserves_first_error_through_abort():
    program = textwrap.dedent(
        """
        import asyncio
        import sys
        from server.cli import cell_attach_pg as apg
        from server.cli import cell_control
        from server.core import pg
        from tests._inner_run import run_each
        from tests.unit.clock_fake import ManualClock, idle_time

        kinds = dict(ValueError=ValueError, RuntimeError=RuntimeError,
                     CancelledError=asyncio.CancelledError, SystemExit=SystemExit,
                     KeyboardInterrupt=KeyboardInterrupt)
        original_close = pg.close_owned
        original_wait = asyncio.wait

        def one(owner, first_kind, abort_kind):
            first = kinds[first_kind]('first')
            events = []
            deadlines = []
            class Conn:
                def is_closed(self): return False
                async def close(self, **kwargs): events.append('public close')
                def terminate(self):
                    events.append('abort')
                    if abort_kind != 'none': raise kinds[abort_kind]('secondary abort')

            # The loop, the owner's phase and the supervised work's end on a manual clock
            # that moves only while every task waits: the 1 s of each is spent by a wait
            # for it, never by the interpreter's start, the imports or a paused process.
            clock = ManualClock(t=1000.0)
            cell_control.time = apg.time = clock

            async def main():
                reaping, release, entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
                children = []
                async def work():
                    children.append(asyncio.current_task())
                    entered.set()
                    try:
                        if owner == 'native' or first_kind != 'CancelledError': raise first
                        await asyncio.Future()
                    finally:
                        if owner == 'supervise' and first_kind == 'CancelledError':
                            reaping.set()
                            await release.wait()
                async def close(conn, *, end):
                    deadlines.append(end)
                    events.append('public close')
                    if owner == 'native':
                        children.append(asyncio.current_task())
                        raise RuntimeError('secondary close')
                pg.close_owned = close
                waits = []
                async def wait(tasks, *, timeout):
                    waits.append(timeout)
                    if len(waits) == 2 and first_kind != 'CancelledError':
                        # Inject a second signal specifically during finalization.
                        reaping.set()
                        await release.wait()
                    return await original_wait(tasks, timeout=timeout)
                if owner == 'supervise': asyncio.wait = wait
                started = clock()
                end = started + 1
                owned = cell_control.Owner()
                owned.conn = Conn()
                async def operation():
                    try:
                        if owner == 'native':
                            result = await cell_control.captured(
                                lambda: owned.call(work, total_s=1)
                            )
                            if isinstance(result, cell_control.Fatal): raise result.error
                        else:
                            await apg.supervise(Conn(), work(), end=end)
                    except BaseException as error:
                        if first_kind == 'CancelledError' and owner == 'supervise':
                            assert isinstance(error, asyncio.CancelledError)
                            assert error.args == ('first',)
                        else:
                            assert error is first, (type(error).__name__, events)
                        return
                    raise AssertionError('first error was swallowed')
                try:
                    task = asyncio.create_task(apg._work_result(operation))
                    if owner == 'supervise':
                        await entered.wait()
                        if first_kind == 'CancelledError': task.cancel('first')
                        await reaping.wait()
                        task.cancel('second')
                    result = await task
                    if isinstance(result, apg._Interrupted): raise result.error
                    assert events.count('abort') == 1, events
                    assert events.index('public close') < events.index('abort'), events
                    expected_end = owned.phase_end if owner == 'native' else end
                    assert expected_end == started + 1, (expected_end, started)
                    assert deadlines == [expected_end], deadlines
                    if owner == 'native': assert owned.close_end == owned.phase_end
                    # The wait for the work ends a quarter of the 1 s before the end,
                    # and the wait for the cancelled work runs to the end itself.
                    if owner == 'supervise': assert waits == [0.75, 1.0], waits
                finally:
                    pg.close_owned = original_close
                    asyncio.wait = original_wait
                    release.set()
                    await asyncio.gather(*children, return_exceptions=True)
                    assert all(child.done() and not child._log_traceback for child in children)

            async def on_clock():
                with idle_time(asyncio.get_running_loop(), clock):
                    await main()

            asyncio.run(on_clock())

        run_each(one, sys.argv[1:])
        """
    )
    firsts = ["ValueError", "CancelledError", "SystemExit", "KeyboardInterrupt"]
    aborts = ["none", "RuntimeError", "CancelledError", "SystemExit", "KeyboardInterrupt"]
    run_inner_cases(
        program,
        [
            f"{owner}-{first}-{abort}"
            for owner in ("native", "supervise")
            for first in firsts
            for abort in aborts
        ],
    )

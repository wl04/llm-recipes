"""Only the visible view can own a read. Commands use a separate worker group."""

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from textual.app import App, SuspendNotSupported
from textual.timer import Timer
from textual.worker import Worker

from llm_recipes.application.contracts import JobState, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.tui.components.inventory import plain


def active_inventory(snapshot: Snapshot | None) -> bool:
    if not snapshot or snapshot.problem == Reason.INTERACTIVE:
        return False
    if snapshot.scope == Workspace.PROFILES:
        return any("preparation" in row.actions for row in snapshot.rows)
    if snapshot.scope == Workspace.INSTANCES:
        return True
    active = {state for state in JobState if not state.terminal}
    return snapshot.scope == Workspace.JOBS and any(row.state in active for row in snapshot.rows)


def explain(error: Problem) -> str:
    return plain(f"{error.reason}: {error.detail} {error.remedy}").strip()


class Reads:
    def __init__(self, app: App[None], authenticate: Callable[[], None] | None) -> None:
        self.app = app
        self.authenticate = authenticate
        # Cancelling an async worker cannot stop a blocking provider already in a thread.
        self.pool = ThreadPoolExecutor(max_workers=2)
        self.worker: Worker[None] | None = None
        self.manual = False
        self.timer: Timer | None = None

    def stop(self) -> None:
        if self.timer:
            self.timer.pause()
        if self.worker:
            self.worker.cancel()
            self.worker = None

    def close(self) -> None:
        self.stop()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def schedule(self, active: bool) -> None:
        if self.timer:
            if active:
                self.timer.resume()
            else:
                self.timer.pause()

    def start[T](
        self,
        query: Callable[[], T],
        apply: Callable[[T | Problem], None],
        *,
        manual: bool = False,
    ) -> None:
        if self.worker and manual and self.manual:
            return
        self.stop()
        self.manual = manual

        async def read() -> None:
            try:
                result: T | Problem = await asyncio.get_running_loop().run_in_executor(
                    self.pool, query
                )
            except Problem as error:
                result = error
            if worker is self.worker and not worker.is_cancelled:
                self.worker = None
                if self.app.screen_stack:
                    apply(result)

        worker: Worker[None] = self.app.run_worker(read, group="observations")
        self.worker = worker

    def challenge(self) -> str:
        if not self.authenticate:
            return "Foreground authentication unavailable"
        focus = self.app.focused
        screen = self.app.screen
        try:
            with self.app.suspend():
                self.authenticate()
        except SuspendNotSupported:
            return "Foreground authentication unsupported in this terminal"
        except KeyboardInterrupt:
            return "Authentication cancelled"
        except Problem as error:
            return explain(error)
        finally:
            if self.app.screen is screen:
                self.app.set_focus(focus, scroll_visible=False)
        return ""

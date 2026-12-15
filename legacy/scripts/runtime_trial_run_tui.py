"""Review and supervise a scoped runtime trial in the dashboard."""

import asyncio
import os
from codecs import getincrementaldecoder
from collections.abc import Callable
from typing import ClassVar, Literal

from launcher import refresh_sudo_ticket
from rich.text import Text
from runtime_trial_status import TrialImageReview
from textual import on, work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, RichLog, Static

TrialOperation = Literal["attach", "resume", "adopt"]


async def start_trial_process(argv: tuple[str, ...]) -> asyncio.subprocess.Process:
    """Run the installed verifier with captured output and no background prompts."""
    return await asyncio.create_subprocess_exec(
        *argv[:-1],
        "--non-interactive",
        argv[-1],
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        env={**os.environ, "PYTHONUNBUFFERED": "1", "NO_COLOR": "1"},
    )


class RuntimeTrialRunScreen(ModalScreen[bool]):
    """Keep the verifier supervised until it exits and preserve its result output."""

    AUTO_FOCUS = "#runtime-trial-run-close"
    BINDINGS: ClassVar = [("escape", "close", "Back")]
    CSS = """
    RuntimeTrialRunScreen { align: center middle; }
    #trial-run-frame { width: 96%; max-width: 100; height: 92%;
        border: round $accent; padding: 0 1; }
    #trial-run-title { text-style: bold; }
    #trial-run-review { height: auto; max-height: 60%; }
    #runtime-trial-run-status { height: auto; max-height: 3; }
    #trial-run-log { height: 1fr; }
    #trial-run-actions { height: 1; }
    #trial-run-actions Button { min-width: 0; margin-right: 1; }
    """

    def __init__(
        self,
        operation: TrialOperation,
        argv: tuple[str, ...],
        candidate: str,
        recipe: str,
        models: str,
        is_current: Callable[[], bool],
        *,
        existing_image: TrialImageReview | None = None,
        revalidate: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        self.operation = operation
        self.argv = argv
        self.candidate = candidate
        self.recipe = recipe
        self.models = models
        self.existing_image = existing_image
        self._is_current = is_current
        self._revalidate = revalidate
        self.busy = False
        self._attempted = False

    def compose(self) -> ComposeResult:
        adopt = self.operation == "adopt"
        title = {
            "attach": "Verify existing image" if self.existing_image else "Verify recipe",
            "resume": "Resume verification",
            "adopt": "Adopt runtime",
        }
        explanation = (
            "Switch only this recipe to the verified runtime, without starting an instance."
            if adopt
            else "Prepare candidate artifacts from local inputs and run the GPU smoke test. "
            "This does not adopt the runtime."
        )
        with Vertical(id="trial-run-frame"):
            yield Static(title[self.operation], id="trial-run-title")
            with VerticalScroll(id="trial-run-review"):
                yield Static(
                    f"Build: {self.candidate}\nRecipe: {self.recipe}\nData root: {self.models}",
                    markup=False,
                )
                if image := self.existing_image:
                    yield Static(
                        f"Image: {image.image_id}\nLauncher: {image.launcher_commit[:12]}",
                        id="runtime-trial-run-image",
                        markup=False,
                    )
                    if self.operation == "attach":
                        yield Static("New trial. No rebuild or reuse of earlier smoke evidence.")
                yield Static(explanation, markup=False)
            yield Static("", id="runtime-trial-run-status", markup=False)
            yield RichLog(id="trial-run-log", max_lines=200, min_width=8, wrap=True)
            with Horizontal(id="trial-run-actions"):
                yield Button("Back", id="runtime-trial-run-close", compact=True)
                yield Button("Authenticate", id="runtime-trial-run-auth", compact=True)
                yield Button(
                    "Confirm adoption" if adopt else "Run verification",
                    id="runtime-trial-run-confirm",
                    compact=True,
                    variant="warning" if adopt else "primary",
                )

    def action_close(self) -> None:
        if self.busy:
            self.notify("Wait for the operation to finish before closing.", severity="warning")
        else:
            self.dismiss(self._attempted)

    @on(Button.Pressed, "#runtime-trial-run-close")
    def _close_pressed(self) -> None:
        self.action_close()

    @on(Button.Pressed, "#runtime-trial-run-auth")
    def _authenticate(self) -> None:
        if self.busy or self._attempted:
            return
        try:
            with self.app.suspend():
                refresh_sudo_ticket()
        except (OSError, ValueError, RuntimeError) as error:
            self._status(f"Authentication failed: {error}")
        else:
            self._status("Authenticated. Review and confirm to continue.")

    @on(Button.Pressed, "#runtime-trial-run-confirm")
    def _confirm(self) -> None:
        if self.busy or self._attempted:
            return
        if not self._is_current():
            self._status("The selected build or inputs changed. Go back and check again.")
            return
        self.busy = self._attempted = True
        for button in self.query("#trial-run-actions Button"):
            button.disabled = True
        self._status("Running. Keep the dashboard open; output appears below.")
        self._run()

    def _status(self, status: str) -> None:
        self.query_one("#runtime-trial-run-status", Static).update(status)

    @work
    async def _run(self) -> None:
        log = self.query_one("#trial-run-log", RichLog)
        try:
            if self._revalidate is not None and not await asyncio.to_thread(self._revalidate):
                self._status("The selected build or verification changed. Go back and check again.")
                return
            process = await start_trial_process(self.argv)
        except OSError as error:
            self._status(f"Could not start the operation: {error}")
        else:
            if process.stdout is not None:
                decoder = getincrementaldecoder("utf-8")(errors="replace")
                while chunk := await process.stdout.read(4096):
                    log.write(Text(decoder.decode(chunk)))
                if trailing := decoder.decode(b"", final=True):
                    log.write(Text(trailing))
            status = await process.wait()
            if status == 0:
                self._status("Finished. Return to the job to recheck the recorded result.")
            else:
                self._status(f"Operation failed (exit {status}). Read the output before returning.")
        finally:
            self._finish()

    def _finish(self) -> None:
        self.busy = False
        close = self.query_one("#runtime-trial-run-close", Button)
        close.disabled = False
        close.label = "Return to job"
        close.focus()

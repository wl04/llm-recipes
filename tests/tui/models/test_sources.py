import asyncio
from pathlib import Path

from textual.widgets import Input

from tests.tui.instances.test_managed import settle
from tests.tui.models.test_discover import discovery, setup_models
from tests.tui.shell.test_shell import rendered


def test_download_rejects_credentials_without_echoing_manifest(tmp_path: Path) -> None:
    backend, models, ui = setup_models(tmp_path)
    source = tmp_path / "private.json"
    source.write_text(
        '{"schema":1,"files":[{"url":"https://dummy-secret@test.invalid/f",'
        '"name":"file.gguf","size":44,"sha256":"' + "b" * 64 + '"}]}'
    )

    async def exercise() -> None:
        async with ui.run_test() as pilot:
            await settle(pilot)
            dialog = discovery(backend, models, ui)
            await ui.push_screen(dialog)
            dialog.query_one(Input).value = str(source)
            await pilot.press("enter")
            await settle(pilot)
            assert "Invalid pinned HTTPS file" in rendered(ui)
            assert "dummy-secret" not in rendered(ui)
            assert not dialog.query_one("#discover-download").display
            assert not backend.jobs.recent()

    asyncio.run(exercise())

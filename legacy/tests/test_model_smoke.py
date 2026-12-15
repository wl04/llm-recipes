"""Exercise a trial server without Docker, a GPU, or real delays."""

from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import model_smoke
import pytest
from baseline import api
from baseline.lifecycle import LifecycleError, StartedServer
from launcher import Recipe, discover_recipes

ROOT = Path(__file__).resolve().parents[1]
IMAGE = "sha256:" + "b" * 64


@pytest.mark.parametrize(
    ("locator", "directory_name", "expected"),
    [
        ("exllamav3-tabbyapi", "exllamav3-tabbyapi", "base"),
        ("exllamav3-tabbyapi/releases/v1.6.7", "v1.6.7", "v1.6.7"),
        ("exllamav3-tabbyapi/releases/v1.6.7-pinned", "v1.6.7-pinned", "v1.6.7-pinned"),
    ],
)
def test_recipe_prepared_root_selects_runtime_specific_path(
    tmp_path: Path, locator: str, directory_name: str, expected: str
) -> None:
    from exl3_artifacts import recipe_prepared_root

    prepared = recipe_prepared_root(tmp_path, locator, directory_name)

    assert prepared == tmp_path / "prepared" / expected


@pytest.fixture
def server_factory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Mock:
    factory = Mock()
    factory.return_value.start.return_value = StartedServer(tmp_path, {"image_id": IMAGE})
    monkeypatch.setattr(model_smoke, "ContainerControl", factory)
    monkeypatch.setattr(model_smoke, "maintain_sudo_ticket", lambda warn: nullcontext())
    return factory


@pytest.fixture(params=["strata", "tabbyapi"])
def recipe(request: pytest.FixtureRequest) -> Recipe:
    recipes = discover_recipes(ROOT / "recipes")
    return next(r for r in recipes.values() if r.adapter == request.param)


def response(model: str, text: str) -> Mock:
    return Mock(
        side_effect=[{"data": [{"id": model}]}, {"choices": [{"message": {"content": text}}]}]
    )


def test_smoke_generates_short_text_for_recipe_defaults(
    recipe: Recipe, server_factory: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = model_smoke.expected_model(recipe)
    request = response(model, "OK")
    monkeypatch.setattr(api, "post_json", request)

    model_smoke.run(recipe, tmp_path, IMAGE, tmp_path / "logs")

    candidate, options = server_factory.call_args.args
    assert options.context == recipe.context
    assert options.draft == recipe.draft
    assert options.vision == recipe.vision
    assert candidate.image == IMAGE
    routes = [call.args[1] for call in request.call_args_list]
    assert routes == ["/v1/models", "/v1/chat/completions"]
    payload = request.call_args.args[2]
    assert payload["model"] == model
    if recipe.adapter == "strata":
        assert payload["max_completion_tokens"] == 16
        assert payload["reasoning_effort"] == "none"
    else:
        assert payload["max_tokens"] == 16
        assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    server_factory.return_value.stop.assert_called_once()


def test_smoke_rejects_missing_assistant_text_even_when_model_is_ready(
    recipe: Recipe, server_factory: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "post_json", response(model_smoke.expected_model(recipe), " "))

    with pytest.raises(ValueError, match="no assistant text"):
        model_smoke.run(recipe, tmp_path, IMAGE, tmp_path / "logs")

    server_factory.return_value.stop.assert_called_once()


def test_smoke_rejects_wrong_image_before_sending_requests(
    recipe: Recipe, server_factory: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = server_factory.return_value
    server.start.return_value = StartedServer(tmp_path, {"image_id": "sha256:" + "c" * 64})
    request = Mock()
    monkeypatch.setattr(api, "post_json", request)

    with pytest.raises(ValueError, match="different image"):
        model_smoke.run(recipe, tmp_path, IMAGE, tmp_path / "logs")

    request.assert_not_called()
    server.stop.assert_called_once()


def test_smoke_stops_owned_container_when_readiness_times_out(
    recipe: Recipe, server_factory: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "post_json", Mock(side_effect=api.ApiError("Connection refused")))
    monkeypatch.setattr(model_smoke, "monotonic", Mock(side_effect=[0, 0, 180]))
    monkeypatch.setattr(model_smoke, "sleep", Mock())

    with pytest.raises(ValueError, match=r"not ready.*Connection refused"):
        model_smoke.run(recipe, tmp_path, IMAGE, tmp_path / "logs")

    server_factory.return_value.stop.assert_called_once()


def test_smoke_reports_cleanup_failure_after_generation(
    recipe: Recipe, server_factory: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(api, "post_json", response(model_smoke.expected_model(recipe), "OK"))
    server_factory.return_value.stop.side_effect = LifecycleError("Cannot stop the server")

    with pytest.raises(ValueError, match="Cannot stop the server"):
        model_smoke.run(recipe, tmp_path, IMAGE, tmp_path / "logs")

"""Verify that a candidate recipe can load and generate one short reply."""

import hashlib
import json
import sys
from pathlib import Path
from time import monotonic, sleep
from urllib.request import ProxyHandler, build_opener
from uuid import uuid4

import yaml
from baseline import api, workloads
from baseline.lifecycle import ContainerControl, LifecycleError, maintain_sudo_ticket
from doctor import read_json
from exl3_artifacts import (
    check_source_preparation,
    conversion_path,
    receipt_path,
    recipe_prepared_root,
)
from launcher import Recipe, file_sha256, recipe_config_files, resolve_launch_options, select_image
from private_records import read_bounded_record
from runtime_selection import recipe_inputs, runtime_inputs
from trial_process import StoppedTrialFailure, TrialPreflightRefusal

STARTUP_TIMEOUT_S = 180.0
REQUEST_TIMEOUT_S = 30.0


def fingerprint(recipe: Recipe, models: Path, *, source_checked: bool = False) -> str:
    """Bind a smoke result to the launch configuration, runtime files, and preparation receipts."""
    root = models / recipe.data_subpath
    prepared = root / "prepared" / recipe.runtime_directory.name
    if recipe.adapter == "strata":
        receipts = [prepared / "prepared.json"]
        inventory = prepared / "artifacts.json"
        try:
            inventory.lstat()
        except FileNotFoundError:
            pass
        else:
            receipts.append(inventory)
    else:
        lock = read_json(recipe.directory / "config/models.lock.json")
        prepared = recipe_prepared_root(root, recipe.runtime, recipe.runtime_directory.name)
        if not source_checked:
            check_source_preparation(models, prepared, lock["target"])
        receipts = [receipt_path(prepared, lock["target"])]
        if recipe.draft == "on":
            receipts.append(conversion_path(prepared, lock) / "prepared.json")
    inputs = (
        *recipe_config_files(recipe),
        recipe.runtime_directory / "runtime.json",
        recipe.runtime_directory / "container/versions.lock.json",
        recipe.runtime_source / "scripts/serve.py",
    )
    hashes = [
        str(models),
        recipe_inputs(recipe.directory),
        runtime_inputs(recipe.runtime_directory, recipe.runtime_source),
        *(file_sha256(path) for path in inputs),
        *(hashlib.sha256(read_bounded_record(path)).hexdigest() for path in receipts),
    ]
    return hashlib.sha256(json.dumps(hashes).encode()).hexdigest()


def expected_model(recipe: Recipe) -> str:
    """Read the public model ID from the candidate's native server configuration."""
    _, native, _ = recipe_config_files(recipe)
    try:
        if recipe.adapter == "tabbyapi":
            model = yaml.safe_load(native.read_text())["model"]["model_name"]
        else:
            model = json.loads(native.read_text())["model_name"]
    except (ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        raise ValueError(f"Invalid model name in {native}") from error
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"Missing model name in {native}")
    return model


def _wait_for_model(control: ContainerControl, url: str, model: str, opener: api.Opener) -> None:
    deadline = monotonic() + STARTUP_TIMEOUT_S
    last = "no model advertised"
    while (remaining := deadline - monotonic()) > 0:
        try:
            result = api.post_json(url, "/v1/models", timeout=min(2.0, remaining), opener=opener)
        except api.ApiError as error:
            last = str(error)
        else:
            entries = result.get("data")
            if isinstance(entries, list):
                names = [
                    entry["id"]
                    for entry in entries
                    if isinstance(entry, dict) and isinstance(entry.get("id"), str)
                ]
                if names:
                    api.require_model(names, model)
                    return
        if not control.is_running():
            raise ValueError(f"The server stopped before the model was ready: {last}")
        sleep(min(1.0, remaining))
    raise ValueError(f"The model was not ready within {STARTUP_TIMEOUT_S:g} s: {last}")


def _generate(url: str, recipe: Recipe, model: str, opener: api.Opener) -> None:
    payload = workloads.request_payload(
        recipe.adapter,
        model,
        [{"role": "user", "content": "Reply with the word hello."}],
        workloads.FUNCTIONAL,
        max_tokens=16,
        extra={},
        stream=False,
    )
    response = api.post_json(
        url, "/v1/chat/completions", payload, timeout=REQUEST_TIMEOUT_S, opener=opener
    )
    choices = response.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return
    raise ValueError("The completion contained no assistant text")


def run(recipe: Recipe, models: Path, image_id: str, logs: Path) -> None:
    """Launch this recipe by image ID and stop only the owned container, even on failure."""
    model = expected_model(recipe)
    options = resolve_launch_options(
        recipe, name=f"model-smoke-{uuid4().hex[:12]}", models=models, logs=logs, detached=True
    )
    control = ContainerControl(
        select_image(recipe, image_id),
        options,
        repo_scripts=recipe.runtime_source.parents[1] / "scripts",
    )
    url = f"http://127.0.0.1:{options.port}"
    opener = build_opener(ProxyHandler({})).open
    try:
        with maintain_sudo_ticket(lambda message: print(message, file=sys.stderr)):
            try:
                control.preflight()
            except (LifecycleError, OSError, ValueError) as error:
                raise TrialPreflightRefusal(
                    f"{recipe.name}: {error}. Server logs: {logs}"
                ) from error
            failure = None
            try:
                started = control.start()
                if started.meta.get("image_id") != image_id:
                    raise ValueError("The server started from a different image")
                try:
                    _wait_for_model(control, url, model, opener)
                    _generate(url, recipe, model, opener)
                except (LifecycleError, ValueError) as error:
                    failure = error
            finally:
                control.stop()
    except TrialPreflightRefusal:
        raise
    except (LifecycleError, ValueError) as error:
        raise ValueError(f"{recipe.name}: {error}. Server logs: {logs}") from error
    if failure is not None:
        raise StoppedTrialFailure(f"{recipe.name}: {failure}. Server logs: {logs}") from failure

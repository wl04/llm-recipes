"""Describe one reviewed launch without resolving any resources again."""

from dataclasses import dataclass
from shlex import join

from llm_recipes.application.contracts import Row
from llm_recipes.domain.contracts import Problem, Review
from llm_recipes.domain.json_input import document
from llm_recipes.tui.components.inventory import plain, runtime_family_label
from llm_recipes.tui.reviews.presentation import device_label


@dataclass(frozen=True, slots=True)
class StartPanels:
    caption: str
    effects: tuple[str, ...]
    mode: str
    target_rows: tuple[str, str, str, str]


def _record(value: object) -> dict[str, object]:
    if isinstance(value, str):
        try:
            return document(value.encode())
        except Problem:
            pass
    return {}


def _labels(profile: Row | None, review: Review, references: dict[str, object]) -> tuple[str, str]:
    model_id = str(references.get("model", "unknown"))
    release_id = str(references.get("release", "unknown"))
    if profile is None or profile.key != review.target:
        return model_id, release_id
    details = dict(profile.details)
    if (
        profile.revision != str(dict(review.facts).get("profile_revision"))
        or details.get("model") != model_id
        or details.get("release") != release_id
    ):
        return model_id, release_id
    model, _, runtime = profile.summary.rpartition(" / ")
    family, space, version = runtime.partition(" ")
    if not model or not family:
        return model_id, release_id
    runtime = runtime_family_label(family) + space + version
    return (
        model if len(model) <= 44 else model_id,
        runtime if len(runtime) <= 44 else release_id,
    )


def _settings(settings: dict[str, object]) -> str:
    context = settings.get("context")
    parts = [f"{context:,} tokens" if type(context) is int else "unknown"]
    for key, label in (("vision", "CPU vision"), ("mtp", "MTP"), ("draft", "Draft")):
        if type(settings.get(key)) is bool:
            parts.append(f"{label} {'on' if settings[key] else 'off'}")
    if "cache_bits" in settings:
        parts.append(f"{settings['cache_bits']}-bit KV cache")
    return " · ".join(parts)


def _gpu(launch: dict[str, object]) -> dict[str, object]:
    gpu = launch.get("gpu")
    return gpu if isinstance(gpu, dict) else {}


def _network(access: tuple[str, ...]) -> str:
    return "outbound allowed" if "egress-unrestricted" in access else "outbound unknown"


def start_panels(review: Review, profile: Row | None = None, *, projected: str = "") -> StartPanels:
    facts = dict(review.facts)
    references = _record(facts.get("references"))
    model, runtime = _labels(profile, review, references)
    name = facts.get("profile_name", review.target)
    revision = facts.get("profile_revision", "unknown")
    gpu = _gpu(_record(facts.get("launch")))
    device = device_label(str(facts.get("device", "unknown")))
    memory = gpu.get("vram_bytes")
    capacity = f"{memory / (1 << 30):g} GiB" if type(memory) is int else "unknown VRAM"
    gpu_label = f"{gpu.get('gfx', 'unknown')} · {device}"
    if not projected:
        gpu_label += f" · {capacity}"
    installation = str(references.get("installation", "unknown"))[:12]
    image = str(facts.get("image", "unknown"))[:19]
    access = review.steps[0].access if review.steps else ()
    route = "cached sudo" if "cached" in access else "direct" if "direct" in access else "unknown"
    return StartPanels(
        caption=plain(f"Start one service · {name} r{revision}"),
        effects=(
            plain(f"Model     {model}"),
            plain(f"Runtime   {runtime}"),
            plain(f"Context   {_settings(_record(facts.get('settings')))}"),
            plain(f"GPU       {gpu_label}"),
            plain(f"Install   {installation} · Image {image}"),
        ),
        mode="",
        target_rows=(
            plain(f"http://127.0.0.1:{facts.get('port')}/v1 · Model ID {facts.get('served_id')}"),
            plain(f"Docker      {facts.get('daemon')} · {route}"),
            f"Access      Model files read-only · {_network(access)}",
            projected or "Runs until stopped. No build or download.",
        ),
    )


def start_details(review: Review) -> str:
    facts = dict(review.facts)
    launch = _record(facts.get("launch"))
    gpu = _gpu(launch)
    access = review.steps[0].access if review.steps else ()
    command = launch.get("command")
    arguments = (
        join(command)
        if isinstance(command, list) and all(isinstance(v, str) for v in command)
        else "unknown"
    )
    lines = [
        f"Container · {facts.get('daemon')}",
        "Image ID",
        str(facts.get("image", "unknown")),
        "Arguments inside the container",
        arguments,
        f"127.0.0.1:{facts.get('port')} → {launch.get('container_port')}/tcp · {_network(access)}",
        f"GPU {facts.get('device')} · {gpu.get('gfx')} · /dev/kfd · {gpu.get('render')}",
        f"Physical GPU ID: {gpu.get('unique_id', 'unknown')}",
        f"Docker endpoint: {facts.get('endpoint')}",
        f"Service identity: {facts.get('service')}",
    ]
    lines.append("Model files are read-only.")
    mounts = launch.get("mounts")
    if isinstance(mounts, list):
        lines.extend(str(m["target"]) for m in mounts if isinstance(m, dict) and "target" in m)
    argv = str(facts.get("argv", "unknown"))
    if '"--tmpfs"' in argv:
        lines.append("Private writable memory for temporary files")
    lines.extend(
        (
            f"Profile: {facts.get('profile_name')} r{facts.get('profile_revision')}",
            f"Profile ID: {review.target}",
            f"Model ID: {facts.get('served_id')}",
            f"Access: {', '.join(access)}",
            f"Settings: {facts.get('settings')}",
        )
    )
    lines.extend(
        f"{key.title()}: {value}" for key, value in _record(facts.get("references")).items()
    )
    lines.extend(("Docker arguments · operation label assigned at execution", argv))
    return "\n".join(map(plain, lines))


def start_delta(previous: Review, current: Review) -> tuple[str, ...]:
    before, after = dict(previous.facts), dict(current.facts)
    changes = [
        plain(f"{label}: {before.get(key)} → {after.get(key)}")
        for key, label in (
            ("port", "Port"),
            ("profile_revision", "Revision"),
            ("device", "GPU"),
            ("served_id", "Model ID"),
            ("daemon", "Docker daemon"),
        )
        if before.get(key) != after.get(key)
    ]
    for key, label in (
        ("image", "Image"),
        ("references", "Installation or model references"),
        ("settings", "Settings"),
        ("engine", "Docker connection"),
    ):
        if before.get(key) != after.get(key):
            changes.append(f"{label} changed")
    return tuple(changes) or ("Other reviewed inputs changed. See Details.",)

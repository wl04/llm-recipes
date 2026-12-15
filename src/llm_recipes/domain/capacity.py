"""Estimate resident memory and staging space from explicit placement metadata."""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Literal

from llm_recipes.domain.contracts import Options, Problem, Reason, digest, validate_options


class Fit(StrEnum):
    FITS = "fits"
    WARNING = "warning"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Device:
    """One memory pool, including 'host'. Shards give resident bytes before offload.

    KV elements include both keys and values across the layers on this device.
    Use zero for no placement, None for unknown. Capacity excludes untracked usage.
    """

    name: str
    capacity_bytes: int | None
    safety_bytes: int | None
    buffer_bytes: int | None
    weights: tuple[int | None, ...]
    kv_elements_per_token: int | None
    offload_bytes: int | None = 0
    fresh: bool = True
    weights_id: str = ""


@dataclass(frozen=True, slots=True)
class Allocation:
    """An optional upper bound extends the byte estimate to a conservative range."""

    device: str
    component: str
    bytes: int | None
    source: str
    confidence: Literal["exact", "calculated", "measured", "unknown"] = "exact"
    upper_bytes: int | None = None
    fresh: bool = True
    shared_id: str = ""
    calibration: str = ""


@dataclass(frozen=True, slots=True)
class Demand:
    """Stages list coexisting disk allocations. Extras include enabled assets and other jobs."""

    context: int
    slots: int
    cache_bits: int | None
    layout: str | None
    devices: tuple[Device, ...]
    stages: tuple[tuple[int | None, ...], ...]
    source: str
    extras: tuple[Allocation, ...] = ()
    model: str = ""
    runtime: str = ""
    settings: Options = ()
    hardware: str = ""

    def calibration_key(self, device: str) -> str:
        """Bind a local measurement to the full selection and the measured device."""
        validate_options(self.settings)
        return digest(
            (
                self.model,
                self.runtime,
                device,
                self.hardware,
                self.settings,
                self.context,
                self.slots,
                self.layout,
                self.cache_bits,
                tuple(
                    (d.name, d.weights, d.offload_bytes, d.kv_elements_per_token)
                    for d in self.devices
                ),
            )
        )


@dataclass(frozen=True, slots=True)
class Estimate:
    allocations: tuple[Allocation, ...]
    peak_disk: int | None
    fit: Fit
    assumptions: tuple[str, ...]
    blockers: tuple[str, ...]
    warnings: tuple[str, ...]


def _validate_counts(*counts: int | None) -> None:
    if any(n is not None and (type(n) is not int or n < 0) for n in counts):
        raise Problem(Reason.INVALID, "Expected non-negative integral resource counts")


def _total(counts: tuple[int | None, ...]) -> int | None:
    _validate_counts(*counts)
    return None if None in counts else sum(n for n in counts if n is not None)


def _resident(request: Demand, device: Device) -> Iterator[Allocation]:
    name = device.name
    _validate_counts(device.capacity_bytes, device.offload_bytes, device.kv_elements_per_token)
    weights = _total(device.weights)
    offload = device.offload_bytes
    if name == "host" and offload != 0:
        raise Problem(Reason.INVALID, "Cannot offload host weights to host")
    if weights is None or offload is None:
        weights = None
    elif offload > weights:
        raise Problem(Reason.INVALID, "Offload exceeds resident weights", name)
    else:
        weights -= offload
    cache = None
    if (
        request.layout == "dense"
        and request.cache_bits is not None
        and device.kv_elements_per_token is not None
    ):
        bits = request.context * request.slots * device.kv_elements_per_token * request.cache_bits
        cache = (bits + 7) // 8

    yield Allocation(
        name,
        "weights",
        weights,
        request.source,
        "calculated",
        fresh=device.fresh,
        shared_id=device.weights_id,
    )
    yield Allocation(name, "cache", cache, request.source, "calculated", fresh=device.fresh)
    yield Allocation(name, "buffers", device.buffer_bytes, request.source, fresh=device.fresh)
    yield Allocation(name, "safety", device.safety_bytes, request.source, fresh=device.fresh)
    if offload != 0:
        yield Allocation("host", "offload", offload, request.source, fresh=device.fresh)


def _evidence(request: Demand, item: Allocation) -> Allocation:
    _validate_counts(item.bytes, item.upper_bytes)
    if (
        not item.source
        or not item.component
        or not item.device
        or type(item.fresh) is not bool
        or item.confidence not in {"exact", "calculated", "measured", "unknown"}
        or (item.upper_bytes is not None and (item.bytes is None or item.upper_bytes < item.bytes))
    ):
        raise Problem(Reason.INVALID, "Invalid allocation evidence")
    if (
        item.bytes is None
        or item.confidence == "unknown"
        or not item.fresh
        or (
            item.confidence == "measured"
            and (
                not request.model
                or not request.runtime
                or item.calibration != request.calibration_key(item.device)
            )
        )
    ):
        return replace(item, bytes=None, upper_bytes=None, confidence="unknown")
    return item


def _allocations(request: Demand) -> Iterator[Allocation]:
    resident = (a for device in request.devices for a in _resident(request, device))
    shared: dict[tuple[str, str], Allocation] = {}
    for original in (*resident, *request.extras):
        item = _evidence(request, original)
        if item.shared_id:
            key = (item.device, item.shared_id)
            previous = shared.get(key)
            if previous is not None:
                if (previous.component, previous.bytes, previous.upper_bytes) != (
                    item.component,
                    item.bytes,
                    item.upper_bytes,
                ):
                    raise Problem(Reason.CONFLICT, "Conflicting shared allocation", item.device)
                continue
            shared[key] = item
        yield item


def estimate(request: Demand) -> Estimate:
    """Check pools independently. A predicted overrun is not proof of incompatibility."""
    _validate_counts(request.context, request.slots, request.cache_bits)
    validate_options(request.settings)
    devices = {device.name: device for device in request.devices}
    if (
        not request.context
        or not request.slots
        or request.cache_bits == 0
        or not request.source
        or len(devices) != len(request.devices)
        or "" in devices
    ):
        raise Problem(Reason.INVALID, "Invalid workload or duplicate memory pool")
    allocations = tuple(_allocations(request))
    peaks = tuple(_total(stage) for stage in request.stages)
    peak = None if None in peaks else max((n for n in peaks if n is not None), default=0)
    blockers: list[str] = []
    warnings: list[str] = []
    if peak is None:
        blockers.append("Unknown peak staging space")
    if "host" not in devices:
        blockers.append("Missing host memory evidence")
    if not any(any(device.weights) for device in request.devices):
        blockers.append("Missing resident weight metadata")
    if not any(device.kv_elements_per_token for device in request.devices):
        blockers.append("Missing cache placement metadata")
    totals = dict.fromkeys(devices, 0)
    for item in allocations:
        if item.device not in devices or item.bytes is None:
            blockers.append(f"{item.device}: unknown or stale {item.component} allocation")
        else:
            totals[item.device] += item.upper_bytes if item.upper_bytes is not None else item.bytes
    for name, device in devices.items():
        if device.capacity_bytes is None or not device.fresh:
            blockers.append(f"{name}: missing or stale capacity")
        elif totals[name] > device.capacity_bytes:
            warnings.append(
                f"{name}: estimated demand {totals[name]} exceeds {device.capacity_bytes} bytes"
            )
    assumptions = (
        f"Resident shard sizes and per-device placement from {request.source}",
        f"{request.layout or 'Unknown'} cache: {request.context} tokens per slot, "
        f"{request.slots} slots, {request.cache_bits or 'unknown'} bits per element",
        "Independent memory pools with safety margins; peak of simultaneous staging allocations",
    )
    fit = Fit.UNKNOWN if blockers else Fit.WARNING if warnings else Fit.FITS
    return Estimate(allocations, peak, fit, assumptions, tuple(blockers), tuple(warnings))

"""Private benchmark evidence. Only a catalog receipt commits an attempt.

Report IDs are ``report:<intent UUID hex>``. Schema 1 payloads mirror benchmark.json:
provider, version, preset, requested phases, public identity, normalized Evidence as
result, and sorted artifact names. Result.schema is the native schema, not the envelope
version. Native bytes are opaque; only explicit export releases them.

Ownership binds the store, report ID, references and directory to the full inventory.
Each stamp is (device, inode, ctime_ns, size); each file also has a SHA-256 digest.
Retain at most 32 attempt directories including interrupted work, without eviction.
"""

import os
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from uuid import UUID
from weakref import finalize

from llm_recipes.application.benchmarking import Evidence, Plan
from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.domain.contracts import Options, Problem, Reason, canonical, validate_options

from . import files

_PUBLIC = {
    "native_sha256",
    "image",
    "device",
    "model",
    "service",
    "instance",
    "endpoint",
    "context",
    "scope",
    "measurement_started_unix_ns",
    "telemetry_samples",
    "telemetry_warning",
    "tool_sha256",
    "step_sha256",
}
_OUTPUTS = {"benchmark.json", "execution.log"}


def _name(intent: str) -> str:
    try:
        return UUID(intent).hex
    except ValueError as exc:
        raise Problem(Reason.INVALID, "Invalid benchmark intent") from exc


class _Attempt:
    """Pin the created inode through publication, even if the directory is unlinked."""

    def __init__(self, directory: int) -> None:
        self.fd = os.dup(directory)
        self.close = finalize(self, os.close, self.fd)
        self.native: tuple[files.Stamp, str] | None = None

    def check(self, directory: int) -> None:
        if not os.path.samestat(os.fstat(self.fd), os.fstat(directory)):
            raise Problem(Reason.CHANGED, "Benchmark directory replaced")

    def read(self, directory: int) -> bytes:
        self.check(directory)
        stamp = files.inventory(directory).get("results.json")
        if stamp is None:
            raise Problem(Reason.MISSING, "No native benchmark result")
        raw = files.read(directory, "results.json", stamp)
        proof = (stamp, sha256(raw).hexdigest())
        if self.native is not None and self.native != proof:
            raise Problem(Reason.CHANGED, "Native benchmark result replaced")
        self.native = proof
        return raw

    def save(
        self, directory: int, plan: Plan, evidence: Evidence, identity: Options, code: int | None
    ) -> files.Snapshot:
        self.check(directory)
        initial = files.inventory(directory)
        if initial.keys() & _OUTPUTS or initial.get("results.json") != (
            self.native[0] if self.native else None
        ):
            raise Problem(Reason.CHANGED, "Unexpected benchmark output")
        outputs = _outputs(plan, evidence, identity, code, set(initial))
        if dict(identity)["native_sha256"] != (self.native[1] if self.native else None):
            raise Problem(Reason.CHANGED, "Native benchmark digest mismatch")
        for filename, raw in outputs.items():
            files.write(directory, filename, raw)
        snapshot = files.snapshot(directory, sync=True)
        if (
            snapshot.contents.keys() != initial.keys() | _OUTPUTS
            or snapshot.proofs.get("results.json") != self.native
            or any(snapshot.proofs[file][0] != stamp for file, stamp in initial.items())
            or any(snapshot.contents[file] != raw for file, raw in outputs.items())
        ):
            raise Problem(Reason.CHANGED, "Benchmark evidence changed during publication")
        return snapshot


def _outputs(
    plan: Plan, evidence: Evidence, identity: Options, code: int | None, names: set[str]
) -> dict[str, bytes]:
    validate_options(identity)
    public = dict(identity)
    if (
        public.keys() - _PUBLIC
        or "native_sha256" not in public
        or any(isinstance(value, str) and not value.isprintable() for value in public.values())
        or (code is not None and type(code) is not int)
        or ("results.json" not in names and evidence.outcome in ("complete", "partial"))
    ):
        raise Problem(Reason.INVALID, "Invalid public benchmark fields")
    envelope = {
        "schema": 1,
        "provider": plan.provider,
        "version": plan.version,
        "preset": plan.preset.name,
        "requested": plan.preset.phases,
        "identity": public,
        "result": asdict(evidence),
        "artifacts": sorted(names | _OUTPUTS),
    }
    return {
        "benchmark.json": canonical(envelope).encode(),
        "execution.log": canonical({"code": code, "outcome": evidence.outcome}).encode(),
    }


class Reports:
    """Use one instance from create through publish. Restart only from durable receipts."""

    def __init__(self, data: Path, store: str, catalog: Resources) -> None:
        self._data = data
        self._store = store
        self._catalog = catalog
        self._attempts: dict[str, _Attempt] = {}

    def _lookup(self, key: str) -> Resource:
        try:
            return self._catalog.get(key)
        except Problem as exc:
            if exc.reason == Reason.MISSING and exc.resource != key:
                raise Problem(Reason.UNAVAILABLE, "Report catalog unavailable") from exc
            raise

    def create(self, intent: str) -> Path:
        """Reserve a fresh private output directory. Never resume an abandoned attempt."""
        name = _name(intent)
        try:
            self._lookup(f"report:{name}")
        except Problem as exc:
            if exc.reason != Reason.MISSING:
                raise
        else:
            raise Problem(Reason.CONFLICT, "Benchmark report already committed")
        if name in self._attempts:
            raise Problem(Reason.CONFLICT, "Benchmark attempt already reserved")
        with files.errors(), files.report(self._data, name, create=True) as directory:
            attempt = _Attempt(directory)
        self._attempts[name] = attempt
        return self._data / "reports" / name

    def _attempt(self, name: str) -> _Attempt:
        attempt = self._attempts.get(name)
        if attempt is None:
            raise Problem(Reason.CHANGED, "Unknown benchmark attempt")
        return attempt

    def native(self, intent: str) -> bytes:
        """Read at most 16 MiB from this attempt's private native output."""
        name = _name(intent)
        attempt = self._attempt(name)
        with files.errors(), files.report(self._data, name) as directory:
            return attempt.read(directory)

    def _ownership(
        self, key: str, references: tuple[tuple[str, str], ...], snapshot: files.Snapshot
    ) -> str:
        return canonical(
            {
                "store": self._store,
                "id": key,
                "inputs": references,
                "directory": snapshot.directory,
                "files": snapshot.proofs,
            }
        )

    def publish(
        self,
        intent: str,
        plan: Plan,
        evidence: Evidence,
        identity: Options,
        references: tuple[tuple[str, str], ...],
        code: int | None,
    ) -> Resource:
        """Commit normalized public fields only after verifying the exact parsed evidence."""
        name = _name(intent)
        key = f"report:{name}"
        attempt = self._attempt(name)
        try:
            with files.errors(), files.report(self._data, name) as directory:
                snapshot = attempt.save(directory, plan, evidence, identity, code)
        finally:
            self._attempts.pop(name).close()
        inputs = tuple(sorted(references))
        record = Resource(
            key,
            Kind.REPORT,
            f"{plan.provider} {plan.preset.name}",
            snapshot.contents["benchmark.json"].decode(),
            inputs,
            self._ownership(key, inputs, snapshot),
        )
        self._catalog.publish((record,))
        return record

    def _verified(self, key: str) -> tuple[Resource, files.Snapshot]:
        name = _name(key.removeprefix("report:"))
        if key != f"report:{name}":
            raise Problem(Reason.INVALID, "Invalid benchmark report ID")
        record = self._lookup(key)
        if record.id != key or record.kind != Kind.REPORT or record.revision != 1:
            raise Problem(Reason.CHANGED, "Unexpected report record")
        with files.errors(), files.report(self._data, name) as directory:
            snapshot = files.snapshot(directory)
        if (
            not snapshot.contents.keys() >= _OUTPUTS
            or snapshot.contents["benchmark.json"] != record.payload.encode()
            or record.ownership != self._ownership(key, record.inputs, snapshot)
        ):
            raise Problem(Reason.CHANGED, "Report evidence does not match its receipt")
        return record, snapshot

    def recover(self, intent: str) -> Resource:
        """Return committed evidence. Only an absent catalog record means MISSING."""
        return self.show(f"report:{_name(intent)}")

    def list(self) -> tuple[Resource, ...]:
        """Catalog summaries only. Use show before presenting result evidence."""
        return self._catalog.list(Kind.REPORT)

    def show(self, key: str) -> Resource:
        """Verify the full inventory before returning public metadata."""
        return self._verified(key)[0]

    def export(self, key: str, target: Path, *, expected: str | None = None) -> None:
        """Copy sensitive verified bytes into a new private directory outside managed data."""
        if target.is_relative_to(self._data) or target.name in ("", ".."):
            raise Problem(Reason.INVALID, "Choose a new external report directory")
        record, snapshot = self._verified(key)
        if expected is not None and record.fingerprint != expected:
            raise Problem(Reason.CHANGED, "Report changed before export")
        with files.errors():
            files.export(target, snapshot.contents)

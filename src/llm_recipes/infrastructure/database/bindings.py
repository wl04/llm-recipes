"""Keep the old service reserved until the reviewed file change is verified under lock."""

from dataclasses import dataclass

from llm_recipes.application.clients.pi import Change, provider_port
from llm_recipes.application.contracts import JobState
from llm_recipes.domain.contracts import Problem, Reason, Step, canonical

from .endpoints import Endpoint, Endpoints, _endpoint, _idle
from .jobs import Jobs, _load


@dataclass(frozen=True)
class Bindings:
    jobs: Jobs

    def find(self, key: str) -> Endpoint:
        for binding in Endpoints(self.jobs.store).list():
            if key in (binding.instance, f"port:{binding.port}"):
                return binding
        raise Problem(Reason.MISSING, "Select a current endpoint")

    def pending(self, endpoint: Endpoint) -> tuple[str, int]:
        if not endpoint.intent or not endpoint.intent.startswith("pi:"):
            raise Problem(Reason.CHANGED, "No pending Pi edit")
        with self.jobs.store.read() as db:
            row = db.execute(
                "SELECT id FROM jobs WHERE active_intent=?", (endpoint.intent[3:],)
            ).fetchone()
            if not row or _endpoint(db, endpoint.port) != endpoint:
                raise Problem(Reason.UNCERTAIN, "Cannot locate the original edit")
            job = _load(db, row[0])
            return job.id, job.revision

    def fingerprint(self, endpoint: Endpoint, key: str) -> str:
        if not endpoint.clients:
            return ""
        if endpoint.clients != (key,):
            raise Problem(Reason.BLOCKED, "Unknown or additional managed client")
        with self.jobs.store.read() as db:
            row = db.execute(
                "SELECT fingerprint FROM clients WHERE key=? AND port=?", (key, endpoint.port)
            ).fetchone()
            if not row or _endpoint(db, endpoint.port) != endpoint:
                raise Problem(Reason.CHANGED, "Client registration changed")
            return str(row[0])

    def reserve(self, intent: str, step: Step, change: Change) -> None:
        port = provider_port(change.key)
        fields = dict(step.inputs)
        with self.jobs.store.transaction() as db:
            endpoint = _idle(db, port)
            row = db.execute("SELECT id FROM jobs WHERE active_intent=?", (intent,)).fetchone()
            if not row:
                raise Problem(Reason.CHANGED, "Client job no longer active")
            job = _load(db, row[0])
            if (
                job.state != JobState.RUNNING
                or job.review.steps != (step,)
                or endpoint.service != fields["service"]
                or str(endpoint.revision) != fields["revision"]
                or endpoint.instance != (step.target if step.kind == "clients.pi" else None)
                or endpoint.clients != ((change.key,) if change.before else ())
            ):
                raise Problem(Reason.CHANGED, "Reviewed binding changed before edit")
            if change.before:
                updated = db.execute(
                    "UPDATE clients SET pending=? WHERE key=? AND port=? "
                    "AND fingerprint=? AND pending IS NULL",
                    (change.after, change.key, port, change.before),
                )
                if updated.rowcount != 1:
                    raise Problem(Reason.CHANGED, "Client fingerprint changed")
            else:
                db.execute(
                    "INSERT INTO clients VALUES (?,?,?,?)", (change.key, port, "", change.after)
                )
            db.execute(
                "UPDATE endpoints SET intent=?,revision=revision+1 WHERE port=?",
                ("pi:" + intent, port),
            )

    def confirm(self, intent: str, step: Step, change: Change, observed: str) -> None:
        if observed not in (change.after, change.before):
            raise Problem(Reason.UNCERTAIN, "Client no longer matches either reviewed state")
        applied = observed == change.after
        port = provider_port(change.key)
        fields = dict(step.inputs)
        with self.jobs.store.transaction() as db:
            endpoint = _endpoint(db, port)
            row = db.execute(
                "SELECT fingerprint,pending FROM clients WHERE key=? AND port=?", (change.key, port)
            ).fetchone()
            if (
                endpoint.intent != "pi:" + intent
                or endpoint.service != fields["service"]
                or endpoint.clients != (change.key,)
                or endpoint.leases
                or not row
                or tuple(row) != (change.before, change.after)
            ):
                raise Problem(Reason.UNCERTAIN, "Cannot confirm the original binding")
            if observed:
                db.execute(
                    "UPDATE clients SET fingerprint=?,pending=NULL WHERE key=?",
                    (observed, change.key),
                )
            else:
                db.execute("DELETE FROM clients WHERE key=?", (change.key,))
            if applied and step.kind == "endpoints.release":
                if endpoint.instance or observed:
                    raise Problem(Reason.UNCERTAIN, "Endpoint is still in use")
                db.execute("DELETE FROM endpoints WHERE port=?", (port,))
            else:
                replacement = (
                    fields.get("replacement", endpoint.service) if applied else endpoint.service
                )
                db.execute(
                    "UPDATE endpoints SET intent=NULL,service=?,revision=revision+1 WHERE port=?",
                    (replacement, port),
                )
            evidence = (("client_edit", intent), ("applied", applied))
            saved = db.execute(
                "UPDATE steps SET outputs=? WHERE intent=? AND state IN ('running','uncertain')",
                (canonical(evidence), intent),
            )
            if saved.rowcount != 1:
                raise Problem(Reason.UNCERTAIN, "Client journal unavailable")

from pathlib import Path

import pytest

from llm_recipes.application.contracts import InstanceKey
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.paths import Roots

PORT = 8401
SERVICE = "a" * 64
INSTANCE = InstanceKey("unix:///local", "engine", "b" * 64)


@pytest.fixture
def endpoints(tmp_path: Path) -> Endpoints:
    store = Store(Roots.resolve(), tmp_path / "authority")
    store.initialize()
    endpoints = Endpoints(store)
    endpoints.attach(PORT, SERVICE, INSTANCE, endpoints.reserve(PORT, SERVICE))
    return endpoints


def test_reserve_blocks_different_service_after_bound_instance_stops(endpoints: Endpoints) -> None:
    change = endpoints.edit(PORT, SERVICE, "pi-a", "", "sha-a")
    endpoints.confirm(PORT, change, "sha-a")
    endpoints.stopped(PORT, INSTANCE, endpoints.begin_stop(PORT, INSTANCE))

    with pytest.raises(Problem) as failure:
        endpoints.reserve(PORT, "c" * 64)

    assert failure.value.reason == Reason.CONFLICT
    assert endpoints.list()[0].clients == ("pi-a",)
    assert endpoints.reserve(PORT, SERVICE)


@pytest.mark.parametrize("purpose", ["benchmark", "verify"])
def test_stop_and_client_edits_refused_with_live_consumer(
    endpoints: Endpoints, purpose: str
) -> None:
    lease = endpoints.borrow(PORT, INSTANCE, purpose)

    with pytest.raises(Problem):
        endpoints.begin_stop(PORT, INSTANCE)
    with pytest.raises(Problem):
        endpoints.edit(PORT, SERVICE, "pi-a", "", "sha-a")

    endpoints.finish(lease, INSTANCE)
    assert endpoints.begin_stop(PORT, INSTANCE)


def test_client_intent_survives_interruption_and_prevents_release(endpoints: Endpoints) -> None:
    change = endpoints.edit(PORT, SERVICE, "pi-a", "", "sha-a")
    reopened = Endpoints(endpoints.store)

    with pytest.raises(Problem):
        reopened.confirm(PORT, change, "different")
    with pytest.raises(Problem):
        reopened.begin_stop(PORT, INSTANCE)

    reopened.confirm(PORT, change, "sha-a")
    reopened.stopped(PORT, INSTANCE, reopened.begin_stop(PORT, INSTANCE))
    with pytest.raises(Problem):
        reopened.release(PORT, SERVICE)
    detach = reopened.edit(PORT, SERVICE, "pi-a", "sha-a", "")
    reopened.confirm(PORT, detach, "")
    reopened.release(PORT, SERVICE)
    assert reopened.list() == ()


def test_stopped_refuses_wrong_immutable_identity_and_retains_intent(endpoints: Endpoints) -> None:
    token = endpoints.begin_stop(PORT, INSTANCE)
    replacement = InstanceKey(INSTANCE.endpoint, INSTANCE.daemon, "f" * 64)

    with pytest.raises(Problem):
        endpoints.stopped(PORT, replacement, token)

    assert endpoints.list()[0].intent == token
    assert endpoints.list()[0].instance == INSTANCE.key


def test_borrow_rejects_abbreviated_container_identity(endpoints: Endpoints) -> None:
    abbreviated = InstanceKey(INSTANCE.endpoint, INSTANCE.daemon, INSTANCE.container[:12])

    with pytest.raises(Problem, match="Full container"):
        endpoints.borrow(PORT, abbreviated, "verify")

    assert endpoints.list()[0].consumers == ()


def test_attach_blocks_alias_of_borrowed_instance(endpoints: Endpoints) -> None:
    alias = InstanceKey("unix:///other", INSTANCE.daemon, INSTANCE.container)
    endpoints.borrow(PORT, INSTANCE, "verify")
    token = endpoints.reserve(PORT + 1, SERVICE)

    with pytest.raises(Problem):
        endpoints.attach(PORT + 1, SERVICE, alias, token)


def test_reconcile_exposes_lease_id_and_requires_verified_exit(endpoints: Endpoints) -> None:
    lease = endpoints.borrow(PORT, INSTANCE, "benchmark")
    reopened = Endpoints(endpoints.store)
    assert reopened.list()[0].leases == (lease,)
    durable = reopened.list()[0].identity
    assert durable is not None
    assert durable == INSTANCE

    with pytest.raises(Problem):
        reopened.recover_lease(lease, durable, lambda *_: False)
    reopened.recover_lease(lease, durable, lambda *_: True)
    assert not reopened.list()[0].consumers


@pytest.mark.parametrize(("first", "second"), [("benchmark", "verify"), ("verify", "benchmark")])
def test_borrow_refuses_second_consumer_while_first_lease_is_active(
    endpoints: Endpoints, first: str, second: str
) -> None:
    lease = endpoints.borrow(PORT, INSTANCE, first)

    with pytest.raises(Problem) as blocked:
        endpoints.borrow(PORT, INSTANCE, second)

    assert blocked.value.reason == Reason.CONFLICT
    assert endpoints.list()[0].leases == (lease,)
    endpoints.finish(lease, INSTANCE)
    assert endpoints.borrow(PORT, INSTANCE, second)


def test_reconcile_refuses_unknown_start_and_allows_verified_absence(endpoints: Endpoints) -> None:
    token = endpoints.reserve(PORT + 1, SERVICE)
    reopened = Endpoints(endpoints.store)

    with pytest.raises(Problem):
        reopened.abort_start(PORT + 1, token, lambda *_: False)
    reopened.abort_start(PORT + 1, token, lambda *_: True)
    assert reopened.reserve(PORT + 1, SERVICE) != token


def test_confirm_allows_unchanged_fingerprint_after_failed_edit(endpoints: Endpoints) -> None:
    token = endpoints.edit(PORT, SERVICE, "key", "", "after")

    Endpoints(endpoints.store).confirm(PORT, token, "")

    assert endpoints.list()[0].clients == ()
    assert endpoints.list()[0].intent is None
    assert endpoints.list()[0].instance == INSTANCE.key

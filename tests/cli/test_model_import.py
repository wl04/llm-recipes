import json
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from llm_recipes import bootstrap
from llm_recipes.application.contracts import (
    Job,
    JobState,
    Progress,
    Receipt,
    Request,
    Snapshot,
    Workspace,
)
from llm_recipes.cli import main
from llm_recipes.domain.contracts import Problem, Reason, Review, Step
from tests.adapters.tabbyapi.fixture import write_model
from tests.models.fixtures import gguf

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("action", ["scan", "add", "copy"])
def test_models_rejects_retired_local_commands_without_touching_input(
    tmp_path: Path, action: str
) -> None:
    source = tmp_path / "untouched.safetensors"
    source.write_bytes(b"original")

    status = main(["models", action, str(source)], authority=tmp_path / "authority")

    assert status == 2
    assert source.read_bytes() == b"original"
    assert not (tmp_path / "authority").exists()


class ImportBackend:
    def __init__(self, tmp_path: Path) -> None:
        self.sources = (tmp_path / "01.gguf", tmp_path / "02.gguf")
        destination = tmp_path / "managed"
        self.review = Review(
            "store",
            "models.import",
            "variant",
            (
                *(
                    Step(
                        "transfer-import-file",
                        str(destination / source.name),
                        (("source", str(source)), ("mode", "copy"), ("stamp", "observed")),
                        size=20,
                    )
                    for source in self.sources
                ),
                Step("register-import", str(destination), (("name", "Model"),)),
            ),
            (("mode", "copy"), ("destination", str(destination)), ("bytes_to_copy", 40)),
            warnings=("Register the selected variant",),
        )
        self.receipt: Receipt | None = None
        self.requests: list[Request] = []
        self.approvals: list[tuple[Review, str]] = []
        self.lookups: list[str] = []
        self.jobs: list[Job] = []
        self.job_reads: list[str] = []
        self.approve_error: KeyboardInterrupt | None = None
        self.job_error: Problem | None = None

    def operations(self) -> ImportBackend:
        return self

    def observe(self, scope: Workspace) -> Snapshot:
        assert scope == Workspace.MODELS
        return Snapshot(scope, self.review.store, "observation", 0)

    def preview(self, request: Request, snapshot: Snapshot) -> Review:
        assert snapshot.store == self.review.store
        self.requests.append(request)
        return self.review

    def approve(self, review: Review, submission_id: str) -> Receipt:
        self.approvals.append((review, submission_id))
        if self.approve_error:
            raise self.approve_error
        return self.make_receipt(submission_id)

    def make_receipt(self, submission_id: str) -> Receipt:
        self.receipt = Receipt(
            self.review.store, submission_id, self.review.digest, "job", 0, "queued"
        )
        return self.receipt

    def inspect_submission(self, submission_id: str) -> Receipt | None:
        self.lookups.append(submission_id)
        return self.receipt

    def inspect_job(self, job_id: str) -> Job:
        self.job_reads.append(job_id)
        if self.job_error:
            raise self.job_error
        return self.jobs.pop(0) if self.jobs else self.job(JobState.SUCCEEDED)

    def job(self, state: JobState, *progress: Progress) -> Job:
        default_state = "succeeded" if state == JobState.SUCCEEDED else "unstarted"
        remaining = (Progress(default_state),) * (len(self.review.steps) - len(progress))
        return Job("job", self.review, state, 1, progress + remaining)

    def args(self, *flags: str) -> list[str]:
        return ["models", "import", *map(str, self.sources), "--json", *flags]

    def approved_args(self) -> list[str]:
        return self.args("--copy", "--approve", self.review.digest, "--submission-id", "saved")


@pytest.fixture
def backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ImportBackend:
    app = ImportBackend(tmp_path)
    monkeypatch.setattr(bootstrap, "launcher", lambda *_args, **_kwargs: app)
    return app


class TerminalInput:
    def __init__(self, answer: str, check_prompt: Callable[[], None]) -> None:
        self.answer = answer
        self.check_prompt = check_prompt

    def isatty(self) -> bool:
        return True

    def readline(self) -> str:
        self.check_prompt()
        return self.answer


def result(output: str) -> dict[str, object]:
    message = cast("dict[str, object]", json.loads(output))
    assert message["schema"] == 1
    return cast("dict[str, object]", message["result"])


def error(output: str) -> dict[str, object]:
    message = cast("dict[str, object]", json.loads(output))
    assert message["schema"] == 1
    return cast("dict[str, object]", message["error"])


@pytest.mark.parametrize(
    ("flags", "mode"),
    [
        ((), "move"),
        (("--copy",), "copy"),
        (("--symlink",), "symlink"),
        (("--hard-link",), "hard-link"),
    ],
)
def test_import_previews_exact_request_when_dry_run(
    backend: ImportBackend, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...], mode: str
) -> None:
    expected = backend.args(
        "--dry-run", *flags, "--variant", "fingerprint", "--display-name", "Model"
    )

    status = main(["--offline", *expected])

    from llm_recipes.application.models.importing import import_request

    assert status == 0
    assert backend.requests == [
        import_request(backend.sources, mode, selected="fingerprint", name="Model", offline=True)
    ]
    assert result(capsys.readouterr().out)["digest"] == backend.review.digest
    assert not backend.lookups
    assert not backend.approvals
    assert not backend.job_reads


def test_import_does_not_prompt_when_dry_run_is_requested_in_terminal(
    backend: ImportBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        sys, "stdin", TerminalInput("yes\n", lambda: pytest.fail("unexpected prompt"))
    )
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    status = main(backend.args("--dry-run"))

    assert status == 0
    assert result(capsys.readouterr().out)["digest"] == backend.review.digest
    assert not backend.approvals


def test_import_explains_approval_without_prompt_when_not_a_terminal(
    backend: ImportBackend, capsys: pytest.CaptureFixture[str]
) -> None:
    status = main(backend.args())

    output = capsys.readouterr()
    assert status == 0
    assert result(output.out)["digest"] == backend.review.digest
    assert "--approve DIGEST --submission-id ID" in output.out + output.err
    assert backend.approvals == []


@pytest.mark.parametrize("flags", [("--approve", "digest"), ("--submission-id", "id")])
def test_import_refuses_partial_approval_before_preview(
    backend: ImportBackend, capsys: pytest.CaptureFixture[str], flags: tuple[str, ...]
) -> None:
    status = main(backend.args(*flags))

    assert status == 2
    assert error(capsys.readouterr().out)["reason"] == Reason.INVALID
    assert not backend.lookups
    assert not backend.requests
    assert not backend.approvals


def test_import_keeps_json_missing_reason_when_registered_database_is_absent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    authority = tmp_path / "authority"
    app = bootstrap.launcher(None, True, authority=authority)
    app.store.initialize()
    source = tmp_path / "untouched.gguf"
    original = gguf("tiny")
    source.write_bytes(original)
    registration = app.store.registration.read_bytes()
    app.store.path.unlink()

    status = main(
        ["--offline", "--json", "models", "import", str(source), "--dry-run"], authority=authority
    )

    assert status == 3
    observed = error(capsys.readouterr().out)
    assert observed["reason"] == Reason.MISSING
    assert "Registered database is missing" in str(observed["detail"])
    assert app.store.registration.read_bytes() == registration
    assert not app.store.path.exists()
    assert source.read_bytes() == original


def test_import_shows_one_approval_prompt_when_neighbor_index_is_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    authority = tmp_path / "authority"
    app = bootstrap.launcher(None, True, authority=authority)
    app.store.initialize()
    source = write_model(tmp_path / "mixed")
    gguf_path = source / "model.gguf"
    gguf_path.write_bytes(gguf("tiny"))
    index = source / "model.safetensors.index.json"
    index.write_text(json.dumps({"weight_map": {"weight": "bad\nUntrusted line.safetensors"}}))

    def check_prompt() -> None:
        lines = capsys.readouterr().err.splitlines()
        assert lines[0].startswith("Move files into")
        assert lines[-1] == "Import these files? [y/N] "
        assert not any("Untrusted line" in line for line in lines)
        assert [line for line in lines if line.startswith("Warning:")] == [
            "Warning: Invalid SafeTensors candidate: "
            "Invalid SafeTensors shard filename in model index"
        ]
        assert not app.jobs.recent()

    monkeypatch.setattr(sys, "stdin", TerminalInput("\n", check_prompt))
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    status = main(["--offline", "--json", "models", "import", str(source)], authority=authority)

    assert status == 0
    assert result(capsys.readouterr().out)["steps"]
    assert not app.jobs.recent()
    assert gguf_path.exists()


@pytest.mark.parametrize("blocked", [False, True])
def test_import_escapes_controls_in_review_without_changing_digest(
    backend: ImportBackend,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    blocked: bool,
) -> None:
    text = "Modèle\nnext\x1bname\u2028end"
    backend.review = replace(
        backend.review,
        warnings=() if blocked else (text,),
        blockers=(text,) if blocked else (),
    )
    digest = backend.review.digest
    rendered = ""

    def check_prompt() -> None:
        nonlocal rendered
        assert not blocked
        rendered = capsys.readouterr().err

    monkeypatch.setattr(sys, "stdin", TerminalInput("n\n", check_prompt))
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    assert main(backend.args()) == 0

    captured = capsys.readouterr()
    lines = (rendered + captured.err).splitlines()
    prefix = "Blocked" if blocked else "Warning"
    assert f"{prefix}: Modèle\\nnext\\x1bname\\u2028end" in lines
    assert not any(line.startswith("next") for line in lines)
    assert f"Approval digest: {digest}" in lines
    assert result(captured.out)["digest"] == digest
    assert not backend.approvals


def test_import_shows_mapping_and_effects_before_asking_when_terminal(
    backend: ImportBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    terminal_review = ""

    def check_prompt() -> None:
        nonlocal terminal_review
        output = capsys.readouterr()
        terminal_review = output.err
        assert output.out == ""
        for step, source in zip(backend.review.steps[:2], backend.sources, strict=True):
            assert str(source) in terminal_review
            assert step.target in terminal_review
        assert "keep" in terminal_review.lower()
        assert "40 bytes" in terminal_review
        assert 'Register "Model"' in terminal_review
        assert backend.review.warnings[0] in terminal_review
        assert backend.approvals == []

    monkeypatch.setattr(sys, "stdin", TerminalInput("yes\n", check_prompt))
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    status = main(backend.args("--copy"))

    output = capsys.readouterr()
    assert status == 0
    assert backend.receipt is not None
    assert backend.approvals == [(backend.review, backend.receipt.submission_id)]
    assert backend.receipt.submission_id in output.err
    assert backend.review.digest in terminal_review + output.err
    assert result(output.out)["job_id"] == "job"


def test_import_reports_all_blockers_without_asking_when_terminal(
    backend: ImportBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    backend.review = replace(backend.review, blockers=("Select a variant", "Not enough space"))
    monkeypatch.setattr(
        sys, "stdin", TerminalInput("yes\n", lambda: pytest.fail("unexpected prompt"))
    )
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    status = main(backend.args())

    output = capsys.readouterr()
    assert status == 0
    assert result(output.out)["blockers"] == ["Select a variant", "Not enough space"]
    assert all(blocker in output.err for blocker in backend.review.blockers)
    assert backend.approvals == []


def test_import_leaves_preview_unapproved_when_terminal_declines(
    backend: ImportBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "stdin", TerminalInput("no\n", lambda: None))
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)

    status = main(backend.args())

    assert status == 0
    assert result(capsys.readouterr().out)["digest"] == backend.review.digest
    assert backend.approvals == []


@pytest.mark.parametrize("cleared", [False, True])
def test_import_replays_receipt_before_preview_when_submission_exists(
    backend: ImportBackend, capsys: pytest.CaptureFixture[str], cleared: bool
) -> None:
    arguments = backend.approved_args()
    backend.receipt = replace(backend.make_receipt("saved"), history_cleared=cleared)
    backend.review = replace(backend.review, blockers=("Source moved",))

    status = main(arguments)

    assert status == 0
    assert result(capsys.readouterr().out)["state"] == (
        "history_cleared" if cleared else "confirmed"
    )
    assert backend.lookups == ["saved"]
    assert not backend.job_reads
    assert not backend.requests
    assert not backend.approvals


def test_import_refuses_conflicting_receipt_before_preview_when_digest_differs(
    backend: ImportBackend, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = backend.approved_args()
    backend.receipt = replace(backend.make_receipt("saved"), digest="different digest")

    status = main(arguments)

    assert status == 3
    assert error(capsys.readouterr().out)["reason"] == Reason.CONFLICT
    assert not backend.requests
    assert not backend.approvals
    assert not backend.job_reads


def test_import_refuses_approval_when_preview_digest_changed(
    backend: ImportBackend, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = backend.approved_args()
    backend.review = replace(backend.review, target="changed")

    status = main(arguments)

    assert status == 3
    assert error(capsys.readouterr().out)["reason"] == Reason.CHANGED
    assert backend.requests
    assert not backend.approvals


def test_import_preserves_submission_key_when_admission_is_interrupted(
    backend: ImportBackend, capsys: pytest.CaptureFixture[str]
) -> None:
    backend.approve_error = KeyboardInterrupt()

    status = main(backend.approved_args())

    output = capsys.readouterr()
    assert status != 0
    assert "jobs submission saved" in str(error(output.out)["remedy"])
    assert "saved" in output.err
    assert backend.approvals == [(backend.review, "saved")]
    assert backend.job_reads == []


def test_import_reports_shard_and_total_progress_on_stderr_while_following_job(
    backend: ImportBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from llm_recipes.cli import model_import

    backend.jobs = [
        backend.job(
            JobState.RUNNING, Progress("running", completed=5, total=20), Progress("unstarted")
        ),
        backend.job(
            JobState.RUNNING, Progress("running", completed=6, total=20), Progress("unstarted")
        ),
        backend.job(
            JobState.RUNNING, Progress("succeeded"), Progress("running", completed=8, total=20)
        ),
        backend.job(JobState.SUCCEEDED, Progress("succeeded"), Progress("succeeded")),
    ]
    times = iter((0.0, 0.0, 0.2, 1.3, 1.5))
    monkeypatch.setattr(model_import, "monotonic", lambda: next(times))
    waiting = ""

    def sleep(_: float) -> None:
        nonlocal waiting
        output = capsys.readouterr()
        waiting += output.err
        assert not output.out
        assert "job" in waiting

    monkeypatch.setattr(model_import, "sleep", sleep)

    status = main(backend.approved_args())

    output = capsys.readouterr()
    assert status == 0
    assert result(output.out)["disposition"] == JobState.SUCCEEDED
    assert "01.gguf" in waiting
    assert "5/20 bytes" in waiting
    assert "5/40 bytes" in waiting
    assert "6/40 bytes" not in waiting
    assert "02.gguf" in waiting
    assert "8/20 bytes" in waiting
    assert "28/40 bytes" in waiting
    assert "40/40 bytes" in output.err


def test_import_recommends_resuming_same_job_when_worker_does_not_claim_it(
    backend: ImportBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from llm_recipes.cli import model_import

    queued = replace(backend.job(JobState.QUEUED), actions=("resume_queued", "cancel"))
    backend.jobs = [queued, queued]
    times = iter((0.0, 0.0, 11.0))
    monkeypatch.setattr(model_import, "monotonic", lambda: next(times))
    monkeypatch.setattr(model_import, "sleep", lambda _: None)

    status = main(backend.approved_args())

    assert status != 0
    failure = error(capsys.readouterr().out)
    assert failure["resource"] == "job"
    assert "jobs resume job" in str(failure["remedy"])
    assert backend.approvals == [(backend.review, "saved")]


def test_import_leaves_job_running_when_monitoring_is_interrupted(
    backend: ImportBackend, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from llm_recipes.cli import model_import

    backend.jobs = [backend.job(JobState.RUNNING)]

    def interrupt(_: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(model_import, "sleep", interrupt)

    status = main(backend.approved_args())

    output = capsys.readouterr()
    assert status != 0
    failure = error(output.out)
    assert failure["resource"] == "job"
    assert "jobs show job" in str(failure["remedy"])
    assert backend.approvals == [(backend.review, "saved")]


@pytest.mark.parametrize(
    ("state", "reason"),
    [
        (JobState.FAILED, Reason.FAILED),
        (JobState.CANCELLED, Reason.FAILED),
        (JobState.BLOCKED, Reason.BLOCKED),
        (JobState.UNCERTAIN, Reason.UNCERTAIN),
    ],
)
def test_import_reports_unsuccessful_job_with_id_when_following_ends(
    backend: ImportBackend, capsys: pytest.CaptureFixture[str], state: JobState, reason: Reason
) -> None:
    backend.jobs = [backend.job(state, Progress("failed", "File effect failed"))]

    status = main(backend.approved_args())

    output = capsys.readouterr()
    assert status != 0
    failure = error(output.out)
    assert failure["resource"] == "job"
    assert failure["reason"] == reason
    assert "File effect failed" in str(failure["detail"])


def test_import_reports_job_id_when_following_cannot_read_job(
    backend: ImportBackend, capsys: pytest.CaptureFixture[str]
) -> None:
    backend.job_error = Problem(Reason.UNAVAILABLE, "Read unavailable")

    status = main(backend.approved_args())

    output = capsys.readouterr()
    assert status != 0
    failure = error(output.out)
    assert failure["resource"] == "job"
    assert "jobs show job" in str(failure["remedy"])

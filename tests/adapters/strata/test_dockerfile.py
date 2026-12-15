import shlex
from pathlib import Path

from llm_recipes.adapters.strata import build
from llm_recipes.application.preparation.assessment import Inputs


def test_build_uses_venv_interpreter_after_creation_in_staged_recipe(inputs: Inputs) -> None:
    recipe = inputs.bundle.source / build(inputs.bundle).recipe
    commands = [
        shlex.split(command)
        for line in recipe.read_text().replace("\\\n", "").splitlines()
        if line.startswith("RUN ")
        for command in line[4:].split("&&")
        if Path(command.split()[0]).name == "python3"
    ]

    create, version, install, check, fetch, smoke = commands
    assert create == ["python3", "-m", "venv", "/opt/venv"]
    assert all(command[0] == "/opt/venv/bin/python3" for command in commands[1:])
    assert "sys.version_info" in version[-1]
    assert install[1:5] == ["-m", "pip", "--isolated", "install"]
    assert check[1:] == ["-m", "pip", "check"]
    assert fetch[1:] == ["/opt/build/fetch_sources.py"]
    assert smoke[1:] == ["-c", "import serve.server"]

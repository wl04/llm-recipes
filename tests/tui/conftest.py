"""Name terminal cases by the actual geometry and input, independent of parameter order."""


def pytest_make_parametrize_id(val: object, argname: str) -> str | None:
    if argname == "size" and isinstance(val, tuple) and len(val) == 2:
        return f"{val[0]}x{val[1]}"
    if argname == "pointer" and isinstance(val, bool):
        return "pointer" if val else "keyboard"
    return None

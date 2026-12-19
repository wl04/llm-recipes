"""Fixed Docker build options shared by review and execution."""


def build_flags(*, network: bool) -> tuple[str, ...]:
    """Return policy flags without worker-resolved labels or paths."""
    return (
        "--quiet",
        "--pull=false",
        "--platform=linux/amd64",
        "--network=default" if network else "--network=none",
    )

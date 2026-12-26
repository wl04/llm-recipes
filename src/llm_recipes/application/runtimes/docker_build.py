"""Fixed Docker build options shared by review and execution."""

PROVISIONING_WARNINGS = (
    "For an installed runtime, verified bases show build provenance, not local availability.",
    "Unmeasured Docker provisioning allowance: 32 GiB each for base and scratch, "
    "64 GiB each for image and build scratch. Actual usage can exceed this estimate.",
)


def build_flags(*, network: bool) -> tuple[str, ...]:
    """Return policy flags without worker-resolved labels or paths."""
    return (
        "--quiet",
        "--pull=false",
        "--platform=linux/amd64",
        "--network=default" if network else "--network=none",
    )

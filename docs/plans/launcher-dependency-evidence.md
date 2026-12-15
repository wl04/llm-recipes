# Launcher dependency trials

## B0 — manifest input

Decision: use explicit closed-record validation in `domain/json_input.py`. No Pydantic runtime dependency. Target: CPython 3.14.8, Linux x86-64. A binary-only uv install from PyPI in a disposable environment resolved Pydantic 2.14.4 and pydantic-core 2.50.5 (MIT; Pydantic project), annotated-types 0.8.0, typing-inspection 0.4.5 and typing-extensions 4.16.0. The last is already in the host closure. Native wheels installed successfully. Median of five new processes: launcher `--help` 34.0 ms, separate interpreter importing `BaseModel` alone 40.6 ms. These are local observations, not budgets.

The strict nested two-shard prototype used `extra='forbid'`, `allow_inf_nan=False` and `hide_input_in_errors=True`. Both approaches accepted positive sizes and rejected a boolean, string, infinity and unknown shard key. Pydantic located the failing shard but included the untrusted extra key in the location. The bundle `Literal[1]` rejected interface 2 but accepted `true`; require an exact integer type before version checks. Duplicate keys, bounded JSON, redaction, trust and cross-file invariants still require separate checks. The prototype did not remove enough parsing to justify the extra closure. See `tests/contracts/test_ingress.py` for negative cases.

The build backend and release builder are pinned to 0.11.20. The nine-package runtime installation excludes development dependencies. Hypothesis 6.173.3 and sortedcontainers 2.4.0 are development-only. Add PyYAML only with a native YAML consumer; use packaging only for Python distribution versions. Model provider and metadata trials belong to B2a.

"""Synthetic schema-2 data for isolated installed and unit workflows."""

from llm_recipes.domain.contracts import canonical

CATEGORIES = ("code", "reasoning", "prose", "json", "file_edit", "summarization", "math", "chat")
USAGE = (
    b'data: {"model":"model-id","choices":[],"usage":{"prompt_tokens":8,'
    b'"completion_tokens":1,"total_tokens":9}}\n\n'
)


def native(
    endpoint: str = "http://127.0.0.1:5353/v1", model: str = "model-id", context: int = 4096
) -> bytes:
    return canonical(
        {
            "schema": 2,
            "betterbench_version": "26.12.1.1",
            "corpus_version": "1.0",
            "env": {
                "endpoint": endpoint,
                "model": model,
                "categories": CATEGORIES,
                "max_model_len": context,
            },
            "config": {
                "max_model_len": context,
                "seed": None,
                "greedy": False,
                "unique_nonce": True,
                "runs_per_category": 5,
                "warmup": 1,
                "temperature": 0.7,
                "top_p": 0.95,
                "top_k": 20,
                "run_single_stream": True,
                "run_prefill": False,
                "run_concurrency": False,
            },
            "single_stream": {
                name: [
                    {
                        "ok": True,
                        "completion_tokens": 12,
                        "n_chunks": 4,
                        "ttft_ms": 2.0,
                        "decode_tps": 15.25,
                        "category": name,
                    }
                    for _ in range(5)
                ]
                for name in CATEGORIES
            },
        }
    ).encode()

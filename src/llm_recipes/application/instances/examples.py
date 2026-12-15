"""Copyable chat requests for managed loopback services."""

import re

from llm_recipes.application.contracts import Connection
from llm_recipes.domain.contracts import Options, canonical


def examples(connection: Connection) -> Options:
    """Omit commands unless the URL and model ID match the launch contract."""
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", connection.url)
    if (
        not match
        or int(match[1]) > 65535
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", connection.served_id)
    ):
        return ()

    url = f"{connection.url}/chat/completions"
    body = canonical(
        {"model": connection.served_id, "messages": [{"role": "user", "content": "Hi"}]}
    )
    curl = (
        f"curl -q --noproxy '*' '{url}' \\\n"
        "  -H 'Content-Type: application/json' \\\n"
        f"  --data '{body}'"
    )
    python = (
        "from contextlib import closing\n"
        "from http.client import HTTPConnection\n"
        "from urllib.parse import urlsplit\n"
        f"url = urlsplit('{url}')\n"
        f"body = '{body}'\n"
        "with closing(HTTPConnection(url.netloc, timeout=60)) as api:\n"
        "    api.request('POST', url.path, body, {'Content-Type': 'application/json'})\n"
        "    print(api.getresponse().read().decode())"
    )
    return (("curl", curl), ("python", python))

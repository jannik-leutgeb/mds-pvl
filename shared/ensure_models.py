"""Pulls missing models through Ollama's HTTP API.

Works with a native Ollama too, so the Ollama image is never needed. The chat
model is only pulled if the LLM endpoint is this Ollama.
"""

import logging
import sys
import time

import requests

import ragcommon as rc

log = logging.getLogger("model-init")

LLM_BASE_URL = rc.env("LLM_BASE_URL", "http://ollama:11434/v1")
LLM_MODEL = rc.env("LLM_MODEL", "qwen3:4b-instruct-2507-q4_K_M")
WAIT_SECONDS = int(rc.env("OLLAMA_WAIT_SECONDS", "60"))


def wait_for_ollama() -> bool:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        try:
            requests.get(f"{rc.OLLAMA_URL}/api/version", timeout=3).raise_for_status()
            return True
        except requests.RequestException:
            time.sleep(2)
    return False


def installed_models() -> set[str]:
    response = requests.get(f"{rc.OLLAMA_URL}/api/tags", timeout=10)
    response.raise_for_status()
    return {m["name"] for m in response.json()["models"]}


def pull(model: str) -> None:
    log.info("Pulling %s – this can take a few minutes", model)
    response = requests.post(f"{rc.OLLAMA_URL}/api/pull",
                             json={"model": model, "stream": False}, timeout=3600)
    response.raise_for_status()
    log.info("Pulled %s", model)


def main() -> int:
    rc.setup_logging()
    if not wait_for_ollama():
        log.error("No Ollama reachable at %s. Either enable the container "
                  "(COMPOSE_PROFILES=ollama) or point OLLAMA_URL to a running Ollama.",
                  rc.OLLAMA_URL)
        return 1

    wanted = [rc.EMBED_MODEL]
    if LLM_BASE_URL.startswith(rc.OLLAMA_URL):
        wanted.append(LLM_MODEL)
    else:
        log.info("LLM endpoint %s is not this Ollama, not pulling a chat model", LLM_BASE_URL)

    present = installed_models()
    for model in wanted:
        if model in present:
            log.info("Present: %s", model)
        else:
            pull(model)
    return 0


if __name__ == "__main__":
    sys.exit(main())

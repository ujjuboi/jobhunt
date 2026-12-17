"""
LLM access layer for JobHunt.

Wraps the OpenAI-compatible oMLX endpoint (/v1) with:
  - a default model resolver (env -> user config -> builtin default)
  - a retry policy for transient failures (connect/timeout/429/5xx)
  - sensible timeouts on the underlying HTTP connections
  - shared logging helpers

Everything in this module is usable offline (no network at import time); the
client is only created lazily inside the call helpers.
"""
import asyncio
import logging
import os
import random
import time
from functools import wraps
from typing import Dict, Any, Iterator, List, Optional

logger = logging.getLogger("jobhunt.llm")

# Import these here to make sure they exist for type checking
try:
    from openai import APIConnectionError, APITimeoutError
except ImportError:
    pass
try:
    import httpx
except ImportError:
    pass

DEFAULT_CHAT_MODEL = "Mincofficial/Minico-M2-1.7B-MLX-bf16"
DEFAULT_EMBEDDING_MODEL = "bge-m3-mlx-fp16"
DEFAULT_TIMEOUT_SECONDS = 60.0
#: Short timeout for the one-shot model catalog lookup on the Settings screen.
MODEL_CATALOG_TIMEOUT_SECONDS = 5.0

# Transient conditions worth retrying with backoff.
TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}
# This list will be expanded with proper exception types during runtime
TRANSIENT_EXCEPTION_TYPES = (ConnectionError, TimeoutError, OSError)


def get_default_model(kind: str = "chat") -> str:
    """Resolve the model for a kind ('chat' | 'embedding').

    Precedence: JOBHUNT_*_MODEL env var -> user config -> builtin default.
    """
    env_var = f"JOBHUNT_{kind.upper()}_MODEL"
    env_val = os.environ.get(env_var)
    if env_val:
        return env_val
    try:
        from .config.user_config import get_user_config
        config = get_user_config()
        models = getattr(config, "model", None)
        if models is not None:
            val = getattr(models, kind, None)
            if val:
                return val
    except Exception:
        logger.debug("Could not read user config for model resolution", exc_info=True)
    if kind == "embedding":
        return DEFAULT_EMBEDDING_MODEL
    return DEFAULT_CHAT_MODEL


def is_transient_error(status_code: Optional[int], error: Optional[BaseException]) -> bool:
    """Return True if the error looks transient (retryable).

    Args:
        status_code: The HTTP status code if one is available, else ``None``.
        error: The raised exception if one is available, else ``None``.

    Returns:
        True for network/timeout/connect errors and 429/5xx statuses.
    """
    if status_code in TRANSIENT_STATUS_CODES:
        return True
    if error is not None:
        # Check if error is a transient exception type
        if isinstance(error, TRANSIENT_EXCEPTION_TYPES):
            return True
        # Handle string representations of exception types for dynamic exception checking
        exc_type_name = type(error).__name__
        exc_module = type(error).__module__
        full_type_name = f"{exc_module}.{exc_type_name}" if exc_module != "__main__" else exc_type_name
        if full_type_name in ("openai.APIConnectionError", "openai.APITimeoutError", 
                              "httpx.ConnectError", "httpx.TimeoutException"):
            return True
    return False


def retry(max_retries: int = 3, base_delay: float = 0.5, jitter: float = 0.1):
    """Decorator: retry a callable on transient errors with exponential backoff.

    Non-transient errors (auth failures, 4xx, malformed payloads) are re-raised
    on the first attempt. Transient errors are retried up to ``max_retries``.
    """
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            attempts = 0
            while True:
                try:
                    return func(*args, **kwargs)
                except Exception as error:
                    status = getattr(error, "status_code", None)
                    if status is None:
                        status = getattr(error, "status", None)
                    if attempts >= max_retries or not is_transient_error(status, error):
                        raise
                    attempts += 1
                    delay = base_delay * (2 ** (attempts - 1)) + random.uniform(0, jitter)
                    logger.warning(
                        "Retrying %s after transient error (%s), attempt %d/%d in %.2fs",
                        func.__name__, error, attempts, max_retries, delay,
                    )
                    time.sleep(delay)

        def wrapper_async(coro):
            @wraps(coro)
            async def async_wrapper(*args, **kwargs):
                attempts = 0
                while True:
                    try:
                        return await coro(*args, **kwargs)
                    except Exception as error:
                        status = getattr(error, "status_code", None)
                        if status is None:
                            status = getattr(error, "status", None)
                        if attempts >= max_retries or not is_transient_error(status, error):
                            raise
                        attempts += 1
                        delay = base_delay * (2 ** (attempts - 1)) + random.uniform(0, jitter)
                        logger.warning(
                            "Retrying %s after transient error (%s), attempt %d/%d in %.2fs",
                            coro.__name__, error, attempts, max_retries, delay,
                        )
                        await asyncio.sleep(delay)
            return async_wrapper

        if asyncio.iscoroutinefunction(func):
            return wrapper_async(func)
        return wrapper
    return decorator


def _build_client(
    max_retries: int = 2,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
):
    """Create the OpenAI client, with timeouts, from the current oMLX settings.

    Args:
        max_retries: Number of SDK-level retries for transient failures.
        timeout: Per-request timeout in seconds.

    Returns:
        A configured :class:`openai.OpenAI` client.
    """
    from openai import OpenAI
    from .config import get_omlx_settings

    settings = get_omlx_settings()
    return OpenAI(
        base_url=settings.base_url,
        api_key=settings.api_key,
        timeout=timeout,
        max_retries=max_retries,
    )


def list_available_models() -> List[str]:
    """List the model ids served by the configured oMLX endpoint.

    Queries the OpenAI-compatible models endpoint (``/models``) with a client
    built from the current oMLX settings. A single attempt is made (no
    retries): the Settings screen prefers a fast, graceful fallback to the
    configured model over a slow retry loop while the server is down.

    Returns:
        The available model ids, sorted alphabetically.

    Raises:
        Exception: Connection, authentication, and protocol failures propagate
            unchanged so callers can render a descriptive message.
    """
    client = _build_client(
        max_retries=0,
        timeout=MODEL_CATALOG_TIMEOUT_SECONDS,
    )
    response = client.models.list()
    return sorted(model.id for model in response.data)


@retry(max_retries=3)
def complete(messages: List[Dict[str, str]], model: Optional[str] = None, **kwargs: Any) -> str:
    """Run a chat completion and return the plain-text reply.

    ``model`` defaults to the resolved chat model. Any OpenAI kwargs
    (temperature, response_format, ...) are forwarded.
    """
    resolved_model = model or get_default_model("chat")
    logger.info(
        "LLM complete request: model=%s messages=%d",
        resolved_model, len(messages),
    )
    client = _build_client()
    started = time.monotonic()
    response = client.chat.completions.create(
        model=resolved_model,
        messages=messages,
        **kwargs,
    )
    reply = response.choices[0].message.content or ""
    logger.info(
        "LLM complete done: model=%s chars=%d preview=%r in %.2fs",
        resolved_model, len(reply), reply[:120], time.monotonic() - started,
    )
    return reply


def stream(messages: List[Dict[str, str]], model: Optional[str] = None, **kwargs: Any) -> Iterator[str]:
    """Stream a chat completion, yielding text deltas as they arrive.

    Transient errors (connection drop, 5xx, 429) restart the stream; the caller
    sees an uninterrupted sequence of deltas. Non-transient errors propagate.
    """
    resolved_model = model or get_default_model("chat")
    logger.info(
        "LLM stream request: model=%s messages=%d",
        resolved_model, len(messages),
    )
    attempts = 0
    started = time.monotonic()
    # Keep track of what's already been yielded to avoid duplication on restart
    seen_content = ""
    yield_count = 0
    while True:
        try:
            client = _build_client()
            response = client.chat.completions.create(
                model=resolved_model,
                messages=messages,
                stream=True,
                **kwargs,
            )
            for chunk in response:
                if chunk.choices:
                    delta = chunk.choices[0].delta
                    if delta and delta.content:
                        # Only yield content that hasn't been seen yet
                        content_to_yield = delta.content
                        if content_to_yield.startswith(seen_content):
                            content_to_yield = content_to_yield[len(seen_content):]
                        if content_to_yield:
                            seen_content += content_to_yield
                            yield_count = yield_count + 1
                            logger.debug(
                                "LLM stream chunk %d: %r",
                                yield_count, content_to_yield[:80],
                            )
                            yield content_to_yield
            logger.info(
                "LLM stream done: model=%s chunks=%d chars=%d in %.2fs",
                resolved_model, yield_count, len(seen_content),
                time.monotonic() - started,
            )
            return
        except Exception as error:
            status = getattr(error, "status_code", None)
            if status is None:
                status = getattr(error, "status", None)
            if attempts >= 3 or not is_transient_error(status, error):
                logger.warning(
                    "LLM stream failed after %d chunks: %s",
                    yield_count, error,
                )
                raise
            attempts += 1
            delay = 0.5 * (2 ** (attempts - 1)) + random.uniform(0, 0.1)
            logger.warning("Restarting stream after transient error (%s), attempt %d/3 in %.2fs",
                            error, attempts, delay)
            time.sleep(delay)
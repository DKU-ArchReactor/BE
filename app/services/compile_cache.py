"""Redis compilation cache with artifact TTL synchronization and graceful fallback."""
import gzip
import hashlib
import json
import uuid

from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis_client import get_redis
from app.core.simulation_token import TOKEN_TTL_SECONDS, create_simulation_token
from app.core.storage import ARTIFACT_TTL_SECONDS, presigned_get_url
from app.schemas.build import BuildCompileRequest, BuildCompileResponse

COMPILE_CACHE_TTL_SECONDS = 600


def build_cache_key(body: BuildCompileRequest) -> str:
    payload = json.dumps(
        {
            "content": body.content,
            "lang": body.lang,
            "compiler_opt": body.compiler_opt,
            "compile_profile": body.compile_profile,
        },
        sort_keys=True,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"cache:compile:{digest}"


def get_cached_compile(body: BuildCompileRequest) -> BuildCompileResponse | None:
    if not settings.REDIS_CACHE_ENABLED:
        return None
    client = get_redis()
    if client is None:
        return None
    try:
        raw = client.get(build_cache_key(body))
        if raw is None:
            return None
        cached = json.loads(raw.decode("utf-8"))
        binary_key = cached.get("binary_key")
        assembly_key = cached.get("assembly_key")
        if binary_key:
            if not client.exists(f"artifact:{binary_key}"):
                return None
            client.expire(f"artifact:{binary_key}", ARTIFACT_TTL_SECONDS)
        if assembly_key:
            client.expire(f"artifact:{assembly_key}", ARTIFACT_TTL_SECONDS)
        artifact_id = cached.get("artifact_id")
        simulation_token = (
            create_simulation_token(uuid.UUID(artifact_id))
            if artifact_id and cached.get("has_simulation_token")
            else None
        )
        return BuildCompileResponse(
            build_id=None,
            simulation_token=simulation_token,
            simulation_token_expires_in=TOKEN_TTL_SECONDS if simulation_token else None,
            status=cached["status"],
            assembly_url=presigned_get_url(assembly_key) if assembly_key else None,
            binary_url=presigned_get_url(binary_key) if binary_key else None,
            log=cached["log"],
            analysis=cached.get("analysis"),
            analysis_error=cached.get("analysis_error"),
            diagnostics=cached.get("diagnostics") or [],
            tutor=cached.get("tutor"),
        )
    except (RedisError, ValueError, KeyError, TypeError):
        return None


def set_cached_compile(
    body: BuildCompileRequest,
    *,
    artifact_id: uuid.UUID,
    has_simulation_token: bool,
    status_value: str,
    assembly_key: str | None,
    binary_key: str | None,
    log: str,
    analysis: dict | None,
    analysis_error: str | None,
    diagnostics: list,
    tutor: dict | None,
) -> None:
    if not settings.REDIS_CACHE_ENABLED:
        return
    client = get_redis()
    if client is None:
        return
    try:
        payload = {
            "artifact_id": str(artifact_id),
            "has_simulation_token": has_simulation_token,
            "status": status_value,
            "assembly_key": assembly_key,
            "binary_key": binary_key,
            "log": log,
            "analysis": analysis,
            "analysis_error": analysis_error,
            "diagnostics": diagnostics,
            "tutor": tutor,
        }
        client.set(
            build_cache_key(body),
            json.dumps(payload),
            ex=COMPILE_CACHE_TTL_SECONDS,
        )
    except (RedisError, TypeError, ValueError):
        pass


def sim_cache_key(elf: bytes, mode: str, max_cycles: int) -> str:
    digest = hashlib.sha256(elf).hexdigest()
    return f"cache:sim:gz:{digest}:{mode}:{max_cycles}"


def get_cached_simulation(elf: bytes, mode: str, max_cycles: int) -> bytes | None:
    if not settings.REDIS_CACHE_ENABLED:
        return None
    client = get_redis()
    if client is None:
        return None
    try:
        return client.get(sim_cache_key(elf, mode, max_cycles))
    except RedisError:
        return None


def set_cached_simulation(elf: bytes, mode: str, max_cycles: int, payload: bytes) -> None:
    if not settings.REDIS_CACHE_ENABLED:
        return
    client = get_redis()
    if client is None:
        return
    try:
        compressed = gzip.compress(payload, compresslevel=4)
        client.set(sim_cache_key(elf, mode, max_cycles), compressed, ex=COMPILE_CACHE_TTL_SECONDS)
    except RedisError:
        pass

"""Tests for Redis compilation cache, artifact fallback, and /api/v1/health."""
import uuid
from redis.exceptions import RedisError

from app.core import storage
from app.schemas.build import BuildCompileRequest
from app.services import compile_cache


class FakeRedis:
    def __init__(self):
        self.store = {}
        self.ttls = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value, ex=None):
        self.store[key] = value if isinstance(value, bytes) else value.encode("utf-8")
        if ex is not None:
            self.ttls[key] = ex

    def exists(self, key):
        return 1 if key in self.store else 0

    def expire(self, key, ex):
        if key in self.store:
            self.ttls[key] = ex
            return True
        return False


def test_compile_cache_roundtrip_and_ttl_refresh(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(compile_cache, "get_redis", lambda: fake)
    monkeypatch.setattr(storage, "get_redis", lambda: fake)
    monkeypatch.setattr(compile_cache.settings, "REDIS_CACHE_ENABLED", True)
    monkeypatch.setattr(compile_cache.settings, "JWT_SECRET_KEY", "test-secret-for-unit-test")
    monkeypatch.setattr(storage.settings, "AWS_S3_BUCKET", "")

    req = BuildCompileRequest(content="int main(){return 0;}", lang="c", compiler_opt="-O0", compile_profile="rv32im")
    artifact_id = uuid.uuid4()
    binary_key = f"builds/anon/{artifact_id}/binary.elf"
    storage.upload_bytes(binary_key, b"\x7fELF", "application/octet-stream")
    fake.ttls[f"artifact:{binary_key}"] = 10

    compile_cache.set_cached_compile(
        req,
        artifact_id=artifact_id,
        has_simulation_token=True,
        status_value="success",
        assembly_key=None,
        binary_key=binary_key,
        log="ok",
        analysis=None,
        analysis_error=None,
        diagnostics=[],
        tutor=None,
    )

    hit = compile_cache.get_cached_compile(req)
    assert hit is not None
    assert hit.status == "success"
    assert hit.simulation_token is not None
    assert hit.binary_url == f"/api/v1/build/artifact?key={binary_key.replace('/', '%2F')}"
    assert fake.ttls[f"artifact:{binary_key}"] == storage.ARTIFACT_TTL_SECONDS


def test_compile_cache_falls_back_on_redis_error(monkeypatch):
    class BrokenRedis:
        def get(self, key):
            raise RedisError("connection refused")

        def set(self, key, value, ex=None):
            raise RedisError("connection refused")

    monkeypatch.setattr(compile_cache, "get_redis", lambda: BrokenRedis())
    monkeypatch.setattr(compile_cache.settings, "REDIS_CACHE_ENABLED", True)
    req = BuildCompileRequest(content="int main(){return 1;}", lang="c", compiler_opt="-O0", compile_profile="rv32im")

    assert compile_cache.get_cached_compile(req) is None
    compile_cache.set_cached_compile(
        req,
        artifact_id=uuid.uuid4(),
        has_simulation_token=False,
        status_value="success",
        assembly_key=None,
        binary_key=None,
        log="ok",
        analysis=None,
        analysis_error=None,
        diagnostics=[],
        tutor=None,
    )

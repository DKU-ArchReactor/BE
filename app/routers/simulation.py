import gzip
import uuid
import json
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from app.core.database import get_db
from app.core.deps import get_current_user_optional
from app.core.simulation_token import anonymous_binary_key
from app.core.storage import download_bytes
from app.models.build import Build, BuildStatus
from app.models.user import User
from app.schemas.simulation import SimulationRequest, SimulationResponse
from app.services.simulation_service import MAX_ELF, run_simulation
from app.services.tutor import simulation_explanations
from app.services import compile_cache
from app.services.assistant.context import build_snapshot, store_snapshot

router = APIRouter(prefix='/api/v1/simulation', tags=['simulation'])


def owned_binary(db, user, build_id):
    build = db.get(Build, build_id)
    if build is None:
        raise HTTPException(404, 'Build not found')
    if build.file.project.user_id != user.user_id:
        raise HTTPException(403, 'Access denied')
    if build.status != BuildStatus.success or not build.binary_key:
        raise HTTPException(409, 'Build has no successful ELF artifact')
    return build.binary_key


@router.post('/run', response_model=SimulationResponse, summary='시뮬레이션 실행', description=(
    '로그인 사용자는 build_id, 비로그인 체험은 빌드 응답의 simulation_token으로 실행한다. '
    '두 필드 중 하나만 지정한다. 만료된 토큰은 410을 반환하며 재컴파일해야 한다. '
    'single은 명령어 하나를 한 클록에 완료하고 pipeline은 5단계 파이프라인으로 실행한다. '
    'COMPLETED, CYCLE_LIMIT, SIMULATION_ERROR는 execution_status로 구분한다.'
))
async def simulate(body: SimulationRequest, request: Request,
                   db: Session = Depends(get_db), user: User | None = Depends(get_current_user_optional)):
    if body.capture_assistant_context and user is None:
        raise HTTPException(401, 'Authentication required to capture assistant context')
    handler_start = time.perf_counter()
    timings = {}
    lookup_start = time.perf_counter()
    if body.simulation_token is not None:
        key = anonymous_binary_key(body.simulation_token)
    else:
        if user is None:
            raise HTTPException(401, 'Authentication required to simulate a saved build',
                                headers={'WWW-Authenticate': 'Bearer'})
        key = await run_in_threadpool(owned_binary, db, user, body.build_id)
    timings['be-lookup'] = (time.perf_counter() - lookup_start) * 1000
    try:
        s3_start = time.perf_counter()
        elf = await run_in_threadpool(download_bytes, key, MAX_ELF)
        timings['s3-read'] = (time.perf_counter() - s3_start) * 1000
    except ValueError:
        raise HTTPException(413, 'ELF exceeds 256 KiB') from None
    if not body.capture_assistant_context:
        cache_start = time.perf_counter()
        cached_sim = await run_in_threadpool(
            compile_cache.get_cached_simulation, elf, body.mode, body.max_cycles
        )
        if cached_sim is not None:
            timings['redis-sim-cache'] = (time.perf_counter() - cache_start) * 1000
            timings['be-handler'] = (time.perf_counter() - handler_start) * 1000
            headers = {
                'Vary': 'Accept-Encoding',
                'Server-Timing': ', '.join(f'{name};dur={duration:.3f}' for name, duration in timings.items()),
            }
            if 'gzip' in request.headers.get('accept-encoding', '').lower():
                headers['Content-Encoding'] = 'gzip'
                return Response(cached_sim, media_type='application/json', headers=headers)
            return Response(gzip.decompress(cached_sim), media_type='application/json', headers=headers)
    result = await run_simulation(elf, body.mode, body.max_cycles, request.is_disconnected, timings=timings)
    result["tutor"] = await run_in_threadpool(
        simulation_explanations, result["result"], elf_bytes=elf
    )
    if body.capture_assistant_context:
        try:
            payload, version = await run_in_threadpool(build_snapshot, result, elf)
            result['assistant_context'] = await run_in_threadpool(store_snapshot, db, user.user_id, payload, version)
        except (ValueError, KeyError, TypeError):
            result['assistant_context'] = {'available': False, 'code': 'CONTEXT_UNSUPPORTED_RESULT'}
        except SQLAlchemyError:
            await run_in_threadpool(db.rollback)
            result['assistant_context'] = {'available': False, 'code': 'CONTEXT_STORAGE_UNAVAILABLE'}
    prepare_start = time.perf_counter()
    result = jsonable_encoder(result)
    timings['be-json-prepare'] = (time.perf_counter() - prepare_start) * 1000
    encode_start = time.perf_counter()
    content = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    timings['be-json-encode'] = (time.perf_counter() - encode_start) * 1000
    if not body.capture_assistant_context:
        await run_in_threadpool(
            compile_cache.set_cached_simulation, elf, body.mode, body.max_cycles, content
        )
    timings['be-handler'] = (time.perf_counter() - handler_start) * 1000
    return Response(content, media_type='application/json', headers={
        'Server-Timing': ', '.join(f'{name};dur={duration:.3f}' for name, duration in timings.items()),
    })

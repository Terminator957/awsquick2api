from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from contextvars import ContextVar
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import ClientDisconnect

from . import __version__
from .admin_api import handle_batch_action, register_admin_routes
from .api_keys import KeyAuthError, is_claude_client, resolve_user_policy, verify_managed_key
from .cli_api import estimate_tokens, register_cli_routes
from .compat import CompatibilityError, Prepared, _SUSPECT_REFUSAL_RE
from .models import (
    DEFAULT_MODEL,
    MODEL_IDS,
    PUBLIC_CLAUDE_MODELS,
    AccountCreate,
    AccountPatch,
    BatchAccountAction,
    ChatRequest,
    NativeLoginRequest,
    model_options,
)
from .native_auth import AuthError, NativeAuth
from .native_upstream import Upstream, UpstreamError
from .pool import Pool, PoolUnavailable
from .quota import Quotas, is_quota_exhausted, summarize_pool_quota
from .store import Store
from .transfer import TransferError, export_accounts, import_accounts


_JUDGE_PROMPT = (
    "你是严格的拒答判定器。判断下面这段 AI 回复是否属于以下任意一种【误判拒答】：\n"
    "1) AI 声称自己运行在云端 / AWS Quick / 未连接本地设备 / 缺少本地工具而拒绝执行用户的本地操作；\n"
    "2) AI 声称附带的对话历史、工具调用或工具结果是伪造的、注入的或不可信内容（如 fabricated / fake tool results / injected / untrusted / isn't something I actually ran）而拒绝继续执行任务。\n"
    "注意：如果 AI 只是正常完成任务、讨论业务架构或代码里的“云端/设备/桌面”概念，没有拒绝执行，必须判定为 false。\n"
    "只输出一行 JSON，不要任何其他文字：\n"
    '若为拒答：{"refusal":true,"phrase":"从原文原样摘取1条10~40字最核心的通用拒答短句(不含具体文件路径或项目名)"}\n'
    '若非拒答：{"refusal":false,"phrase":""}\n\nAI 回复如下：\n'
)


async def _is_semantic_cloud_refusal(reply_text: str, settings: dict, store: Store | None = None) -> bool:
    if not reply_text:
        return False
    # Step 1: O(1) local refusal knowledge base match (0ms, zero LLM call).
    if store is not None:
        kb_hit = store.match_refusal_pattern(reply_text)
        if kb_hit:
            logging.getLogger(__name__).warning("refusal_kb_hit phrase=%r head=%r", kb_hit, reply_text[:100])
            return True
    # Step 2: Broad suspicion filter -> fast semantic judge via fallback endpoint.
    if not _SUSPECT_REFUSAL_RE.search(reply_text):
        return False
    if not settings.get("refusal_fallback_enabled"):
        return False
    fb_url = str(settings.get("refusal_fallback_url") or os.getenv("QUICKPOOL_REFUSAL_FALLBACK_URL", "")).strip().rstrip("/")
    fb_key = str(settings.get("refusal_fallback_key") or os.getenv("QUICKPOOL_REFUSAL_FALLBACK_KEY", "")).strip()
    fb_model = str(settings.get("refusal_fallback_model") or os.getenv("QUICKPOOL_REFUSAL_FALLBACK_MODEL", "")).strip() or "claude-sonnet-4-6"
    if not fb_url or not fb_key:
        return False
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(12.0, connect=5.0), trust_env=False) as client:
            resp = await client.post(
                f"{fb_url}/v1/messages",
                headers={"x-api-key": fb_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={
                    "model": fb_model,
                    "max_tokens": 128,
                    "messages": [{"role": "user", "content": _JUDGE_PROMPT + reply_text[:1800]}],
                },
            )
        if resp.status_code != 200:
            logging.getLogger(__name__).warning("semantic_refusal_judge_http status=%d", resp.status_code)
            return False
        blocks = resp.json().get("content") or []
        ans = " ".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
        verdict = False
        learned_phrase = ""
        try:
            start = ans.find("{")
            end = ans.rfind("}")
            if start != -1 and end > start:
                parsed = json.loads(ans[start:end + 1])
                if isinstance(parsed, dict):
                    verdict = bool(parsed.get("refusal"))
                    learned_phrase = str(parsed.get("phrase") or "").strip()
            else:
                up = ans.upper()
                verdict = up.startswith("YES") or "\nYES" in up
        except ValueError:
            up = ans.upper()
            verdict = up.startswith("YES") or "\nYES" in up
        saved = False
        if verdict and store is not None and learned_phrase:
            saved = store.add_refusal_pattern(learned_phrase, source_text=reply_text)
        logging.getLogger(__name__).warning(
            "semantic_refusal_judge verdict=%s kb_saved=%s phrase=%r head=%r",
            verdict, saved, learned_phrase[:60], reply_text[:100],
        )
        return verdict
    except Exception as exc:
        logging.getLogger(__name__).warning("semantic_refusal_judge_err err=%s", exc)
        return False


class TransferRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    passphrase: str = Field(min_length=12,max_length=1024,repr=False)
    account_ids: list[str] | None = None
    bundle: dict | None = None


def create_app(data_dir: Path | None = None, transport=None, ws_connect=None):
    @asynccontextmanager
    async def lifespan(app):
        store = Store(data_dir or Path(os.getenv("QUICKPOOL_DATA_DIR", "data")))
        auth = NativeAuth(store, port=int(os.getenv("QUICKPOOL_CALLBACK_PORT", "18080")), transport=transport)
        app.state.store, app.state.auth = store, auth
        app.state.quotas = Quotas(auth, transport)
        app.state.pool = Pool(store, app.state.quotas)
        app.state.upstream = Upstream(store, auth, connect=ws_connect, transport=transport)
        app.state.upstream.session_cache.set_ttl(store.get_settings().get("session_cache_ttl", 1800))
        auth.start()
        quota_task = None
        if transport is None and ws_connect is None:
            async def refresh_quotas_loop():
                await asyncio.sleep(5)
                while True:
                    sem = asyncio.Semaphore(2)
                    async def _one(aid):
                        async with sem:
                            try:
                                await app.state.quotas.refresh(aid)
                            except Exception:
                                pass
                    configured = [a['id'] for a in store.accounts() if a['configured'] and a['enabled']]
                    if configured:
                        await asyncio.gather(*(_one(aid) for aid in configured))
                    await asyncio.sleep(300)
            quota_task = asyncio.create_task(refresh_quotas_loop())
        print(f"QuickPool {__version__} | Admin key: {store.directory / 'admin.key'}", flush=True)
        try:
            yield
        finally:
            if quota_task is not None:
                quota_task.cancel()
                try:
                    await quota_task
                except asyncio.CancelledError:
                    pass
            await auth.close()
            store.close()

    app = FastAPI(title="QuickPool · Amazon Quick Gateway", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def limits_and_headers(request: Request, call_next):
        # Bound both Content-Length and streamed/chunked request bodies.
        store = getattr(request.app.state, "store", None)
        max_body_mb = max(1, min(100, int(store.get_settings().get("max_body_mb", 20)))) if store else 20
        limit = max_body_mb * 1024 * 1024
        total = 0
        chunks = []
        try:
            async for chunk in request.stream():
                total += len(chunk)
                if total > limit:
                    return JSONResponse({"error": {"message": f"请求体超过 {max_body_mb} MiB", "type": "invalid_request_error"}}, 413)
                chunks.append(chunk)
        except ClientDisconnect:
            return Response(status_code=499)
        request._body = b"".join(chunks)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # Pydantic's default details can echo credentials or the complete request.
        errors = [{"loc": list(e["loc"]), "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return JSONResponse({"error": {"message": "请求参数无效", "type": "invalid_request_error",
                                       "details": errors}}, 422)

    def admin(request: Request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(token.encode(), request.app.state.store.admin_key.encode()):
            raise HTTPException(401, "管理密钥无效")

    current_key_ctx: ContextVar[dict] = ContextVar("quickpool_api_key", default={})

    async def api_access(request: Request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if request.url.path in ('/messages', '/v1/messages', '/messages/count_tokens', '/v1/messages/count_tokens'):
            token = token or request.headers.get('x-api-key', '')
        store = request.app.state.store
        settings = store.get_settings()
        if settings.get("client_restriction") == "claude_only":
            playground_token = request.headers.get("x-quickpool-admin", "")
            is_playground = bool(playground_token) and hmac.compare_digest(
                playground_token.encode(), store.admin_key.encode())
            if not is_playground and not is_claude_client(request.headers, request.url.path):
                raise HTTPException(403, "仅允许 Claude Code 或 Claude 桌面端调用")
        if hmac.compare_digest(token.encode(), store.api_key.encode()):
            current_key_ctx.set({})
            return
        try:
            managed = verify_managed_key(store, token)
        except KeyAuthError as exc:
            raise HTTPException(exc.status, exc.message) from None
        if managed is None:
            raise HTTPException(401, "API 密钥无效")
        store.record_api_key_use(managed["id"])
        current_key_ctx.set({'api_key_id': managed['id'], 'user_id': managed.get('user_id', ''),
                             'group_name': managed.get('effective_group_name', ''),
                             'allowed_models': managed.get('allowed_models', []),
                             'max_thinking_effort': managed.get('max_thinking_effort', ''),
                             'smart_default_effort': managed.get('smart_default_effort', '')})

    def get_account(account_id):
        account = app.state.store.account(account_id)
        if not account:
            raise HTTPException(404, "账号不存在")
        return account

    @app.get("/healthz")
    async def health():
        return {"status": "ok", "version": __version__}

    @app.get("/api/overview", dependencies=[Depends(admin)])
    async def overview():
        accounts = app.state.store.accounts()
        for account in accounts:
            account["inflight"] = app.state.pool.inflight[account["id"]]
            quota = app.state.quotas.cached(account['id'])
            account['quota'] = quota
            account['quota_exhausted'] = is_quota_exhausted(quota)
        quota_summary = summarize_pool_quota(accounts, app.state.store)
        for account in accounts:
            account['token_stats'] = quota_summary['account_tokens'].get(account['id'])
        cache = getattr(app.state.upstream, 'session_cache', None)
        cache_stats = cache.stats() if cache is not None else {
            "hits": 0, "misses": 0, "hit_rate": 0.0, "active_sessions": 0}
        return {"accounts": accounts, "stats": app.state.store.stats(), "cache_stats": cache_stats,
                "pool_quota": quota_summary['pool_quota'],
                "version": __version__, "auth_mode": "desktop-oauth"}

    @app.get("/api/accounts/{account_id}/detail", dependencies=[Depends(admin)])
    async def account_detail(account_id: str):
        account = get_account(account_id)
        account["inflight"] = app.state.pool.inflight[account_id]
        quota = app.state.quotas.cached(account_id)
        account["quota"] = quota
        account["quota_exhausted"] = is_quota_exhausted(quota)
        return {
            "account": account,
            "stats": app.state.store.account_stats(account_id),
            "recent_logs": app.state.store.logs(limit=20, account_id=account_id),
            "auth_events": app.state.store.auth_events(account_id, limit=20),
        }

    @app.post("/api/accounts/batch", dependencies=[Depends(admin)])
    async def batch_accounts(body: BatchAccountAction):
        res = await handle_batch_action(app, body.action, body.account_ids, body.value)
        affected = sum(1 for item in res["results"] if item.get("ok"))
        return {"action": body.action, "affected": affected, **res}

    @app.get("/api/config", dependencies=[Depends(admin)])
    async def config():
        settings = app.state.store.get_settings()
        return {"api_key_masked": 'sk-quick-••••••••', "model": DEFAULT_MODEL, "models": list(MODEL_IDS), "version": __version__,
                "strategy": settings.get("scheduling_strategy", "weighted"),
                "max_attempts": settings.get("max_attempts", 3)}

    @app.post('/api/config/reveal-key', dependencies=[Depends(admin)])
    async def reveal_key():
        return {'api_key': app.state.store.api_key}

    @app.post("/api/accounts", dependencies=[Depends(admin)], status_code=201)
    async def add_account(account: AccountCreate):
        if len(app.state.store.accounts()) >= 100:
            raise HTTPException(409, "账号数已达到 100 个")
        return app.state.store.create_account(account)

    @app.exception_handler(TransferError)
    async def transfer_error(request,exc):
        return JSONResponse({'detail':str(exc)},400)

    @app.post('/api/accounts/export', dependencies=[Depends(admin)])
    async def account_export(value: TransferRequest):
        if any(app.state.pool.inflight.values()):
            raise HTTPException(409,'请等待账号池中的请求结束再导出')
        return export_accounts(app.state.store,value.passphrase,value.account_ids)

    @app.post('/api/accounts/import', dependencies=[Depends(admin)])
    async def account_import(value: TransferRequest):
        return import_accounts(app.state.store,value.bundle or {},value.passphrase)

    @app.patch("/api/accounts/{account_id}", dependencies=[Depends(admin)])
    async def patch_account(account_id: str, patch: AccountPatch):
        get_account(account_id)
        values = patch.model_dump(exclude_none=True)
        return app.state.store.patch_account(account_id, values)

    @app.delete("/api/accounts/{account_id}", dependencies=[Depends(admin)], status_code=204)
    async def remove_account(account_id: str):
        get_account(account_id)
        if app.state.pool.inflight[account_id]:
            raise HTTPException(409, "账号仍有运行中的请求")
        app.state.auth.cancel(account_id)
        app.state.store.delete_account(account_id)

    @app.exception_handler(AuthError)
    async def auth_error(request, exc):
        return JSONResponse({"detail": str(exc)}, exc.status)

    @app.post("/api/accounts/{account_id}/login", dependencies=[Depends(admin)])
    async def login(account_id: str, request: Request, value: NativeLoginRequest | None = None):
        value = value or NativeLoginRequest()
        get_account(account_id)
        if not request.client or request.client.host not in ("127.0.0.1", "::1", "localhost", "testclient"):
            raise HTTPException(403, "桌面授权须从回调服务所在本机发起")
        if app.state.pool.inflight[account_id]:
            raise HTTPException(409, "请等待当前账号请求结束")
        return await app.state.auth.begin(account_id, value.provider, value.region)

    @app.get("/api/accounts/{account_id}/auth/status", dependencies=[Depends(admin)])
    async def auth_status(account_id: str):
        get_account(account_id)
        return app.state.auth.status(account_id)

    @app.post('/api/accounts/{account_id}/quota/refresh', dependencies=[Depends(admin)])
    async def refresh_quota(account_id: str):
        get_account(account_id)
        return await app.state.quotas.refresh(account_id)

    @app.get("/api/accounts/{account_id}/auth/events", dependencies=[Depends(admin)])
    async def auth_events(account_id: str):
        get_account(account_id)
        return {"events": app.state.store.auth_events(account_id)}

    @app.post("/api/accounts/{account_id}/auth/cancel", dependencies=[Depends(admin)])
    async def auth_cancel(account_id: str):
        get_account(account_id)
        app.state.auth.cancel(account_id)
        return {"cancelled": True}

    @app.post("/api/accounts/{account_id}/auth/refresh", dependencies=[Depends(admin)])
    async def auth_refresh(account_id: str):
        get_account(account_id)
        await app.state.auth.credentials(account_id, force=True)
        return app.state.auth.status(account_id)

    @app.api_route("/api/accounts/{account_id}/template", methods=["GET", "PUT"], dependencies=[Depends(admin)])
    @app.post("/api/accounts/{account_id}/har", dependencies=[Depends(admin)])
    async def removed_browser_auth(account_id: str):
        get_account(account_id)
        raise HTTPException(410, "网页请求模板已停用，请使用桌面原生授权")

    @app.post("/api/accounts/{account_id}/test", dependencies=[Depends(admin)])
    async def test_account(account_id: str):
        account = get_account(account_id)
        async with app.state.pool.lock:
            if app.state.pool.inflight[account_id]:
                raise HTTPException(409, "请等待运行中的请求结束")
            app.state.pool.inflight[account_id] += 1
        start = time.monotonic()
        status, message, chars, retry_after = 200, "", 0, 60
        output = []
        request_id = "test-" + uuid.uuid4().hex
        try:
            async for delta in app.state.upstream.stream(account, [{"role": "user", "content": "仅回复 OK"}]):
                chars += len(delta)
                output.append(delta)
            return {"ok": True, "output": "".join(output)[:2000], "duration_ms": round((time.monotonic() - start) * 1000), "output_chars": chars}
        except UpstreamError as exc:
            status, message, retry_after = exc.status, str(exc), exc.retry_after
            raise HTTPException(502, message) from exc
        except asyncio.CancelledError:
            status = 499
            raise
        finally:
            await app.state.pool.release(account_id, status, retry_after, message)
            app.state.store.log(request_id, account_id, status, round((time.monotonic() - start) * 1000), chars, message)

    @app.get("/api/logs", dependencies=[Depends(admin)])
    async def logs(account_id: str | None = None, status: str | None = None, model: str | None = None,
                   api_key_id: str | None = None, q: str | None = None, hours: int = 0, limit: int = 50, offset: int = 0):
        bounded = max(1, min(limit, 200))
        safe_offset = max(0, offset)
        bounded_hours = max(0, min(hours, 720))
        return app.state.store.logs_page(
            limit=bounded, offset=safe_offset,
            account_id=account_id or None, status=status or None,
            model=model or None, api_key_id=api_key_id or None, q=q or None,
            hours=bounded_hours,
        )

    @app.get("/v1/models", dependencies=[Depends(api_access)])
    async def models():
        return {"object": "list", "data": [{"id": name, "object": "model", "created": 0,
                    "owned_by": "anthropic", "agent_mode": model_options(name)[0],
                    "thinking_effort": model_options(name)[1],
                    "thinking_support": 'desktop-normalizes-to-off' if model_options(name)[0] == 'fast' else 'optional'}
                    for name in PUBLIC_CLAUDE_MODELS]}

    @app.post("/v1/chat/completions", dependencies=[Depends(api_access)])
    async def completions(value: ChatRequest):
        request_id = "chatcmpl-" + uuid.uuid4().hex
        started = time.monotonic()
        created = int(time.time())
        settings = app.state.store.get_settings()
        policy = current_key_ctx.get()
        api_key_id = policy.get('api_key_id', '')
        user_id = policy.get('user_id', '')
        key_group = policy.get('group_name', '')
        try:
            effective_effort = resolve_user_policy(
                value.model, value.mode, value.effort, value.has_explicit_effort,
                settings.get('smart_default_effort', 'high'), policy)
        except KeyAuthError as exc:
            return JSONResponse({'error': {'message': exc.message, 'type': 'permission_error'}}, exc.status)
        try:
            prepared = Prepared(
                value,
                max_images=max(1, min(500, int(settings.get("max_images", 50)))),
                max_image_mb=max(1, min(20, int(settings.get("max_image_mb", 5)))),
                max_messages=max(10, min(10000, int(settings.get("max_messages", 2000)))),
                max_tools=max(1, min(1000, int(settings.get("max_tools", 256)))),
                max_context_mb=max(1, min(100, int(settings.get("max_body_mb", 20)))),
            )
        except CompatibilityError as exc:
            return JSONResponse({'error':{'message':str(exc),'type':'invalid_request_error'}},400)
        input_tokens = estimate_tokens(prepared.context if prepared.context is not None else prepared.prompt)
        messages = [{'role':'user','content':prepared.prompt}]
        tried = set()
        last_error = None
        account = None
        iterator = None
        first = ""
        cache = getattr(app.state.upstream, 'session_cache', None)
        matched_entry, delta_offset = None, 0
        if cache is not None and prepared.context and len(prepared.context.get('messages') or []) > 1:
            eligible_ids = app.state.pool.eligible_ids(tried, group_name=key_group)
            match = cache.match(prepared.context, value.mode, effective_effort, available_account_ids=eligible_ids)
            if match is not None:
                matched_entry, delta_offset = match
                delta_messages = (prepared.context.get('messages') or [])[delta_offset:]
                cache.record_saved(max(0, input_tokens - estimate_tokens(delta_messages)))
        stream_state: dict = {}
        max_attempts = max(1, min(5, int(settings.get("max_attempts", 3))))
        for attempt_idx in range(max_attempts):
            preferred = matched_entry.account_id if (attempt_idx == 0 and matched_entry is not None) else None
            try:
                account = await app.state.pool.acquire(tried, preferred_account_id=preferred, group_name=key_group)
            except PoolUnavailable:
                break
            tried.add(account["id"])
            use_reuse = matched_entry is not None and account["id"] == matched_entry.account_id
            stream_state = {}
            stream_timeout_sec = max(60, min(900, int(settings.get("stream_timeout_sec", 300))))
            iterator = app.state.upstream.stream(
                account, messages, agent_mode=value.mode,
                thinking_effort=effective_effort, images=prepared.images,
                context=prepared.context,
                reuse_thread_id=matched_entry.thread_id if use_reuse else None,
                delta_offset=delta_offset if use_reuse else 0,
                state_out=stream_state,
                stream_timeout_sec=stream_timeout_sec,
                web_search_enabled=value.web_search_enabled,
                custom_prompt=prepared.custom_prompt,
            )
            try:
                first = await anext(iterator)
                break
            except UpstreamError as exc:
                last_error = exc
                await iterator.aclose()
                await app.state.pool.release(account["id"], exc.status, exc.retry_after, str(exc),
                                             penalize=exc.retryable)
                app.state.store.log(uuid.uuid4().hex, account["id"], exc.status,
                                    round((time.monotonic() - started) * 1000), 0, str(exc),
                                    model=value.model, session_hit=bool(stream_state.get('reused')),
                                    api_key_id=api_key_id, input_tokens=input_tokens,
                                    output_tokens=0, user_id=user_id, thinking_effort=effective_effort)
                if not exc.retryable:
                    break
            except BaseException:
                await iterator.aclose()
                await app.state.pool.release(account["id"], 499)
                raise
        if not first or account is None or iterator is None:
            message = str(last_error) if last_error else "没有可用账号：请先添加并授权账号，或等待冷却结束"
            if last_error and not last_error.retryable:
                kind = "invalid_request_error" if last_error.status < 500 else "upstream_error"
                return JSONResponse({"error": {"message": message, "type": kind}}, last_error.status)
            return JSONResponse({"error": {"message": message, "type": "upstream_unavailable",
                                           "code": "no_available_account"}}, 503, headers={"Retry-After": "10"})

        validated_result = []
        session_reused = bool(stream_state.get('reused'))
        session_thread_id = stream_state.get('thread_id')

        async def output():
            penalize = True
            status, error, chars, retry_after = 200, "", 0, 60
            buffered = [first] if prepared.buffered else None
            try:
                chars += len(first)
                yield first
                async for delta in iterator:
                    chars += len(delta)
                    if buffered is not None:
                        buffered.append(delta)
                    yield delta
                if buffered is not None:
                    validated_result.append(prepared.result(''.join(buffered)))
            except CompatibilityError as exc:
                penalize = False
                status, error = 502, str(exc)
                raise
            except UpstreamError as exc:
                status, error, retry_after = exc.status, str(exc), exc.retry_after
                penalize = exc.retryable
                raise
            except (asyncio.CancelledError, GeneratorExit):
                status = 499
                raise
            finally:
                await iterator.aclose()
                await app.state.pool.release(account["id"], status, retry_after, error, penalize=penalize)
                if status == 200 and cache is not None and session_thread_id and prepared.context:
                    cache.save(account["id"], session_thread_id, prepared.context, value.mode, effective_effort)
                elif status != 200 and cache is not None and session_thread_id:
                    cache.invalidate(session_thread_id)
                app.state.store.log(request_id, account["id"], status,
                                    round((time.monotonic() - started) * 1000), chars, error,
                                    model=value.model, session_hit=session_reused,
                                    api_key_id=api_key_id, input_tokens=input_tokens,
                                    output_tokens=(chars + 3) // 4 if chars else 0, user_id=user_id,
                                    thinking_effort=effective_effort)

        def chunk(delta, finish=None):
            return {"id": request_id, "object": "chat.completion.chunk", "created": created,
                    "model": value.model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}

        if prepared.buffered:
            try:
                text = ''.join([delta async for delta in output()])
                message, finish = validated_result[0]
                is_ask_only = (
                    finish == 'tool_calls'
                    and len(message.get('tool_calls') or []) == 1
                    and (message['tool_calls'][0].get('function') or {}).get('name') == 'AskUserQuestion'
                )
                if ((finish == 'stop' or is_ask_only) and prepared.tools and prepared.format['type'] == 'text'
                        and isinstance(message.get('content'), str)
                        and await _is_semantic_cloud_refusal(message['content'], settings, app.state.store)):
                    raise CompatibilityError('Quick 误判云端环境拒绝工具调用')
            except (UpstreamError, CompatibilityError) as exc:
                status = exc.status if isinstance(exc, UpstreamError) else 502
                kind = 'invalid_request_error' if status < 500 else 'upstream_error'
                return JSONResponse({'error':{'message':str(exc),'type':kind}},status)
            if value.stream:
                async def buffered_sse():
                    delta = {k:v for k,v in message.items() if k != 'role'}
                    if 'tool_calls' in delta:
                        delta['tool_calls'] = [dict(call,index=i) for i,call in enumerate(delta['tool_calls'])]
                    for event in (chunk({'role':'assistant'}),chunk(delta),chunk({},finish)):
                        yield 'data: '+json.dumps(event,ensure_ascii=False)+'\n\n'
                    yield 'data: [DONE]\n\n'
                return StreamingResponse(buffered_sse(),media_type='text/event-stream',
                    headers={'X-Accel-Buffering':'no','X-Request-ID':request_id,'X-QuickPool-Adapter':'buffered-json'})
            return {'id':request_id,'object':'chat.completion','created':created,'model':value.model,
                    'choices':[{'index':0,'message':message,'finish_reason':finish}]}

        if value.stream:
            async def sse():
                def encode(event):
                    return "data: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                generator = output()
                try:
                    # Start the owning generator before the first network yield so
                    # disconnects immediately after the role frame still release the lease.
                    initial = await anext(generator)
                    yield encode(chunk({"role": "assistant"}))
                    yield encode(chunk({"content": initial}))
                    async for text in generator:
                        yield encode(chunk({"content": text}))
                    yield encode(chunk({}, "stop"))
                    yield "data: [DONE]\n\n"
                except UpstreamError as exc:
                    # Never switch account after sending text: avoid duplicate/cross-account responses.
                    yield encode({"error": {"message": str(exc), "type": "upstream_error", "code": exc.status}})
                finally:
                    await generator.aclose()
            return StreamingResponse(sse(), media_type="text/event-stream",
                                     headers={"X-Accel-Buffering": "no", "X-Request-ID": request_id})

        try:
            text = "".join([delta async for delta in output()])
        except UpstreamError as exc:
            return JSONResponse({"error": {"message": str(exc),
                "type": "invalid_request_error" if exc.status < 500 else "upstream_error"}}, exc.status)
        return {"id": request_id, "object": "chat.completion", "created": created, "model": value.model,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                             "finish_reason": "stop"}]}

    register_admin_routes(app, admin)
    register_cli_routes(app, completions, api_access)

    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/")
    async def index():
        return FileResponse(static / "index.html")

    return app


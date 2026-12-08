"""Connect the Ratspeak chat bridge to Hermes's own manual compression."""
import asyncio
import re


def register(ctx):
    ctx.register_platform_handler("api_server", install)


def install(app, adapter):
    from aiohttp import web
    from agent.conversation_compression_manual import CompressRequest, MIN_MESSAGES
    from gateway.session_api import restore_api_session
    from gateway.session_authorities import require_active_authority
    from persistence.core.errors import AuthorityRefusal

    @web.middleware
    async def compact(request, handler):
        # Hermes's native profile middleware validates the named-profile route and scopes its key.
        if request.method != "POST" or not re.fullmatch(r"(?:/p/[^/]+)?/api/ratspeak/compact", request.path):
            return await handler(request)
        if not adapter._expected_api_key():
            return adapter._auth_failed_response()
        denied = adapter._check_auth(request)
        if denied is not None:
            return denied
        session = request.headers.get("X-Hermes-Session-Id", "")
        if not re.fullmatch(r"ratspeak-[a-f0-9]{32}", session):
            raise web.HTTPBadRequest()
        runner = adapter.gateway_runner
        try:
            authority = require_active_authority(runner, adapter._ensure_store)
            ref = restore_api_session(authority, session)
        except AuthorityRefusal as exc:
            if exc.reason == "not_found":
                return web.json_response({"reply": "There’s nothing to compact in this tab yet."})
            raise web.HTTPConflict() from exc
        live = authority.sessions[session]
        # A claim in progress has already released its gate. Check the durable admission as well.
        async with live.claim_gate, live.mutation_lock:
            pending = await asyncio.to_thread(authority.persistence.admissions.list, session_id=session)
            if pending:
                return web.json_response({"reply": "Hermes has an unfinished turn in this tab. Try again after it finishes."})
            entry = runner.session_store.lookup_by_session_key(live.route)
            if entry is None or entry.session_id != authority.physical_target(ref):
                raise web.HTTPConflict()
            history = await runner.async_session_store.load_transcript(entry.session_id)
            if len(history) < MIN_MESSAGES:
                return web.json_response({"reply": "There’s nothing older to compact in this tab."})
            reply = await runner._run_manual_compression(live.source, entry, history, CompressRequest())
            return web.json_response({"reply": reply})

    app.middlewares.append(compact)

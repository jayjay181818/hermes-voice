"""A private TLS server, fixed peer and dedicated client certificate. No generic proxy."""
import asyncio
from contextlib import closing, contextmanager
import hashlib
import ipaddress
import json
import os
import re
import secrets
import signal
import ssl
import sys
from pathlib import Path

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives.serialization import load_ssh_public_key
from .choice import _SPEAKER, live_start, load, numbers, resolve
from .consent import Consent, Window
from .gateway import Gateway
from .live import LiveSession
from .pair import home_address
from .recovery import instance, private_directory, review_socket, state_file
from .speech import Speech, TTS
from .state import Sessions
from .talk import Site
from .turn import Turns


def authorized(req, peer, fingerprint):
    transport = req.transport
    if (not transport or req.headers.get('Origin') is not None or req.query_string
            or req.raw_path not in {'/turn/'+op for op in ('ready','pcm','typed','stop')}):
        return False
    tls = transport.get_extra_info('ssl_object')
    if not tls or transport.get_extra_info('peername')[0] != peer:
        return False
    der = tls.getpeercert(binary_form=True)
    return bool(der) and secrets.compare_digest(hashlib.sha256(der).hexdigest(), fingerprint)


def application(turns, peer, fingerprint, *, stopping=None):
    app = web.Application(client_max_size=960001)
    if stopping is None:
        stopping = asyncio.Event()

    async def shutdown(app):
        stopping.set()
        turns.stop()

    app.on_shutdown.append(shutdown)

    async def post(request):
        if not authorized(request,peer,fingerprint):
            raise web.HTTPForbidden()
        if stopping.is_set():
            raise web.HTTPServiceUnavailable()
        action = request.match_info['action']
        if action == 'ready':
            try:
                if turns.uncertain or not await turns.gateway.ready():
                    raise ValueError()
            except Exception:
                raise web.HTTPServiceUnavailable() from None
            return web.json_response({'protocol':1,'turn_based':True,'live':False})
        nonce = request.headers.get('X-Turn','')
        if (len(request.headers.getall('X-Turn',[])) != 1
                or not re.fullmatch('[a-f0-9]{32}',nonce)):
            raise web.HTTPBadRequest()
        headers = {'Cache-Control':'no-store'}
        if action == 'stop':
            turns.stop(nonce)
            return web.json_response({'jobs':len(turns.jobs),'uncertain':turns.uncertain},headers=headers)
        try:
            async with asyncio.timeout(5):
                if ('Content-Encoding' in request.headers
                        or len(request.headers.getall('Content-Type',[])) != 1):
                    raise ValueError()
                body = await request.read()
            if stopping.is_set():
                raise web.HTTPServiceUnavailable()
            if action == 'pcm' and request.content_type == 'application/octet-stream':
                result = await turns.handle(nonce, audio=body)
            elif action == 'typed' and request.content_type == 'text/plain' and len(body)<=8000:
                result = await turns.handle(nonce, typed=body.decode())
            else:
                raise ValueError()
            if 'pcm' in result:
                return web.Response(body=result['pcm'],content_type='application/octet-stream',
                    headers={**headers,'X-Question':str(int(result['question']))})
            return web.json_response(result, headers=headers)
        except PermissionError:
            raise web.HTTPForbidden() from None
        except (ValueError, UnicodeError):
            raise web.HTTPConflict() from None
        except Exception:
            raise web.HTTPServiceUnavailable() from None

    app.router.add_post('/turn/{action:pcm|typed|stop|ready}',post)
    return app


async def reject_redirect(*args):
    raise ValueError('redirect denied')


async def supervise(root, service):
    """Keep the lock through startup, signal-driven unwinding and final close."""
    with instance(root):
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        stopping = False

        def stop():
            nonlocal stopping
            if not stopping:
                stopping = True
                task.cancel()

        previous = {}
        try:
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.getsignal(sig)
                loop.add_signal_handler(sig, stop)
            await service(root)
        except asyncio.CancelledError:
            if not stopping:
                raise
        finally:
            for sig, handler in previous.items():
                loop.remove_signal_handler(sig)
                signal.signal(sig, handler)


@contextmanager
def service_state(root, idle=3600):
    path = root/'state.db'
    if not os.path.lexists(path):
        path.touch(mode=0o600, exist_ok=False)
    state_file(path)
    with closing(Sessions(path, idle=idle)) as db:
        state_file(path)
        if db.outstanding():
            raise SystemExit('previous admission unresolved')
        yield db


async def serve_turns(root, turns, runner, start_site, *, stopping=None):
    if stopping is None:
        stopping = asyncio.Event()
    clients = {}

    def accept(reader, writer):
        if stopping.is_set():
            writer.close()
            return
        job = asyncio.create_task(turns.consent.handle(reader, writer))
        clients[job] = writer
        job.add_done_callback(clients.pop)

    await runner.setup()
    try:
        with review_socket(root) as sock:
            options = {'cleanup_socket': False} if sys.version_info >= (3,13) else {}
            listener = await asyncio.start_unix_server(accept, sock=sock, limit=512, **options)
            try:
                await start_site()
                while True:
                    turns.store.expire()
                    await asyncio.sleep(1)
            finally:
                stopping.set()
                turns.stop()
                listener.close()
                for job, writer in clients.items():
                    writer.close()
                    job.cancel()
                await asyncio.gather(*clients, return_exceptions=True)
                await listener.wait_closed()
    finally:
        stopping.set()
        turns.stop()
        try:
            await runner.cleanup()
        finally:
            # Stopping the request does not stop its shielded gateway job. Keep
            # HTTP and SQLite open until positive completion or durable ambiguity.
            turns.stop()
            jobs = tuple(turns.jobs)
            if jobs:
                _, pending = await asyncio.wait(jobs, timeout=3)
                for job in pending:
                    job.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)


async def run(root):
    await supervise(root, _run)


async def _run(root):
    from dotenv import dotenv_values
    cfg = load(root)
    if resolve(cfg) != TTS:
        await run_live(root, cfg, dotenv_values)
        return
    tail = ipaddress.ip_network('100.64.0.0/10')
    if any(ipaddress.ip_address(cfg[k]) not in tail for k in ('listen','peer')):
        raise SystemExit('private interface required')
    scope = tuple(cfg['scope'])
    if len(scope)!=3 or not all(isinstance(s,str) and s for s in scope):
        raise SystemExit('invalid scope')
    if not re.fullmatch('[a-f0-9]{64}',cfg['client_sha256']):
        raise SystemExit('bad certificate fingerprint')
    with service_state(root, cfg.get('idle_seconds',3600)) as db:
        tls = server_tls(root)
        await listen(root,cfg,scope,tls,dotenv_values,db)


def private_client():
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(reject_redirect)
    return aiohttp.ClientSession(trace_configs=[trace],trust_env=False,
            cookie_jar=aiohttp.DummyCookieJar(),connector=aiohttp.TCPConnector(force_close=True))


async def run_live(root, cfg, dotenv_values):
    """The speaker's own link instead of HA's. Shut until the owner signs a window open."""
    if not _SPEAKER <= cfg.keys():
        raise SystemExit('speaker settings missing; no fallback')
    limits, port = numbers(cfg), cfg['live_port']
    if (not all(isinstance(cfg[k], str) and home_address(cfg[k]) for k in ('live_listen', 'live_peer'))
            or cfg['live_listen'] == cfg['live_peer'] or type(port) is not int or not 1024 <= port <= 65535
            or type(hourly := cfg.get('hourly_limit', 12)) is not int or not 1 <= hourly <= 60):
        raise SystemExit('private home address, port and hourly limit required')
    scope = tuple(cfg['scope'])
    if len(scope) != 3 or not all(isinstance(s,str) and s for s in scope):
        raise SystemExit('invalid scope')
    if not re.fullmatch('[a-f0-9]{64}', cfg['live_client_sha256']):
        raise SystemExit('bad certificate fingerprint')
    start = live_start(cfg)
    with service_state(root, cfg.get('idle_seconds',3600)) as db:
        tls = server_tls(root)
        keys = dotenv_values(Path.home()/'.hermes'/'.env',interpolate=False)
        window = Window(usual=limits['window_minutes']*60, longest=limits['window_longest_minutes']*60)
        desk = root/'desk.pub'
        consent = Consent(load_ssh_public_key((root/'owner.pub').read_bytes()),
                          json.dumps(scope,separators=(',',':')), window=window,
                          desk=load_ssh_public_key(desk.read_bytes()) if desk.exists() else None)
        async with private_client() as http:
            gateway = Gateway(http,keys['API_SERVER_KEY'])
            if not await gateway.ready():
                raise SystemExit('voice guard unavailable')
            turns = Turns(scope,db,None,gateway,consent,window=window)
            key = keys['OPENAI_API_KEY']
            LiveSession(http,key,start,None)  # refuses a malformed key now, not at the first question
            site = Site(turns,window,peer=cfg['live_peer'],fingerprint=cfg['live_client_sha256'],
                        session=lambda sink: LiveSession(http,key,start,sink),
                        per_hour=hourly,per_day=limits['live_daily_minutes']*60)

            async def start_site():
                await site.start(cfg['live_listen'],port,tls)

            await serve_turns(root, turns, site, start_site)


def server_tls(root):
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_3
    tls.load_cert_chain(root/'server.pem',root/'server.key')
    tls.load_verify_locations(cafile=str(root/'ca.pem'))
    tls.verify_mode = ssl.CERT_REQUIRED
    return tls


async def listen(root,cfg,scope,tls,dotenv_values,db):
    keys = dotenv_values(Path.home()/'.hermes'/'.env',interpolate=False)
    owner = load_ssh_public_key((root/'owner.pub').read_bytes())
    consent = Consent(owner, json.dumps(scope,separators=(',',':')))
    async with private_client() as http:
        gateway = Gateway(http,keys['API_SERVER_KEY'])
        speech = Speech(http,keys['OPENAI_API_KEY'],db.charge,cfg.get('style',''))
        if not await gateway.ready():
            raise SystemExit('voice guard unavailable')
        turns = Turns(scope,db,speech,gateway,consent,limit=cfg.get('hourly_limit',12))
        stopping = asyncio.Event()
        app = application(turns,cfg['peer'],cfg['client_sha256'],stopping=stopping)
        runner = web.AppRunner(app,access_log=None,handler_cancellation=True,
                               auto_decompress=False,shutdown_timeout=3)

        async def start_site():
            await web.TCPSite(runner,cfg['listen'],cfg['port'],ssl_context=tls).start()

        await serve_turns(root, turns, runner, start_site, stopping=stopping)


if __name__ == '__main__':
    os.umask(0o077)
    op, directory = sys.argv[1:]
    root = Path(directory)
    private_directory(root)
    if op == 'usage':
        import sqlite3
        db = sqlite3.connect((root/'state.db').resolve().as_uri()+'?mode=ro', uri=True)
        with db:
            costs = db.execute('SELECT kind,COUNT(*),SUM(units),SUM(cost) FROM usage GROUP BY kind').fetchall()
            try:
                live = db.execute('SELECT state,reason,COUNT(*),SUM(seconds),MIN(first_audio_ms),MAX(backlog_ms) '
                                  'FROM live GROUP BY state,reason').fetchall()
            except sqlite3.OperationalError:
                live = []
            print(json.dumps({'estimated_usd_by_kind':costs,'live_sessions':live,
                  'unresolved_or_running':db.execute('SELECT COUNT(*) FROM inflight').fetchone()[0]}))
        db.close()
    elif op == 'serve':
        try:
            asyncio.run(run(root))
        except OSError:
            raise SystemExit('bridge unavailable; check private state and review endpoint') from None
    else:
        raise SystemExit('unknown command')

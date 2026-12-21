"""The completion verifier inside a real managed worker: the worker's turn settles as not completed
when read-back contradicts the request, and the receipt and the completion event it settles name
the verdict. A turn with nothing to check is untouched. The ordinary daemon owns the worker."""
import asyncio
from contextlib import closing
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import threading

import pytest

from tests.fixtures.child_env import hermes_child_env
from tests.gateway.fixtures.local_recovery_probe import daemon, rpc, websocket
from tests.gateway.test_managed_worker_launch import Model
from tests.process_scan import children_matching
from tests.waiting import async_wait_until


@pytest.mark.platforms("linux")
@pytest.mark.live_system_guard_bypass
def test_a_managed_worker_turn_settles_unverified_and_its_receipt_names_it(tmp_path):
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir(mode=0o700)
    user.mkdir()
    peer = ThreadingHTTPServer(('127.0.0.1', 0), Model)
    peer.requests = []
    peer.control_mode = False
    peer.command = 'printf MANAGED_TOOL_EFFECT'
    peer.tool_args = {}
    peer.blocked, peer.release = threading.Event(), threading.Event()
    thread = threading.Thread(target=peer.serve_forever, daemon=True)
    thread.start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    (home / 'config.yaml').write_text(json.dumps({
        'gateway': {'multiplex_profiles': False, 'managed_workers': True},
        'model': {'provider': 'custom', 'default': 'managed-model', 'base_url': url},
        'auxiliary': {'title_generation': {'enabled': False}},
        'approvals': {'mode': 'manual'},
        'platform_toolsets': {'cli': ['terminal']}}))
    env = hermes_child_env(('PATH', 'LANG', 'TZ', 'TIRITH_ENABLED'))
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home),
               PYTHONPATH=os.pathsep.join([str(root)]), OPENAI_API_KEY='loopback-only',
               OPENAI_BASE_URL=url, HERMES_COMPLETION_VERIFIER='1')

    def query(sql, args=()):
        with closing(sqlite3.connect(f'file:{home / "state.db"}?mode=ro', uri=True)) as db:
            return db.execute(sql, args).fetchall()

    async def turn(ws, text, input_id):
        created = await rpc(ws, 'session.create', request_id=input_id, source='cli', cwd=str(home),
                            model='managed-model', provider='custom', base_url=url, api_key='loopback-only',
                            toolsets=['terminal'], ignore_rules=True)
        assert 'result' in created, created
        sid = created['result']['session_id']
        assert 'result' in await rpc(ws, 'prompt.submit', session_id=sid, input_id=input_id, text=text)
        return sid

    async def settled(ws, sid, input_id):
        await async_wait_until(lambda: query('SELECT status FROM session_admissions WHERE request_id=?', (
            input_id,)) == [('terminal',)], timeout=40, interval=.05, what='managed turn terminal')
        [(admission,)] = query('SELECT admission_id FROM session_admissions WHERE request_id=?', (input_id,))
        receipt = (await rpc(ws, 'prompt.receipt', session_id=sid, admission_id=admission,
                             include_result=True))['result']
        restored = await rpc(ws, 'session.resume', session_id=sid)
        replay = await rpc(ws, 'session.events.since', session_id=sid,
                           replay_epoch=restored['result']['replay_epoch'], last_sequence=0)
        frames = [e['payload'] for e in replay['result']['events'] if e['type'] == 'message.complete']
        return receipt, frames

    async def exercise(desc, owner):
        async with websocket(home, desc) as ws:
            sid = await turn(ws, 'Create `notes.md` with the agenda.', 'managed-unverified')
            assert await asyncio.to_thread(peer.blocked.wait, 240), (home / 'restart.log').read_text()
            workers = children_matching(owner.pid, lambda p: p.cmdline()[-2:] == ['-m', 'agent.managed_worker'])
            assert len(workers) == 1, [p.pid for p in workers]
            peer.release.set()
            receipt, frames = await settled(ws, sid, 'managed-unverified')
            assert query('SELECT status FROM worker_executions WHERE session_id=?', (sid,)) == [('terminal',)]

            result = receipt['result']
            assert result['completed'] is False and result['failed'] is False, result
            verification = result['completion_verification']
            assert verification['status'] == 'unverified', verification
            assert '`notes.md` was not written' in verification['summary'], verification
            assert 'Completion not verified' in result['final_response'], result['final_response']
            assert len(frames) == 1 and frames[0]['warning'] == verification['summary'], frames
            assert frames[0]['completion_verification']['status'] == 'unverified', frames

            # Control: nothing asked for, nothing claimed; the same worker path leaves the turn alone.
            peer.blocked.clear()
            sid = await turn(ws, 'Run the command and report its output.', 'managed-clean')
            assert await asyncio.to_thread(peer.blocked.wait, 240), (home / 'restart.log').read_text()
            peer.release.set()
            receipt, frames = await settled(ws, sid, 'managed-clean')
            assert receipt['result']['completed'] is True, receipt['result']
            assert (receipt['result'].get('completion_verification') or {}).get('status') != 'unverified', receipt['result']
            assert len(frames) == 1 and 'warning' not in frames[0], frames

    try:
        with daemon(root, home, env, barrier=False) as (owner, desc):
            asyncio.run(exercise(desc, owner))
    finally:
        peer.release.set()
        peer.shutdown()
        peer.server_close()
        thread.join(timeout=5)

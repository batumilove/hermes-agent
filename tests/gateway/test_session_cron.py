"""Cron admissions retain exact job identity and stored-job model policy."""
import asyncio
from types import SimpleNamespace

import pytest

from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle


def test_cron_admission_uses_job_model_and_exact_retry(tmp_path, monkeypatch):
    from cron import jobs
    from gateway import run, session_cron
    from gateway.session import SessionStore
    from gateway.session_authority import SessionAuthority
    from gateway.session_contract import SessionActor
    from persistence.core.errors import AuthorityRefusal

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(jobs, 'get_job', lambda jid: {'id': jid, 'prompt': 'original', 'model': 'per-job-model'})
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {}, 'platform_toolsets': {'cli': []}})
    db = storage_handle(tmp_path)
    from gateway.config import GatewayConfig
    store = SessionStore(tmp_path / 'sessions', GatewayConfig())
    runner = SimpleNamespace(_draining=False, session_store=store, adapters={})
    authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='test', persistence=storage_handle(tmp_path),
                                 epoch=db.runtime.begin_epoch(instance_id='test'))
    runner.session_authority = authority
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    actor = SessionActor('owner', str(tmp_path), frozenset({'session:create', 'session:submit', 'session:control'}), 'viewer')

    async def probe():
        params = {'job_id': 'job', 'request_id': 'fire', 'extra_prompt': 'extra'}
        receipt = await session_cron.operation(authority, 'submit', params, actor)
        assert await session_cron.operation(authority, 'submit', params, actor) == receipt
        assert await session_cron.operation(authority, 'submit', params) == receipt
        with pytest.raises(AuthorityRefusal):
            await session_cron.operation(authority, 'submit', dict(params, extra_prompt='changed'), actor)
        policy = runner.adapters[next(iter(runner.adapters))].policies[receipt['session_id']]
        assert policy.model == 'per-job-model'
        assert policy.source == 'cron'

    try:
        asyncio.run(probe())
    finally:
        db.close()


@pytest.mark.asyncio
async def test_cron_cancel_between_claim_and_execution_registration_stops_the_job(tmp_path, monkeypatch):
    """A started admission whose execute() has not registered its event yet still honours cancel."""
    from contextlib import nullcontext
    import json
    from cron import scheduler
    from gateway import run, session_cron
    from gateway.session_authority import LiveSession, SessionAuthority, admission_row
    from gateway.session_contract import SessionActor, SessionRef

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    db = storage_handle(tmp_path)
    seed_session(db, 's', 'cron')
    authority = SessionAuthority(SimpleNamespace(_draining=False), profile_id='p', instance_id='test',
                                 epoch=db.runtime.begin_epoch(instance_id='test'), persistence=storage_handle(tmp_path))
    authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='cron-owner'), 'route')
    actor = SessionActor('cron-owner', 'p', frozenset({'session:create', 'session:submit', 'session:control'}), 'ticker')
    ref = SessionRef('p', 's')
    monkeypatch.setattr(run, '_profile_runtime_scope', lambda home: nullcontext())
    seen = {}

    def run_job(job, *, extra_prompt, execution_id, cancel_event):
        seen['cancelled_at_start'] = cancel_event.is_set()
        return (False, '', '', 'cancelled')
    monkeypatch.setattr(scheduler, 'run_job', run_job)

    with db:
        db.admissions.admit(epoch=authority.epoch, principal_id='cron-owner', session_id='s',
                            request_id='cron:job:fire', payload={'text': ''})
        row = admission_row(db.admissions.claim(epoch=authority.epoch, session_id='s'))
        # The claim is committed and visible as `started`; execute() has not run yet.
        params = {'session_id': 's', 'admission_id': row['admission_id']}
        assert await session_cron.operation(authority, 'cancel', params, actor) == {'ok': True}
        policy = SimpleNamespace(request_json=json.dumps({
            'extra_prompt': None, 'request_id': 'cron:job:fire', 'cron_job': {'id': 'job'}}))
        with pytest.raises(RuntimeError):
            await session_cron.execute(authority, ref, row, policy)
    assert seen == {'cancelled_at_start': True}
    assert authority._cron_cancellations == {}


@pytest.mark.asyncio
async def test_an_unverified_fire_is_named_in_the_admissions_completion_frame(tmp_path, monkeypatch):
    """The job fails on the verdict line, and the admission's message.complete carries that verdict:
    a failed cron fire settles with more than "The admitted turn failed." """
    from contextlib import nullcontext
    import json
    from cron import scheduler
    from gateway import run, session_cron
    from gateway.session_authority import LiveSession, SessionAuthority, admission_row
    from gateway.session_contract import SessionActor, SessionRef
    from gateway.session_settlement_recovery import completion_payload

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    db = storage_handle(tmp_path)
    seed_session(db, 's', 'cron')
    authority = SessionAuthority(SimpleNamespace(_draining=False), profile_id='p', instance_id='test',
                                 epoch=db.runtime.begin_epoch(instance_id='test'), persistence=storage_handle(tmp_path))
    authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='cron-owner'), 'route')
    ref = SessionRef('p', 's')
    monkeypatch.setattr(run, '_profile_runtime_scope', lambda home: nullcontext())
    verdict = {'status': 'unverified', 'rounds': 0, 'checks': [],
               'summary': 'Completion not verified: `notes.md` was not written.'}

    def run_job(job, *, extra_prompt, execution_id, cancel_event):
        job['_completion_verification'] = dict(verdict)  # what the scheduler stamps after the agent run
        return False, '', '', verdict['summary']
    monkeypatch.setattr(scheduler, 'run_job', run_job)

    with db:
        db.admissions.admit(epoch=authority.epoch, principal_id='cron-owner', session_id='s',
                            request_id='cron:job:fire', payload={'text': ''})
        row = admission_row(db.admissions.claim(epoch=authority.epoch, session_id='s'))
        policy = SimpleNamespace(request_json=json.dumps({
            'extra_prompt': None, 'request_id': 'cron:job:fire', 'cron_job': {'id': 'job'}}))
        with pytest.raises(RuntimeError, match=r'^Completion not verified: `notes.md` was not written\.$'):
            await session_cron.execute(authority, ref, row, policy)
    captured = authority.pending_results[row['admission_id']]
    assert captured['result']['failed'] is True
    assert captured['result']['completion_verification'] == verdict
    assert captured['result']['error'] == verdict['summary']
    frame = completion_payload(row, {'outcome': 'failed'}, 'The admitted turn failed.', captured)
    assert frame['status'] == 'error' and frame['warning'] == verdict['summary']
    assert frame['completion_verification']['status'] == 'unverified'


@pytest.mark.asyncio
async def test_owner_execution_binds_the_scheduler_cron_identity_inside_run_job(tmp_path, monkeypatch):
    """The owner runs the job on its own loop thread, which never saw the firing scheduler's
    ``enter_cron_execution``: ``ctx.current_cron_execution()`` must still name this fire, keyed on
    the scheduler's execution id (the admission's request id), never on the admission id."""
    from contextlib import nullcontext
    import json
    from cron import scheduler
    from cron.execution_identity import current_cron_execution
    from cron.executions import create_execution, mark_execution_running
    from gateway import run, session_cron
    from gateway.session_authority import LiveSession, SessionAuthority, admission_row
    from gateway.session_contract import SessionRef

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    execution = create_execution('job', source='builtin', scheduled_instant='2026-10-08T09:00:00')
    record = mark_execution_running(execution['id'])
    db = storage_handle(tmp_path)
    seed_session(db, 's', 'cron')
    authority = SessionAuthority(SimpleNamespace(_draining=False), profile_id='p', instance_id='test',
                                 epoch=db.runtime.begin_epoch(instance_id='test'), persistence=storage_handle(tmp_path))
    authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='cron-owner'), 'route')
    monkeypatch.setattr(run, '_profile_runtime_scope', lambda home: nullcontext())
    seen = {}

    def run_job(job, *, extra_prompt, execution_id, cancel_event):
        seen['execution_id'] = execution_id
        seen['identity'] = current_cron_execution()
        return (True, 'doc', 'answer', None)
    monkeypatch.setattr(scheduler, 'run_job', run_job)
    request_id = 'cron:job:' + execution['id']
    with db:
        db.admissions.admit(epoch=authority.epoch, principal_id='cron-owner', session_id='s',
                            request_id=request_id, payload={'text': ''})
        row = admission_row(db.admissions.claim(epoch=authority.epoch, session_id='s'))
        policy = SimpleNamespace(request_json=json.dumps({
            'extra_prompt': None, 'request_id': request_id, 'cron_job': {'id': 'job', 'name': 'Job'}}))
        assert await session_cron.execute(authority, SessionRef('p', 's'), row, policy) == 'answer'
    ident = seen['identity']
    assert seen['execution_id'] == execution['id'] != row['admission_id']
    assert ident is not None and (ident.job_id, ident.job_name, ident.execution_id) == ('job', 'Job', execution['id'])
    assert (ident.source, ident.scheduled_instant, ident.started_at) == (
        'builtin', record['scheduled_instant'], record['started_at'])
    assert current_cron_execution() is None


def test_draining_owner_still_answers_status_and_cancel_of_admitted_cron_work(tmp_path, monkeypatch):
    """A stop/restart sets ``_draining`` while it waits for in-flight cron work. The in-gateway
    firer polls ``status`` until the run settles: refusing it made the firer raise
    CronExecutionUnknown and pause the job although the run completed. New fires stay fenced."""
    import threading
    from cron import jobs
    from cron.scheduler_authority import run_canonical_job
    from gateway import run, session_cron
    from gateway.config import GatewayConfig
    from gateway.session import SessionStore
    from gateway.session_authority import SessionAuthority, admission_row
    from persistence.core.errors import AuthorityRefusal

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setattr(jobs, 'get_job', lambda jid: {'id': jid, 'prompt': 'p', 'model': 'm'})
    monkeypatch.setattr(run, '_load_gateway_config', lambda: {'model': {}, 'platform_toolsets': {'cli': []}})
    db = storage_handle(tmp_path)
    runner = SimpleNamespace(_draining=False, session_store=SessionStore(tmp_path / 'sessions', GatewayConfig()),
                             adapters={})
    authority = SessionAuthority(runner, profile_id=str(tmp_path), instance_id='test', persistence=storage_handle(tmp_path),
                                 epoch=db.runtime.begin_epoch(instance_id='test'))
    runner.session_authority = authority
    admitted = threading.Event()
    monkeypatch.setattr(authority, '_schedule', lambda ref: admitted.set())
    polled_while_draining = threading.Event()
    real_operation = session_cron.operation

    async def observed_operation(owner, name, params, actor=None):
        draining = runner._draining
        result = await real_operation(owner, name, params, actor)
        if name == 'status' and draining:
            polled_while_draining.set()  # answered, not refused, during the drain
        return result
    monkeypatch.setattr(session_cron, 'operation', observed_operation)

    async def probe():
        session_cron.bind_owner(authority)
        try:
            firer = asyncio.create_task(asyncio.to_thread(run_canonical_job, {'id': 'job'}, execution_id='fire'))
            assert await asyncio.to_thread(admitted.wait, 10), firer
            runner._draining = True  # shutdown begins while the admitted run executes
            sid = next(iter(authority.sessions))
            row = admission_row(db.admissions.claim(epoch=authority.epoch, session_id=sid))
            assert await session_cron.operation(
                authority, 'cancel', {'session_id': sid, 'admission_id': row['admission_id']}) == {'ok': True}
            # the firer polls status at least once during the drain, and is answered
            assert await asyncio.to_thread(polled_while_draining.wait, 10), 'firer never polled status during the drain'
            db.admissions.settle(epoch=authority.epoch, admission_id=row['admission_id'],
                                 generation=row['generation'], outcome='completed',
                                 result={'result': {'cron_result': [True, 'doc', 'answer', None]}, 'usage': {}})
            assert await asyncio.wait_for(firer, 10) == (True, 'doc', 'answer', None)
            with pytest.raises(AuthorityRefusal, match='runtime_draining'):
                await session_cron.operation(authority, 'submit',
                                             {'job_id': 'job', 'request_id': 'next', 'extra_prompt': None})
        finally:
            session_cron.unbind_owner(authority)

    try:
        asyncio.run(probe())
    finally:
        db.close()


@pytest.mark.asyncio
async def test_boot_automatically_finishes_verified_cron_fire(tmp_path, monkeypatch):
    """A lost owner's completed child carries through queue recovery and terminal publication."""
    from cron import jobs, scheduler
    from gateway import session_cron
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from gateway.session_local_startup import recover_local_sessions_async
    from persistence.authority.checkpoints import CheckpointStep
    from persistence.authority.coordination import OwnerStamp
    import time

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_UNATTENDED_RESUME", "1")
    monkeypatch.setattr(jobs, "get_job", lambda jid: {"id": jid, "prompt": "finish inventory", "model": "fixture"})
    calls = []

    def run_job(job, *, extra_prompt, execution_id, cancel_event):
        calls.append((job["id"], execution_id, extra_prompt))
        return True, "doc", "inventory complete", None

    monkeypatch.setattr(scheduler, "run_job", run_job)
    runner = GatewayRunner(GatewayConfig())
    first = await initialize_session_authority(runner, profile_id="default", instance_id="before")
    monkeypatch.setattr(first, "_schedule", lambda ref: None)
    receipt = await session_cron.operation(first, "submit", {
        "job_id": "inventory", "request_id": "fire1", "extra_prompt": "use the count"})
    sid = receipt["session_id"]
    store = first.persistence
    claimed = store.admissions.claim(epoch=first.epoch, session_id=sid)
    key = dict(epoch=first.epoch, admission_id=claimed.admission_id, generation=claimed.generation)
    store.checkpoints.register(**key, steps=[CheckpointStep("child", "d1")], expires_at=time.time() + 3600)
    store.coordination.record_delegation_dispatch(
        delegation_id="d1", origin_session="agent:main:local:dm:inventory", origin_ui_session_id="",
        parent_session_id=sid, dispatched_at=1.0, owner=OwnerStamp(pid=1, started_at=1),
        task={}, origin_session_id=sid)
    store.coordination.record_delegation_completion(
        delegation_id="d1", state="completed", completed_at=2.0, event={}, result={"count": 42})
    store.checkpoints.model_wait(**key, waiting=True, children=1)
    for instance in ("after", "again"):
        runner = GatewayRunner(GatewayConfig())
        owner = await initialize_session_authority(runner, profile_id="default", instance_id=instance)
        await recover_local_sessions_async(owner, schedule=True)
        task = owner.sessions[sid].task
        if task:
            await asyncio.wait_for(task, 20)
        state = await session_cron.operation(owner, "status", receipt)
        assert state["status"] == "terminal" and state["result"][2] == "inventory complete", state
    assert len(calls) == 1
    assert calls[0][:2] == ("inventory", "fire1")
    assert "use the count" in calls[0][2] and '"count": 42' in calls[0][2]

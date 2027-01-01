"""Offline strict scheduler routing contracts; real modules, synthetic send boundary."""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
import pytest
from gateway.config import Platform
from cron.scheduler_delivery import _live_route_metadata
from plugins.platforms.telegram.adapter import TelegramAdapter
from plugins.platforms.telegram.adapter_thread_retry import retry_missing_thread
from plugins.platforms.telegram import standalone as senders


def test_scheduler_marks_topic_strict(monkeypatch):
    import cron.scheduler_delivery as delivery
    monkeypatch.setattr(delivery, '_is_channel_dm_topic', lambda *a: False)
    monkeypatch.setattr(delivery._origin, 'stamp_origin_discriminators', lambda *a: None)
    t = NS(job={'id': 'synthetic'}, thread_id='333907', platform=Platform.TELEGRAM,
           chat_id='407304892', runtime_adapter=None, loop=None, notify_delivery=True,
           is_relay=False, shared_routes=False, fresh_telegram_topic_assigned=False, run_session_id=None)
    _, text, media = _live_route_metadata(t)
    assert text.get('strict_topic') is True
    assert media.get('strict_topic') is True


def test_scheduler_new_topic_preference_cannot_replace_explicit_topic(monkeypatch):
    import cron.scheduler_delivery as delivery
    target = {'platform': 'telegram', 'chat_id': '407304892', 'thread_id': '333907'}
    adapter = TelegramAdapter.__new__(TelegramAdapter)
    monkeypatch.setattr(delivery, '_resolve_target_transport', lambda *args: ((None, NS(extra={}), adapter, {}), None))
    result = delivery._prepare_target_delivery(
        {'id': 'synthetic', 'origin': target}, target, adapters={}, loop=NS(is_running=lambda: True),
        config=NS(), notify_delivery=True, mirror_enabled=False, mirror_text='', delivery_errors=[],
        user_cfg={'cron': {'telegram_new_thread_per_output': True}})
    assert result.thread_id == '333907'
    assert not result.fresh_telegram_topic_assigned


def test_live_thread_rejection_never_discards_strict_topic():
    adapter = NS(name='test', _prune_stale_dm_topic_binding=lambda *a, **k: pytest.fail('pruned'))
    result = retry_missing_thread(adapter, ValueError('Message thread not found'), '-100123', None,
        {'strict_topic': True}, False, 333907, {'message_thread_id': 333907}, False, True)
    assert result.success is False


def test_live_media_strict_topic_rejects_anchor_fallback():
    assert not TelegramAdapter._should_retry_without_dm_topic_reply_anchor(
        ValueError('Message thread not found'),
        {'strict_topic': True, 'telegram_dm_topic_reply_fallback': True, 'direct_messages_topic_id': '333907'}, None)


@pytest.mark.parametrize('topic', [None, '', '1'])
def test_live_strict_topic_cannot_normalize_to_root(topic):
    with pytest.raises(ValueError, match='topic'):
        TelegramAdapter._thread_kwargs_for_send('-100123', topic, {'strict_topic': True})


@pytest.mark.parametrize('topic', [None, '', '1'])
def test_standalone_strict_topic_cannot_normalize_to_root(monkeypatch, topic):
    send = AsyncMock(return_value=NS(message_id=1))
    monkeypatch.setattr(senders, '_telegram_bot', lambda token, extra=None: NS())
    monkeypatch.setattr(senders, '_telegram_format', lambda message: (message, None, False))
    monkeypatch.setattr(senders, '_send_telegram_message_with_retry', send)
    result = asyncio.run(senders._send_telegram(
        'synthetic', '-100123', 'alert', thread_id=topic, strict_topic=True))
    assert 'error' in result
    send.assert_not_awaited()


def test_platform_dispatch_carries_strict_topic(monkeypatch):
    from gateway.outbound import send as tool
    sender = AsyncMock(return_value={'error': 'rejected'})
    monkeypatch.setattr(tool, '_plugin_standalone_sender', lambda platform: (sender, None))
    asyncio.run(tool._send_to_platform(Platform.TELEGRAM, NS(token='synthetic', extra={}),
        '-100123', 'alert', thread_id='333907', strict_topic=True))
    assert sender.call_args.kwargs['strict_topic'] is True


def test_scheduler_inchannel_cannot_flatten_explicit_telegram_topic(monkeypatch):
    import cron.scheduler_delivery as d
    origin = {'platform': 'telegram', 'chat_id': '-100123', 'thread_id': '333907'}
    adapter = NS(supports_inchannel_continuable=True)
    monkeypatch.setattr(d, '_resolve_origin', lambda job: origin)
    monkeypatch.setattr(d, '_resolve_target_transport', lambda *a: ((None, NS(extra={}), adapter, {}), None))
    monkeypatch.setattr(d, '_resolve_cron_surface_mode', lambda *a: 'in_channel')
    target = d._prepare_target_delivery({'id': 'synthetic'}, dict(origin), adapters={},
        loop=NS(is_running=lambda: True), config=NS(), notify_delivery=True,
        mirror_enabled=False, mirror_text='', delivery_errors=[])
    assert target.thread_id == '333907'
    assert target.in_channel_surface is False


@pytest.mark.parametrize('media', [False, True])
def test_standalone_strict_rejection_never_sends_root(monkeypatch, tmp_path, media):
    calls = []
    async def reject(*a, **kwargs):
        calls.append(dict(kwargs))
        if kwargs.get('message_thread_id'):
            raise ValueError('Message thread not found')
        return NS(message_id=1)
    monkeypatch.setattr(senders, '_send_telegram_message_with_retry', reject)
    monkeypatch.setattr(senders, '_telegram_send_media', reject)
    monkeypatch.setattr(senders, '_telegram_bot', lambda token, extra=None: NS())
    monkeypatch.setattr(senders, '_telegram_format', lambda message: (message, None, False))
    path = tmp_path / 'test.bin'
    path.write_bytes(b'synthetic')
    result = asyncio.run(senders._send_telegram('synthetic', '-100123', 'alert',
        media_files=[(str(path), False)] if media else [], thread_id='333907', strict_topic=True))
    assert 'error' in result
    assert calls and all(c.get('message_thread_id') == 333907 for c in calls)


def test_standalone_interactive_fallback_unchanged(monkeypatch):
    calls = []
    async def reject(*a, **kwargs):
        calls.append(dict(kwargs))
        if kwargs.get('message_thread_id'):
            raise ValueError('Message thread not found')
        return NS(message_id=1)
    monkeypatch.setattr(senders, '_send_telegram_message_with_retry', reject)
    asyncio.run(senders._telegram_send_text_chunk(NS(), '-100123', 'alert', None, False,
                                                {'message_thread_id': 333907}))
    assert len(calls) == 2 and 'message_thread_id' not in calls[-1]


@pytest.mark.parametrize('thread_id', [None, '333907'])
def test_scheduler_standalone_carries_topic_strictness(monkeypatch, thread_id):
    from cron import scheduler_delivery as d
    from gateway.outbound import send

    sender = AsyncMock(return_value={'success': True})
    monkeypatch.setattr(send, '_send_to_platform', sender)
    monkeypatch.setattr(d._sched, '_interpreter_shutting_down', lambda *a: False)
    monkeypatch.setattr(d, '_get_standalone_send_timeout', lambda: 60)
    target = NS(job={'id': 'synthetic'}, platform=Platform.TELEGRAM, pconfig=NS(),
                chat_id='-100123', thread_id=thread_id, notify_delivery=True,
                force_document=False, where='synthetic', standalone_in_flight=False,
                run_session_id=None)
    result, error = d._standalone_send(target, 'alert', [])
    assert error is None and result['success'] is True
    assert sender.await_args.kwargs['thread_id'] == thread_id
    assert sender.await_args.kwargs['strict_topic'] is (thread_id is not None)


def test_ephemeral_topic_is_resolved_once_and_shared_by_text_media_and_seed(monkeypatch):
    from concurrent.futures import Future
    from cron import scheduler_delivery as d
    from gateway import delivery

    resolved = AsyncMock(return_value='900')
    monkeypatch.setattr(delivery, '_ensure_named_dm_topic', resolved)

    def schedule(coro, loop):
        future = Future()
        future.set_result(asyncio.run(coro))
        return future

    monkeypatch.setattr('agent.async_utils.safe_schedule_threadsafe', schedule)
    monkeypatch.setattr(d, '_is_channel_dm_topic', lambda *a: False)
    monkeypatch.setattr(d._origin, 'stamp_origin_discriminators', lambda *a: None)
    text_routes, media_routes, seeds = [], [], []

    def send_text(t, text, thread_id, metadata, **kwargs):
        text_routes.append((thread_id, dict(metadata)))
        return True, False, '123'

    def send_media(t, metadata, files, *args):
        media_routes.append(dict(metadata))

    monkeypatch.setattr(d, '_live_send_text', send_text)
    monkeypatch.setattr(d, '_live_send_media', send_media)
    monkeypatch.setattr(d, '_seed_live_delivery_sessions', lambda t, message_id: seeds.append(t.thread_id))
    target = NS(job={'id': 'synthetic'}, platform=Platform.TELEGRAM,
                platform_name='telegram', chat_id='407304892', thread_id='Cron: report',
                runtime_adapter=NS(), loop=NS(), notify_delivery=True,
                is_relay=False, shared_routes=False, fresh_telegram_topic_assigned=True, run_session_id=None)
    assert d._deliver_via_live_adapter(
        target, 'report', [('report.png', False)], target_errors=[], delivery_errors=[],
        unverified_targets=[])
    resolved.assert_awaited_once_with(
        target.runtime_adapter, '407304892', 'Cron: report', refresh=False, persist=False)
    assert target.thread_id == '900'
    assert text_routes[0][0] == '900'
    assert text_routes[0][1]['thread_id'] == media_routes[0]['thread_id'] == '900'
    assert text_routes[0][1]['strict_topic'] is media_routes[0]['strict_topic'] is True
    assert text_routes[0][1]['telegram_dm_topic_created_for_send'] is True
    assert seeds == ['900']

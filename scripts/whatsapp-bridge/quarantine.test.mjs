import assert from 'node:assert/strict';
import { test } from 'node:test';
import { createDeferredMedia, extractBridgeEvent } from './bridge_helpers.js';

test('media stays off disk until released once by the adapter', async () => {
  const pending = createDeferredMedia(2);
  let downloads = 0;
  let cached;
  const event = await extractBridgeEvent({
    msg: { key: { id: 'fixture' }, message: { imageMessage: { caption: 'hello' } } },
    chatId: 'chat', senderId: 'sender', deferredMedia: pending,
    downloadMedia: async () => { downloads++; return Buffer.from('fixture'); },
    rememberApproved: payload => { cached = payload; },
    writeMediaFile: async () => 'cached.jpg',
  });
  assert.equal(downloads, 0);
  assert.deepEqual(event.mediaUrls, []);
  assert.equal(event.body, 'hello');
  const reply = await extractBridgeEvent({
    msg: { key: { id: 'reply' }, message: { extendedTextMessage: {
      text: 'reply', contextInfo: { stanzaId: 'fixture', quotedMessage: { imageMessage: {} } },
    } } },
    chatId: 'chat', senderId: 'sender', deferredMedia: pending,
    lookupQuotedMedia: () => cached, rememberApproved: () => {},
  });
  assert.equal(cached, undefined);
  assert.deepEqual((await pending.take(event.deferredMediaId)()).mediaUrls, ['cached.jpg']);
  assert.deepEqual((await pending.take(reply.deferredMediaId)()).quotedMediaUrls, ['cached.jpg']);
  assert.equal(downloads, 1);
  assert.equal(pending.take(event.deferredMediaId), undefined);
  const oldest = pending.add(() => {});
  pending.add(() => {});
  pending.add(() => {});
  assert.equal(pending.take(oldest), undefined);
});

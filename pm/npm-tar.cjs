// Docker's npm 12.2.2 callers still expect tar 7 Node streams. Keep the
// archive implementation in the unmodified, separately pinned tar 8 package.
const { EventEmitter } = require('node:events')
const { Readable, PassThrough, Writable } = require('node:stream')
const { buffer } = require('node:stream/consumers')
const tar = require('./engine')

function extract(options) {
  if (options.file) return tar.extract(options)
  // pacote listens for end; node-gyp waits for a completed Writable.
  const input = new PassThrough()
  // Tar can return at the archive terminator before the producer finishes.
  const done = tar.extract({ ...options, input: input.iterator({ destroyOnReturn: false }) })
  const sink = new Writable({
    write(chunk, encoding, callback) {
      input.write(chunk, encoding, callback)
    },
    final(callback) {
      input.end()
      done.then(() => {
        if (!sink.destroyed) sink.emit('end')
        callback()
      }, callback)
    },
    destroy(error, callback) {
      input.destroy()
      callback(error)
    },
  })
  // Drain trailing padding so even a backpressured write can finish.
  done.then(() => input.resume(), error => sink.destroy(error))
  return sink
}

function create(options, files) {
  const stream = Readable.fromWeb(tar.create(options, files))
  stream.concat = () => buffer(stream)
  return stream
}

// npm pack, stage and libnpmdiff all list a complete buffer synchronously.
function list({ filter, onentry }) {
  const parser = new EventEmitter()
  parser.end = input => {
    tar.listSync({
      input,
      onEntry(entry) {
        const legacy = Object.assign(new EventEmitter(), entry)
        legacy.concat = () => Buffer.from(entry.bytes())
        legacy.resume = () => {}
        if (filter && !filter(entry.path, legacy)) return
        onentry?.(legacy)
        if (legacy.listenerCount('data')) legacy.emit('data', legacy.concat())
        legacy.emit('end')
      },
    })
  }
  return parser
}

module.exports = { extract, x: extract, create, c: create, list, t: list }

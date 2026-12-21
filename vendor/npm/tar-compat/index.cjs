'use strict'

const { PassThrough, Writable } = require('node:stream')
const tar = require('tar-modern')

function extract(options, files) {
  if (options.file != null || options.f != null || options.input != null) {
    return tar.extract(options, files)
  }

  // Native installers pipe downloads into a Node Writable. Finish only once extraction completes.
  const input = new PassThrough()
  // Tar can return at the archive terminator before the producer finishes.
  const extraction = tar.extract({ ...options, input: input.iterator({ destroyOnReturn: false }) }, files)
  const output = new Writable({
    write(chunk, encoding, callback) {
      input.write(chunk, encoding, callback)
    },
    final(callback) {
      input.end()
      extraction.then(() => callback(), callback)
    },
    destroy(error, callback) {
      input.destroy()
      callback(error)
    }
  })
  // Drain trailing padding so even a backpressured write can finish.
  extraction.then(() => input.resume(), error => output.destroy(error))
  return output
}

function create(options, files, callback) {
  const result = tar.create(options, files)
  if (typeof callback === 'function') result.then(() => callback(), callback)
  return result
}

Object.assign(exports, tar)
exports.extract = exports.x = extract
exports.create = exports.c = create

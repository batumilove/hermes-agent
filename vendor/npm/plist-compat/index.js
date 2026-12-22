import { build, parse } from 'plist'

// plist 5 decodes <data> as Uint8Array. Electron Builder only exempts
// Buffers and dates from its recursive dictionary-key sort.
function asNodeData(value) {
  if (value instanceof Uint8Array) return Buffer.from(value)
  if (Array.isArray(value)) return value.map(asNodeData)
  if (value === null || typeof value !== 'object' || value instanceof Date) return value
  return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, asNodeData(item)]))
}

// Electron's signing, universal and packaging tools use the former default export.
export default { build, parse: input => asNodeData(parse(input)) }

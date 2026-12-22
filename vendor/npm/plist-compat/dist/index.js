import { parse } from './parse.js';
import { parseOpenStep } from './parse-openstep.js';
import { parseBinary } from './parse-binary.js';
import { build } from './build.js';
import { buildBinary } from './build-binary.js';
export { parse, parseOpenStep, parseBinary, build, buildBinary };
// Hermes compatibility: electron tooling imports plist's historical default export.
export default { parse, parseOpenStep, parseBinary, build, buildBinary };
//# sourceMappingURL=index.js.map

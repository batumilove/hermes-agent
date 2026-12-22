import { parse } from './parse.browser.js';
import { parseOpenStep } from './parse-openstep.js';
import { parseBinary } from './parse-binary.js';
import { build } from './build.browser.js';
import { buildBinary } from './build-binary.js';
export { parse, parseOpenStep, parseBinary, build, buildBinary };
// Hermes compatibility: electron tooling imports plist's historical default export.
export default { parse, parseOpenStep, parseBinary, build, buildBinary };
//# sourceMappingURL=index.browser.js.map

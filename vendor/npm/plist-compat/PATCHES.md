# Reviewed plist compatibility wrapper

This directory contains the npm `plist` 5.0.1 release, which includes the fix for
GHSA-rwwr-mcmf-whxp / CVE-2026-124078. Hermes adds only a default ESM export in
the two public index modules because the existing `@electron/osx-sign` consumer
imports `plist` as a default. Named exports and parser behavior remain unchanged.
`SOURCE.json` records the upstream package identity and `PATCH.diff` records the
complete local compatibility change. The upstream MIT license is preserved.

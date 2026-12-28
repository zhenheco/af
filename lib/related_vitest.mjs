// Ask the project's own Vitest which test files depend on the given files. Runs no test.
// usage: node related_vitest.mjs <package dir> <output json> '{"changed": [...], "readers": [...]}'   (absolute paths)
import { createRequire } from 'node:module';
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';

const [root, output, request] = process.argv.slice(2);
const { changed, readers } = JSON.parse(request);
const entry = createRequire(join(root, 'package.json')).resolve('vitest/node');
const { createVitest } = await import(pathToFileURL(entry).href);
const vitest = await createVitest('test', { root, watch: false, run: true, reporters: [{}] });
try {
  const testsFor = async (files) => {
    if (!files.length) return [];
    vitest.config.related = files;
    return [...new Set((await vitest.getRelevantTestSpecifications()).map((spec) => spec.moduleId))].sort();
  };
  const related = {};
  for (const file of changed) related[file] = await testsFor([file]);
  writeFileSync(output, JSON.stringify({ related, readers: await testsFor(readers) }));
} finally {
  await vitest.close();
}
process.exit(0);

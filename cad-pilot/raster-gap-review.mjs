import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createManualCadProjectFromGraph } from '../backend/api/manual-cad-core.js';

const [graphPath, imagePath] = process.argv.slice(2);
if (!graphPath || !imagePath) {
  console.error('Usage: node cad-pilot/raster-gap-review.mjs graph.json prepared-input.png');
  process.exit(2);
}
const rawGraph = readFileSync(graphPath);
const graph = JSON.parse(rawGraph);
const project = createManualCadProjectFromGraph(graph);
const pipes = project.pipes.filter(pipe => pipe.visible !== false && !pipe.reviewOnly);
const worker = fileURLToPath(new URL('./raster_gap_review.py', import.meta.url));
const result = spawnSync(process.env.MASK_PYTHON || 'python3', [worker, imagePath], {
  input: JSON.stringify({ width: project.width, height: project.height, pipes }),
  encoding: 'utf8',
  stdio: ['pipe', 'pipe', 'inherit'],
});
if (result.error) throw result.error;
if (result.status !== 0) process.exit(result.status ?? 1);
const candidates = JSON.parse(result.stdout);
process.stdout.write(JSON.stringify({
  graphSha256: createHash('sha256').update(rawGraph).digest('hex'),
  candidates,
}, null, 2) + '\n');

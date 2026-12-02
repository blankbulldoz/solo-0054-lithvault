// 续传前端纯逻辑核对：与 examples/resume_walk.py 的两幕剧本同语义。
// 运行：node examples/check_resume_logic.mjs
import assert from 'node:assert/strict';
import {
  CHUNK_SIZE, byteRange, chunkCount, compareManifest, fileChunkDigests,
  formatDuration, formatRate, trafficPlan,
} from '../lithvault/static/resume-core.js';
import '../lithvault/static/resume.js'; // 仅验证模块图可加载（DOM 只在函数内访问）

const DEMO_CHUNK = 64 * 1024;

function block(ordinal, chunk = DEMO_CHUNK) {
  const tag = `LITHVAULT-RESUME ordinal=${String(ordinal).padStart(2, '0')} `.padEnd(64, '#');
  const fill = Buffer.alloc(chunk - 64, 0x41 + (ordinal % 26));
  return Buffer.concat([fill, Buffer.from(tag, 'ascii')]);
}

const pieces = Array.from({ length: 6 }, (_, i) => block(i));
const file = new Blob([Buffer.concat(pieces)], { type: 'application/octet-stream' });

assert.equal(chunkCount(file.size, DEMO_CHUNK), 6);
assert.deepEqual(byteRange(2, DEMO_CHUNK, file.size), {
  start: 131072, end: 196608, bytes: 65536,
  text: '131072–196607（半开区间 [131072, 196608)）',
});

const digests = await fileChunkDigests(file, DEMO_CHUNK);
assert.equal(digests.length, 6);
for (const [i, piece] of pieces.entries()) {
  const { createHash } = await import('node:crypto');
  assert.equal(digests[i].digest, createHash('sha256').update(piece).digest('hex'), `块 ${i} 摘要应与 Node SHA-256 一致`);
  assert.equal(digests[i].size, DEMO_CHUNK);
}

// 服务端会话视图（已验真 0–2，清单为全部 6 块）。
const session = {
  count: 6,
  verified_ordinals: [0, 1, 2],
  missing_ordinals: [3, 4, 5],
  received_bytes: 3 * DEMO_CHUNK,
  chunks: digests.map((d) => ({ ordinal: d.ordinal, digest: d.digest, expected_digest: d.digest, size: d.size, state: d.ordinal < 3 ? 'verified' : 'pending' })),
  manifest: digests.map((d) => ({ ordinal: d.ordinal, digest: d.digest, size: d.size })),
};

// 同一文件重选：清单一致，流量计划只发 3–5。
const same = compareManifest(session.chunks, digests);
assert.equal(same.same, true);
const plan = trafficPlan(session, digests);
assert.deepEqual(plan.sendOrdinals, [3, 4, 5]);
assert.deepEqual(plan.skipOrdinals, [0, 1, 2]);
assert.equal(plan.sendBytes, 3 * DEMO_CHUNK);
assert.equal(plan.skipBytes, 3 * DEMO_CHUNK);
assert.equal(plan.totalBytes, 6 * DEMO_CHUNK);

// 同名同大小文件：只改未上传的中间块序号 3 的一个字节。
const wrongPieces = pieces.map((p, i) => (i === 3 ? Buffer.from(p).fill(0xff, DEMO_CHUNK / 2, DEMO_CHUNK / 2 + 1) : p));
const wrongFile = new Blob([Buffer.concat(wrongPieces)]);
const wrongDigests = await fileChunkDigests(wrongFile, DEMO_CHUNK);
const wrong = compareManifest(session.chunks, wrongDigests);
assert.equal(wrong.same, false);
assert.equal(wrong.mismatches.length, 1);
assert.equal(wrong.mismatches[0].ordinal, 3);
assert.notEqual(wrong.mismatches[0].expected, wrong.mismatches[0].actual);
const wrongPlan = trafficPlan(session, wrongDigests);
assert.deepEqual(wrongPlan.sendOrdinals, [3, 4, 5]); // 已验真 0–2 仍跳过
assert.equal(wrongPlan.sendBytes, 3 * DEMO_CHUNK);

// 块数不同也要能识别。
const fewer = digests.slice(0, 5);
assert.equal(compareManifest(session.chunks, fewer).countMismatch, true);

// 旧会话无清单时，已验真块仍可比对，未绑定块不拦截（兼容旧入口）。
const legacy = { chunks: [
  { ordinal: 0, digest: digests[0].digest, expected_digest: null },
  { ordinal: 1, digest: digests[1].digest, expected_digest: null },
] };
assert.equal(compareManifest(legacy.chunks, digests.slice(0, 2)).same, true);

assert.match(formatDuration(1234), /1\.2 秒/);
assert.match(formatRate(3 * DEMO_CHUNK, 40), /MiB\/s|KiB\/s/);

// 浏览器真实分块常量与服务端单块上限一致。
assert.equal(CHUNK_SIZE, 256 * 1024);

console.log('resume-core 逻辑核对通过：清单比对、缺口计划、流量口径、摘要计算全部符合预期');

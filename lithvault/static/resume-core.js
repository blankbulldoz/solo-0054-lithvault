// 续传纯逻辑：分块摘要、清单比对、缺口与流量计划。不依赖 DOM，可被 Node 直接测试。
export const CHUNK_SIZE = 256 * 1024; // 浏览器每块 256 KiB，与服务端 BLOCK_LIMIT 对齐

export function chunkCount(size, chunkSize = CHUNK_SIZE) {
  if (!Number.isInteger(size) || size < 0) throw new Error('文件大小无效');
  return Math.ceil(size / chunkSize);
}

export function toHex(buffer) {
  return [...new Uint8Array(buffer)].map((byte) => byte.toString(16).padStart(2, '0')).join('');
}

// 计算文件每个切片的 SHA-256；onProgress(done, total) 用于进度条。
export async function fileChunkDigests(file, chunkSize = CHUNK_SIZE, onProgress) {
  if (!globalThis.crypto?.subtle) {
    throw new Error('当前浏览器环境不支持 SHA-256 摘要（需通过 127.0.0.1 或 HTTPS 打开工作台）');
  }
  const count = chunkCount(file.size, chunkSize);
  const chunks = [];
  for (let ordinal = 0; ordinal < count; ordinal += 1) {
    const start = ordinal * chunkSize;
    const end = Math.min(file.size, start + chunkSize);
    const slice = file.slice(start, end);
    const digest = toHex(await crypto.subtle.digest('SHA-256', await slice.arrayBuffer()));
    chunks.push({ ordinal, digest, size: end - start });
    onProgress?.(ordinal + 1, count);
  }
  return chunks;
}

// 半开字节区间 [start, end) 及其可读文案。
export function byteRange(ordinal, chunkSize, totalSize) {
  const start = ordinal * chunkSize;
  const end = Math.min(totalSize, start + chunkSize);
  return { start, end, bytes: end - start, text: `${start}–${end - 1}（半开区间 [${start}, ${end})）` };
}

/**
 * 把会话清单（describe().manifest 或 describe().chunks）与当前重选文件的块摘要比对。
 * 已绑定清单的序号以 expected_digest/manifest.digest 为准；旧会话没有清单时，
 * 只核对服务端已验真的块，未绑定序号不拦截（保持旧入口行为）。
 */
export function compareManifest(sessionChunks, fileChunks) {
  const expected = new Map();
  for (const item of sessionChunks || []) {
    const wanted = item.expected_digest ?? item.digest;
    if (wanted) expected.set(item.ordinal, wanted);
  }
  const mismatches = [];
  for (const chunk of fileChunks || []) {
    const wanted = expected.get(chunk.ordinal);
    if (wanted && wanted !== chunk.digest) {
      mismatches.push({ ordinal: chunk.ordinal, expected: wanted, actual: chunk.digest, size: chunk.size });
    }
  }
  const countMismatch = expected.size > 0 && expected.size !== (fileChunks || []).length;
  return { same: mismatches.length === 0 && !countMismatch, mismatches, countMismatch };
}

// 根据服务端会话视图与本地文件块，计算哪些块要发、哪些已验真可跳过及流量。
export function trafficPlan(session, fileChunks) {
  const verified = new Set(session?.verified_ordinals || []);
  const send = [];
  const skip = [];
  for (const chunk of fileChunks || []) {
    (verified.has(chunk.ordinal) ? skip : send).push(chunk);
  }
  const sumBytes = (list) => list.reduce((total, chunk) => total + chunk.size, 0);
  return {
    sendOrdinals: send.map((chunk) => chunk.ordinal),
    skipOrdinals: skip.map((chunk) => chunk.ordinal),
    sendBytes: sumBytes(send),
    skipBytes: sumBytes(skip),
    totalBytes: sumBytes(fileChunks || []),
  };
}

export function formatDuration(milliseconds) {
  if (!Number.isFinite(milliseconds) || milliseconds < 0) return '—';
  if (milliseconds < 1000) return `${Math.round(milliseconds)} 毫秒`;
  return `${(milliseconds / 1000).toFixed(1)} 秒`;
}

export function formatRate(bytes, milliseconds) {
  if (!milliseconds || milliseconds <= 0) return '—';
  const perSecond = (bytes / (milliseconds / 1000));
  if (perSecond >= 1024 * 1024) return `${(perSecond / (1024 * 1024)).toFixed(2)} MiB/s`;
  if (perSecond >= 1024) return `${(perSecond / 1024).toFixed(1)} KiB/s`;
  return `${Math.round(perSecond)} B/s`;
}

export function shortDigest(digest) {
  return digest ? `${digest.slice(0, 8)}…${digest.slice(-4)}` : '—';
}

// 本地记住最近操作的会话 id，仅用于页面打开时高亮；服务端列表才是事实来源。
const STORE_KEY = 'lithvault.resume.sessions.v1';

export function rememberSession(session) {
  let map = {};
  try {
    map = JSON.parse(localStorage.getItem(STORE_KEY) || '{}');
  } catch {
    map = {};
  }
  map[session.id] = {
    id: session.id, key: session.key, name: session.file_name || null,
    size: session.size || null, at: Date.now(),
  };
  try {
    localStorage.setItem(STORE_KEY, JSON.stringify(map));
  } catch {
    // 隐私模式等场景下 localStorage 不可用不影响服务端续传。
  }
}

export function rememberedIds() {
  try {
    return new Set(Object.keys(JSON.parse(localStorage.getItem(STORE_KEY) || '{}')));
  } catch {
    return new Set();
  }
}

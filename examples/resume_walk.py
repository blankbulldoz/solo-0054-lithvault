"""续传能力现场演示与核对（独立临时仓 + 真实 HTTP 服务）。

两段剧本，全部断言真实 HTTP 与盘面状态：

A. 同一文件：第 3 块应答丢失（服务端已落盘并提交），页面重开后通过
   ``GET /api/uploads`` 列表接回原会话，核对服务端已验真块，只补缺失块，
   发布后逐字节比对有序下载，并统计实际补传量。

B. 同名同大小、仅一个未上传中间块被改动的文件：浏览器清单比对与服务端
   清单校验双重拒绝，原会话重试前后快照一致、错块不落盘；随后同事发布
   换代对象头，旧会话发布被 409 拒绝；基于新头继承已验真块另开会话，
   只补剩余块并发布，核对三代版本与有序字节。

运行：python3 examples/resume_walk.py
"""
from contextlib import contextmanager
import json
from pathlib import Path
import socket
import sys
import time
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lithvault.config import Layout  # noqa: E402
from lithvault.identity import digest  # noqa: E402
from lithvault.server import Handler, Server  # noqa: E402
from lithvault.store import Store  # noqa: E402

CHUNK = 64 * 1024          # 演示切片；浏览器工作台固定 256 KiB，记账口径相同
ORDINALS = 6
KEY_A = '现场/续传样本.bin'
KEY_B = '测绘/北岭.bin'
FILE_NAME = '北岭.bin'


class CheckFailed(AssertionError):
    pass


def check(condition, message):
    if not condition:
        raise CheckFailed(message)


class Meter:
    """统计实际发出的请求体字节与请求数（流量代价口径）。"""

    def __init__(self):
        self.requests = 0
        self.body_bytes = 0
        self.put_bytes = 0


def make_client(base, meter=None):
    meter = meter or Meter()

    def call(path, body=None, *, verb='GET', expected=200):
        headers = {}
        data = None
        if isinstance(body, dict):
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        if data is not None:
            meter.requests += 1
            meter.body_bytes += len(data)
            if verb == 'PUT':
                meter.put_bytes += len(data)
        else:
            meter.requests += 1
        try:
            response = urlopen(Request(base + '/api' + path, data=data, method=verb,
                                       headers=headers), timeout=20)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            check(response.code == expected, f'{verb} {path} 期望 {expected}，实际 {response.code}：{raw[:240]!r}')
            if response.headers.get_content_type() == 'application/json':
                return json.loads(raw)
            return raw

    return call, meter


def post(call, path, body=None, expected=200):
    return call(path, body if body is not None else {}, verb='POST', expected=expected)


def stage(call, session, ordinal, payload, expected=200):
    return call(f'/uploads/{session}/parts/{ordinal}', payload, verb='PUT', expected=expected)


def read_content(call, key, **options):
    return call('/objects/content?' + urlencode({'key': key, **options}))


def build_block(ordinal):
    tag = f'LITHVAULT-RESUME ordinal={ordinal:02d} '.encode('ascii')
    tag = tag.ljust(64, b'#')
    fill = bytes([0x41 + (ordinal % 26)]) * (CHUNK - 64)
    return fill + tag


def build_file(*, altered_ordinal=None):
    pieces = []
    for index in range(ORDINALS):
        block = bytearray(build_block(index))
        if altered_ordinal == index:
            block[CHUNK // 2] ^= 0xFF  # 改动一个中间块内的一个字节，大小不变
        pieces.append(bytes(block))
    return b''.join(pieces), pieces


def manifest_of(pieces):
    return [{'digest': digest(piece), 'size': len(piece)} for piece in pieces]


def manifest_mismatches(server_manifest, file_pieces):
    """与浏览器 resume-core.compareManifest 同一语义的 Python 镜像。"""
    expected = {entry['ordinal']: entry['digest'] for entry in (server_manifest or [])}
    mismatches = []
    for ordinal, piece in enumerate(file_pieces):
        wanted = expected.get(ordinal)
        if wanted is not None and wanted != digest(piece):
            mismatches.append(ordinal)
    if len(file_pieces) != len(expected):
        mismatches.append('count')
    return mismatches


def put_with_lost_reply(port, session, ordinal, payload):
    """发完整 PUT 请求后不读响应直接断开，模拟回执丢失；服务端仍会提交。"""
    path = f'/api/uploads/{session}/parts/{ordinal}'
    sock = socket.create_connection(('127.0.0.1', port), timeout=15)
    try:
        request = (
            f'PUT {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n'
            f'Content-Type: application/octet-stream\r\n'
            f'Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n'
        ).encode('ascii') + payload
        sock.sendall(request)
        time.sleep(0.3)  # 留时间让服务端读完、落盘并提交事务
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    finally:
        sock.close()


@contextmanager
def vault():
    class Quiet(Handler):
        def log_message(self, *_args):
            pass

    class LocalServer(Server):
        def __init__(self, address, store):
            self.store = store
            from http.server import ThreadingHTTPServer
            ThreadingHTTPServer.__init__(self, address, Quiet)

        def handle_error(self, request, client_address):
            # 剧本 A 故意制造回执丢失/断连，忽略向已关闭连接写响应的噪声。
            pass

    with TemporaryDirectory(prefix='lithvault-resume-demo-') as root:
        store = Store(Layout.at(root))
        with LocalServer(('127.0.0.1', 0), store) as server:
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
            thread.start()
            try:
                yield store, server.server_port
            finally:
                server.shutdown()
                thread.join(timeout=10)


def publish_simple(call, key, pieces):
    session = post(call, '/uploads', {'key': key, 'count': len(pieces)}, 201)['id']
    for index, piece in enumerate(pieces):
        stage(call, session, index, piece)
    return post(call, f'/uploads/{session}/publish')['version']


def act_a_lost_reply_cross_page(store, port):
    print('\n========== 剧本 A：同一文件 · 应答丢失 · 跨页面续传 ==========')
    base = f'http://127.0.0.1:{port}'
    call, meter = make_client(base)

    data, pieces = build_file()
    mani = manifest_of(pieces)
    check(len(data) == ORDINALS * CHUNK, '样例文件大小应为 6 × 64 KiB')

    sid = post(call, '/uploads', {
        'key': KEY_A, 'count': ORDINALS, 'size': len(data),
        'file_name': FILE_NAME, 'chunks': mani}, 201)['id']
    print(f'[页面 1] 新建会话 {sid[:12]}… 键={KEY_A}，{ORDINALS} 块 × {CHUNK // 1024} KiB')

    first = stage(call, sid, 0, pieces[0])
    second = stage(call, sid, 1, pieces[1])
    check(first['duplicate'] is False and second['duplicate'] is False, '前两块应首次接收')
    print(f'[页面 1] 块 0、1 收到 200；块 2（序号 2，中间块）发出后回执丢失…')

    put_with_lost_reply(port, sid, 2, pieces[2])
    first_phase_bytes = 3 * CHUNK  # 三个请求体都已真正发出，含丢失回执的块 2

    print('[重开页面] 新页面从 GET /api/uploads 发现开放会话并拉取接收情况…')
    reopen_call, reopen_meter = make_client(base)
    listing = reopen_call('/uploads')
    check(any(s['id'] == sid and s['status'] == 'open' for s in listing), '列表应包含原开放会话')
    state = reopen_call(f'/uploads/{sid}')
    check(state['verified_ordinals'] == [0, 1, 2],
          f'丢失回执的块 2 应已验真，实际 {state["verified_ordinals"]}')
    check(state['missing_ordinals'] == [3, 4, 5], f'缺口应为 [3,4,5]，实际 {state["missing_ordinals"]}')
    check(state['received_bytes'] == 3 * CHUNK, '已收字节应为 3 块')
    check(state['head_current'] == 0 and state['head_changed'] is False, '该键尚无对象头')
    check(manifest_mismatches(state['manifest'], pieces) == [], '重新选择的同一文件清单必须一致')
    print(f'[重开页面] 服务端已验真 0–2（{3 * CHUNK // 1024} KiB，含回执丢失的块 2）；'
          f'待补 3–5（{3 * CHUNK // 1024} KiB），已验真块不重发')

    started = time.perf_counter()
    for ordinal in state['missing_ordinals']:
        result = stage(reopen_call, sid, ordinal, pieces[ordinal])
        check(result['duplicate'] is False and result['bytes'] == CHUNK, f'块 {ordinal} 应新接收')
    elapsed = time.perf_counter() - started
    resume_bytes = reopen_meter.put_bytes
    check(resume_bytes == 3 * CHUNK, f'续传实际请求体应为 3 块，实际 {resume_bytes} 字节')
    print(f'[续传] 仅补传序号 3、4、5，实际发送 {resume_bytes} 字节（{resume_bytes / 1024:.0f} KiB），'
          f'耗时 {elapsed:.2f} 秒')

    # 刻意的幂等重放探测：对已验真块 2 再放一次，服务端去重且不重复落盘。
    probe_call, probe_meter = make_client(base)
    replay = stage(probe_call, sid, 2, pieces[2])
    check(replay['duplicate'] is True, '同位置同内容重传应返回 duplicate=true')
    print(f'[核对] 对已验真块 2 的幂等重放返回 duplicate=true（探测流量 {probe_meter.put_bytes} B，'
          '浏览器正常续传不会重发该块）')

    version = post(reopen_call, f'/uploads/{sid}/publish')['version']
    downloaded = read_content(reopen_call, KEY_A)
    check(downloaded == data, '成功下载的有序字节必须与原文件逐字节一致')
    for start, end in ((0, 1), (CHUNK - 10, CHUNK + 10),
                       (2 * CHUNK - 3, 3 * CHUNK + 3), (len(data) - 7, len(data))):
        check(read_content(reopen_call, KEY_A, start=start, end=end) == data[start:end],
              f'跨块区间 [{start},{end}) 字节必须有序正确')
    print(f'[发布] 会话 {sid[:12]} 发布为 v{version}；整文件 {len(data)} 字节下载比对一致，跨块区间正确')

    return {
        'act': 'A 同一文件跨页面续传',
        'key': KEY_A, 'version': version, 'file_bytes': len(data),
        'verified_after_reopen': [0, 1, 2],
        'lost_reply_ordinal': 2,
        'first_phase_sent_bytes': first_phase_bytes,
        'resume_sent_ordinals': [3, 4, 5],
        'resume_sent_bytes': resume_bytes,
        'skipped_verified_bytes': 3 * CHUNK,
        'full_redo_bytes': len(data),
        'idempotent_probe_bytes': probe_meter.put_bytes,
        'resume_seconds': round(elapsed, 3),
        'api_requests': meter.requests + reopen_meter.requests + probe_meter.requests,
        'download_matches': True,
    }


def act_b_wrong_file_and_generation(store, port):
    print('\n========== 剧本 B：同名同大小错文件重试 · 对象头换代 · 继承重开 ==========')
    base = f'http://127.0.0.1:{port}'
    call, meter = make_client(base)

    v0 = publish_simple(call, KEY_B, [b'colleague-baseline-head-v0-' * 400])
    print(f'[前置] {KEY_B} 当前对象头 v{v0}（同事先前发布的基线）')

    data, pieces = build_file()
    wrong_data, wrong_pieces = build_file(altered_ordinal=3)
    changed = [i for i, (a, b) in enumerate(zip(pieces, wrong_pieces)) if a != b]
    check(len(wrong_data) == len(data), '重选文件必须同名同大小')
    check(changed == [3], f'应只有中间块序号 3 不同，实际差异块 {changed}')
    mani = manifest_of(pieces)
    wrong_mani = manifest_of(wrong_pieces)

    sid = post(call, '/uploads', {
        'key': KEY_B, 'count': ORDINALS, 'size': len(data),
        'file_name': FILE_NAME, 'chunks': mani}, 201)['id']
    state0 = call(f'/uploads/{sid}')
    check(state0['base'] == v0, f'新会话基线应为 v{v0}')
    for ordinal in (0, 1, 2):
        stage(call, sid, ordinal, pieces[ordinal])
    before = call(f'/uploads/{sid}')
    before_canonical = json.dumps(before, sort_keys=True, ensure_ascii=False)
    print(f'[现场] 原会话 {sid[:12]} 已验真 0–2；块 3（被改动的中间块）及 4–5 尚未上传')

    # 错误重试 1：浏览器逐块摘要比对，在发任何请求之前拦截。
    mismatches = manifest_mismatches(before['manifest'], wrong_pieces)
    check(mismatches == [3], f'清单比对应只报序号 3 不一致，实际 {mismatches}')
    client_blocked_bytes = 0
    print('[错文件重试 1] 浏览器重算 SHA-256：第 4 块（序号 3）与会话清单不符 → 阻止接入，零请求发出')

    # 错误重试 2：绕过界面强行把错块 PUT 进原会话，服务端清单校验必须 409。
    wrong_call, wrong_meter = make_client(base)
    error = stage(wrong_call, sid, 3, wrong_pieces[3], expected=409)
    check('清单' in error.get('error', ''), f'服务端应拒绝清单不符块，实际 {error}')
    print(f'[错文件重试 2] 强行 PUT 错块 → 409：{error["error"]}')

    after = call(f'/uploads/{sid}')
    after_canonical = json.dumps(after, sort_keys=True, ensure_ascii=False)
    check(after_canonical == before_canonical, '错误重试前后会话视图必须完全一致')
    wrong_digest = digest(wrong_pieces[3])
    with store.catalog.session() as db:
        part_count = db.execute('SELECT COUNT(*) AS c FROM upload_parts WHERE upload=? AND ordinal=3',
                                (sid,)).fetchone()['c']
        block_count = db.execute('SELECT COUNT(*) AS c FROM blocks WHERE digest=?',
                                 (wrong_digest,)).fetchone()['c']
    check(part_count == 0, '原会话序号 3 不得出现错块进度')
    check(block_count == 0, '错块摘要不得进入 blocks 表')
    check(not store.volumes.path('primary', wrong_digest).exists(), '错块字节不得写入块盘')
    print('[核对] 错误重试前后会话 JSON 一致；序号 3 无进度、blocks 无错摘要、主盘无错字节（污染被阻断）')

    # 连接恢复后，另一位同事发布换代对象头。
    colleague_content = b'colleague-republished-generation-v1-' * 300
    v1 = publish_simple(call, KEY_B, [colleague_content])
    check(v1 > v0, '同事发布应产生更新版本号')
    heads = {row['key']: row for row in call('/objects')}
    check(heads[KEY_B]['id'] == v1, '对象头应指向同事的新版本')
    check(read_content(call, KEY_B) == colleague_content, '当前下载应是同事发布的字节')
    print(f'[换代] 同事发布 v{v1}（{len(colleague_content)} B），对象头从 v{v0} 移到 v{v1}')

    stale_error = post(call, f'/uploads/{sid}/publish', expected=409)
    check('对象头已换代' in stale_error['error'], f'旧会话发布应被 409 拒绝，实际 {stale_error}')
    check(f'v{v0}' in stale_error['error'] and f'v{v1}' in stale_error['error'], '报错应含基线与当前版本')
    stale_state = call(f'/uploads/{sid}')
    check(stale_state['head_changed'] is True and stale_state['head_current'] == v1, '会话视图应标记头已变化')
    check(read_content(call, KEY_B) == colleague_content, '旧会话被拒后当前内容必须仍是同事版本')
    print(f'[约束] 旧会话 {sid[:12]} 发布 → 409：{stale_error["error"]}')

    # 工作台引导：基于最新头另开会话，并按相同清单继承已验真块 0–2。
    rebase = post(call, '/uploads', {
        'key': KEY_B, 'count': ORDINALS, 'size': len(data),
        'file_name': FILE_NAME, 'chunks': mani, 'inherit': sid}, 201)
    new_sid = rebase['id']
    check(rebase['base'] == v1, '新会话必须锚定当前对象头 v1')
    check(rebase['verified_ordinals'] == [0, 1, 2], f'应继承 [0,1,2]，实际 {rebase["verified_ordinals"]}')
    check(rebase['inherited_ordinals'] == [0, 1, 2], '继承序号应回显')
    check(rebase['missing_ordinals'] == [3, 4, 5], f'新会话缺口应为 [3,4,5]，实际 {rebase["missing_ordinals"]}')
    old_still_open = call(f'/uploads/{sid}')
    check(old_still_open['status'] == 'open' and old_still_open['verified_ordinals'] == [0, 1, 2],
          '继承不得消耗或改动旧会话')
    print(f'[重开] 新会话 {new_sid[:12]} 锚定 v{v1}，继承已验真块 0–2；旧会话保持开放不变')

    resume_call, resume_meter = make_client(base)
    started = time.perf_counter()
    for ordinal in (3, 4, 5):
        result = stage(resume_call, new_sid, ordinal, pieces[ordinal])
        check(result['duplicate'] is False, f'新会话块 {ordinal} 应首次接收')
    elapsed = time.perf_counter() - started
    final_bytes = resume_meter.put_bytes
    check(final_bytes == 3 * CHUNK, f'最终补传应为 3 块，实际 {final_bytes}')
    v2 = post(resume_call, f'/uploads/{new_sid}/publish')['version']
    check(v2 > v1, '用户续传发布应再产生新版本')
    print(f'[补传] 新会话仅发送块 3–5 共 {final_bytes} 字节（{final_bytes / 1024:.0f} KiB），'
          f'耗时 {elapsed:.2f} 秒；发布为 v{v2}')

    check(read_content(resume_call, KEY_B) == data, '当前头下载必须是用户原文件的有序字节')
    check(read_content(resume_call, KEY_B, version=v2) == data, 'v2 显式下载应等于原文件')
    check(read_content(resume_call, KEY_B, version=v1) == colleague_content, 'v1 应保留同事字节')
    check(read_content(resume_call, KEY_B, version=v0) == b'colleague-baseline-head-v0-' * 400,
          'v0 历史应保留基线字节')
    history = call('/objects/history?' + urlencode({'key': KEY_B}))
    check([row['id'] for row in history] == [v2, v1, v0],
          f'历史代际顺序应为 [{v2},{v1},{v0}]，实际 {[row["id"] for row in history]}')
    for start, end in ((3 * CHUNK - 16, 4 * CHUNK + 16), (5 * CHUNK - 1, len(data))):
        check(read_content(resume_call, KEY_B, version=v2, start=start, end=end) == data[start:end],
              f'v2 跨块区间 [{start},{end}) 必须有序正确')
    print(f'[核对] 下载有序字节与原文件一致；历史代际 v{v2}(用户) > v{v1}(同事) > v{v0}(基线)，旧版本均可读')

    return {
        'act': 'B 错文件拦截 + 头换代 + 继承续传',
        'key': KEY_B,
        'versions': {'baseline_v0': v0, 'colleague_v1': v1, 'resume_v2': v2},
        'file_bytes': len(data),
        'wrong_file_changed_ordinals': changed,
        'old_session_before_after_identical': True,
        'wrong_put_rejected': 409,
        'wrong_attempt_wire_bytes': wrong_meter.put_bytes,
        'client_blocked_wire_bytes': client_blocked_bytes,
        'initial_session_sent_ordinals': [0, 1, 2],
        'inherited_ordinals': [0, 1, 2],
        'final_resume_sent_ordinals': [3, 4, 5],
        'final_resume_sent_bytes': final_bytes,
        'inherited_skipped_bytes': 3 * CHUNK,
        'resume_seconds': round(elapsed, 3),
        'history_order': [v2, v1, v0],
        'download_matches': True,
    }


def print_report(reports):
    print('\n==================== 续传核对报告 ====================')
    for report in reports:
        print(f"\n■ {report['act']}  键={report['key']}")
        for key, value in report.items():
            if key in ('act', 'key'):
                continue
            print(f'  - {key}: {json.dumps(value, ensure_ascii=False)}')
    a, b = reports
    print('\n---------------------- 结论 ----------------------')
    print(f"A 剧本：跨页面接回会话 {a['verified_after_reopen']} 已验真不重发；"
          f"续传实际补传 {a['resume_sent_bytes']} B（整文件 {a['file_bytes']} B，"
          f"节省 {a['skipped_verified_bytes']} B）；下载 {a['file_bytes']} B 逐字节一致。")
    print(f"B 剧本：错文件差异块 {b['wrong_file_changed_ordinals']} 被双重拦截且会话前后一致；"
          f"同事 v{b['versions']['colleague_v1']} 换代后旧会话发布被拒；"
          f"继承 {b['inherited_ordinals']} 后仅补传 {b['final_resume_sent_bytes']} B，"
          f"v{b['versions']['resume_v2']} 下载有序字节正确，历史 {b['history_order']}。")
    print('全部核对通过。')


def main():
    reports = []
    with vault() as (store, port):
        reports.append(act_a_lost_reply_cross_page(store, port))
    with vault() as (store, port):
        reports.append(act_b_wrong_file_and_generation(store, port))
    print_report(reports)


if __name__ == '__main__':
    main()

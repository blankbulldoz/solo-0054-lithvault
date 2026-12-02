"""旧归档 SHA-512 兼容通道的端到端场景演练。

用独立临时仓 + 真实 HTTP 服务演示题目要求的三种发布结果：

- ``duplicate`` 重复引用：同一旧 SHA-512 块在不同块序号重复出现，一次投递
  覆盖两个序号；另一块由上一批次已交付清单建立双身份，签收即判定可复用；
  新仓按 SHA-256 去重，发布凭据逐序号记录旧→新身份映射。
- ``corruption`` 单个块损坏：等长损坏的块在 SHA-512 核验处被拒绝并给出
  重传清单；发布闸门返回必须重传的块；正确重传后发布成功。另覆盖盘上
  副本损坏后经重传原子修复。
- ``update`` 同键更新：同一归档键连续发布两版，凭据记录上一版本与更新
  关系；发布重试返回同一凭据；旧清单的当时块顺序与旧版本仍可追溯、复验。

用法：
    python3 examples/legacy_walk.py all
    python3 examples/legacy_walk.py duplicate
"""
import argparse
from contextlib import contextmanager
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lithvault.config import Layout
from lithvault.identity import digest
from lithvault.server import Handler, Server
from lithvault.store import Store

REPO_ROOT = Path(__file__).resolve().parents[1]

# 三组确定性内容；长度刻意互不相同，便于在报告中按摘要定位。
DUP_A = b'legacy-dup-alpha-block-' * 120
DUP_B = b'legacy-dup-bravo-block-' * 100
DUP_C = b'legacy-dup-charlie-block-' * 90

BAD_D = b'legacy-corrupt-delta-block-' * 110
BAD_E = b'legacy-corrupt-echo-block-' * 130
BAD_F = b'legacy-corrupt-foxtrot-block-' * 80
DISK_G = b'legacy-disk-damage-golf-block-' * 95

UPD_U1 = b'legacy-update-uniform-block-' * 100
UPD_U2 = b'legacy-update-union-block-' * 120
UPD_U3 = b'legacy-update-ultra-block-' * 110

KEY_DUP = '旧档兼容/重复引用对象.bin'
KEY_CORRUPT = '旧档兼容/损坏重传对象.bin'
KEY_DISK = '旧档兼容/盘损修复对象.bin'
KEY_UPDATE = '旧档兼容/同键更新对象.bin'
KEY_PREV = '旧档兼容/前驱批次对象.bin'


def sha512(data):
    return hashlib.sha512(data).hexdigest()


def sha256(data):
    return digest(data)


def old_block(data):
    return {'digest': sha512(data), 'size': len(data)}


def make_client(base):
    def call(path, body=None, *, verb='GET', expected=200):
        headers = {}
        data = None
        if isinstance(body, dict):
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        elif isinstance(body, (bytes, bytearray)):
            data = bytes(body)
        request = Request(base + '/api' + path, data=data, method=verb, headers=headers)
        try:
            response = urlopen(request, timeout=15)
        except HTTPError as exc:
            response = exc
        with response:
            raw = response.read()
            assert response.code == expected, (path, response.code, raw[:600])
            if response.headers.get_content_type() == 'application/json':
                return json.loads(raw)
            return raw
    return call


@contextmanager
def local_vault():
    class Quiet(Handler):
        def log_message(self, *_):
            pass

    class LocalServer(Server):
        def __init__(self, address, store):
            self.store = store
            from http.server import ThreadingHTTPServer
            ThreadingHTTPServer.__init__(self, address, Quiet)

    with tempfile.TemporaryDirectory(prefix='legacy-walk-') as root:
        store = Store(Layout.at(root))
        with LocalServer(('127.0.0.1', 0), store) as server:
            thread = Thread(target=server.serve_forever, kwargs={'poll_interval': .05})
            thread.start()
            try:
                yield make_client(f'http://127.0.0.1:{server.server_port}'), store
            finally:
                server.shutdown()
                thread.join()


# ---------------------------------------------------------------- HTTP 操作

def sign(call, key, blocks, expected=201, **extra):
    body = {'key': key, 'blocks': blocks, **extra}
    return call('/legacy/manifests', body, verb='POST', expected=expected)


def put_part(call, manifest_id, ordinal, data, expected=200):
    return call(f'/legacy/manifests/{manifest_id}/parts/{ordinal}', data,
                verb='PUT', expected=expected)


def put_digest(call, old_digest, data, expected=200):
    return call(f'/legacy/blocks/{old_digest}', data, verb='PUT', expected=expected)


def detail(call, manifest_id):
    return call(f'/legacy/manifests/{manifest_id}')


def publish(call, manifest_id, expected=200):
    return call(f'/legacy/manifests/{manifest_id}/publish', verb='POST', expected=expected)


def verify_credential(call, credential):
    return call('/legacy/credentials/verify', credential, verb='POST')


def read_object(call, key, version=None):
    query = {'key': key}
    if version is not None:
        query['version'] = version
    return call('/objects/content?' + urlencode(query))


def cli_verify(credential, data_root=None):
    with tempfile.NamedTemporaryFile('w', encoding='utf-8', suffix='.json', delete=False) as handle:
        json.dump(credential, handle, ensure_ascii=False)
        path = Path(handle.name)
    command = [sys.executable, '-m', 'lithvault.legacy', 'verify', str(path)]
    if data_root is not None:
        command += ['--data', str(data_root)]
    try:
        result = subprocess.run(command, capture_output=True, text=True, cwd=REPO_ROOT, timeout=60)
        try:
            report = json.loads(result.stdout)
        except ValueError:
            report = None
        return result.returncode, report, result.stderr
    finally:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------- 场景一

def scenario_duplicate(call, store):
    notes = []
    # 前驱批次：旧摘要 DUP_B 已通过同一通道签收、收件并发布，建立双身份绑定。
    previous = sign(call, KEY_PREV, [old_block(DUP_B)])
    previous_id = previous['manifest_id']
    put_part(call, previous_id, 0, DUP_B)
    previous_pub = publish(call, previous_id)
    assert previous_pub['credential']['version'] >= 1
    notes.append(f'前驱批次已交付：清单 {previous_id[:8]}… 发布版本 '
                 f"v{previous_pub['version']}，旧摘要 {sha512(DUP_B)[:12]}… 已绑定 SHA-256")

    # 本批清单顺序 [A, B, A, C]：A 在序号 0 与 2 重复引用，B 已可复用。
    manifest = sign(call, KEY_DUP, [old_block(DUP_A), old_block(DUP_B),
                                    old_block(DUP_A), old_block(DUP_C)])
    mid = manifest['manifest_id']
    repeated = manifest['report']['repeated_references']
    assert len(repeated) == 1 and repeated[0]['old_digest'] == sha512(DUP_A)
    assert repeated[0]['ordinals'] == [0, 2]
    reusable_ordinals = [bucket['ordinals'] for bucket in manifest['report']['reusable_blocks']]
    assert reusable_ordinals == [[1]], reusable_ordinals
    notes.append('签收即出报告：重复引用 A@序号[0,2]；B@序号1 命中前驱双身份，标记为已验证可复用')

    # 签收重试（网络超时后同体重发）返回同一份清单与指纹。
    retry = sign(call, KEY_DUP, [old_block(DUP_A), old_block(DUP_B),
                                 old_block(DUP_A), old_block(DUP_C)], expected=200)
    assert retry['manifest_id'] == mid and retry['idempotent'] is True
    notes.append(f'清单签收重试幂等：仍为 {mid[:8]}…，指纹 {manifest["fingerprint"][:12]}… 不变')

    # 按序号投递 A（序号 0），再按旧 SHA-512 摘要投递一次 A，覆盖序号 2。
    first = put_part(call, mid, 0, DUP_A)
    assert first['duplicate'] is False and first['state'] == 'verified'
    digest_receipt = put_digest(call, sha512(DUP_A), DUP_A)
    covered = {(item['manifest_id'], item['ordinal']) for item in digest_receipt['covered_references']}
    assert (mid, 0) in covered and (mid, 2) in covered
    put_part(call, mid, 3, DUP_C)

    report = detail(call, mid)['report']
    assert report['complete'] is True
    assert report['retransmit_blocks'] == []
    ready_old = {bucket['old_digest'] for bucket in report['verified_blocks']}
    assert ready_old == {sha512(DUP_A), sha512(DUP_C)}
    assert [b['old_digest'] for b in report['reusable_blocks']] == [sha512(DUP_B)]
    notes.append('收件完成：A 仅传输一次即覆盖两个重复序号；C 新收件；B 零传输复用；无重传块')

    pub = publish(call, mid)
    credential = pub['credential']
    version = credential['version']
    assert credential['ordinal_count'] == 4 and credential['unique_blocks'] == 3
    assert [item['new_digest'] for item in credential['order']] == [
        sha256(DUP_A), sha256(DUP_B), sha256(DUP_A), sha256(DUP_C)]
    assert read_object(call, KEY_DUP, version) == DUP_A + DUP_B + DUP_A + DUP_C
    inventory = store.volumes.inventory()
    assert all(sha256(data) in inventory for data in (DUP_A, DUP_B, DUP_C))
    with store.catalog.session() as db:
        ref_rows = db.execute('SELECT ordinal,digest FROM version_blocks WHERE version=? ORDER BY ordinal',
                              (version,)).fetchall()
        assert [row['digest'] for row in ref_rows] == [sha256(DUP_A), sha256(DUP_B),
                                                        sha256(DUP_A), sha256(DUP_C)]
        registered = {row['digest'] for row in db.execute('SELECT digest FROM blocks')}
        assert registered == {sha256(DUP_A), sha256(DUP_B), sha256(DUP_C)}
    notes.append(f'发布结果：{KEY_DUP} → v{version}，4 个有序序号引用 3 个唯一 SHA-256 块，'
                 '重复序号保留为两条版本块行，对象字节按原顺序完整读回')

    verification = verify_credential(call, credential)
    assert verification['valid'] is True, verification['problems']
    assert all(verification['checks'].values()), verification['checks']
    notes.append(f'发布凭据复验通过（scope={verification["scope"]}）：摘要链、签收顺序指纹、'
                 '版本顺序、双身份绑定、盘上 SHA-512 重算全部一致')

    tampered = copy.deepcopy(credential)
    tampered['order'][0]['new_digest'] = '0' * 64
    tampered_report = verify_credential(call, tampered)
    assert tampered_report['valid'] is False
    code, cli_report, stderr = cli_verify(credential, store.catalog.path.parent)
    assert code == 0 and cli_report['valid'] is True, stderr
    bad_code, bad_report, bad_stderr = cli_verify(tampered)
    assert bad_code == 1 and bad_report is not None and bad_report['valid'] is False, bad_stderr
    notes.append('篡改凭据任一映射后复验立即失败；CLI `lithvault.legacy verify` 在线/离线复验结论一致')
    return notes


# ---------------------------------------------------------------- 场景二

def scenario_corruption(call, store):
    notes = []
    manifest = sign(call, KEY_CORRUPT, [old_block(BAD_D), old_block(BAD_E), old_block(BAD_F)])
    mid = manifest['manifest_id']
    put_part(call, mid, 0, BAD_D)
    put_part(call, mid, 2, BAD_F)

    # 单个块在传输中损坏：等长翻转一个字节，SHA-512 必然不符。
    corrupted = bytearray(BAD_E)
    corrupted[len(corrupted) // 2] ^= 0xFF
    rejection = put_part(call, mid, 1, bytes(corrupted), expected=409)
    details = rejection['details']
    assert details['reason'] == 'sha512_mismatch'
    assert details['expected_sha512'] == sha512(BAD_E)
    assert details['actual_sha512'] == sha512(bytes(corrupted))
    notes.append(f'损坏块 E 投递被拒（409）：期望 SHA-512 {sha512(BAD_E)[:16]}…，'
                 f'实收 {details["actual_sha512"][:16]}…，损坏字节不入库、不建身份')

    # 此时发布被闸门拒绝，报告精确指出唯一必须重传的块 E（D/F 已就绪）。
    blocked = publish(call, mid, expected=409)
    retransmit = blocked['details']['report']['retransmit_blocks']
    assert [(bucket['old_digest'], bucket['reason']) for bucket in retransmit] == [
        (sha512(BAD_E), 'sha512_mismatch')], retransmit
    assert retransmit[0]['ordinals'] == [1]
    status = detail(call, mid)
    assert status['report']['retransmit_blocks'][0]['old_digest'] == sha512(BAD_E)
    notes.append('发布闸门返回重传清单：仅序号 1 的旧摘要 E 必须重传（原因 sha512_mismatch），'
                 'D、F 已验证可复用，旧对象头保持不变')

    # 正确重传 E（允许重试），随后发布成功并可原样读回。
    retry_receipt = put_part(call, mid, 1, BAD_E)
    assert retry_receipt['state'] == 'verified' and retry_receipt['duplicate'] is False
    pub = publish(call, mid)
    credential = pub['credential']
    assert read_object(call, KEY_CORRUPT, credential['version']) == BAD_D + BAD_E + BAD_F
    assert verify_credential(call, credential)['valid'] is True
    notes.append(f'正确重传 E 后发布成功：{KEY_CORRUPT} → v{credential["version"]}，'
                 '内容拼接与旧清单顺序一致，凭据复验通过')

    # 盘上副本损坏变体：已收件块的主盘文件被改坏，发布前巡检式闸门要求重传。
    disk_manifest = sign(call, KEY_DISK, [old_block(DISK_G)])
    disk_mid = disk_manifest['manifest_id']
    put_part(call, disk_mid, 0, DISK_G)
    g_path = store.volumes.path('primary', sha256(DISK_G))
    g_path.write_bytes(b'corrupted-on-disk-' * 7)
    disk_blocked = publish(call, disk_mid, expected=409)
    disk_rt = disk_blocked['details']['report']['retransmit_blocks']
    assert len(disk_rt) == 1 and disk_rt[0]['old_digest'] == sha512(DISK_G)
    assert disk_rt[0]['reason'] == 'copy_corrupt', disk_rt
    notes.append('盘上单个块文件损坏时，发布核验判定 copy_corrupt 并把该旧块列入重传')

    put_part(call, disk_mid, 0, DISK_G)  # 原子替换坏文件
    disk_pub = publish(call, disk_mid)
    assert g_path.read_bytes() == DISK_G
    assert read_object(call, KEY_DISK, disk_pub['credential']['version']) == DISK_G
    assert verify_credential(call, disk_pub['credential'])['valid'] is True
    notes.append(f'重传触发原子文件替换并复验通过：{KEY_DISK} → v{disk_pub["credential"]["version"]}')
    return notes


# ---------------------------------------------------------------- 场景三

def scenario_update(call, store):
    notes = []
    first = sign(call, KEY_UPDATE, [old_block(UPD_U1), old_block(UPD_U2)])
    mid1 = first['manifest_id']
    put_part(call, mid1, 0, UPD_U1)
    put_part(call, mid1, 1, UPD_U2)
    pub1 = publish(call, mid1)
    cred1 = pub1['credential']
    v1 = cred1['version']
    assert cred1['previous_version'] is None and cred1['updated'] is False
    notes.append(f'同键首次签收发布：{KEY_UPDATE} → v{v1}，凭据记录 previous_version=null、updated=false')

    # 同键第二份旧清单：U2 已在上一版交付（可复用），新块 U3 需收件。
    second = sign(call, KEY_UPDATE, [old_block(UPD_U2), old_block(UPD_U3)])
    mid2 = second['manifest_id']
    assert second['report']['reusable_blocks'][0]['old_digest'] == sha512(UPD_U2)
    assert second['report']['reusable_blocks'][0]['ordinals'] == [0]
    put_part(call, mid2, 1, UPD_U3)
    pub2 = publish(call, mid2)
    cred2 = pub2['credential']
    v2 = cred2['version']
    assert v2 == v1 + 1
    assert cred2['previous_version'] == v1 and cred2['updated'] is True
    notes.append(f'同键更新发布：{KEY_UPDATE} → v{v2}，凭据记录 previous_version=v{v1}、updated=true；'
                 'U2 经双身份验证直接复用，仅 U3 实际传输')

    # 整对象发布之间允许重试：重复发布返回同一凭据与版本。
    repeat = publish(call, mid2)
    assert repeat['idempotent'] is True
    assert repeat['credential']['credential_id'] == cred2['credential_id']
    assert repeat['credential']['credential_digest'] == cred2['credential_digest']
    assert repeat['version'] == v2
    notes.append('发布重试幂等：同一 credential_id 与凭据摘要，不产生新版本')

    # 当前头指向新版，默认读取得到新内容；历史与旧版本仍可读。
    assert read_object(call, KEY_UPDATE) == UPD_U2 + UPD_U3
    assert read_object(call, KEY_UPDATE, version=v1) == UPD_U1 + UPD_U2
    history = call('/objects/history?' + urlencode({'key': KEY_UPDATE}))
    assert [row['id'] for row in history] == [v2, v1]
    heads = {row['key']: row['id'] for row in call('/objects')}
    assert heads[KEY_UPDATE] == v2
    notes.append(f'对象头已切到 v{v2}：当前读取为 U2+U3；显式 version={v1} 仍读回 U1+U2；'
                 f'历史顺序 [{v2}, {v1}]')

    # 已交付的旧清单仍追溯到当时块顺序，且旧凭据对照当前仓复验通过。
    old_manifest = detail(call, mid1)
    assert old_manifest['status'] == 'published'
    assert [item['old_digest'] for item in old_manifest['receipt']['order']] == [
        sha512(UPD_U1), sha512(UPD_U2)]
    assert old_manifest['credential']['credential_id'] == cred1['credential_id']
    assert verify_credential(call, cred1)['valid'] is True
    assert verify_credential(call, cred2)['valid'] is True
    notes.append(f'旧清单 {mid1[:8]}… 的签收顺序原样可查（U1,U2）；即使对象头已更新，'
                 'v1 发布凭据仍对照版本表、块盘与 SHA-512 绑定复验通过')
    return notes


SCENARIOS = {
    'duplicate': scenario_duplicate,
    'corruption': scenario_corruption,
    'update': scenario_update,
}


def main():
    parser = argparse.ArgumentParser(description='旧归档 SHA-512 兼容通道场景演练')
    parser.add_argument('scenario', choices=(*SCENARIOS.keys(), 'all'))
    args = parser.parse_args()
    flows = tuple(SCENARIOS) if args.scenario == 'all' else (args.scenario,)
    for flow in flows:
        with local_vault() as (call, store):
            notes = SCENARIOS[flow](call, store)
        print(f'\n===== 场景 {flow} 发布结果说明 =====')
        for note in notes:
            print('  - ' + note)
        print(f'{flow}：通过')
    print('\n全部兼容通道场景断言通过。')


if __name__ == '__main__':
    main()

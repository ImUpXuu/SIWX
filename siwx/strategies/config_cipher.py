"""策略：WCDB Config.Cipher 只读扫描（WeChat 4.1.10+，无需管理员、无需重启）。

核心扫描逻辑移植自原 pc_wechat_exp.config_cipher_extract（已验证 4.1.10~4.1.12）：
进程内存中存在字符串 "com.Tencent.WCDB.Config.Cipher"（len=30 > SSO，堆分配），
定位其 std::string 节点：node+0x10=数据指针、node+0x18=长度、node+0x28=config_ptr；
config_ptr+0x88 处对象携带 blob 指针/长度；blob 为固定 32 字节 XOR 掩码混淆的
配置串，解码后含 x'<64~192 hex>' 字面量（key64 + 可选 salt32）。

自研增强（掩码失效兜底，应对微信升级）：
  ① crib-drag 约束求解 —— 已知 blob 含 x'<L hex>' 结构，穷举起点把
     "该位置必须是 x / ' / hex / '" 变成每残差类 (i%32) 掩码候选集合交集，
     每个候选掩码立即经 HMAC 验证裁决，命中即停（验证引导搜索）。
  ② 已知明文 crib（issue #49）—— 用 WCDB 密码配置里稳定的 PRAGMA 长句
     反推掩码，长度 ≥32 时可完整约束 32 个残差类；
  ③ ASCII 打分法 —— 无以上结构时按可打印占比恢复（另有更窄的配置字符集变体）。

issue #49（Windows 微信 4.2.0.53，0/19）：实测链路已走到"取得 42 个配置
blob"，但内置掩码与旧兜底全部未命中。4.2 同时可能改动配置对象内 blob 指针
的偏移与 blob 长度上限，故本模块另外做了三点适配：按候选偏移读取 config
对象（CONFIG_OBJ_OFFSETS）、把 blob 上限放宽到 8KB、掩码求解从"只解
blobs[0]"改为逐 blob 尝试并带总时间预算；候选提取同时接受无 x'' 包裹的
裸 hex 长串（4.2 若改了包裹形态仍能取到 key）。
"""
import re
import struct
import time

from siwx import winproc
from siwx.sqlcipher import verify_enc_key

CONFIG_CIPHER_NAME = b"com.Tencent.WCDB.Config.Cipher"
CONFIG_XOR_MASK = bytes.fromhex(
    "d2c7442458020000004889442450488b"
    "450048844c2448488944254048584c24"
)
# 4.1.x 的配置串远小于 1KB；4.2 起可能变长，超限会整条被丢弃（静默漏 key）。
CONFIG_BLOB_MAX = 8192
# config 对象内 blob 指针所在偏移。0x88 是 4.1.10~4.1.12 实测值，其余为
# 4.2 布局漂移时的邻近候选槽位（先试实测值，失败再试邻近，命中即用）。
CONFIG_OBJ_OFFSETS = (0x88, 0x80, 0x90, 0x78, 0x98)
CONFIG_LITERAL_RE = re.compile(rb"[xX]'([0-9a-fA-F]{64,192})'")
# 裸 hex 长串（无 x'' 包裹）：4.2 若只改包裹形态，这条路仍能取到 key。
# 前后加边界，避免把更长的 hex 串截断成伪 key（截断后 HMAC 必然不过，
# 但会白跑验证并污染候选计数）。
HEX_RUN_RE = re.compile(rb"(?<![0-9a-fA-F])([0-9a-fA-F]{64,192})(?![0-9a-fA-F])")
HEX_ALPHABET = b"0123456789abcdefABCDEF"
# 配置串的典型字符集：比"可打印"窄得多，掩码打分的选择性更强。
CONFIG_TEXT_CHARSET = frozenset(
    b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    b" _=;:,.'\"()-/+*%\n\r\t")

# 掩码求解预算：4.2 上 blob 可能多达数十个，逐 blob 跑 O(n²) crib 会拖垮
# 任务面板。超预算即停并留下可诊断日志，而不是让"提取"看起来卡死。
_MASK_SOLVE_BUDGET_S = 8.0
_CRIB_BLOB_MAX = 2048      # x'' 字面量 crib 只对 ≤2KB 的 blob 跑（O(n²)）
_BLOB_MIN_LEN = 64         # 更短的 blob 不可能是密码配置
_SCORING_SLICE = 4096      # 打分只看前 4KB，避免大 blob 拖慢

# 已知明文 crib：WCDB 密码配置里稳定的 PRAGMA 长句（含空格/无空格两种写法）。
# 长度 ≥32 时单句即可完整约束 32 个残差类；短句由字符集打分补齐。
KNOWN_PLAINTEXT_TOKENS = (
    b"PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;",
    b"PRAGMA cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;PRAGMA",
    b"PRAGMA cipher_hmac_algorithm = HMAC_SHA512;",
    b"PRAGMA cipher_page_size = 4096;PRAGMA",
    b"cipher_kdf_algorithm = PBKDF2_HMAC_SHA512;",
    b"cipher_hmac_algorithm = HMAC_SHA512;",
    b"PRAGMA cipher_page_size = 4096;",
    b"PRAGMA kdf_iter = 256000;")


def _key_windows(run: str):
    """在一条 hex 字面量里滑窗产出 (key_hex, embedded_salt_or_None)。

    96 位 = key(64) + salt(32)；更长的串按 32 位步进尝试，末位对齐到尾部。
    """
    starts = [0]
    if len(run) > 96:
        starts.extend(range(0, len(run) - 63, 32))
        starts.append(len(run) - 64)
    for start in dict.fromkeys(starts):
        if start < 0 or start + 64 > len(run):
            continue
        yield (run[start: start + 64],
               run[start + 64: start + 96] if start + 96 <= len(run) else None)


def _u64_from(data: bytes, offset: int) -> int:
    if offset < 0 or offset + 8 > len(data):
        return 0
    return struct.unpack_from("<Q", data, offset)[0]


def _probable_32_byte_key(data: bytes) -> bool:
    return (len(data) == 32 and len(set(data)) >= 15
            and data not in (b"\x00" * 32, b"\xff" * 32))


def _xor_repeat(data: bytes, mask: bytes) -> bytes:
    mlen = len(mask)
    return bytes(v ^ mask[i % mlen] for i, v in enumerate(data))


def _blob_key_candidates(blob: bytes):
    """XOR 解码并产出 (key_hex, embedded_salt_or_None)。"""
    if not blob or len(blob) > CONFIG_BLOB_MAX:
        return
    decoded = _xor_repeat(blob, CONFIG_XOR_MASK)
    seen = set()
    for m in CONFIG_LITERAL_RE.finditer(decoded):
        run = m.group(1).decode("ascii").lower()
        for key_hex, embedded in _key_windows(run):
            try:
                key = bytes.fromhex(key_hex)
            except ValueError:
                continue
            if not _probable_32_byte_key(key):
                continue
            item = (key_hex, embedded)
            if item not in seen:
                seen.add(item)
                yield item


def _candidates_from_decoded_generic(decoded: bytes, mask: bytes):
    """任意掩码解码后的候选提取（crib / 打分恢复用）。

    4.1.x 形态是 x'<64~192 hex>'；4.2 起包裹形态未知，故额外接受"裸 hex
    长串"，由调用方的 HMAC 验证裁决真伪（验证失败只是白跑一次比对）。
    """
    out = []
    seen = set()
    runs = [m.group(1) for m in CONFIG_LITERAL_RE.finditer(decoded)]
    runs += [m.group(1) for m in HEX_RUN_RE.finditer(decoded)]
    for raw in runs:
        run = raw.decode("ascii").lower()
        for key_hex, embedded in _key_windows(run):
            if (key_hex, embedded) in seen:
                continue
            seen.add((key_hex, embedded))
            try:
                kb = bytes.fromhex(key_hex)
            except ValueError:
                continue
            if _probable_32_byte_key(kb):
                out.append((key_hex, embedded))
    return out


def _try_candidates(cands, page1_by_salt, key_map, attrib, strategy, log):
    """逐候选 HMAC 验证。返回 (found, tried, bad_hex)：
    tried=实际参与验证的候选数，bad_hex=因非法 hex 被丢弃的候选数
    （审计 §3.4:63-66/94-97/106-109/114-121：候选丢弃与 HMAC 失败计数）。"""
    found = tried = bad_hex = 0
    for key_hex, emb_salt in cands:
        try:
            kb = bytes.fromhex(key_hex)
        except ValueError:
            bad_hex += 1
            continue
        tried += 1
        targets = []
        if emb_salt and emb_salt in page1_by_salt and emb_salt not in key_map:
            targets.append(emb_salt)
        targets.extend(s for s in page1_by_salt if s not in key_map and s != emb_salt)
        for salt in targets:
            if verify_enc_key(kb, page1_by_salt[salt]):
                log(f"  [{strategy}] salt={salt[:16]}… 已验证 (key={key_hex[:8]}…)")
                key_map[salt] = key_hex
                attrib[salt] = strategy
                found += 1
            if len(key_map) >= len(page1_by_salt):
                break
        if len(key_map) >= len(page1_by_salt):
            break
    return found, tried, bad_hex


# ---------------- 自研掩码恢复（crib-drag 约束求解） ----------------

def _crib_masks(blob: bytes, check):
    """穷举 x' 字面量起点 → 残差类掩码集合交集 → 逐候选掩码交给 check 裁决。"""
    n = len(blob)
    if n < 130:
        return None
    for p in range(0, n - 130):
        for lit_len in (96, 64, 128):
            if p + lit_len + 3 > n:
                continue
            sets = [set(range(256)) for _ in range(32)]
            ok = True

            def constrain(pos, plain_set):
                nonlocal ok
                if not ok:
                    return
                r = pos % 32
                b = blob[pos]
                s = sets[r]
                s.intersection_update(b ^ c for c in plain_set)
                if not s:
                    ok = False

            constrain(p, b"x")
            if not ok:
                continue
            constrain(p + 1, b"'")
            for i in range(p + 2, p + 2 + lit_len):
                if not ok:
                    break
                constrain(i, HEX_ALPHABET)
            if ok:
                constrain(p + 2 + lit_len, b"'")
            if not ok:
                continue

            # 组合展开（全部单解为常态；歧义时按序尝试，check 兜底）。
            # 带节点预算，且返回 bytes（旧实现返回 list，调用方 .hex() 会炸）。
            mask = _enumerate_masks(sets, check)
            if mask is not None:
                return mask
    return None


def _scoring_mask(blob: bytes, charset=None):
    """ASCII 打分法：每残差类选使解码 mostly 可打印的掩码字节。

    charset=None 时按"可打印 ASCII"判定（历史行为，保持兼容）；传入更窄的
    配置文本字符集时选择性显著更强，用于 4.2 掩码变化后的兜底。
    只看前 _SCORING_SLICE 字节，避免大 blob 把打分拖慢。
    """
    if len(blob) < 128:
        return None
    data = blob[:_SCORING_SLICE]
    mask = bytearray(32)
    for r in range(32):
        best_m, best_score = 0, 0.0
        for m in range(256):
            good = total = 0
            for p in range(r, len(data), 32):
                c = data[p] ^ m
                total += 1
                if charset is None:
                    ok = c == 0 or c in (9, 10, 13) or 0x20 <= c <= 0x7E
                else:
                    ok = c in charset
                if ok:
                    good += 1
            if total and good / total > best_score:
                best_score = good / total
                best_m = m
        if best_score < 0.8:
            return None
        mask[r] = best_m
    return bytes(mask)


def _enumerate_masks(sets, check, node_budget: int = 20000):
    """按残差类回溯枚举掩码，带全局节点预算（防组合爆炸把提取挂死）。

    返回命中的掩码字节，或在预算内无解时返回 None。
    """
    combo = [0] * 32
    nodes = [0]
    found = []

    def rec(r: int) -> bool:
        if r == 32:
            mask = bytes(combo)
            if check(mask):
                found.append(mask)
                return True
            return False
        for m in sorted(sets[r]):
            nodes[0] += 1
            if nodes[0] > node_budget:
                return False
            combo[r] = m
            if rec(r + 1):
                return True
        return False

    rec(0)
    return found[0] if found else None


def _known_plaintext_mask(blob: bytes, check):
    """已知明文 crib：用 WCDB 配置里稳定的 PRAGMA 长句反推掩码。

    长句覆盖全部 32 个残差类时可直接得到完整掩码；短句缺的残差类用
    "配置字符集打分"补齐（补错时 check 会否掉）。
    """
    n = len(blob)
    if n < 32:
        return None
    fill = _scoring_mask(blob, CONFIG_TEXT_CHARSET)
    tried = set()
    for token in KNOWN_PLAINTEXT_TOKENS:
        tlen = len(token)
        for p in range(0, n - tlen + 1):
            slots = [None] * 32
            ok = True
            for i in range(tlen):
                r = (p + i) % 32
                v = blob[p + i] ^ token[i]
                if slots[r] is None:
                    slots[r] = v
                elif slots[r] != v:
                    ok = False
                    break
            if not ok:
                continue
            if any(v is None for v in slots):
                if fill is None:
                    continue
                cand = bytes(slots[r] if slots[r] is not None else fill[r]
                             for r in range(32))
            else:
                cand = bytes(slots)
            if cand in tried:
                continue
            tried.add(cand)
            if check(cand):
                return cand
    return None


def _recover_mask(blob: bytes, check):
    """按"精确度优先"尝试多种掩码恢复法，返回 (mask|None, 方法名)。

    顺序考量：
      1. 已知明文 crib —— 掩码整体变了也能从稳定 PRAGMA 长句反推，最稳；
      2. x'' 字面量 crib —— 4.1.x 形态，结构约束强；
      3. ASCII 打分 —— 无可用结构时的最后兜底（歧义大，靠 check 否掉）。
    不假设"裸 hex 无包裹"：64 位 hex 只能把每类掩码收窄到十几个候选，
    32 类组合爆炸，既慢又不可靠；该场景由 1 + 裸 hex 候选提取覆盖。
    """
    if not blob:
        return None, ""
    m = _known_plaintext_mask(blob, check)
    if m is not None:
        return m, "known-plaintext"
    if len(blob) <= _CRIB_BLOB_MAX:
        m = _crib_masks(blob, check)
        if m is not None:
            return m, "literal"
    for charset in (CONFIG_TEXT_CHARSET, None):
        sm = _scoring_mask(blob, charset)
        if sm is not None and check(sm):
            return sm, "scoring"
    return None, ""


def _recover_mask_all(blobs, check, dbg=None):
    """逐个 blob 尝试掩码恢复（4.2 上 blobs[0] 往往不是密码配置），带总预算。"""
    deadline = time.monotonic() + _MASK_SOLVE_BUDGET_S
    order = sorted(
        range(len(blobs)),
        key=lambda i: (not (_BLOB_MIN_LEN <= len(blobs[i]) <= _CRIB_BLOB_MAX),
                       -len(blobs[i])))
    for tried_n, i in enumerate(order):
        if time.monotonic() > deadline:
            if dbg:
                dbg(f"[cipher] 掩码求解超预算 {_MASK_SOLVE_BUDGET_S}s，"
                    f"已尝试 {tried_n}/{len(order)} 个 blob")
            break
        mask, how = _recover_mask(blobs[i], check)
        if mask is not None:
            if dbg:
                dbg(f"[cipher] 掩码恢复命中 blob#{i}"
                    f"（{how}，len={len(blobs[i])}）")
            return mask, f"{how}@blob#{i}"
    return None, ""


def _blob_diag(blobs) -> str:
    """只给形态统计（数量/长度/最佳可打印率），绝不含 blob 内容——里面就是密钥。"""
    if not blobs:
        return "blobs=0"
    lens = [len(b) for b in blobs]
    best = 0.0
    for b in blobs[:16]:
        sm = _scoring_mask(b, CONFIG_TEXT_CHARSET) or _scoring_mask(b)
        if sm:
            dec = _xor_repeat(b[:_SCORING_SLICE], sm)
            good = sum(1 for c in dec
                       if c == 0 or c in (9, 10, 13) or 0x20 <= c <= 0x7E)
            best = max(best, good / len(dec))
    return (f"blobs={len(blobs)} len_min={min(lens)} len_max={max(lens)} "
            f"best_printable={best:.2f}")


def _read_blob(h, config_ptr):
    """按候选偏移读取 config 对象 → blob；命中第一个可用槽位即返回。

    4.1.x 实测偏移 0x88；4.2 起对象布局可能变化，按 CONFIG_OBJ_OFFSETS
    顺序尝试（读失败或长度不合理就换下一个），命中即用。
    """
    for off in CONFIG_OBJ_OFFSETS:
        obj = winproc.read_mem(h, config_ptr + off, 0x28)
        if not obj or len(obj) < 0x18:
            continue
        data_ptr = _u64_from(obj, 0x8)
        data_len = _u64_from(obj, 0x10)
        if not (0 < data_len <= CONFIG_BLOB_MAX):
            continue
        if not (0x10000 <= data_ptr < winproc.MAX_USER_ADDRESS):
            continue
        blob = winproc.read_mem(h, data_ptr, int(data_len))
        if blob and len(blob) == data_len:
            return blob
    return None


def extract(ctx) -> int:
    """统一策略入口（两遍只读扫描 + 掩码恢复兜底）。"""
    page1_by_salt = ctx["page1_by_salt"]
    key_map = ctx["key_map"]
    attrib = ctx["attrib"]
    log = ctx["log"]
    # 审计 §2.1 双通道：Debug 才该出现的失败细分/计数走 dbg（不刷任务面板）
    dbg = ctx.get("dbg", log)

    pids = winproc.psutil_pid_list()
    if not pids:
        log("[cipher] 未检测到微信进程，跳过 Config.Cipher 扫描")
        return 0
    log(f"[cipher] 微信进程 {pids} — 只读扫描 (无需管理员、无需重启)")

    entry = len(key_map)
    tot_found = tot_tried = tot_bad = 0
    total_salts = len(page1_by_salt)
    stop_reason = "已扫描完所有进程"
    for pid in pids:
        if len(key_map) >= total_salts:
            stop_reason = "全部 salt 已覆盖，提前结束"
            break
        h = winproc.open_process(pid)
        if not h:
            # 审计 §3.4:227-230：配合 winproc use_last_error 改造，记真实错误码
            dbg(f"[cipher] PID={pid} 打开失败 "
                f"err={winproc._stats.get('open_last_err', 0)}")
            continue
        # P3-5：每个进程独立计贡献。旧实现用跨进程的 found_any 决定 break，
        # 多开微信时只要第一个进程命中就停，其他实例持有的密钥全部漏扫。
        pid_entry = len(key_map)
        pid_found = False
        try:
            regions = winproc.enum_regions(h)
            total_mb = sum(s for _b, s in regions) // 1048576
            log(f"[cipher] PID={pid}: {len(regions)} 个区域 / {total_mb} MB")

            # 第一遍：定位 needle 字符串出现地址
            needle_addrs = set()
            for base, data in winproc.iter_chunks(
                    h, regions, overlap=len(CONFIG_CIPHER_NAME) - 1):
                pos = data.find(CONFIG_CIPHER_NAME)
                while pos >= 0:
                    needle_addrs.add(base + pos)
                    pos = data.find(CONFIG_CIPHER_NAME, pos + 1)
            if not needle_addrs:
                log(f"[cipher] PID={pid}: 未找到 WCDB 配置对象")
                continue
            log(f"[cipher] PID={pid}: 定位 {len(needle_addrs)} 个 needle")

            # 第二遍：找指向 needle 的 (ptr, len) 节点 → config 对象 → blob
            # 指针链逐层计数（审计 §3.4:264-279：结构体偏移因微信版本失效时
            # 定位失败发生在哪一层）
            blobs = []
            seen = set()
            n_node = n_cfg = n_blob = 0
            pair_patterns = [
                struct.pack("<Q", a) + struct.pack("<Q", len(CONFIG_CIPHER_NAME))
                for a in needle_addrs
            ]
            for base, data in winproc.iter_chunks(h, regions, overlap=0x80):
                if len(key_map) >= len(page1_by_salt):
                    break
                for pat in pair_patterns:
                    pos = data.find(pat)
                    while pos >= 0:
                        qaddr = base + pos
                        node_base = qaddr - 0x10
                        node = winproc.read_mem(h, node_base, 0x50)
                        if node and len(node) >= 0x40:
                            n_node += 1
                            if (_u64_from(node, 0x10) in needle_addrs
                                    and _u64_from(node, 0x18) == len(CONFIG_CIPHER_NAME)):
                                config_ptr = _u64_from(node, 0x28)
                                if 0x10000 <= config_ptr < winproc.MAX_USER_ADDRESS:
                                    n_cfg += 1
                                    # 4.2 适配：对象内 blob 指针偏移可能漂移，
                                    # 按 CONFIG_OBJ_OFFSETS 逐个槽位试（见 _read_blob）
                                    blob = _read_blob(h, config_ptr)
                                    if blob is not None and blob not in seen:
                                        n_blob += 1
                                        seen.add(blob)
                                        blobs.append(blob)
                        pos = data.find(pat, pos + 1)
            dbg(f"[cipher] PID={pid} 指针链: node命中={n_node} config命中={n_cfg} "
                f"blob命中={n_blob} RPM失败={winproc._stats.get('rpm_fail', 0)}")
            if not blobs:
                log(f"[cipher] PID={pid}: 未取得配置 blob")
                continue
            log(f"[cipher] PID={pid}: 取得 {len(blobs)} 个配置 blob，尝试内置掩码…")

            for i, blob in enumerate(blobs):
                cands = list(_blob_key_candidates(blob))
                # 审计 §3.4:287-289：blob 在但解不出候选（内置掩码失效第一信号）。
                # blob 内容绝不落日志。
                dbg(f"[cipher] blob#{i} len={len(blob)} 候选={len(cands)}")
                f, tr, bd = _try_candidates(
                    cands, page1_by_salt, key_map, attrib, "cipher", log)
                tot_found += f
                tot_tried += tr
                tot_bad += bd
                if f:
                    pid_found = True
            dbg(f"[cipher] PID={pid} 候选汇总: 命中={tot_found} "
                f"尝试={tot_tried} 非法hex={tot_bad}")
            dbg(f"[cipher] PID={pid} 贡献 +{len(key_map) - pid_entry}，"
                f"累计 {len(key_map)}/{total_salts}")

            # 掩码恢复兜底（微信升级导致内置掩码失效时）。按本进程是否命中
            # 判断，而不是跨进程的 found_any：前一个进程命中不该让后一个
            # 进程跳过求解。
            if not pid_found and len(key_map) < total_salts:
                log("[cipher] 内置掩码未命中，启用验证引导的掩码求解…")
                dbg(f"[cipher] 掩码求解 {len(blobs)} 个 blob，"
                    f"预算 {_MASK_SOLVE_BUDGET_S}s")

                def check(mask_bytes, _blobs=blobs):
                    for blob in _blobs:
                        decoded = _xor_repeat(blob, mask_bytes)
                        cands = _candidates_from_decoded_generic(decoded, mask_bytes)
                        if cands and _try_candidates(
                                cands, page1_by_salt, key_map, attrib,
                                "cipher/掩码恢复", log)[0]:
                            return True
                    return False

                # issue #49：4.2 上 blobs[0] 往往不是密码配置（实测 42 个 blob），
                # 逐 blob 试；方法按 hexrun → x'' 字面量 → 已知明文 → 打分递进。
                mask, how = _recover_mask_all(blobs, check, dbg)
                if mask is not None:
                    log(f"[cipher] 求解掩码({how}): {mask.hex()}")
                    pid_found = True
                else:
                    # 4.1.x 从未走到这里；4.2 失败必须可见且可反馈（不含密钥）
                    log(f"[cipher] ⚠ 掩码求解失败：{_blob_diag(blobs)}")
                    log("[cipher] 内置掩码与 hexrun/字面量/已知明文/打分 均未命中")
                    log("[cipher] 请把日志级别调为 detailed 后重跑"
                        "（设置→日志模式，或环境变量 SIWX_LOG_LEVEL=detailed），"
                        "把 [cipher] 开头的行反馈给维护者（日志已脱敏，不含密钥）")
        finally:
            winproc.close_handle(h)
        # P3-5：只有"该进程贡献了密钥但仍有 salt 未覆盖"才继续下一个 PID；
        # 已全覆盖时上面的循环头会在下一轮 break，这里显式收尾并说明原因。
        if len(key_map) >= total_salts:
            stop_reason = "全部 salt 已覆盖，提前结束"
            break
        if pid_found:
            dbg(f"[cipher] PID={pid} 命中 {len(key_map) - pid_entry} 个，仍有 "
                f"{total_salts - len(key_map)} 个 salt 未覆盖 → 继续下一个进程")

    found = len(key_map) - entry
    dbg(f"[cipher] 扫描结束原因: {stop_reason}（PID 数={len(pids)}）")
    log(f"[cipher] Config.Cipher 扫描完成: 验证 {found} 个密钥")
    return found

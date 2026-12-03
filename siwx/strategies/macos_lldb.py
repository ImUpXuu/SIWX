"""Strategy: macOS LLDB breakpoint + PBKDF2 derivation (WeChat 4.1.x).

On macOS WeChat 4.1.x (verified on 4.1.13), raw keys are no longer cached in
memory, only a 32-byte passphrase remains. This strategy uses LLDB to set a
breakpoint on sqlite3_key / sqlite3_key_v2 and captures the passphrase **while
WeChat is logging in** — login is when WeChat opens all its databases and the
key material passes through sqlite3_key. It then derives per-database keys
using PBKDF2-SHA512 (256000 iterations). An already-logged-in, long-running
WeChat never hits the breakpoint: keys are captured during login only.

Requires: macOS + lldb CLI + WeChat logging in (re-login within the capture
window; an already-running logged-in session is not enough).
"""
import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path

from siwx.sqlcipher import verify_enc_key

# PBKDF2 params (matches WeChat 4.1.x; verified on 4.1.13)
PBKDF2_ITERATIONS = 256000
PBKDF2_DKLEN = 32
PBKDF2_DIGEST = "sha512"


def _version_tuple(v: str):
    """'4.1.8' → (4, 1, 8)；容忍 '4.1.8.106' 与非数字尾巴。"""
    parts = []
    for seg in (v or "").split("."):
        digits = ""
        for ch in seg:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    return tuple(parts[:3])


def _wechat_bundle_version():
    """读微信 App Bundle 的版本号（P1-4 前置判定）；读不到返回 None 不拦路。"""
    import plistlib
    candidates = [
        Path("/Applications/WeChat.app/Contents/Info.plist"),
        Path.home() / "Applications" / "WeChat.app" / "Contents" / "Info.plist",
    ]
    for p in candidates:
        try:
            with open(p, "rb") as f:
                v = plistlib.load(f).get("CFBundleShortVersionString")
            if v:
                return str(v)
        except (OSError, ValueError):
            continue
    return None


def extract(ctx) -> int:
    """macOS only: LLDB breakpoint to capture passphrase + PBKDF2 derivation."""
    import sys
    if sys.platform != "darwin":
        return 0

    page1_by_salt = ctx["page1_by_salt"]
    key_map = ctx["key_map"]
    attrib = ctx["attrib"]
    log = ctx["log"]
    # 审计 §3.4：逐 salt 细分等 Debug 才需要的信号走 dbg（95 行已有无条件汇总）
    dbg = ctx.get("dbg", log)

    # 版本基线提示（issue #30/#32）：此前这里的门槛是 4.1.80 —— 那是
    # "4.1.8.0" 的笔误被当成了 (4, 1, 80) 参与比较。macOS 微信最高只有
    # 4.1.15，于是 5.0.9~5.0.10 把所有 macOS 用户直接拦在策略门外，
    # 一次 attach 都没发生过（issue #32 的 4.1.8.106 / 4.1.15 都是这样）。
    # 真实基线是 4.1.8：PR #26 作者在 4.1.13 上实测 31/31 salt 验证通过。
    # 低于基线只提示、不拦路——没有任何实测证据证明某个 macOS 版本必然
    # 走不通，硬拦只会重蹈"版本号猜错导致全员 0/N"的覆辙。
    bundle_ver = _wechat_bundle_version()
    if bundle_ver is not None:
        log(f"[macos_lldb] 微信版本: {bundle_ver}")
        if _version_tuple(bundle_ver) < (4, 1, 8):
            log("[macos_lldb] ⚠ 微信版本低于 4.1.8 —— LLDB 断点路径只在"
                " 4.1.8+ 上验证过，继续尝试，但失败概率较高")
    else:
        dbg("[macos_lldb] 未读到微信 App 版本号（非标准安装路径?），跳过版本提示")

    try:
        result = subprocess.run(["lldb", "--version"], capture_output=True, check=True, timeout=10)
        ver = result.stdout.decode("utf-8", errors="replace").strip()[:100]
        log(f"[macos_lldb] lldb 版本: {ver}")
    except FileNotFoundError:
        log("[macos_lldb] 错误: lldb 未安装 (需要 Xcode Command Line Tools)")
        return 0
    except subprocess.TimeoutExpired:
        log("[macos_lldb] 错误: lldb --version 超时")
        return 0
    except subprocess.CalledProcessError as e:
        log(f"[macos_lldb] 错误: lldb 执行失败: {e}")
        return 0

    try:
        result = subprocess.run(["pgrep", "-x", "WeChat"], capture_output=True, text=True)
        pids = [int(p) for p in result.stdout.split() if p.strip().isdigit()]
    except Exception as e:
        log(f"[macos_lldb] 错误: pgrep 失败: {e}")
        pids = []

    if not pids:
        log("[macos_lldb] 错误: 未检测到 WeChat 进程")
        return 0

    log(f"[macos_lldb] WeChat PIDs: {pids}, 需验证 salt: {len(page1_by_salt)}个")

    entry = len(key_map)
    for pid in pids:
        if len(key_map) >= len(page1_by_salt):
            break
        log(f"[macos_lldb] PID={pid}: 开始 LLDB 断点捕获...")
        candidates = _capture_passphrase_via_lldb(pid, log, dbg)
        if not candidates:
            log(f"[macos_lldb] PID={pid}: 未捕获到 passphrase")
            continue
        log(f"[macos_lldb] PID={pid}: 捕获 {len(candidates)} 个 passphrase 候选，逐个验证")

        # 本地补丁：4.2.0 登录页有诱饵 KDF，逐候选试，命中即停
        derived = 0
        for passphrase in candidates:
            for salt_hex, page1 in page1_by_salt.items():
                if salt_hex in key_map:
                    continue
                salt_bytes = bytes.fromhex(salt_hex)
                dk = hashlib.pbkdf2_hmac(
                    PBKDF2_DIGEST,
                    bytes.fromhex(passphrase),
                    salt_bytes,
                    PBKDF2_ITERATIONS,
                    dklen=PBKDF2_DKLEN,
                )
                if verify_enc_key(dk, page1):
                    key_hex = dk.hex()
                    log(f"  [macos_lldb] salt={salt_hex[:16]}... 已验证 (key={key_hex[:8]}...)")
                    key_map[salt_hex] = key_hex
                    attrib[salt_hex] = "macos_lldb"
                    derived += 1
                else:
                    dbg(f"[macos_lldb] salt={salt_hex[:16]}... 派生 HMAC 未命中")
                if len(key_map) >= len(page1_by_salt):
                    break
            if derived:
                break
        log(f"[macos_lldb] PID={pid}: 派生 {derived} 个密钥")

    found = len(key_map) - entry
    if found:
        log(f"[macos_lldb] done: +{found}")
    return found


def _build_lldb_script(pid: int) -> str:
    """渲染 LLDB 内嵌 Python 脚本。

    issue #3 反复出现 "error: module importing failed" 的根因：
    lldb Python 绑定里 SBTarget.AttachToProcessWithID 的签名是
    (SBListener listener, pid, SBError error)，第一参数必须是监听器。
    旧代码误传 SBDebugger，脚本 import 阶段即抛 TypeError，而 lldb 对
    外只显示一句 "module importing failed"，真实异常被吞掉，导致密钥
    捕获永远 0/N（issue #3 在 PR #7 后仍复现）。

    因此本脚本约定（均已对照 lldb Python 绑定实测）：
    1. AttachToProcessWithID 传 debugger.GetListener()；
    2. 寄存器读取用 SBFrame.FindRegister（SBValueList 没有 GetRegisterByName）；
    3. 符号回退用 SBModule.FindSymbols（返回 SBSymbolContextList，
       旧代码误用 FindSymbol 并按其返回列表方式遍历，回退分支从不生效）；
    4. 断点命中后必须从 listener 手动泵事件：脚本在 lldb 驱动的命令
       处理器里同步执行，驱动主循环不会并发泵事件，只轮询 GetState()
       会永远停在 eStateRunning，表现为"断点命中但 0 次捕获"；
    5. 顶层逻辑整体包 try/except，任何意外异常都会把完整 traceback
       打到 stdout 并以 FAIL:ScriptError:... 收尾，保证外层一定能看到
       真实错误，而不再是无从下手的 "module importing failed"。
    """
    script = f"""
import lldb, time, sys, traceback

pid = {pid}

def _reg(frame, names):
    for n in names:
        r = frame.FindRegister(n)
        if r and r.IsValid():
            return r.GetValueAsUnsigned()
    return None

def _main():
    debugger = lldb.SBDebugger.Create()
    # 同步 attach: 异步模式下 AttachToProcessWithID 不等 attach 完成就返回，
    # 随后建断点/Continue 都会在"半挂载"状态下执行而失败，必须先同步
    debugger.SetAsync(False)
    target = debugger.CreateTarget("")
    if not target:
        print("FAIL:CreateTarget")
        return

    error = lldb.SBError()
    # 绑定签名: AttachToProcessWithID(SBListener listener, pid, SBError error)
    # 必须传 debugger.GetListener()；传 debugger 会在 import 期抛 TypeError
    # （旧代码即为此，issue #3 一直 0/N 的直接原因）。
    process = target.AttachToProcessWithID(debugger.GetListener(), pid, error)
    if error.Fail() or not process.IsValid():
        print(f"FAIL:Attach:{{error}}")
        return

    # Attach 后按名字在所有模块上创建断点（兼容符号表/导出表两种形态）
    bp_key = target.BreakpointCreateByName("sqlite3_key")
    bp_v2 = target.BreakpointCreateByName("sqlite3_key_v2")
    # 微信 4.1.x 的 SQLCipher 不导出 sqlite3_key（按名字只会匹配到系统 libsqlite3 的
    # 空壳），因此额外在 CCKeyDerivationPBKDF 上下断点：SQLCipher 用它把 passphrase
    # 派生为数据库密钥 (rounds=256000)，参数里直接就是 passphrase。
    bp_cc = target.BreakpointCreateByName("CCKeyDerivationPBKDF")
    n_loc = (bp_key.GetNumLocations() + bp_v2.GetNumLocations()
             + bp_cc.GetNumLocations())

    # Fallback: 扫描各模块符号表按地址建断点
    # (SBModule.FindSymbols 返回 SBSymbolContextList，取 .symbol 才有 .addr)
    if n_loc == 0:
        for mod in target.module_iter():
            for fn in ["sqlite3_key", "sqlite3_key_v2"]:
                try:
                    sc_list = mod.FindSymbols(fn)
                except Exception as e:
                    # 审计 §3.4:168：符号扫描失败带 SYMERR: 前缀回传，
                    # 外层解析钩子（_capture 的 SYMERR: 分支）可见
                    print(f"SYMERR:{{fn}}:{{type(e).__name__}}: {{e}}")
                    continue
                if not sc_list:
                    continue
                for i in range(sc_list.GetSize()):
                    sym = sc_list.GetContextAtIndex(i).symbol
                    if not sym:
                        continue
                    sa = sym.addr
                    if sa and sa.IsValid():
                        la = sa.GetLoadAddress(target)
                        if la != lldb.LLDB_INVALID_ADDRESS:
                            target.BreakpointCreateByAddress(la)
                            n_loc += 1

    print(f"BP:{{n_loc}}")
    if n_loc == 0:
        try:
            process.Detach()
        except Exception as e:
            # 审计 §3.4:186-188：Detach 失败 = 微信可能卡在断点暂停，用户可感副作用
            print(f"WARN:DetachFail:{{type(e).__name__}}: {{e}}")
        print("FAIL:NoSymbol")
        return

    # attach 与建断点完成后切异步: Continue() 立即返回，随后必须自己从
    # listener 泵事件，进程状态才会更新（见下方 while 循环注释）。
    debugger.SetAsync(True)
    listener = debugger.GetListener()
    process.Continue()

    deadline = time.time() + 150
    found = False
    dead = False
    hits = 0
    cc_other = 0
    ev = lldb.SBEvent()
    while time.time() < deadline and not found and not dead:
        # 关键：脚本是在 lldb 驱动的命令处理器里同步执行的，驱动主循环
        # 不会并发泵事件；若只轮询 GetState()，进程会永远停在 eStateRunning，
        # 表现为"断点命中但 0 次捕获"。因此必须从 attach 时传入的 listener
        # 上取事件并同步进程状态（async 模式下事件即状态变更的唯一来源）。
        while listener.WaitForEvent(1, ev):
            if lldb.SBProcess.EventIsProcessEvent(ev):
                st = lldb.SBProcess.GetStateFromEvent(ev)
                if st in (lldb.eStateExited, lldb.eStateCrashed,
                          lldb.eStateDetached, lldb.eStateUnloaded):
                    dead = True
                    print(f"PROCESS_DEAD:{{st}}")
                    break
        if dead:
            break
        if process.GetState() != lldb.eStateStopped:
            continue
        for thread in process:
            if thread.GetStopReason() != lldb.eStopReasonBreakpoint:
                continue
            hits += 1
            # --- CCKeyDerivationPBKDF(alg, password, passwordLen, salt, saltLen,
            #                          prf, rounds, derivedKey, derivedKeyLen) ---
            # arm64: x1=password x2=passwordLen x6=rounds
            # x86_64: rsi=password rdx=passwordLen, rounds 在栈上 (rsp+8)
            if thread.GetStopReasonDataAtIndex(0) == bp_cc.GetID():
                frame = thread.GetFrameAtIndex(0)
                pw = _reg(frame, ["x1", "rsi"])
                plen = _reg(frame, ["x2", "rdx"])
                rounds = _reg(frame, ["x6"])
                if rounds is None:
                    sp = _reg(frame, ["rsp"])
                    if sp:
                        rounds = process.ReadUnsignedFromMemory(sp + 8, 8, error)
                if rounds is not None:
                    rounds &= 0xFFFFFFFF
                if plen == 32 and pw:
                    # 本地补丁(WeChat 4.2.0)：登录界面有 rounds!=256000 的
                    # 诱饵 KDF，首中即停会抓错。收集全部候选，仅 256000 收尾。
                    data = process.ReadMemory(pw, 32, error)
                    if not error.Fail() and len(data) == 32:
                        print(f"OK:{{data.hex()}}")
                        if rounds == 256000:
                            found = True
                            break
                        print(f"HIT:cc rounds={{rounds}} 候选已记录，继续等 256000")
                else:
                    cc_other += 1
                    if cc_other <= 8:
                        print(f"HIT:cc rounds={{rounds}} plen={{plen}} pw={{bool(pw)}} hits={{hits}}")
                continue
            # 用断点 ID 区分命中了哪个函数，二者参数位不同:
            # sqlite3_key(db, pKey, nKey)         -> pKey=arg2, nKey=arg3
            # sqlite3_key_v2(db, zDb, pKey, nKey) -> pKey=arg3, nKey=arg4
            is_v2 = (thread.GetStopReasonDataAtIndex(0) == bp_v2.GetID())
            frame = thread.GetFrameAtIndex(0)
            # x86_64: rdi/rsi/rdx/rcx = arg1/2/3/4; arm64: x0..x3
            if is_v2:
                pKey_val = _reg(frame, ["rdx", "x2"])
                nKey_val = _reg(frame, ["rcx", "x3"])
            else:
                pKey_val = _reg(frame, ["rsi", "x1"])
                nKey_val = _reg(frame, ["rdx", "x2"])
            if pKey_val is None:
                expr = "(const void*)$arg3" if is_v2 else "(const void*)$arg2"
                v = frame.EvaluateExpression(expr)
                if v and v.IsValid():
                    pKey_val = v.GetValueAsUnsigned()
            if nKey_val is None:
                expr = "(int)$arg4" if is_v2 else "(int)$arg3"
                v = frame.EvaluateExpression(expr)
                if v and v.IsValid():
                    nKey_val = v.GetValueAsUnsigned()
            if nKey_val is not None:
                nKey_val &= 0xFFFFFFFF  # int 参数高位可能残留脏数据 (arm64 w3)
            if pKey_val and nKey_val == 32:
                data = process.ReadMemory(pKey_val, 32, error)
                if not error.Fail() and len(data) == 32:
                    print(f"OK:{{data.hex()}}")
                    # 本地补丁：登录页辅助库也会以 32B key 调用，只记录
            else:
                print(f"HIT:v2={{is_v2}} pk={{pKey_val}} nk={{nKey_val}} hits={{hits}}")
        if found:
            break
        try:
            process.Continue()
        except Exception:
            break

    if not found:
        print(f"FAIL:Timeout hits={{hits}}")

    # Detach（而非 Kill），保留断点现场恢复，让微信继续运行
    try:
        if process.IsValid():
            process.Detach()
    except Exception as e:
        # 审计 §3.4:267-271：Detach 失败静默会让微信卡在断点暂停
        print(f"WARN:DetachFail:{{type(e).__name__}}: {{e}}")

try:
    _main()
except SystemExit:
    raise
except Exception as e:
    traceback.print_exc(file=sys.stdout)
    print(f"FAIL:ScriptError:{{type(e).__name__}}: {{e}}")
"""
    return script


def _lldb_cmd_prefix(log) -> list:
    """选择与微信进程架构一致的 lldb 启动前缀。

    /usr/bin/lldb 是 xcrun 垂片，会继承父进程架构。若 Python/终端跑在 Rosetta
    (x86_64) 下，启动的 debugserver 也是 x86_64，附加 arm64 原生的微信时会报
    "debugserver is x86_64 binary running in translation, attach failed"。
    Apple Silicon 上微信为 arm64 时，强制用 arm64 运行 lldb。
    """
    try:
        r = subprocess.run(["sysctl", "-n", "hw.optional.arm64"],
                           capture_output=True, text=True, timeout=5)
        if r.stdout.strip() != "1":
            return []  # Intel Mac，无需处理
        wx = "/Applications/WeChat.app/Contents/MacOS/WeChat"
        if os.path.exists(wx):
            r = subprocess.run(["lipo", "-archs", wx],
                               capture_output=True, text=True, timeout=5)
            if "arm64" not in r.stdout:
                return []  # 微信是 x86_64 (Rosetta)，用默认 x86_64 lldb
        log("[macos_lldb] Apple Silicon: 强制以 arm64 启动 lldb")
        return ["arch", "-arm64"]
    except Exception:
        return []


def _capture_passphrase_via_lldb(pid: int, log, dbg=None) -> str | None:
    """LLDB breakpoint to capture sqlite3_key passphrase arg, with detailed logging."""
    dbg = dbg or log
    script = _build_lldb_script(pid)
    script_path = None
    candidates = []

    try:
        with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False) as f:
            f.write(script)
            script_path = f.name

        result = subprocess.run(
            _lldb_cmd_prefix(log)
            + ["lldb", "-b", "-O", f"command script import {script_path}"],
            capture_output=True, text=True, timeout=180)

        # Parse and log output（本地补丁：收集全部候选，逐个验证）
        for line in result.stdout.splitlines():
            if line.startswith("OK:"):
                # OK: 行含 passphrase 明文，只进内存列表，绝不落日志
                _c = line[3:].strip()
                if _c and _c not in candidates:
                    candidates.append(_c)
            elif line.startswith("BP:"):
                log(f"[macos_lldb] 断点位置数: {line[3:]}")
            elif line.startswith("FAIL:"):
                log(f"[macos_lldb] LLDB: {line}")
            elif line.startswith("SYM:"):
                log(f"[macos_lldb] symbol: {line[4:]}")
            elif line.startswith("SYMERR:"):
                log(f"[macos_lldb] 符号扫描失败: {line[7:]}")
            elif line.startswith("WARN:"):
                log(f"[macos_lldb] ⚠ {line[5:]}")
            elif line.startswith("HIT:"):
                log(f"[macos_lldb] breakpoint hit: {line[4:]}")
            elif line.startswith("PROCESS_DEAD:"):
                log(f"[macos_lldb] process died: {line[13:]}")
            elif line.startswith("Traceback") or line.startswith("  File"):
                log(f"[macos_lldb] 脚本异常: {line}")
            else:
                # 审计 §3.4:299-317：只补不匹配任何已知前缀的行（OK: 行已在
                # 上面 return，不会走到这里）
                dbg(f"[macos_lldb] 未识别行: {line[:200]}")
        if result.stderr:
            err = result.stderr.strip()[:4000]
            if err:
                log(f"[macos_lldb] stderr: {err}")
    except subprocess.TimeoutExpired:
        log("[macos_lldb] error: LLDB timeout (90s)")
    except Exception as e:
        log(f"[macos_lldb] error: {e}")
    finally:
        # 审计核查 agent-2 B4：os.unlink 原在 subprocess.run 之后，超时异常
        # 直接抛出导致临时脚本残留；try/finally 保证任何路径都清理。
        if script_path:
            try:
                os.unlink(script_path)
            except OSError:
                pass

    return candidates or None

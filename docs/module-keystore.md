# module-keystore.py — 静止加密密钥库（DPAPI / macOS Keychain）

> **文件**: `siwx/keystore.py`（macOS 加密实现见 `siwx/keystore_macos.py`）
> **角色**: 静止状态加密的密钥持久化

---

## 职责

1. **salt 索引**: 以 salt_hex 为 key（数据库的真实身份）
2. **静止加密**:
   - Windows：DPAPI `CryptProtectData` + 项目熵；
   - macOS：Keychain 保管 32B 文件密钥 + AES-256-GCM（`SIWXKEY2`）；
   - Linux：明文 JSON + 0600（无系统级等价物）
3. **原子写入**: 先写 `.tmp` 再 `os.replace`
4. **密钥管理**: 插入、加载、列出唯一密钥

---

## 存储位置

```
paths.data_dir() / "keystore.bin"
```

- Windows: `%LOCALAPPDATA%\stories-in-wx\keystore.bin`
- macOS: `~/Library/Application Support/stories-in-wx/keystore.bin`
- Linux: `~/.local/share/stories-in-wx/keystore.bin`

旧版本路径（`%LOCALAPPDATA%\stories-in-wx\keystore.bin` 或安装目录下）会自动迁移到新位置。

---

## 数据格式

### 磁盘格式（加密后）

- **Windows**：DPAPI 加密的二进制 blob，不可直接读取。
- **macOS**：`SIWXKEY2` 密文——`magic(8B) + mode(1B) + version(1B) + nonce(12B)
  + 密文长度(4B LE) + AES-256-GCM 密文与 tag`，AAD 绑定 magic/mode/version。
  文件密钥（32B）存放在 Keychain（`service=com.siwx.keystore`，
  `WhenUnlockedThisDeviceOnly`），不在磁盘上。旧版明文 JSON 在首次读取时
  自动迁移为密文。
- **Linux**：明文 JSON（0600）。

### 内存格式（解密后）

```json
{
  "abcdef1234567890abcdef1234567890": {
    "key": "abcdef1234567890abcdef1234567890abcdef1234567890abcdef1234567890",
    "strategy": "cipher",
    "updated": 1725600000
  },
  "fedcba9876543210fedcba9876543210": {
    "key": "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210",
    "strategy": "mmkv",
    "updated": 1725600000
  }
}
```

| 字段 | 说明 |
|---|---|
| `key` | 64 位 hex 密钥（小写） |
| `strategy` | 来源策略名称 |
| `updated` | 更新时间戳 |

---

## 关键函数

### `store_path() → Path`

返回密钥库文件路径。

```python
>>> store_path()
WindowsPath('C:/Users/xxx/AppData/Local/stories-in-wx/keystore.bin')
```

---

### `load() → dict`

读取并解密密钥库。

```
流程:
1. 检查新位置文件是否存在
2. 若不存在，检查旧位置（兼容迁移）
3. 读取二进制内容
4. 解密：Windows `CryptUnprotectData()`；macOS 识别 `SIWXKEY2` 后走
   Keychain 取文件密钥 + AES-256-GCM；Linux 为明文 JSON
5. JSON 解析
6. 返回 dict
```

**异常处理**: 任何错误（文件不存在、解密失败、JSON 解析错误）返回空 dict。
**向后兼容**: 旧位置数据自动迁移到新位置。

---

### `save(store: dict) → None`

加密并保存密钥库。

```
流程:
1. 确保父目录存在
2. JSON 序列化
3. CryptProtectData() 加密（带项目熵）
4. 写入 .tmp 临时文件
5. os.replace() 原子替换
```

**原子写入**: 先写 `.tmp` 再 `os.replace`，防止写入过程中断导致密钥库损坏。

---

### `insert(store, salt, key, strategy) → None`

插入或更新一条密钥记录。

```python
insert(store, "abcdef...", "64hex...", "cipher")
# store["abcdef..."] = {"key": "64hex...", "strategy": "cipher", "updated": 1725600000}
```

**注意**: key 自动转小写。

---

### `unique_keys(store) → generator`

遍历密钥库中的唯一密钥（去重）。

```python
for key in unique_keys(store):
    print(key)  # 64位 hex，每个只出现一次
```

**过滤**: 只输出长度为 64 的有效 hex 密钥。

---

## 静止加密实现

### 平台差异

- **Windows**: DPAPI（`CryptProtectData` + 项目熵）加密落盘
- **macOS**: Keychain 保管 32B 文件密钥（`WhenUnlockedThisDeviceOnly`，
  不同步 iCloud、不随迁移走）+ AES-256-GCM 加密整份密钥库（`SIWXKEY2`）。
  实现见 `siwx/keystore_macos.py`（ctypes 直连 Security.framework，零新依赖）。
  - 首次使用会做一次写入/读回/删除自检；Keychain 锁定或无 GUI 会话时
    判定不可用，回退明文 0600 并告警（不会把用户卡在「读不出密钥」）。
  - 旧版明文 JSON 在首次读取时自动迁移为密文；迁移失败保留明文。
  - `SIWX_KEYCHAIN_DISABLE=1` 可强制关闭（排障用）。
- **Linux**: 明文 JSON + 0600（无系统级等价物）

### 项目熵

```python
_ENTROPY = b"stories-in-wx::keystore::v1"
```

额外的熵绑定，确保只有本应用能解密（即使其他程序调用 `CryptUnprotectData` 没有这个熵也无法解密）。

### CryptProtectData

```python
def _protect(data: bytes) -> bytes:
    # 创建输入 blob
    blob_in = _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.c_void_p))
    # 创建熵 blob
    blob_ent = _DATA_BLOB(len(_ENTROPY), ctypes.cast(ent, ctypes.c_void_p))
    # 调用 DPAPI
    _crypt32.CryptProtectData(blob_in, None, blob_ent, None, None, 0, blob_out)
    # 提取结果
    return ctypes.string_at(blob_out.pbData, blob_out.cbData)
```

### CryptUnprotectData

```python
def _unprotect(data: bytes) -> bytes:
    # 类似 _protect，但调用 CryptUnprotectData
    # 使用相同的熵
    ...
```

---

## 设计决策

### 为什么按 salt 索引？

原项目 pc_wechat_exp 按路径存 key + 明文 JSON：
1. 同 salt 的多分片共享密钥，salt 才是密钥的真实身份
2. 路径可能变化（分片轮转），salt 不变

### 为什么用 DPAPI？

- Windows 原生加密，无需管理密钥
- 绑定当前 Windows 用户账户
- 其他用户/系统无法解密

### 为什么原子写入？

防止写入过程中断（崩溃、断电）导致密钥库损坏。
先写 `.tmp` 再 `os.replace` 保证原子性。

---

## 使用示例

```python
from siwx import keystore

# 加载密钥库
store = keystore.load()
print(f"已有 {len(store)} 条密钥")

# 插入新密钥
keystore.insert(store, "salt_hex...", "64hex_key...", "cipher")

# 保存
keystore.save(store)

# 遍历唯一密钥
for key in keystore.unique_keys(store):
    print(key)
```

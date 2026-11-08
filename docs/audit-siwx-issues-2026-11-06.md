# SIWX 问题审计报告（5.3.0 静态复核 · 全量体验与审计前置盘）

> 日期：2026-11-06
> **源码基线**：`main` @ `8891dd2`（= v5.3.0 + PR #44 zstd 线程安全修复，`siwx/__init__.py __version__ = "5.3.0"`）
> 审计方式：**静态源码复核 + 全量测试实跑 + 隐私扫描器全树实跑**。
> 审计范围：**排除「恢复到微信源库」**（`siwx/restore.py`、`api_backup.py` 的 `/restore/*` 路径）——该线由他人负责，本轮不出结论、不出建议。
> 本轮**未持有真实微信解密库**，因此所有条目的"影响面"一律标为**代码事实**，不给真实命中数。
> 沿用 `docs/audit-siwx-issues-2026-10-03.md` v2.1 的纪律：**构造样本复现 ≠ 实测**；条目定级需在真实库上重跑后复核，未复核前不得当作规模结论使用。

---

## 一、结论速览

1. v5.0.7 审计的 D 系列（引用/转发解析）**在代码层面已全部闭环**：D1（`<refermsg[\s>]` 容忍属性）、D2/D3（改 `refermsg.type` 全等开关 + 逐类型兜底文案）、D7（`content=None` 兜底）、D8（`html.unescape`）。见 `api_chat.py:205-207`、`:823-842`。**这些不需要再动**，但需要真实库回归确认口径。
2. 当前**最大的一块不是 bug，是三条没有写进威胁模型的信任边界**：插件系统等于任意代码执行且 UI 零披露、MCP 无 chat 级授权且插件工具直接进 AI 面、`--trust-lan` 在控制台里完全不可见。
3. 「静默缺失」这条主线**只剩最后一公里**：导出管线的完整性计数（`parse.fallback_labels`、`quote_failed`、`images_requested` vs `ok`）**已经算出来并写进了 manifest**，但 `run_export` 的返回值没有透传，结果面板也就显示不出来（`exporter.py:1007-1060` vs `:1095-1110`、`export.js:877-891`）。这是一条改动量以"行"计、收益直接命中项目原罪的修复。
4. **F4（前端缓存戳）没有闭环，而且被一条测试伪装成已闭环**：`test_version_sync.py:75-84` 只断言 `index.html` 的 `/app.js?v=` 与 `/common.js?v=`；`/widgets.js?v=2026100601` 在 7 个 page 模块里各写一遍，`/app.css?v=`、`/vendor/vue...?v=` 完全在断言之外。
5. **CI 没有 Linux runner**，而 `tests/test_linux_hook.py` 的 22 条用例在 Linux 上本地全绿、在现有三平台矩阵（windows×3 + macos×1）上全部 skip——等于对外宣称的实验性 Linux 支持在主链路上从未被机器验证过。
6. 隐私红线扫描器（`scripts/privacy_scan.py`）只有增量模式、没有全树模式；本轮全树实跑命中 **66 处，逐条核对后全部是合成占位符**（`wxid_test_friend`、`C:\Users\alice`），**没有发现真实个人标识泄漏**。但白名单是手维护的枚举表，含 `bob`/`carol` 而不含 `alice`、含 `wxid_test` 而不含 `wxid_test_friend`——**新同事往测试里加一个合成人设，就会吃到一条假的隐私红线**。

---

## 二、A 组：没有写进威胁模型的信任边界（建议优先级最高）

### A1 — 插件 = 任意代码执行，控制台零披露 【P1，安全叙事】

- **证据**：`plugins/loader.py:1-20` docstring 明示"扫描用户级目录 + importlib 装载"，`_load_module()` 直接 `exec_module`；`server.py:174-175` 在 Flask 启动路径上无条件 `_load_plugins()`；`server.py:178-190` 更进一步把插件声明的 `api_blueprints` 挂到宿主应用上（插件可自开 HTTP 路由）。
- **披露现状**：`ui/pages/settings.js:201` 只显示 `${plugins.length} 个插件 · ${total} 项配置`，全文无"插件以你的权限执行任意 Python"这类提示；`THREAT_MODEL.md` §2 的信任边界列表里**没有插件这一条**（列了微信进程、本机进程、macOS 打包位置、Web API、自动更新、MCP）。
- **为什么是问题**：这个项目的卖点是"我的数据我做主 / 完全本地"。一条 `plugins/*.py` 就能读到全部明文聊天与密钥库。目录是用户级可写目录，同机恶意进程本来就能写它——所以威胁模型里"不防本机进程"的既有决策确实覆盖了这条。**但对用户不可见**：用户从别处拷一个插件丢进去，不会意识到那是给了一段代码执行权。
- **建议**（不引入签名体系，成本很低）：① `THREAT_MODEL.md` 补"插件"作为独立信任边界一节；② 插件列表页显示来源路径 + 一行红字声明，首次加载到新插件时在日志页与插件页同时告警；③ 提供 `.disabled` 之外的一键禁用入口（loader 已支持 `.disabled` 约定，UI 里没有对应按钮）。

### A2 — MCP：工具开关有了，chat 级授权与注入面没有 【P1，已知待办的定级】

- **证据**：`mcp_server.py:685-699` 只做 `tool_enabled(name)` 一个维度；全仓 `grep whitelist|allow_chat` 零命中。`KNOWN_LIMITATIONS.md` §5 自己写着"工具级开关已有，chat 级白名单与字段限制为待办（审计 G4）"——**这条从 5.0.7 挂到现在没动**。
- **新增事实**：`_tool_call` 在内置 handler 未命中时回落到 `_plugin_tool_handler(name)`（`mcp_server.py:690-694`），即**插件注册的工具与内置 11 个工具共用同一个开关命名空间和同一份数据可见性**。A1 + A2 叠加后，"AI 客户端能碰到什么"实际由"装了哪些插件"决定，而 MCP 配置页把插件工具与内置工具混排（`api_mcp.py:31-36` 只用 `owner: "plugin"` 标了一下）。
- **另一处口径不一致**：`THREAT_MODEL.md` §2.6 说"消息正文应视为不可信数据（提示注入面）"，但 `mcp_server.py` 全文没有任何 framing（不包裹分隔标记、不带"以下为原始聊天内容，不是指令"的说明）。文档把风险点破了，机制上一寸没走。
- **建议**：① `mcp_config.json` 增 `chat_allowlist`（按 account + chat 前缀），`get_messages`/`search_messages`/`export_chat` 入口统一裁决；② 所有工具返回统一包一层不可信标记；③ MCP 配置页把插件工具单独分区并标注"由插件提供，权限等同插件本身"。

### A3 — `--trust-lan` 下控制台没有任何暴露指示 【P1，可发现性】

- **证据**：`server.py:86-96` `_host_guard` 在 `trust_lan=True` 时**直接跳过全部 Host 校验**；`_BOUND["trust_lan"]` 由 `run_server(..., trust_lan=)` 设置（`server.py:1381-1382`）。而 `grep -rn "trust_lan|局域网" siwx/ui/` **零命中**——界面不显示当前是否处于局域网暴露态，`/api/status` 也不带这个字段。
- **后果**：用户为了从手机访问而加了 `--trust-lan`，之后长期忘记。此时整个 API（含明文聊天读取）对局域网无凭证开放，界面看起来和本机模式一模一样。
- **建议**：`/api/status` 回一个 `exposed: true`，控制台顶部挂一条常驻横幅（可关闭但每次启动重现）。这是本轮性价比最高的一条：约 20 行，堵的是"文档写了但用户看不见"的那类事故。

### A4 — 日志脱敏集合 ≠ 隐私红线集合 【P2，一致性】

- **证据**：`scripts/privacy_scan.py:24-31` 把 **手机号**、**邮箱** 列为红线；`siwx/logger.py:265-334` 的 `desensitize_msg()` 覆盖 8 类（64/32 位 hex 密钥、`wxid_`、`gh_`、`@chatroom`、`local_id`/`serverId` 键值、含空格路径、通用路径、`account|chat|ownerId|username|talker` 键值），**不含手机号与邮箱**。
- **触发路径存在**：MCP 调用日志会把 args 落盘（`mcp_server.py:696-698`，已过 `desensitize_msg`）。用户搜"13800138000"这种关键词时，`keyword` 值原样进 `mcp.log`；日志页支持"脱敏导出"，导出的就是这份。同类还有 `/api/logs/client` 上报的前端日志。
- **建议**：把"什么算敏感"收成一份定义（正则 + 名称），`privacy_scan.py` 与 `logger.py` 同源引用——这正是 `test_version_sync.py` 里"单一断言源"的既有做法。

---

## 三、B 组：「静默缺失」的残留两处

### B1 — 完整性计数已算好，只差没透传给结果面板 【P1，本轮首推】

- **证据链**：
  - 计算侧齐备：`exporter.py:731/764/769-778` 统计 `quote_parsed/quote_failed/link_parsed/merged_forward_items/fallback_labels/media_attached`；`:1007-1060` 写进 per-session manifest，含 `images_requested` vs `images_ok`、`videos_skipped`、`files_skipped`、`record_subitem_voices`。
  - 透传侧缺：`exporter.py:1095-1110` 的 `run_export` 返回 dict 只有 `message_count/image_count/voice_count/truncated`，**`parse` 段与 requested/skipped 全都没带出去**。
  - 显示侧自然也没有：`ui/pages/export.js:877-891` 的会话行是 `✓ 会话 — N 条消息 · 图片 X · 语音 Y · size · dur`，X/Y 是**成功数**，不是"要 500 出 320"。`:988` 只把 `truncated` 上抛（P3-8 做对了，说明模式是通的）。
- **为什么值得优先做**：项目自己的立论是"避免静默缺失"（`KNOWN_LIMITATIONS.md` 开篇原话）。现在解析兜底率（多少条消息落在 `[链接]`/`[引用]` 这类占位上）只存在于 `manifest.json` 里，普通用户不会去开——于是 D5 当年"2252 条全部显示成 `[链接]` 而无人知晓"这一类问题，在当前版本**仍然只能靠用户自己去数文件**。
- **建议**：`run_export` 返回体加 `parse` 与 `media_requested` 两项（数据现成），`sessionResultLine` 在"图片"后追加 `（请求 N，缺 M）`，并在结果面板顶部加一行汇总：`本次兜底文案 X 条 / 引用解析失败 Y 条`。全链路都在同一个函数对上，改动以十行计。

### B2 — 密钥部分命中时不做任何点破 【P1，首次失败体验】

- **证据**：`extract.py:244-259` 的失败提示条件严格是 `verified == 0 and total_salts > 0`——**只有全灭才解释**。`server.py:446-458`（`auto`）与 `:471-481`（`sync`）的判定都是 `if rep["verified"] > 0:` 就直接进入解密。UI 侧 `settings.js:374-377` 显示 `badge-part`「密钥 3/12」，但只是徽章，不阻断也不解释。
- **后果**：3/12 命中 → 9 个 salt 的库解不开 → 聊天页少了几个会话，用户看到的是"数据本来就这样"。这正是最难在 issue 里被复现和描述的一类缺失。
- **建议**：`verified < total_salts` 时，在任务结束处输出一条结构化提示（哪几个 salt、涉及哪些库文件、建议动作），并在聊天页顶部对"有库未解密"的账号挂一条可点开的说明。`extract.py` 的 report 里其实已经带了 `salts[]`（含 `verified/strategy/dbs`，`:223-231`），数据结构现成，缺的是"部分失败也要说话"这条策略。

---

## 四、C 组：v5.0.7 的 F 系列在 5.3.0 的实况（重跑定级）

| 编号 | 5.0.7 结论 | 5.3.0 实况（代码事实） | 证据 |
|---|---|---|---|
| **F1** 双渲染器 | P1 | **仍在**。解析层已收敛（`export_stream.parse_quote_or_link` 单一数据源），渲染层两套各写一遍 | `ui/pages/chat.js:799 renderMessageList` vs `html_template.py:168-262 stream_html_*`；`:9` 注释自陈"数据契约"共享但渲染不共享 |
| **F2** 导出 HTML 体量 | P1 | **仍在**。全量消息内嵌单个 `<script>`，`rawContent` 每条截 8000 字符；按月分片未做 | `html_template.py:181/261`、`:98` |
| **F3** 单文件裂图 | P2 | **仍在**，靠"请用 ZIP"文档兜 | 与 `KNOWN_LIMITATIONS.md` §4 一致 |
| **F4** 缓存戳手工 | P2 | **未闭环且被测试伪装**（见下） | `test_version_sync.py:75-84` |
| **F5** 导出 HTML 无触屏 | P2 | **仍在**：`grep -c touch html_template.py` = 0，而 `chat.js` 有 7 处 | 与 v2.1 断言一致 |

**F4 值得单独说**（本轮新增判断）：`ui/app.js:15` 有 `UI_VERSION = '2026102404'`，页面模块的动态 import 走 `?v=${UI_VERSION}`（`app.js:38/444`）——这半边是对的。但 7 个 page 模块各自硬编码 `import ... from '/widgets.js?v=2026100601'`（`pages/backup.js:6`、`chat.js:4`、`export.js:7`、`logs.js:2`、`settings.js:2`、`sns.js:12`、`stats.js:2`），戳比 UI_VERSION 旧 24 天；`index.html:10` 的 `/app.css?v=` 和 `:51` 的 vendor 戳也不在断言内。改 `widgets.js` 忘记同步这 7 处 → 浏览器继续跑旧代码，表现为"改了没生效"。**一条看起来在管这件事的测试，恰好管不到最容易漏的那几处**，这比没有测试更危险。
建议：page 模块的 `widgets.js` import 也走同一个常量（或干脆由 server 注入 `?v=`），并把 `test_version_sync.py` 的断言改成"扫 `siwx/ui/**` 下所有 `?v=` 字面量必须等于 UI_VERSION 白名单值"。

---

## 五、D 组：资源上限不一致（性能与可用性）

### D1 — 聊天图片有 128MB 预算 LRU，朋友圈媒体缓存没有预算 【P1】

- **证据**：`media.py:61 _IMG_CACHE_MAX_BYTES = 128 * 1024 * 1024` + `:65 _IMG_CACHE_LOCK`（v5.3.0 的发版说明也把这条列为改进项）。而朋友圈侧 `api_sns.py:479 cache = acc_dir / "sns_media"`、`:321 .../sns_media/emoji`、`server.py:351 cache_dir=acc_dir / "sns_media"`——全仓 `grep` 只这三处引用，**没有任何淘汰、字节预算或上限**，只有设置页整块清缓存。
- **后果**：长期浏览朋友圈（尤其视频、实况照片）会在账号输出目录里单调增长；而聊天图片那条线已经证明"有预算"是可实现、且是他们想要的口径。同一项目里两套媒体缓存只有一个有刹车，属于会被用户撞出来的差异。
- **建议**：`sns_media` 复用同一套预算/淘汰策略（或至少给一个可配置上限 + 设置页显示占用），并在 `settings → 缓存状态` 里分别显示两个缓存的占用。

### D2 — CDN 下载整包读进内存，无字节上限 【P1】

- **证据**：`sns_cdn.py:231-244 fetch()` → `raw = resp.read()`，无 `Content-Length` 检查、无流式写盘上限；缓存读侧 `read_cached()`（`:363-385`）同样是 `p.read_bytes()` 全量入内存。只有 `fetch_media` 命中缓存后才在 `api_sns.py:480-496` 走 `send_file(conditional=True)`——**首次那条路径仍然是整段视频进内存**。
- **后果**：他们发版说明里刚写"实况照片有概率卡"是因为旧实现全量缓冲；缓存命中改好了，**首次下载未命中时的内存峰值没变**。几百 MB 的视频 → 数百 MB 常驻，且是在 Flask 请求线程里。
- **建议**：`fetch` 加 `MAX_MEDIA_BYTES`（超限直接失败并给 `reason: too-large`），并按块写入 `.part` 后再解密；解密已经是 ISAAC64 流密码（`sns_isaac64.py` 有 `keystream(n)`），天然支持分块，改造成本低。

### D3 — CDN host 白名单实现正确，但重定向后不复校 【P2】

- **证据**：`sns_cdn.py:120-130 is_wechat_cdn()` 用 `host == s or host.endswith("." + s)`，**没有** `evil-qpic.cn` 这类后缀拼接绕过，且剥了 userinfo 与端口——这里写得对。但 `fetch()` 走 `urllib.request.urlopen`，默认跟随重定向，**落地 host 不再校验**（`:240`）。
- **建议**：用自定义 opener 禁重定向、拿到 3xx 后对 `Location` 再跑一次 `is_wechat_cdn`，否则 `reason: offsite-redirect` 失败。属于把已经存在的正确不变量守到底，几行。

---

## 六、E 组：体验一致性

### E1 — macOS「60 秒窗口」只在首启向导里说过一次 【P1】

- **更正我上一轮的判断**：这条**不是**完全缺失。`ui/onboarding.js:284` 有明确的 mac 提示（"点击「提取并解密」后 60 秒内重新登录微信，已登录跑着的微信不会再触发"），措辞是对的。
- **真正的问题**：它是首启向导第 3 步的一段静态文字。用户最常走的第二条路——**设置 → 数据源 → 「重新提取」**（`settings.js:337`，`微信升级/换账号后必走`）——没有任何 mac 提示；失败后只有一句 `toast('提取失败：' + job.error)`（`settings.js:368-369`），`job.error` 是自由文本。错过窗口的人是在第二次、第三次重试时才看到 `extract.py:249-256` 的那几行日志，而那几行**只在全 0 命中时打印**（见 B2）。
- **建议**：把 mac 时序提示做成可复用的提示组件，在"任何触发 `mode=keys/auto` 的入口"都显示；提取启动后在任务卡上挂倒计时条（前端已有 5 秒轮询 `/api/status` 的通道，不新增轮询）；错过窗口时后端返回 `reason: window-missed`，前端直接说"窗口过了，重来一次即可"，而不是留用户猜。

### E2 — 平台判定用浏览器而不是服务端 【P2】

- **证据**：`onboarding.js:281 const isMac = navigator.platform === 'MacIntel' || navigator.platform.includes('Mac')`。
- **后果**：在服务端是 Windows、用平板/手机浏览器打开控制台时会给出错误平台的提示（反过来 mac 用户看不到提示）。项目里已经有权威口径：`/api/settings/env`（`api_settings.py:110`）与 `env_info.py`。
- **建议**：提示分支一律读服务端 `system`，浏览器 UA 只做兜底。

### E3 — API 错误是自由文本，机器不可读 【P2】

- **证据**：`grep 'jsonify({"error":'` 在 `siwx/*.py` 共 **103 处**，而带 `reason`/`code` 的只有 **7 处**（且集中在 sns）。对比之下 `sns_cdn.py:459-465` 的设计是正解——"失败原因用机器可读枚举（`not-cdn`/`empty-url`/`http-404`/`undecodable`），中文文案给人看"。
- **后果**：前端只能整段插值展示错误，无法给"下一步动作"；issue 里的 `[Bug]` 描述也就只能靠用户转述。
- **建议**：不必一次性改 103 处。把 sns 已有的 `reason` 口径写成一份枚举表放进 `docs/`，新端点必须带 `reason`，旧端点在改动时顺手补——和 `validate.py`（历史上"每个蓝图各写一遍"收成一份）是同一条路子。

---

## 七、F 组：工程与门禁

### F1 — CI 没有 Linux runner 【P1，本轮唯一"实测过"的结论】

- **证据**：`.github/workflows/release.yml:22-31` 矩阵只有 `windows-latest × 3.10/3.11/3.12` 与 `macos-latest × 3.12`，**无 ubuntu**。
- **实测**：本轮在 Linux 上跑 `python -m pytest -q -rs` → **856 passed / 12 skipped（13.5s）**；其中 `tests/test_linux_hook.py` 单独跑 **22 passed / 2 skipped**。也就是说：Linux 密钥提取策略（进程内 INT3 钩子、shim 构建、ELF 定位）的 22 条回归用例，在**当前 CI 的三个平台上全部是 skip 状态**——主链路从未执行过它们，而 README 已把 Linux 作为平台支持之一对外宣传（"实验性，4.1.13.23 实测"）。
- **建议**：加一个 `ubuntu-latest × 3.12` 的 test job（只跑测试，不打包）。顺带：`macos_lldb` 相关用例在无 lldb Python 绑定时也 skip（`test_macos_lldb.py:369`），macOS 那条线同理是"有测试名、无测试执行"。

### F2 — 隐私红线扫描器缺全树模式，白名单与合成人设词表已经漂移 【P1，门禁有效性】

- **实测**：本轮把 `git ls-files` 的全部行喂给 `scripts/privacy_scan.py --stdin`（模拟全树扫描）→ **66 处命中**，逐条回落到文件后核对：`tests/test_regressions.py` 28 处、`tests/test_fix_b5_media_keys.py` 7 处，其余是注释里的示例目录名（`siwx/media.py` 的 `wxid_demo_d29b`、`logger.py` 的 `C:\Users\John Doe`）。**全部是合成占位符，没有发现真实 wxid / 手机号 / 明文密钥泄漏**——这条结论本身值得记下来。
- **但暴露两个结构问题**：
  1. 工具只有 `--range/--rev/--staged/--stdin`，**没有 `--all`**，所以历史存量永远扫不到；而 v5.3.0 的发版说明已经把"CI 接线隐私红线扫描"写成改进项，容易被理解成"仓库已经被扫过"。
  2. 白名单是手维护的枚举集合（`privacy_scan.py:40-66`）：`ALLOW_PATH_USER` 有 `bob`/`carol` **没有 `alice`**（而 `test_regressions.py` 里正是 `C:\Users\alice`）；有 `wxid_test` **没有 `wxid_test_friend`/`wxid_test_a`/`wxid_kw_window`**。也就是说**今天任何人在测试里新增一个合成人设，就会吃到一条假的隐私红线红灯**；而上面 66 处存量命中也说明它没法直接开全树门禁。
- **建议**：① 加 `--all`（供发版前手动跑一次）；② 白名单从"逐个枚举"改成"形状匹配"（`wxid_(test|demo|example|friend|peer|other|kw|missing|target)_\w+`）+ 直接 `import tests.fixtures` 取词表做单一事实源；③ CI 仍保持增量门禁（存量清了之后再开全树）。

### F3 — 112 处 `except ...: pass` 与 206 处宽捕获，缺 lint 约束 【P2，指标性】

- **实测口径**：AST 统计全 `siwx/`：handler 总数 **526**，其中**处理后直接 `pass`（完全静默）112 处**，宽捕获（`except Exception`/bare）206 处。集中区：`media.py` 19 静默 / 32 宽、`sns_cdn.py` 8 / 11、`backup.py` 6、`voice.py` 5、`stats.py` 5。
- **注意**：v5.0.8 的发版说明写的是"30+ 处静默异常不再吞错"，方向对，但按今天的量级看，**新增代码又长回来了一截**（媒体/CDN/备份这三条线在 5.0.8 之后才成型）。
- **建议**：不必禁止——很多 `pass` 是对的（读缓存失败当 miss）。给一条机械可判的规矩即可：`except ... : pass` 必须同行注释原因，或改 `log.detailed(...)`；把这条做成 `scripts/` 里的小检查挂进 PR（他们已经有 privacy_scan / 版本一致性两个先例，风格一致）。

### F4 — 仓库存续与可复现性没有安排 【P2，项目风险，非代码】

- **证据**：`#14 请clone本仓库到本地，我们的工具目前随时可能面临封禁`（10-01 开，至今 open，且出现在仓库 Issues 首位而不是文档里）；`#36`/`#45` 是"⚠️ 上游历史被重写，已自动跳过同步"的自动 issue，跨 10 月与 11 月各一条，说明 fork↔upstream 同步链**每月都在真实踩**。
- **建议**：① 把"仓库随时可能没"从 issue 抬到 README 顶部：镜像地址 / 可验证的 release 哈希清单（现在 SHA-256 与产物同源，`THREAT_MODEL.md` §4.2 已自认这是残余风险，镜像 + 独立渠道公布哈希是当下最现实的补偿）；② 上游同步失败时产出可操作的差异报告（哪些提交分叉、建议 rebase 还是 merge），而不是留一条自动 issue 让人自己看。

---

## 八、本轮**验证为良好**的项（避免重复审、也避免误报）

这些是我实际查过、结论是"没问题"的，写下来是为了下次别再占审计预算：

1. **HTTP 入口的路径裁决已经收成一份**：`validate.py`（含 P3-20 对 `"."`/`".."` 穿越到输出根再 `rmtree` 的修复）被 `api_chat/api_sns/api_settings/server/mcp_server/stats/restore/auto_update` 共同引用，21 处调用点口径一致；`/api/export/download`、`/api/sns/export/download`、`/api/export/open` 全部限定 `exports_root()` 内（`api_export.py:63-76`、`api_sns.py:438-453`）；`/plugin-pages/<plugin>/<path:filename>` 先 `resolve()+relative_to`（`server.py:754-768`）；`/api/media/backup/open` 干脆**不接受 path 参数**（`server.py:1299-1305`）——这是最稳的写法。
2. **`/api/run` 的两个目录入参有裁决**：`db_dir` 走 `discover.validate_db_path`、`out_dir` 必须落在输出根内（`server.py:853-865`），注释把"为什么不校验就是任意目录读写原语"讲清楚了。
3. **Host + Origin/Sec-Fetch 守卫在 app 级 `before_request` 上**，蓝图路由同样受覆盖；`Origin: null` 与 `same-site` 一律拒；`is_wechat_cdn` 的后缀匹配实现正确。
4. **TLS 校验已恢复**：`sns_cdn.py:231-238` 注释自陈"曾默认关闭证书校验"，现已改回 `ssl.create_default_context()`——这是 v5.0.x 那批 S 系列之外的一个真高危项，已闭环。
5. **sqlite 连接无泄漏**：AST 扫 16 个热点模块的全部函数，只有 `restore.py:75 _conn` 是"返回连接由调用方关闭"的形态（属排除范围）。其余 30+ 处 `sqlite3.connect` 都有 `close()`/`with closing` 配对。
6. **日志脱敏的覆盖面扎实**：`logger.py:310-334` 对密钥/wxid/gh/chatroom/id 键值/含空格路径逐项处理且保证幂等（重复脱敏安全），MCP 的 args 与异常都过它（`mcp_server.py:696-698/720-722`）；access log 刻意不带 query string 以免关键词入日志（`server.py:47-50`）。缺的只是 A4 那条手机号/邮箱。
7. **并发纪律在改善**：19 处显式锁，`_ZCTX_LOCK`（`api_chat.py:186-192`）说明刚踩过并正在补，而 `api_chat`/`media`/`stats`/`server`/`keystore` 的模块级缓存基本都有锁保护——建议把这轮之后的一次专项盘（"哪些共享态还没锁"）排进去，但本轮没发现新的明显竞态。
8. **导出结果面板的失败可见性已经做了不少**：失败会话独立分区置顶、取消与失败区分、截断按格式列出并给出改用 JSON 的指引（`export.js:976-990`）。B1 是这条线上没走完的最后一段，不是从零开始。
9. **测试与文档的一致性门禁存在且有效**：`test_version_sync.py` 把 `__version__` ↔ README 徽章 ↔ `docs/README.md` 头钉死，实测本地全绿。
10. **v5.0.7 审计 D1/D2/D3/D7/D8 已按建议修法落地**，代码里直接引用了审计条目号，可追溯性是这个项目很强的地方。

---

## 九、本轮**给不出结论**的（需要真实库，别按本文定级）

1. **packed_info 复合 localType 的真实出现频率**（v2.1 待验证清单 ①）——决定它是否值得升 P0；本轮只确认 `KNOWN_LIMITATIONS.md` §2 仍写"其他子类型按 49 处理"。
2. **时区漂移对导出的影响面**（待验证清单 ②）——`extract`/导出仍用本机时区。
3. **媒体组合键改造后的真实互挂残留是否归零**——19210 键 / 350 会话 是 5.0.7 口径的快照数字，5.0.7+ 的组合键改造后没有新数据。
4. **sns 首次拉大视频的实际内存峰值**（D2 的影响量级）——本轮无真实媒体，只能确认代码没有上限。
5. **恢复到微信源库的整条线**——按分工排除，未审。

---

## 十、建议的最小动作集（按性价比排序）

| # | 动作 | 成本 | 条目 |
|---|---|---|---|
| 1 | `/api/status` 回 `exposed`，控制台顶部常驻局域网暴露横幅 | 约 20 行 | A3 |
| 2 | `run_export` 返回体透传 `parse` + `media_requested/skipped`，会话行显示"请求 N 缺 M" | 十行级，数据现成 | B1 |
| 3 | 密钥 `verified < total` 时也说话（结构化 + 聊天页顶部提示） | 小 | B2 |
| 4 | CI 加 `ubuntu-latest` 测试 job（不打包） | 改 workflow | F1 |
| 5 | `privacy_scan` 加 `--all` + 白名单改形状匹配并从 `tests/fixtures.py` 取词表 | 小，且立刻消除假红灯 | F2 |
| 6 | `?v=` 断言扩到 `siwx/ui/**` 全部字面量；page 模块的 widgets import 走常量 | 小 | C/F4 |
| 7 | `sns_media` 缓存接预算/淘汰；`fetch` 加字节上限 + 重定向复校 | 中 | D1/D2/D3 |
| 8 | 插件信任边界写进 THREAT_MODEL + 控制台披露 + 禁用按钮 | 中（文档为主） | A1 |
| 9 | MCP `chat_allowlist` + 不可信内容 framing + 插件工具分区 | 中 | A2 |
| 10 | 敏感项定义（正则集合）在 `logger` 与 `privacy_scan` 间收成一份 | 中 | A4 |
| 11 | 错误 `reason` 枚举表进 `docs/`，新端点必须带 | 中，渐进 | E3 |
| 12 | `except: pass` 必须带注释或改 `log.detailed`，做成 `scripts/` 检查进 PR | 小 | F3 |
| 13 | macOS 60 秒提示复用到「重新提取」入口 + 倒计时 + `window-missed` | 中 | E1 |
| 14 | 双渲染器收敛（F1）——放在体验优化批次**最前面**做，否则每条体验改动都要写两遍 | 大 | C/F1 |

第 1–7 项我判断可以并到下一个 minor 版本里；第 14 项建议单独立一个分支窗口，别和功能改动混在一起。

---

## 附：本文的局限

- 全部条目为**静态源码复核**，未在任何真实微信数据库上执行解析/导出，因此**没有一条给出真实命中数**。按项目自己的标准，本文所有定级都只是"待校准的建议级别"。
- 复核环境为 Linux/Python 3.12，Windows 专属路径（`config_cipher`、`winproc`、DPAPI）与 macOS LLDB 路径的测试在本环境为 skip，未覆盖。
- 「恢复到微信源库」按分工排除；`.siwxpack` 的容器格式与密码学参数也未纳入本轮。

---

## 核实附录（2026-11-08，独立复核）

本文入库前由第三方对本仓库 `main` @ `c83ba6e`（= 本文基线 `8891dd2` + `c83ba6e` 视频导出）做了逐条静态核实。**结论：全部条目的核心断言属实**，以下为需要更正或补充的细节：

| 条目 | 原文断言 | 核实结果 |
|---|---|---|
| B1(b) | `run_export` 返回 dict 只有 `message_count/image_count/voice_count/truncated` | **已过时**：基线 `c83ba6e` 起返回体已含 `video_count/file_count/media_count/avatar_count/written_total` 等。核心结论仍成立：`parse` 段与全部 `*_requested/*_skipped` 计数未透传，且 pack=zip 时 `export_dir` 被 rmtree，manifest.json 随之消失——返回值是唯一幸存通道。 |
| B1(d) 补充 | —（原文未发现） | **新问题**：`export.js` 读 `r.truncated`，但 `run_export_multi` 的返回 dict 与 per-session results 均不含 `truncated` 键——Web 批量导出路径下截断提示是死信号。 |
| C/F4(a) | "页面模块的动态 import 走 `?v=${UI_VERSION}`（app.js:38/444）" | **不准确**：页面模块 import（`app.js:274`）走 `?v=${Date.now()}`；走 `UI_VERSION` 的是页面 CSS（:38）、onboarding.js（:444）、disclaimer.html（:615）。其余（7 处 widgets 戳漂移、vendor 戳漂移、断言范围过窄）属实。 |
| E2(b) | "/api/settings/env 是权威口径" | **需补充**：端点存在，但 `env_info.collect()` 返回中文标签键（`操作系统` 等），**无机器可读的 `system` 字段**，前端不能直接消费。另发现 `settings.js:24` 用 `/^Win/i.test(navigator.platform)` 判平台，与 onboarding 的 Mac 判定口径不一致。 |
| F1(b) | "test_linux_hook.py 的 22 条用例" | **量级正确、数字略偏**：实际测试方法 24–25 个，其中 4 处 `@unittest.skipUnless(platform.system() == "Linux", ...)`（:86/:234/:247/:331），其余用例用 mock 模拟平台、跨平台照跑。 |
| A2(a) | "全仓 `grep whitelist|allow_chat` 零命中" | **字面不精确**：命中 6 处但全在非 MCP 语境（URL host 白名单测试名、privacy_scan 的 `ALLOW_CHATROOM`）。siwx 运行时代码确无 chat 级白名单，实质断言成立。 |
| A1(b) | "Flask 启动路径无条件 `_load_plugins()`" | **基本成立**：唯一例外是环境变量 `SIWX_NO_PLUGINS`（`loader.py:32-40`），无配置文件级开关。 |
| F3(a) | "526 handler / 112 静默 pass / 206 宽捕获" | **量级吻合**（grep 近似口径：538 / 111 / 217）。静默 pass 前几名：`media.py` 18、`restore.py` 11、`sns_cdn.py` 8、`backup.py` 6。 |
| E3(a) | "带 reason/code 的只有 7 处" | **口径需澄清**：jsonify 层 6 处（api_sns×3、api_chat×2、server×1），若计入 mcp_server 的 `_reply(error={"code":...})` 则为 8。量级属实。 |
| F2(c) | "全树实跑命中 66 处" | 原作者实测口径，独立复核未重跑（改为静态核对），确认树内确有白名单外合成占位符（`wxid_test_friend`×4、`wxid_test_a`×3、`wxid_kw_window`、`C:\Users\alice`、`user_a`），假红灯风险成立。 |

其余条目（A3、A4、B2、D1、D2、D3、E1、F2(a)(b)、F4 缓存戳、F1(a)(c)(d)）逐条核对**与代码事实一致**，无更正。

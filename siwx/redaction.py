"""敏感项模式注册表 —— logger 脱敏与 privacy_scan 检测的单一数据源（审计 A4）。

此前「日志脱敏集合」（siwx/logger.py）与「隐私红线集合」
（scripts/privacy_scan.py）各自维护正则，两边覆盖面不一致：
日志里手机号/邮箱明文落盘（mcp.log 的 args 记录就此漏过），红线扫描
却又各查一遍。本模块把敏感项的**模式定义**收成一份：

- siwx.logger.desensitize_msg()：改写（掩码）——日志落盘/展示前遮掉；
- scripts/privacy_scan.py：检测（命中即报）——扫描到真实标识即失败。

两条消费线行为各自实现，本模块只收敛正则与替换语义。仅依赖 re，
不 import 任何其他 siwx 模块（import 无副作用，脚本可安全加载）。
"""
import re
from dataclasses import dataclass
from typing import Callable, Pattern

# ── 独立导出的编译正则（privacy_scan 等检测侧直接取用）────────────
# 手机号：大陆 11 位，1[3-9] 开头；前后不得为数字（避免从更长数字串
# ——如时间戳 20261108139…——里截出半截假命中）。
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
# 个人邮箱：常见公共邮箱服务商。自建域名邮箱不在覆盖面（红线文档口径
# 与此一致）；掩码侧同样只处理这批服务商，见 _mask_email。
EMAIL_RE = re.compile(
    r"\b[\w.+-]+@(?:qq|gmail|163|126|outlook|foxmail|icloud|hotmail)\.com\b",
    re.IGNORECASE)


@dataclass(frozen=True)
class SensitivePattern:
    """一条敏感项规则：名字 + 编译正则 + 动作语义（match → 替换文本）。

    name 供检测侧报告与日志定位；replace 是改写侧的替换函数，
    检测侧忽略它、只使用 regex。
    """
    name: str
    regex: Pattern
    replace: Callable          # (re.Match) -> str


def _last_segment(path: str) -> str:
    """路径 → 末段（同时兼容 \\ 与 / 分隔；尾随标点/空白不并进末段）。"""
    return re.split(r"[\\/]", path.rstrip())[-1]


def _mask_phone(m) -> str:
    """手机号 → 前 3 后 4（138****5678）。

    保留运营商段与尾 4 是排障可辨识的最小信息；打码后不再连续 11 位
    数字，天然幂等（重复脱敏不变）。
    """
    v = m.group()
    return f"{v[:3]}****{v[-4:]}"


def _mask_email(m) -> str:
    """邮箱 → 本地部分留首字符 + 域名保留（a***@qq.com）。

    选「保留域名」：能看出服务商便于排障（日志里区分 qq/gmail 场景），
    可关联到真人的主要是本地部分，遮掉即可。打码后本地部分含 `*`
    不再匹配 EMAIL_RE，天然幂等。
    """
    local, domain = m.group().split("@", 1)
    return f"{local[:1]}***@{domain}"


def _mask_kv(m):
    """键值对账号标识 → 保留前 4 字符 + ***（含 *** 的跳过，保证幂等）。"""
    v = m.group(2)
    if "***" in v or len(v) <= 4:
        return m.group()
    return f"{m.group(1)}={v[:4]}***"


# 注册表：顺序即执行顺序，**不可随意调换**（注释标明先后依赖）。
PATTERNS = [
    # 匹配 64 位 hex 密钥
    SensitivePattern("64位hex密钥", re.compile(r"[0-9a-fA-F]{64}"),
                     lambda m: "****"),
    # 匹配 32 位 hex（md5 / 半截 token）。必须在 64 位规则之后应用：64 位先被
    # 替换成 "****"，否则 32 位规则会把一个 64 位密钥拆成两段残留
    # （"****" + 剩余 32 位仍可反查）。
    SensitivePattern("32位hex", re.compile(r"[0-9a-fA-F]{32}"),
                     lambda m: "****"),
    # 匹配 wxid_xxx
    SensitivePattern("wxid", re.compile(r"wxid_[a-zA-Z0-9_\-]+"),
                     lambda m: m.group()[:5] + "***"),
    # 匹配 gh_xxx (公众号)
    SensitivePattern("gh_公众号", re.compile(r"gh_[a-zA-Z0-9_\-]+"),
                     lambda m: m.group()[:3] + "***"),
    # 匹配 @chatroom
    SensitivePattern("群id", re.compile(r"\d+@chatroom"),
                     lambda m: "***@chatroom"),
    # 纯数字消息 ID：只按 `键=值` / `键: 值` 形式匹配。不做无差别数字脱敏——
    # 日志里的耗时/时间戳/计数必须保留，否则排障文本直接失真。
    SensitivePattern("消息id键值", re.compile(
        r"\b((?:server|local)_?id)\s*([=:])\s*(\d+)", re.IGNORECASE),
        lambda m: f"{m.group(1)}{m.group(2)}***"),
    # 手机号（审计 A4 新增）：置于路径规则之前——独立数字串先遮，
    # 不影响后续路径匹配（路径规则按非空白聚合，脱过的段不再含完整号码）
    SensitivePattern("手机号", PHONE_RE, _mask_phone),
    # 个人邮箱（审计 A4 新增）
    SensitivePattern("个人邮箱", EMAIL_RE, _mask_email),
    # 匹配绝对路径 (Windows/Mac)。审计 §7.7：原规则 `[/][^\s]+` 会把 `17/5684`、
    # `img=3/5` 这类比率/分数当路径匹配，脱敏后输出损坏文本（175684）。
    # 收紧为带明确锚点的形式：盘符 / UNC / ~/ / 常见 POSIX 绝对根。
    # P3-23：真实路径常含空格（C:\Program Files (x86)、C:\Users\John Doe、
    # ~/Library/Application Support）。这类路径没有"以空格为界"的可靠判据，
    # 因此单列一条"敏感前缀 + 允许空格"的规则：惰性匹配到下一个 "键=值"、
    # 引号/标点或行尾为止，只保留末段。普通无空格路径仍走下面的老规则，
    # 比率/分数继续不受影响。
    SensitivePattern("含空格路径", re.compile(
        r"(?:[A-Za-z]:[\\/](?:Program Files(?: \(x86\))?|Users|ProgramData|Windows)"
        r"|/Users/|~/Library/Application Support/|~/Library/)"
        r"[^<>\"|*\r\n]*?"
        r"(?=\s+\w+=|[\"'<>|,;)]|$)"),
        lambda m: _last_segment(m.group())),
    SensitivePattern("路径", re.compile(
        r"(?:[A-Za-z]:[\\/][^\s]+"                      # Windows 盘符路径
        r"|\\\\[^\s]+"                                  # UNC 路径
        r"|~/[^\s]+"                                    # 用户目录简写
        r"|/(?:Users|home|tmp|var|etc|private|opt|usr|Applications|System|Library)/[^\s]+)"),
        lambda m: _last_segment(m.group())),
    # 匹配键值对形式的账号标识：account=/chat=/ownerId=/username=/talker= 后的值，
    # 覆盖 wxid_/gh_ 之外的自定义微信号（如 wxalias_xxx）
    SensitivePattern("账号键值", re.compile(
        r"\b(account|chat|ownerId|username|talker)=([^\s'\"&,;]+)"),
        _mask_kv),
]


def apply(msg: str) -> str:
    """按注册表顺序执行整条脱敏管道（幂等：重复应用结果不变）。"""
    for p in PATTERNS:
        msg = p.regex.sub(p.replace, msg)
    return msg

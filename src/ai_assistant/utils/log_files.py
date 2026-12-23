"""
日志文件附件处理（用户上传 .log/.txt 或 zip 日志包）

用途：用户在飞书上传日志文件追问时，把文件落地到本地目录，小文件正文直接注入
AI 上下文，大文件/压缩包只告知 AI 本地路径，让它用代码排查工具自行读取。
带日志文件的消息会自动进入代码排查（Agentic）模式。

设计要点：
- 只接受白名单扩展名，避免把可执行文件、办公文档等无关附件拉下来。
- 单文件大小上限（默认 50MB），超限跳过并在上下文中说明，不静默丢弃。
- zip 解压做了防护：拒绝绝对路径与 ../ 穿越条目（zip slip），限制解压总量与条目数。
- 按会话分子目录存放，便于定位与整体清理。
- 定时清理（默认每天 23:00 清理超过 24 小时的文件），避免磁盘无限增长。
"""
import gzip
import os
import re
import shutil
import tarfile
import threading
import time
import zipfile
from datetime import datetime
from typing import List, Optional, Tuple

from loguru import logger

from ai_assistant.utils.text_stream import is_binary

# 可选的压缩格式支持（py7zr 用于 .7z，rarfile 用于 .rar）
try:
    import py7zr
    _HAS_7Z = True
except ImportError:
    _HAS_7Z = False

try:
    import rarfile
    _HAS_RAR = True
except ImportError:
    _HAS_RAR = False

# 内置默认白名单：运维排查常见的文本格式 + 日志压缩包。
# 配置项 log_files.extra_ext（以及旧键 allowed_ext）只会在此基础上**追加**，不会覆盖。
# 防回归：旧实现是 `allowed_ext or 默认`，config 一写就整体替换默认，config 漏写
# .tar.gz 时 .tar.gz 附件被当作"非日志类附件"跳过。
#
# 刻意不放：
# - 可执行/二进制（.exe/.dll/.so/.jar 等）：对 AI 排查无用，只会占磁盘。
# - 脚本（.sh/.bat/.ps1/.py）：附件只读不执行，本身无执行风险；但已有加固测试把
#   payload.sh 作为必须拒收的样例，这里保持该决策，确有需要可用 extra_ext 追加。
# - 办公文档（.docx/.xlsx/.pdf）：read_text_head 读不出可用文本。
# - .env：几乎必然含凭据，默认不收，避免把密钥整段注入 AI 上下文。
_DEFAULT_TEXT_EXT = [
    ".log", ".txt", ".out", ".err",
    ".sql", ".json", ".jsonl", ".yaml", ".yml", ".xml", ".toml",
    ".properties", ".conf", ".cfg", ".ini",
    ".csv", ".tsv", ".md",
]
# 压缩包：落地后解压，不读正文。.gz 覆盖 logrotate 产出的 app.log.1.gz 等单文件压缩。
_ARCHIVE_EXT = [".zip", ".tar", ".tar.gz", ".tgz", ".gz", ".7z", ".rar"]
_DEFAULT_ALLOWED_EXT = _DEFAULT_TEXT_EXT + _ARCHIVE_EXT

# 配置中扩展名条目的合法形态：一段或多段 ".字母数字"，如 .sql、.tar.gz
_EXT_ENTRY_RE = re.compile(r"^(\.[a-z0-9]{1,16})+$")


def _normalize_ext_list(raw) -> List[str]:
    """
    把配置里的扩展名列表规范成小写、带前导点的形式，非法条目告警后丢弃。

    兼容 YAML 写成单个字符串（extra_ext: ".sql"）的情况，否则会被逐字符迭代。
    """
    if not raw:
        return []
    if isinstance(raw, str):
        raw = [raw]
    result: List[str] = []
    for item in raw:
        if not isinstance(item, str):
            logger.warning(f"log_files 扩展名配置项不是字符串，已忽略: {item!r}")
            continue
        e = item.strip().lower()
        if e and not e.startswith("."):
            e = f".{e}"
        if not _EXT_ENTRY_RE.match(e):
            logger.warning(f"log_files 扩展名配置项格式不合法，已忽略: {item!r}（应形如 .sql 或 .tar.gz）")
            continue
        result.append(e)
    return result


# zip 解压防护上限
_ZIP_MAX_ENTRIES = 200
_ZIP_MAX_TOTAL_BYTES = 200 * 1024 * 1024  # 解压后总量上限 200MB，防解压炸弹

# 文件名清洗改用黑名单：原先的白名单 [^A-Za-z0-9._\-一-龥] 只覆盖 CJK 统一汉字区
# （U+4E00-U+9FA5），平假名/片假名、西里尔、谚文乃至 U+9FA6 之后的汉字全被替换成
# 下划线，再被 strip("._") 连带吃掉分隔点，导致 ログ.log → "log"：扩展名退化成名字
# 主体，is_allowed 判定为空后缀而拒收合法日志。枚举 Unicode 区段是打不完的地鼠，
# 因此只剔除真正危险的字符，其余 Unicode 一律保留。
#
# 黑名单内容：ASCII 控制字符与 DEL（文件名里不可见，易被用来伪装）、路径分隔符
# / \、Windows 保留字符 < > : " | ? *（其中 : 同时是 NTFS 数据流与盘符分隔符）。
# 冒号被替换成下划线而非截断，原因见 split_name_ext 的注释。
_UNSAFE_NAME_RE = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')

# 路径分隔符：os.path.basename 只认当前平台的分隔符，Linux 上取不出
# "..\\..\\windows\\cfg" 的主体，必须两种分隔符都切。
_PATH_SEP_RE = re.compile(r"[/\\]")

# 合法扩展名形态：点 + 1~16 位字母数字。更复杂的形态（含横线、下划线、多段）
# 一律当作名字主体的一部分，避免把 "a.b-c_1" 这类会话 ID 误切成扩展名。
_EXT_RE = re.compile(r"^\.[A-Za-z0-9]{1,16}$")

# 首尾一律剔除的字符：点与空格在 Windows 上会被静默去掉，留着会让写入的文件名
# 与磁盘上的实际名字不一致；下划线是清洗的产物，留在首尾没有意义。
_STRIP_CHARS = " ._"

# Windows 保留设备名：字符过滤完全挡不住它们，必须整名比对。带任意扩展名同样保留
# （CON.log 仍指向设备），因此只比对名字主体。
_WINDOWS_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)

# 文件名总长上限（保持原有行为）
_MAX_NAME_LEN = 120


def split_name_ext(name: str) -> Tuple[str, str]:
    """
    从原始文件名中切出（名字主体, 扩展名），扩展名判定不受主体净化影响。

    先剥目录、再把危险字符替换成下划线，最后切扩展名。这样即使主体被整体改写，
    扩展名也原样保留——这是 ログ.log 被误拒的直接成因（主体变下划线后扩展名被
    strip 吞掉）。

    核心不变式：**判定用的扩展名必须等于最终落盘名字的扩展名**。
    sanitize_filename 用本函数切出的 ext 拼最终名字，is_allowed 又用本函数取
    ext，因此只要 ext 取自"危险字符已替换之后"的字符串，「校验通过的后缀」与
    「磁盘上的后缀」就永远一致，不会出现校验一个、落地另一个。

    Args:
        name: 原始文件名（可能带路径、盘符或 ":stream" 后缀）

    Returns:
        (名字主体, 扩展名)；扩展名含前导点且形态不合法时返回空串
    """
    # 两种分隔符都切，取最后一段，挡住 ../../etc/passwd 与 ..\..\windows\cfg
    base = _PATH_SEP_RE.split(name or "")[-1]
    # NTFS 数据流 / 盘符的冒号：替换成下划线，而不是在冒号处截断。
    #
    # 原先是截断（取冒号前半段），目的是防 "a:evil.exe" 被洗成 "evil.exe" 的
    # fail-open。但截断误伤了带时间戳的日志名：
    # "app-2026-10-23 11:18:03.log" 被截成 "app-2026-10-23 11"，扩展名整段丢失，
    # is_allowed 判为空后缀 → 用户上传的合法日志被 400 拒收。
    #
    # 替换两头都顾，因为替换**不会移除结尾的扩展名**：
    #   "a:evil.exe"        → "a_evil.exe"       → .exe → 照旧拒收（无 fail-open）
    #   "app.log:evil.exe"  → "app.log_evil.exe" → .exe → 拒收（落盘名确实以 .exe 结尾）
    #   "app-2026-10-23 11:18:03.log" → "app-2026-10-23 11_18_03.log" → .log → 放行
    # 判定的后缀就是落盘名字的后缀（见上面的不变式）；冒号本身已被替换掉，
    # 不可能在磁盘上创建 NTFS 数据流或引用盘符。
    base = _UNSAFE_NAME_RE.sub("_", base)

    # 只剥尾部空格，不剥尾部点。
    # 剥空格：sanitize_filename 后面会 strip 掉它，不在这里一起剥会让 "app.log "
    # 的 ext 被 _EXT_RE 判为不合法（".log " 带空格）→ 按原始名判定时被拒收，而
    # 清洗后的 "app.log" 又是合法的，违反上面的不变式。
    # 不剥点："app.log." 的后缀必须判为空而被拒收——这是白名单绕过的入口之一
    # （过去它被洗成兜底名 "attachment.log" 从而过关）。
    base = base.rstrip(" ")

    stem, ext = os.path.splitext(base)
    if not _EXT_RE.match(ext):
        # 形态不合法（含横线/空格、过长、只有一个点、或根本没有点）时整体当主体。
        # 这同时让 "app.log."（splitext 取到 ext="."）、"..."、"_" 取到空后缀而被
        # is_allowed 拒收——防回归：它们过去会被 sanitize_filename 洗成兜底名
        # "attachment.log" 从而绕过白名单，详见 _collect_web_log_files 的注释。
        return base, ""
    return stem, ext


def sanitize_filename(name: str, fallback: str = "attachment") -> str:
    """
    清洗文件名：剔除危险字符并规避保留设备名，保留任意语言的可读名字。

    与旧实现的差别：不再用字符白名单，日文假名、西里尔、谚文等不会被替换成
    下划线；扩展名在净化主体之前切出，主体被改写也不影响后缀识别。

    Args:
        name: 原始文件名
        fallback: 清洗后主体为空时使用的兜底名

    Returns:
        安全的文件名（不含路径分隔符与控制字符）
    """
    stem, ext = split_name_ext(name)
    cleaned = _UNSAFE_NAME_RE.sub("_", stem).strip(_STRIP_CHARS)

    if not cleaned:
        if not ext:
            # 整个名字都没救（空串、纯分隔符、纯非法字符）时原样用兜底名，
            # 保持 sanitize_filename("", fallback="attachment") == "attachment"
            return fallback[:_MAX_NAME_LEN]
        # 主体没了但扩展名合法：借用兜底名的主体，保住后缀
        cleaned = _UNSAFE_NAME_RE.sub("_", split_name_ext(fallback)[0]).strip(_STRIP_CHARS)
        cleaned = cleaned or "attachment"

    # 保留设备名加前缀规避（在 strip 之后做，否则前缀会被当首部下划线剥掉）
    if cleaned.upper() in _WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"

    # 截断只动主体，扩展名必须完整保留，否则后续 is_allowed 判定会失效
    return cleaned[: max(1, _MAX_NAME_LEN - len(ext))] + ext


def build_oversize_notice(contents) -> str:
    """
    从内容块中找出因超过大小上限被跳过的日志附件，生成附在回复末尾给用户看的提示。

    提示由程序确定性追加，不交给 AI 决定说不说：原先超限只在服务端打 WARNING、
    给 AI 塞一条 note，用户前台完全不知道文件没被读过。

    Args:
        contents: Content 列表（只看 type == "log_file" 且 data["oversize"] 为真的块）

    Returns:
        提示文本；没有超限附件时返回空串
    """
    lines = []
    for c in contents or []:
        data = getattr(c, "data", None)
        if getattr(c, "type", "") != "log_file" or not isinstance(data, dict):
            continue
        if not data.get("oversize"):
            continue
        lines.append(
            f"- {data.get('name') or 'attachment'}："
            f"{data.get('size_bytes', 0) / 1024 / 1024:.1f}MB，"
            f"上限 {data.get('limit_bytes', 0) / 1024 / 1024:.0f}MB"
        )
    if not lines:
        return ""
    return (
        "**⚠️ 以下附件超过大小上限，未被读取，上面的回答没有参考其内容：**\n"
        + "\n".join(lines)
        + "\n建议精简文件、突出重点后重新上传，例如只截取报错时间点前后的日志，"
        "或只保留相关模块 / 关键词的行。"
    )


class LogFileManager:
    """日志文件附件的落地、读取与定时清理"""

    def __init__(
        self,
        enabled: bool = True,
        base_dir: str = "./data/log_files",
        max_size_mb: int = 50,
        inline_chars: int = 20000,
        cleanup_hour: int = 23,
        retention_hours: int = 24,
        allowed_ext: Optional[List[str]] = None,
        extra_ext: Optional[List[str]] = None,
    ):
        """
        Args:
            enabled: 是否启用日志文件处理
            base_dir: 落地根目录
            max_size_mb: 单文件大小上限（MB）
            inline_chars: 直接注入 AI 的文本字符上限，超出只给路径
            cleanup_hour: 每日清理时刻（0-23）
            retention_hours: 文件保留时长（小时）
            allowed_ext: 旧配置键，兼容保留。语义已从"替换默认"改为"追加到默认"
            extra_ext: 在内置默认白名单基础上追加的扩展名
        """
        self.enabled = enabled
        self.base_dir = os.path.abspath(base_dir)
        self.max_size_bytes = max(1, int(max_size_mb)) * 1024 * 1024
        self.inline_chars = max(0, int(inline_chars))
        self.cleanup_hour = max(0, min(23, int(cleanup_hour)))
        self.retention_seconds = max(1, int(retention_hours)) * 3600

        # 白名单 = 内置默认 ∪ 旧键 allowed_ext ∪ 新键 extra_ext（保序去重）。
        # 配置永远只能扩大白名单，不能让默认格式失效（防回归，见 _DEFAULT_ALLOWED_EXT 注释）。
        legacy = _normalize_ext_list(allowed_ext)
        extra = _normalize_ext_list(extra_ext)
        merged: List[str] = []
        for e in _DEFAULT_ALLOWED_EXT + legacy + extra:
            if e not in merged:
                merged.append(e)
        self.allowed_ext = merged
        # 解压后判定"文本日志"的后缀：白名单中除压缩包以外的全部，
        # 与准入白名单保持一致（解压包内的 .sql 等也要列给 AI）
        self.text_ext = tuple(e for e in merged if e not in _ARCHIVE_EXT)

        self._cleanup_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        if self.enabled:
            os.makedirs(self.base_dir, exist_ok=True)
            logger.info(
                f"日志文件处理已启用: dir={self.base_dir}, 单文件上限={max_size_mb}MB, "
                f"注入上限={self.inline_chars}字符, 每日{self.cleanup_hour}:00清理超过{retention_hours}小时的文件, "
                f"配置追加扩展名={[e for e in merged if e not in _DEFAULT_ALLOWED_EXT] or '无'}"
            )

    # ============ 扩展名与大小校验 ============

    def is_allowed(self, file_name: str) -> bool:
        """
        判断扩展名是否在白名单内。

        用 split_name_ext 而非 os.path.splitext：后者对被净化过的名字会取错后缀
        （"log" 取不到 ".log"），且不剥 NTFS 数据流后缀。调用方既可以传原始名
        也可以传清洗后的名字，判定结果一致。

        多段后缀（如 .tar.gz，或配置追加的 .log.gz）split_name_ext 只取得到最后一段，
        这里对白名单中所有多段后缀通用地做 endswith 判断，不再逐个硬编码。
        """
        name_lower = (file_name or "").lower()
        if any(name_lower.endswith(e) for e in self.allowed_ext if e.count(".") > 1):
            return True
        return split_name_ext(file_name or "")[1].lower() in self.allowed_ext

    def describe_allowed(self) -> str:
        """给用户/AI 的提示文案用的扩展名清单，与实际白名单同源，避免文案过时"""
        return "/".join(self.allowed_ext)

    @staticmethod
    def is_gzip_single(path: str) -> bool:
        """单文件 .gz（非 .tar.gz）"""
        lower = path.lower()
        return lower.endswith(".gz") and not lower.endswith(".tar.gz")

    # ============ 落地 ============

    def save_bytes(self, session_id: str, file_name: str, data: bytes) -> Optional[str]:
        """
        把下载到的文件字节落地到会话子目录。

        Args:
            session_id: 会话 ID（用于分目录）
            file_name: 原始文件名
            data: 文件内容

        Returns:
            落地后的绝对路径；未启用/超限/写入失败时返回 None
        """
        if not self.enabled or not data:
            return None
        if len(data) > self.max_size_bytes:
            logger.warning(
                f"日志文件超过大小上限，已跳过: name={file_name}, "
                f"size={len(data) / 1024 / 1024:.1f}MB, 上限={self.max_size_bytes / 1024 / 1024:.0f}MB"
            )
            return None

        safe_session = sanitize_filename(session_id, fallback="session")
        safe_name = sanitize_filename(file_name, fallback="attachment.log")
        target_dir = os.path.join(self.base_dir, safe_session)
        try:
            os.makedirs(target_dir, exist_ok=True)
            # 同名文件加时间戳后缀，避免多次上传互相覆盖
            path = os.path.join(target_dir, safe_name)
            if os.path.exists(path):
                stem, ext = os.path.splitext(safe_name)
                path = os.path.join(target_dir, f"{stem}_{int(time.time())}{ext}")
            with open(path, "wb") as f:
                f.write(data)
            logger.info(f"日志文件已落地: {path} ({len(data) / 1024:.1f}KB)")
            return path
        except Exception as e:
            logger.warning(f"日志文件落地失败: name={file_name}, error={e}")
            return None

    def extract_zip(self, zip_path: str) -> Tuple[Optional[str], List[str]]:
        """
        解压 zip 到同名子目录，带 zip slip 与解压炸弹防护。

        Args:
            zip_path: zip 文件路径

        Returns:
            (解压目录, 解压出的文本日志文件路径列表)；失败时 (None, [])
        """
        if not zipfile.is_zipfile(zip_path):
            logger.warning(f"不是有效的 zip 文件: {zip_path}")
            return None, []

        out_dir = os.path.splitext(zip_path)[0] + "_unzipped"
        extracted: List[str] = []
        try:
            os.makedirs(out_dir, exist_ok=True)
            out_root = os.path.abspath(out_dir)
            total = 0
            with zipfile.ZipFile(zip_path) as zf:
                infos = zf.infolist()
                if len(infos) > _ZIP_MAX_ENTRIES:
                    logger.warning(f"zip 条目过多({len(infos)})，只处理前 {_ZIP_MAX_ENTRIES} 个")
                    infos = infos[:_ZIP_MAX_ENTRIES]

                for info in infos:
                    if info.is_dir():
                        continue
                    # zip slip 防护：拒绝绝对路径与 ../ 穿越
                    name = info.filename.replace("\\", "/")
                    if name.startswith("/") or ".." in name.split("/"):
                        logger.warning(f"跳过可疑 zip 条目（路径穿越）: {info.filename}")
                        continue

                    total += info.file_size
                    if total > _ZIP_MAX_TOTAL_BYTES:
                        logger.warning("zip 解压总量超过上限，停止解压（疑似解压炸弹）")
                        break

                    target = os.path.abspath(os.path.join(out_root, name))
                    # 双重校验：解析后的目标必须仍在 out_root 内
                    if not target.startswith(out_root + os.sep) and target != out_root:
                        logger.warning(f"跳过越界 zip 条目: {info.filename}")
                        continue

                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with zf.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if self._is_text_log(target):
                        extracted.append(target)

            logger.info(f"zip 已解压: {zip_path} → {out_dir}, 文本日志 {len(extracted)} 个")
            return out_dir, extracted
        except Exception as e:
            logger.warning(f"zip 解压失败: path={zip_path}, error={e}")
            return None, []

    def extract_tar(self, tar_path: str) -> Tuple[Optional[str], List[str]]:
        """
        解压 tar/tar.gz/tgz 到同名子目录，带 tar slip 与解压炸弹防护。

        Args:
            tar_path: tar 文件路径（支持 .tar, .tar.gz, .tgz）

        Returns:
            (解压目录, 解压出的文本日志文件路径列表)；失败时 (None, [])
        """
        # 判断文件扩展名以确定解压目录名
        if tar_path.lower().endswith(('.tar.gz', '.tgz')):
            # .tar.gz 和 .tgz 去掉双后缀
            if tar_path.lower().endswith('.tar.gz'):
                out_dir = tar_path[:-7] + "_unzipped"
            else:  # .tgz
                out_dir = tar_path[:-4] + "_unzipped"
        else:
            # .tar 单后缀
            out_dir = os.path.splitext(tar_path)[0] + "_unzipped"

        extracted: List[str] = []
        try:
            # 尝试打开 tar 文件（自动检测压缩格式）
            if not tarfile.is_tarfile(tar_path):
                logger.warning(f"不是有效的 tar 文件: {tar_path}")
                return None, []

            os.makedirs(out_dir, exist_ok=True)
            out_root = os.path.abspath(out_dir)
            total = 0
            entry_count = 0

            with tarfile.open(tar_path, mode='r:*') as tf:
                members = tf.getmembers()

                if len(members) > _ZIP_MAX_ENTRIES:
                    logger.warning(f"tar 条目过多({len(members)})，只处理前 {_ZIP_MAX_ENTRIES} 个")
                    members = members[:_ZIP_MAX_ENTRIES]

                for member in members:
                    entry_count += 1

                    # 跳过目录
                    if member.isdir():
                        continue

                    # 符号链接防护：tar 特有风险，一律拒绝
                    if member.issym() or member.islnk():
                        logger.warning(f"跳过符号链接 tar 条目: {member.name}")
                        continue

                    # tar slip 防护：拒绝绝对路径与 ../ 穿越
                    name = member.name.replace("\\", "/")
                    if name.startswith("/") or ".." in name.split("/"):
                        logger.warning(f"跳过可疑 tar 条目（路径穿越）: {member.name}")
                        continue

                    # 解压炸弹防护：累加大小
                    total += member.size
                    if total > _ZIP_MAX_TOTAL_BYTES:
                        logger.warning("tar 解压总量超过上限，停止解压（疑似解压炸弹）")
                        break

                    target = os.path.abspath(os.path.join(out_root, name))

                    # 双重校验：解析后的目标必须仍在 out_root 内
                    if not target.startswith(out_root + os.sep) and target != out_root:
                        logger.warning(f"跳过越界 tar 条目: {member.name}")
                        continue

                    # 只处理普通文件
                    if not member.isfile():
                        continue

                    # 创建父目录并解压
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with tf.extractfile(member) as src:
                        if src:  # extractfile 可能返回 None
                            with open(target, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                            if self._is_text_log(target):
                                extracted.append(target)

            logger.info(f"tar 已解压: {tar_path} → {out_dir}, 文本日志 {len(extracted)} 个")
            return out_dir, extracted
        except Exception as e:
            logger.warning(f"tar 解压失败: path={tar_path}, error={e}")
            return None, []

    def extract_gz(self, gz_path: str) -> Tuple[Optional[str], List[str]]:
        """
        解压单文件 .gz（如 logrotate 产出的 app.log.1.gz）到同名子目录。

        旧实现没有这条分支：.gz 不在白名单里直接被跳过；即使配置追加了 .gz，
        也会落到 read_text_head 把 gzip 二进制当文本读，注入给 AI 一堆乱码。

        实为 tar 包却叫 .gz（如 logs.gz）时转交 extract_tar。
        解压量受 _ZIP_MAX_TOTAL_BYTES 限制，超出即停止并删除半成品（防解压炸弹）。

        Returns:
            (解压目录, 解压出的文本文件路径列表)；失败时 (None, [])
        """
        try:
            if tarfile.is_tarfile(gz_path):
                return self.extract_tar(gz_path)
        except Exception as e:
            logger.debug(f"tar 探测失败，按单文件 gz 处理: path={gz_path}, error={e}")

        base = os.path.basename(gz_path)
        inner_name = base[:-3] if base.lower().endswith(".gz") else base
        inner_name = sanitize_filename(inner_name, fallback="decompressed.log")
        out_dir = gz_path[:-3] + "_unzipped" if gz_path.lower().endswith(".gz") else gz_path + "_unzipped"
        target = os.path.join(out_dir, inner_name)
        try:
            os.makedirs(out_dir, exist_ok=True)
            total = 0
            with gzip.open(gz_path, "rb") as src, open(target, "wb") as dst:
                while True:
                    chunk = src.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _ZIP_MAX_TOTAL_BYTES:
                        raise ValueError("gz 解压总量超过上限（疑似解压炸弹）")
                    dst.write(chunk)
        except Exception as e:
            logger.warning(f"gz 解压失败: path={gz_path}, error={e}")
            try:
                if os.path.exists(target):
                    os.remove(target)
            except OSError as rm_err:
                logger.warning(f"gz 半成品清理失败: path={target}, error={rm_err}")
            return None, []

        # 轮转名 app.log.1 的后缀是 .1，按后缀判不出；用户明确发来的单个 gz，
        # 只要解出来不是二进制就列给 AI
        extracted = [] if is_binary(target, 8192) else [target]
        logger.info(f"gz 已解压: {gz_path} → {target}, 文本 {len(extracted)} 个")
        return out_dir, extracted

    def extract_7z(self, path: str) -> Tuple[Optional[str], List[str]]:
        """
        解压 .7z 到同名子目录，带路径穿越与解压炸弹防护。

        依赖 py7zr（纯 Python 实现，无需外部工具）。未安装时优雅降级并记录告警。

        Args:
            path: 7z 文件路径

        Returns:
            (解压目录, 解压出的文本日志文件路径列表)；失败时 (None, [])
        """
        if not _HAS_7Z:
            logger.warning("缺少 py7zr 库，无法解压 .7z 文件（pip install py7zr）")
            return None, []

        out_dir = os.path.splitext(path)[0] + "_unzipped"
        extracted: List[str] = []
        try:
            os.makedirs(out_dir, exist_ok=True)
            out_root = os.path.abspath(out_dir)

            with py7zr.SevenZipFile(path, mode="r") as zf:
                infos = zf.list()
                if len(infos) > _ZIP_MAX_ENTRIES:
                    logger.warning(f"7z 条目过多({len(infos)})，只处理前 {_ZIP_MAX_ENTRIES} 个")
                    infos = infos[:_ZIP_MAX_ENTRIES]

                total = 0
                safe_targets: List[str] = []
                for info in infos:
                    if info.is_directory:
                        continue
                    # 路径穿越防护：拒绝绝对路径与 ../ 穿越
                    name = info.filename.replace("\\", "/")
                    if name.startswith("/") or ".." in name.split("/"):
                        logger.warning(f"跳过可疑 7z 条目（路径穿越）: {info.filename}")
                        continue

                    # 解压炸弹防护：累加解压后大小
                    total += info.uncompressed or 0
                    if total > _ZIP_MAX_TOTAL_BYTES:
                        logger.warning("7z 解压总量超过上限，停止解压（疑似解压炸弹）")
                        break

                    target = os.path.abspath(os.path.join(out_root, name))
                    if not target.startswith(out_root + os.sep) and target != out_root:
                        logger.warning(f"跳过越界 7z 条目: {info.filename}")
                        continue

                    safe_targets.append(info.filename)

                if safe_targets:
                    # 仅提取通过校验的条目，避免 py7zr 直接写越界路径
                    zf.extract(path=out_dir, targets=safe_targets)

            # 遍历解压目录收集文本日志（与 zip 解压保持一致）
            for root, _dirs, files in os.walk(out_dir):
                for fname in files:
                    fpath = os.path.join(root, fname)
                    if self._is_text_log(fpath):
                        extracted.append(fpath)

            logger.info(f"7z 已解压: {path} → {out_dir}, 文本日志 {len(extracted)} 个")
            return out_dir, extracted
        except Exception as e:
            logger.warning(f"7z 解压失败: path={path}, error={e}")
            return None, []

    def extract_rar(self, rar_path: str) -> Tuple[Optional[str], List[str]]:
        """
        解压 .rar 到同名子目录，带路径穿越与解压炸弹防护。

        依赖 rarfile 库（纯 Python）+ 系统已安装的 unrar/bsdtar 工具；
        未安装库或缺少外部解压工具时优雅降级并记录告警。

        Args:
            rar_path: rar 文件路径

        Returns:
            (解压目录, 解压出的文本日志文件路径列表)；失败时 (None, [])
        """
        if not _HAS_RAR:
            logger.warning("缺少 rarfile 库，无法解压 .rar 文件（pip install rarfile）")
            return None, []

        if not rarfile.is_rarfile(rar_path):
            logger.warning(f"不是有效的 rar 文件: {rar_path}")
            return None, []

        out_dir = os.path.splitext(rar_path)[0] + "_unzipped"
        extracted: List[str] = []
        try:
            os.makedirs(out_dir, exist_ok=True)
            out_root = os.path.abspath(out_dir)
            total = 0
            with rarfile.RarFile(rar_path) as rf:
                infos = rf.infolist()
                if len(infos) > _ZIP_MAX_ENTRIES:
                    logger.warning(f"rar 条目过多({len(infos)})，只处理前 {_ZIP_MAX_ENTRIES} 个")
                    infos = infos[:_ZIP_MAX_ENTRIES]

                for info in infos:
                    if info.is_dir():
                        continue
                    # 符号链接防护（若 rar 条目为符号链接则跳过）
                    if getattr(info, "is_symlink", lambda: False)():
                        logger.warning(f"跳过符号链接 rar 条目: {info.filename}")
                        continue

                    # 路径穿越防护：拒绝绝对路径与 ../ 穿越
                    name = info.filename.replace("\\", "/")
                    if name.startswith("/") or ".." in name.split("/"):
                        logger.warning(f"跳过可疑 rar 条目（路径穿越）: {info.filename}")
                        continue

                    # 解压炸弹防护：累加大小
                    total += info.file_size
                    if total > _ZIP_MAX_TOTAL_BYTES:
                        logger.warning("rar 解压总量超过上限，停止解压（疑似解压炸弹）")
                        break

                    target = os.path.abspath(os.path.join(out_root, name))
                    # 双重校验：解析后的目标必须仍在 out_root 内
                    if not target.startswith(out_root + os.sep) and target != out_root:
                        logger.warning(f"跳过越界 rar 条目: {info.filename}")
                        continue

                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with rf.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    if self._is_text_log(target):
                        extracted.append(target)

            logger.info(f"rar 已解压: {rar_path} → {out_dir}, 文本日志 {len(extracted)} 个")
            return out_dir, extracted
        except Exception as e:
            logger.warning(f"rar 解压失败: path={rar_path}, error={e}")
            return None, []

    def _is_text_log(self, path: str) -> bool:
        """
        判断解压出的文件是否为可直接阅读的文本。

        与准入白名单同源（self.text_ext），防回归：旧实现硬编码
        (".log", ".txt", ".out", ".err")，白名单放进 .sql 后包内的 .sql 仍不会列给 AI。
        """
        return os.path.splitext(path)[1].lower() in self.text_ext

    # ============ 读取 ============

    def read_text_head(self, path: str, limit: Optional[int] = None) -> str:
        """
        读取文本文件内容（截断到 limit 字符）。

        Args:
            path: 文件路径
            limit: 字符上限（None 用配置的 inline_chars）

        Returns:
            文件文本（可能被截断，截断时带说明）；读取失败返回空串
        """
        cap = self.inline_chars if limit is None else limit
        if cap <= 0:
            return ""
        try:
            # 日志编码不确定，errors="replace" 保证不因个别乱码整体失败
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read(cap + 1)
            if len(text) > cap:
                return text[:cap] + f"\n...[内容超过 {cap} 字符已截断，完整文件见上述路径]"
            return text
        except Exception as e:
            logger.warning(f"读取日志文件失败: path={path}, error={e}")
            return ""

    # ============ 定时清理 ============

    def start_cleanup_scheduler(self) -> None:
        """启动每日定时清理线程（守护线程，进程退出自动结束）"""
        if not self.enabled or self._cleanup_thread is not None:
            return
        self._cleanup_thread = threading.Thread(
            target=self._cleanup_loop, daemon=True, name="log-files-cleanup"
        )
        self._cleanup_thread.start()
        logger.info(f"日志文件清理调度已启动: 每日 {self.cleanup_hour}:00")

    def stop_cleanup_scheduler(self) -> None:
        """停止清理线程"""
        self._stop_event.set()

    def _cleanup_loop(self) -> None:
        """
        循环等待到配置的清理时刻执行清理。

        用"到点检测"而非 sleep 到精确时刻，避免系统休眠/时钟跳变导致错过。
        每 10 分钟检查一次，命中目标小时且当天未清理过则执行。
        """
        last_cleanup_date = None
        while not self._stop_event.is_set():
            try:
                now = datetime.now()
                today = now.date()
                if now.hour == self.cleanup_hour and last_cleanup_date != today:
                    self.cleanup_once()
                    last_cleanup_date = today
            except Exception as e:
                logger.warning(f"日志文件清理调度异常: {e}")
            # 10 分钟一次检查，兼顾及时性与开销
            self._stop_event.wait(600)

    def cleanup_once(self) -> int:
        """
        清理超过保留时长的文件与空目录。

        Returns:
            删除的文件数
        """
        if not self.enabled or not os.path.isdir(self.base_dir):
            return 0

        cutoff = time.time() - self.retention_seconds
        removed = 0
        try:
            for root, dirs, files in os.walk(self.base_dir, topdown=False):
                for name in files:
                    path = os.path.join(root, name)
                    try:
                        if os.path.getmtime(path) < cutoff:
                            os.remove(path)
                            removed += 1
                    except Exception as e:
                        logger.debug(f"删除日志文件失败: {path}, {e}")
                # 自底向上删空目录（不动 base_dir 自身）
                for name in dirs:
                    d = os.path.join(root, name)
                    try:
                        if not os.listdir(d):
                            os.rmdir(d)
                    except Exception:
                        pass
            logger.info(f"日志文件清理完成: 删除 {removed} 个文件（保留 {self.retention_seconds // 3600} 小时内）")
        except Exception as e:
            logger.warning(f"日志文件清理失败: {e}")
        return removed

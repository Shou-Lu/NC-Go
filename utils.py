import os
import re
import ssl
import secrets
import json
import time
import base64
import hashlib
import platform
import subprocess
import shutil
import signal
import uuid
from pathlib import Path
from datetime import datetime
from typing import Optional, Dict, Any, Set, List, Tuple

from astrbot.api import logger

PLUGIN_NAME = "pulid_napcat_go_to_astrbot"
PLUGIN_VERSION = "7.7.1"
CONFIG_VERSION = 6

# NapCat 单一稳定版本供应：不跟随上游 latest。
# 上游新版会频繁触发 QQ 登录失效（被踢下线），因此只供应经长期验证的 4.18.5。
NAPCAT_PINNED_VERSION = "4.18.5"
NAPCAT_PINNED_RELEASE_TAG = f"napcat-v{NAPCAT_PINNED_VERSION}"
NAPCAT_RELEASE_REPO = "shou-lu/NC-Go"
NAPCAT_RELEASE_BASE = f"https://github.com/{NAPCAT_RELEASE_REPO}/releases/download"
# 本仓库 release 资产 NapCat.Shell.zip 的 SHA256（发布时写入），用于完整性校验。
NAPCAT_PINNED_SHA256 = (
    "93fc7207e4efe94bd642bae71c1d540b9c0b676fff8b3df99643b182b0d2a62b"
)
# 可选安装方式：prebuilt=下载本仓库固定预编译包（默认，推荐）；source=下载固定源码在本机自编译
INSTALL_MODE_PREBUILT = "prebuilt"
INSTALL_MODE_SOURCE = "source"
INSTALL_MODES = (INSTALL_MODE_PREBUILT, INSTALL_MODE_SOURCE)
DEFAULT_INSTALL_MODE = INSTALL_MODE_PREBUILT

# 源码包同样由本仓库 Release 固定托管，带固定 SHA256
NAPCAT_SOURCE_ASSET = "NapCat.Source.zip"
NAPCAT_SOURCE_SHA256 = (
    "4dc762dd2a221385e25cb2a749f1c4602989cbcc9ef762fd26ecfbccce7e85c5"
)

# 本地自编译用的 npm 源（默认国内可用）与 Node / pnpm 版本
DEFAULT_BUILD_REGISTRY = "https://registry.npmmirror.com"
# corepack 默认会解析 pnpm 的 latest，新版 pnpm 与旧 corepack 的 shim 不兼容，
# 因此固定使用本地验证过的 pnpm 版本
NAPCAT_BUILD_PNPM_VERSION = "9.15.4"
NAPCAT_BUILD_NODE_MAJOR_MIN = 20
NAPCAT_BUILD_NODE_VERSION = "v20.19.0"
# 系统无可用 Node 时，从这些镜像下载固定版本 Node（带固定 SHA256）
NAPCAT_BUILD_NODE_MIRRORS = (
    "https://cdn.npmmirror.com/binaries/node",
    "https://nodejs.org/dist",
)
NAPCAT_BUILD_NODE_ASSETS = {
    ("linux", "x64"): (
        "node-v20.19.0-linux-x64.tar.xz",
        "b4e336584d62abefad31baecff7af167268be9bb7dd11f1297112e6eed3ca0d5",
    ),
    ("linux", "arm64"): (
        "node-v20.19.0-linux-arm64.tar.xz",
        "dbe339e55eb393955a213e6b872066880bb9feceaa494f4d44c7aac205ec2ab9",
    ),
    ("windows", "x64"): (
        "node-v20.19.0-win-x64.zip",
        "be72284c7bc62de07d5a9fd0ae196879842c085f11f7f2b60bf8864c0c9d6a4f",
    ),
}

DEFAULT_NAPCAT_VERSION = NAPCAT_PINNED_VERSION
# 旧默认镜像 gh.zwy.one 已不可用，默认改为实测可用的加速镜像
LEGACY_DOWNLOAD_MIRROR = "https://gh.zwy.one/"
DEFAULT_DOWNLOAD_MIRROR = "https://githubproxy.cc/"

# 顺序即尝试顺序：把实测可用的镜像放在前面，减少失败重试耗时
NAPCAT_MIRROR_CANDIDATES = [
    "https://githubproxy.cc/",
    "https://cdn.crashmc.com/",
    "https://git.yylx.win/",
    "https://gh-proxy.com/",
    "https://ghproxy.net/",
    "https://gh.h233.eu.org/",
    "https://gh.zwy.one/",
    "https://raw.ihtw.moe/",
    "https://gh.llkk.cc/",
    "https://gh.xxooo.cf/",
    "https://ghfile.geekertao.top/",
    "https://ghproxy.cxkpro.top/",
    "https://ghfast.top/",
]

# ============ 默认基础配置 ============
DEFAULT_NAPCAT_JSON = {
    "fileLog": False,
    "consoleLog": True,
    "fileLogLevel": "debug",
    "consoleLogLevel": "info",
    "packetBackend": "auto",
    "packetServer": "",
    "o3HookMode": 1,
    "bypass": {
        "hook": False,
        "window": False,
        "module": False,
        "process": False,
        "container": False,
        "js": False,
    },
}

DEFAULT_NAPCAT_ACCOUNT_JSON = {**DEFAULT_NAPCAT_JSON, "autoTimeSync": True}

DEFAULT_NAPCAT_PROTOCOL_JSON = {
    "enable": False,
    "network": {"httpServers": [], "websocketServers": [], "websocketClients": []},
}

DEFAULT_WEBUI_JSON = {
    # host 保持全部接口：插件页面会把 WebUI 地址改写成当前访问 AstrBot 的主机名，
    # 远程部署时需要 NapCat 监听所有接口才能打开 WebUI。
    # token 不写固定值，由 resolve_webui_token() 在首次创建时随机生成。
    "host": "::",
    "port": 6099,
    "token": "",
    "loginRate": 10,
    "autoLoginAccount": "",
    "disableWebUI": False,
    "accessControlMode": "none",
    "ipWhitelist": [],
    "ipBlacklist": [],
    "enableXForwardedFor": False,
    "enable2FA": False,
    "totpSecret": "",
}

DEFAULT_ONEBOT11_TEMPLATE = {
    "network": {
        "httpServers": [],
        "httpSseServers": [],
        "httpClients": [],
        "websocketServers": [],
        "websocketClients": [],
        "plugins": [],
    },
    "musicSignUrl": "",
    "enableLocalFile2Url": False,
    "parseMultMsg": False,
    "imageDownloadProxy": "",
    "timeout": {
        "baseTimeout": 10000,
        "uploadSpeedKBps": 256,
        "downloadSpeedKBps": 256,
        "maxTimeout": 1800000,
    },
}

NAPCAT_SUPPORTED_QQ_MIN = 28498
NAPCAT_SUPPORTED_QQ_MAX = 999999
RECOMMENDED_LINUXQQ_VERSION = "3.2.34"

LINUXQQ_DEB_URLS = [
    "https://github.com/shou-lu/NC-Go/releases/download/data-v0.0.0/QQ_3.2.34_Linux_amd64.deb",
]

IS_WINDOWS = platform.system() == "Windows"
IS_LINUX = platform.system() == "Linux"
IS_MACOS = platform.system() == "Darwin"

DEPLOY_MODES = {"auto", "windows", "docker", "native"}
DEFAULT_DEPLOY_MODE = "auto"
DEFAULT_DOCKER_IMAGE = "mlikiowa/napcat-docker"
DEFAULT_DOCKER_TAG = "latest"
DEFAULT_DOCKER_CONTAINER = "napcat-go"
DOCKER_NAPCAT_CONFIG_PATH = "/app/napcat/config"
DOCKER_QQ_DATA_PATH = "/app/.config/QQ"
DOCKER_WEBUI_PORT = 6099

DEFAULT_CONFIG = {
    "auto_sync": True,
    "auto_start": True,
    "auto_start_after_install": True,
    "sudo_password": "",
    "napcat_port": 6099,
    "napcat_version": DEFAULT_NAPCAT_VERSION,
    "napcat_download_mirror": DEFAULT_DOWNLOAD_MIRROR,
    "napcat_install_mode": DEFAULT_INSTALL_MODE,
    "napcat_build_registry": DEFAULT_BUILD_REGISTRY,
    "napcat_config_dir": "",
    "astrbot_config_path": "",
    "qq_number": "",
    "deploy_mode": DEFAULT_DEPLOY_MODE,
    "docker_image": DEFAULT_DOCKER_IMAGE,
    "docker_tag": DEFAULT_DOCKER_TAG,
    "docker_container_name": DEFAULT_DOCKER_CONTAINER,
    "onboarding_done": False,
    "onboarding_version": 0,
    "ui_theme": "auto",
}

CREATE_NO_WINDOW = 0x08000000

# NapCat 残留进程识别模式：
# 只覆盖本插件安装目录下的进程、NapCat 入口文件、插件生成的 launcher.sh、
# NapCat 安装的 /opt/QQ 运行时，以及本插件 launcher 启动的 Xvfb（屏幕参数特征）。
# 不使用 napcat / Xvfb 这类宽泛词，避免误杀同机其他进程。
REMNANT_EXTRA_PATTERNS = (
    r"napcat\.mjs",
    r"/opt/QQ/",
    r"(?:xvfb-run|Xvfb)[^\n]*1280x800x24",
)

# 旧版本写死过的 WebUI token，检测到会被强制轮换
LEGACY_WEBUI_TOKEN = "5503af8581de"


def build_remnant_pattern(*install_dirs: Optional[str]) -> str:
    """构造残留进程匹配用的正则（用于 pgrep / 进程表扫描）。

    仅覆盖传入的安装目录（插件数据目录 / 旧插件目录）以及 NapCat 入口、
    NapCat 安装的 QQ 运行时、本插件 launcher 启动的 Xvfb。
    """
    parts: List[str] = []
    for d in install_dirs:
        if d and str(d).strip():
            parts.append(re.escape(str(d).rstrip("/")))
    parts.extend(REMNANT_EXTRA_PATTERNS)
    return "|".join(parts)


def compile_remnant_re(*install_dirs: Optional[str]) -> "re.Pattern[str]":
    return re.compile(build_remnant_pattern(*install_dirs))


def normalize_install_mode(value: Optional[str]) -> str:
    """归一化安装方式，非法值回落到预编译包。"""
    mode = (value or "").strip().lower()
    return mode if mode in INSTALL_MODES else DEFAULT_INSTALL_MODE


def normalize_build_registry(value: Optional[str]) -> str:
    """归一化 npm 源，空值时用默认源。"""
    reg = (value or "").strip()
    return reg if reg.startswith(("http://", "https://")) else DEFAULT_BUILD_REGISTRY


def _probe_cmd(args: List[str], timeout: int = 20) -> Tuple[bool, str]:
    """执行命令并返回 (ok, 首行输出)。用于探测 node / pnpm 版本。"""
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            creationflags=CREATE_NO_WINDOW if IS_WINDOWS else 0,
        )
    except Exception:
        return False, ""
    out = (proc.stdout or b"").decode("utf-8", "ignore").strip()
    if not out:
        out = (proc.stderr or b"").decode("utf-8", "ignore").strip()
    first = out.splitlines()[0].strip() if out else ""
    return proc.returncode == 0, first


def node_asset_for_platform(
    system: Optional[str] = None, machine: Optional[str] = None
) -> Optional[Dict[str, str]]:
    """返回当前平台对应的固定版本 Node 下载信息，不支持的平台返回 None。"""
    sysname = (system or platform.system()).strip().lower()
    mach = (machine or platform.machine()).strip().lower()
    if mach in ("x86_64", "amd64", "x64"):
        arch = "x64"
    elif mach in ("aarch64", "arm64"):
        arch = "arm64"
    else:
        return None
    entry = NAPCAT_BUILD_NODE_ASSETS.get((sysname, arch))
    if not entry:
        return None
    filename, sha256 = entry
    kind = "zip" if filename.endswith(".zip") else "tarxz"
    return {
        "file": filename,
        "sha256": sha256,
        "kind": kind,
        "version": NAPCAT_BUILD_NODE_VERSION,
        "urls": [
            f"{mirror}/{NAPCAT_BUILD_NODE_VERSION}/{filename}"
            for mirror in NAPCAT_BUILD_NODE_MIRRORS
        ],
    }


def detect_node_toolchain() -> Dict[str, Any]:
    """检测本机 Node / pnpm 工具链，供本地自编译使用。

    system_ok=True 表示可直接用系统工具链编译；否则若 bundled 不为 None，
    插件会自动下载固定版本 Node 到插件数据目录再编译。
    """
    info: Dict[str, Any] = {
        "node": "",
        "node_version": "",
        "node_major": 0,
        "pnpm": "",
        "pnpm_version": "",
        "corepack": "",
        "system_ok": False,
        "bundled": None,
        "platform": f"{platform.system()} {platform.machine()}",
        "node_min_major": NAPCAT_BUILD_NODE_MAJOR_MIN,
        "reason": "",
    }

    node = shutil.which("node") or ""
    info["node"] = node
    if node:
        ok, ver = _probe_cmd([node, "-v"])
        if ok:
            info["node_version"] = ver.lstrip("v")
            m = re.match(r"(\d+)", ver.lstrip("v"))
            info["node_major"] = int(m.group(1)) if m else 0

    pnpm = shutil.which("pnpm") or ""
    info["pnpm"] = pnpm
    if pnpm:
        ok, ver = _probe_cmd([pnpm, "-v"])
        info["pnpm_version"] = ver if ok else ""

    corepack = shutil.which("corepack") or ""
    info["corepack"] = corepack
    info["bundled"] = node_asset_for_platform()

    node_ready = bool(node) and info["node_major"] >= NAPCAT_BUILD_NODE_MAJOR_MIN
    pnpm_ready = bool(pnpm) or bool(corepack)

    if node_ready and pnpm_ready:
        info["system_ok"] = True
    elif not node:
        info["reason"] = "未检测到 Node.js"
    elif info["node_major"] < NAPCAT_BUILD_NODE_MAJOR_MIN:
        info["reason"] = (
            f"Node.js 版本过低（{info['node_version']}，需要 >= {NAPCAT_BUILD_NODE_MAJOR_MIN}）"
        )
    else:
        info["reason"] = "未检测到 pnpm / corepack"
    return info


def resolve_webui_token(existing: Optional[str] = None) -> str:
    """返回 WebUI 访问 token：沿用已有有效值，否则随机生成。

    旧版本使用固定默认 token，所有安装共用同一口令；检测到旧值会强制
    轮换为随机 token，避免默认口令被直接利用。
    """
    token = (existing or "").strip()
    if not token or token == LEGACY_WEBUI_TOKEN:
        return secrets.token_hex(16)
    return token


# 从 NapCat 日志里抓 QQ 号
QQ_LOGIN_ID_RE = re.compile(
    r"(?:快速登录成功|登录成功|Login\s+Success|login\s+success)[：:\s]*(\d{5,12})",
    re.IGNORECASE,
)

_ASCII_ART_CHARS = set("┌┐└┘─│█║═╔╗╚╝")
_INSTALL_KEEP_SUBSTR = (
    "失败",
    "错误",
    "警告",
    "error",
    "Error",
    "ERROR",
    "failed",
    "Failed",
    "无法",
    "No such",
    "not found",
    "未找到",
    "安装完成",
    "安装失败",
    "成功",
    "完成",
    "开始",
    "下载",
    "解压",
    "拷贝",
    "安装到",
    "安装目录",
    "✔",
    "✘",
    "launcher",
    "launcher.sh",
    "Xvfb",
    "sudo",
    "密码",
    "chown",
    "qq",
    "command not found",
    "文件已存在",
    "重命名",
)
_TS_INFO = re.compile(r"^\[\d{4}-\d{2}-\d{2}[ T]\d\d:\d\d:\d\d\]\s*:")
_SECRET_SALT = b"ncgo-sudo-secret-v1"


def _read_os_release() -> Dict[str, str]:
    info: Dict[str, str] = {}
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        try:
            if not os.path.exists(path):
                continue
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    info[k.strip()] = v.strip().strip('"').strip("'")
            if info:
                break
        except Exception:
            continue
    return info


def _detect_distro_family() -> str:
    osr = _read_os_release()
    ids = (osr.get("ID", "") + " " + osr.get("ID_LIKE", "")).lower()
    if not ids.strip():
        if os.path.exists("/etc/arch-release") or shutil.which("pacman"):
            return "arch"
        if os.path.exists("/etc/debian_version") or shutil.which("apt-get"):
            return "debian"
        if os.path.exists("/etc/redhat-release") or shutil.which("dnf"):
            return "fedora"
        return "unknown"
    if "arch" in ids:
        return "arch"
    if "debian" in ids or "ubuntu" in ids:
        return "debian"
    if "fedora" in ids or "rhel" in ids or "centos" in ids:
        return "fedora"
    return "unknown"


def detect_docker_binary() -> Optional[str]:
    return shutil.which("docker")


def resolve_deploy_mode(
    mode: str, *, is_windows: bool = IS_WINDOWS, docker_binary_available: bool = True
) -> str:
    m = str(mode or DEFAULT_DEPLOY_MODE).strip().lower()
    if m not in DEPLOY_MODES:
        m = DEFAULT_DEPLOY_MODE
    if is_windows:
        return "windows"
    if m == "auto":
        return "docker" if docker_binary_available else "native"
    if m == "windows":
        return "native"
    return m


def build_docker_run_args(
    container,
    image_ref,
    host_config_dir,
    host_qq_dir,
    uid,
    gid,
    host_webui_port,
    extra_publish="3001:3001",
):
    return [
        "run",
        "-d",
        "--name",
        container,
        "--restart",
        "unless-stopped",
        "-e",
        f"NAPCAT_UID={uid}",
        "-e",
        f"NAPCAT_GID={gid}",
        "-p",
        f"{host_webui_port}:{DOCKER_WEBUI_PORT}",
        "-p",
        extra_publish,
        "--add-host=host.docker.internal:host-gateway",
        "-v",
        f"{host_config_dir}:{DOCKER_NAPCAT_CONFIG_PATH}",
        "-v",
        f"{host_qq_dir}:{DOCKER_QQ_DATA_PATH}",
        image_ref,
    ]


def reverse_ws_host(deploy_mode: str, astrbot_host: str) -> str:
    return "host.docker.internal" if deploy_mode == "docker" else astrbot_host


def _filter_install_output(text: str) -> List[str]:
    out: List[str] = []
    prev = None
    for raw in text.splitlines():
        line = re.sub(r"\x1b\[[0-9;]*[mK]", "", raw).strip()
        if not line:
            continue
        if any(ch in _ASCII_ART_CHARS for ch in line):
            continue
        if line in ("--", "-" * 20) or re.match(r"^[-=━─_*]{10,}$", line):
            continue
        if _TS_INFO.match(line):
            if line != prev:
                out.append(line)
            prev = line
            continue
        if any(k in line for k in _INSTALL_KEEP_SUBSTR):
            if line != prev:
                out.append(line)
        prev = line
    return out


def resolve_persistent_dir(context: Any) -> Path:
    candidate = None
    if hasattr(context, "get_data_dir"):
        try:
            candidate = Path(context.get_data_dir())
        except Exception:
            candidate = None
    if candidate is None:
        candidate = Path("data") / "plugin_data" / PLUGIN_NAME
    else:
        if candidate.name != PLUGIN_NAME:
            candidate = candidate / PLUGIN_NAME
    if not candidate.is_absolute():
        try:
            candidate = (Path.cwd() / candidate).resolve()
        except Exception:
            candidate = candidate.absolute()
    candidate.mkdir(parents=True, exist_ok=True)
    return candidate


def make_ssl_context(strict: bool = False) -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if not strict:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _mask_token(t: Optional[str]) -> str:
    s = str(t or "")
    if not s:
        return ""
    if len(s) <= 8:
        return "*" * len(s)
    return s[:4] + "..." + s[-4:]


def _machine_master_key() -> bytes:
    parts: List[str] = []
    try:
        parts.append(str(uuid.getnode()))
    except Exception:
        pass
    for getter in (platform.node, lambda: str(Path.home().resolve())):
        try:
            parts.append(getter())
        except Exception:
            pass
    raw = "|".join(parts).encode("utf-8", errors="ignore")
    return hashlib.pbkdf2_hmac("sha256", raw, _SECRET_SALT, 200_000, dklen=32)


def _encrypt_secret(plain: str) -> str:
    if not plain:
        return ""
    data = plain.encode("utf-8")
    try:
        from cryptography.fernet import Fernet

        key = base64.urlsafe_b64encode(_machine_master_key())
        return "enc:fernet:" + Fernet(key).encrypt(data).decode("ascii")
    except Exception:
        salt = os.urandom(16)
        stream = b""
        cnt = 0
        while len(stream) < len(data):
            stream += hashlib.pbkdf2_hmac(
                "sha256",
                _machine_master_key(),
                salt + cnt.to_bytes(4, "big"),
                1,
                dklen=32,
            )
            cnt += 1
        out = bytes(b ^ stream[i] for i, b in enumerate(data))
        return "enc:v1:" + base64.b64encode(salt + out).decode("ascii")


def _decrypt_secret(stored: str) -> str:
    if not stored:
        return ""
    try:
        if stored.startswith("enc:fernet:"):
            from cryptography.fernet import Fernet

            key = base64.urlsafe_b64encode(_machine_master_key())
            return (
                Fernet(key)
                .decrypt(stored[len("enc:fernet:") :].encode("ascii"))
                .decode("utf-8")
            )
        if stored.startswith("enc:v1:"):
            blob = base64.b64decode(stored[len("enc:v1:") :])
            salt, enc = blob[:16], blob[16:]
            stream = b""
            cnt = 0
            while len(stream) < len(enc):
                stream += hashlib.pbkdf2_hmac(
                    "sha256",
                    _machine_master_key(),
                    salt + cnt.to_bytes(4, "big"),
                    1,
                    dklen=32,
                )
                cnt += 1
            return bytes(b ^ stream[i] for i, b in enumerate(enc)).decode("utf-8")
    except Exception:
        return ""
    return stored


def is_qq_installed() -> bool:
    if IS_WINDOWS:
        try:
            import winreg
        except ImportError:
            return True
        for path in [
            r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\QQ",
            r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\QQ",
        ]:
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                    s, _ = winreg.QueryValueEx(key, "UninstallString")
                    if s:
                        return True
            except Exception:
                continue
        return False
    for p in ["/opt/QQ/qq", "/opt/QQ/QQ"]:
        try:
            if os.path.exists(p) and os.access(p, os.X_OK):
                return True
        except Exception:
            continue
    cand = shutil.which("qq")
    if cand:
        try:
            real = os.path.realpath(cand)
            if os.path.exists(real) and os.access(real, os.X_OK):
                return True
        except Exception:
            pass
    for p in ["/usr/bin/qq", "/usr/local/bin/qq", "/opt/linuxqq/qq", "/usr/lib/qq/qq"]:
        try:
            if os.path.exists(p) and os.access(p, os.X_OK):
                return True
        except Exception:
            continue
    return False


def get_linux_qq_version() -> Optional[str]:
    if IS_WINDOWS:
        return None
    try:
        r = subprocess.run(
            ["dpkg-query", "-W", "-f=${Version}", "linuxqq"],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
        )
        if r.returncode == 0 and (r.stdout or "").strip():
            return r.stdout.strip()
    except Exception:
        pass
    for qq_bin in ("/opt/QQ/qq", "/usr/bin/qq"):
        try:
            if not os.path.exists(qq_bin):
                continue
            r = subprocess.run(
                [qq_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                stdin=subprocess.DEVNULL,
            )
            out = (r.stdout or "") + (r.stderr or "")
            m = re.search(r"(\d+\.\d+\.\d+)[-_](\d+)", out)
            if m:
                return f"{m.group(1)}-{m.group(2)}"
        except Exception:
            continue
    return None


def _parse_build_from_version(v: Optional[str]) -> Optional[int]:
    if not v:
        return None
    m = re.search(r"[-_](\d+)$", v)
    if m:
        return int(m.group(1))
    parts = re.split(r"[-_.]", v)
    for p in reversed(parts):
        if p.isdigit():
            return int(p)
    return None


def get_linux_qq_build_code() -> Optional[int]:
    return _parse_build_from_version(get_linux_qq_version())


def is_linux_qq_version_compatible() -> bool:
    code = get_linux_qq_build_code()
    if code is None:
        return False
    return NAPCAT_SUPPORTED_QQ_MIN <= code <= NAPCAT_SUPPORTED_QQ_MAX


def probe_deb_version(deb_path: Path) -> Optional[str]:
    try:
        r = subprocess.run(
            ["dpkg-deb", "-f", str(deb_path), "Version"],
            capture_output=True,
            text=True,
            timeout=20,
            stdin=subprocess.DEVNULL,
        )
        if r.returncode == 0:
            v = (r.stdout or "").strip()
            if v:
                return v
    except Exception:
        pass
    return None


def is_deb_build_compatible(
    deb_path: Path,
) -> Tuple[bool, Optional[str], Optional[int]]:
    v = probe_deb_version(deb_path)
    if not v:
        return False, None, None
    code = _parse_build_from_version(v)
    if code is None:
        return False, v, None
    return (NAPCAT_SUPPORTED_QQ_MIN <= code <= NAPCAT_SUPPORTED_QQ_MAX), v, code


def list_pids_by_name(name: str, exact: bool = False) -> Set[int]:
    """按进程名查询 PID。

    exact=False（默认）在 Linux 下用 `pgrep -f` 匹配完整命令行，适合
    napcat.mjs 这类入口；exact=True 用 `pgrep -x` 精确匹配进程名，
    适合 qq 这类短名，避免误匹配命令行里带 "qq" 的其他进程。
    """
    pids: Set[int] = set()
    if IS_WINDOWS:
        try:
            out = subprocess.check_output(
                ["tasklist", "/FI", f"IMAGENAME eq {name}", "/FO", "CSV", "/NH"],
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
                timeout=10,
            ).decode("utf-8", errors="ignore")
        except Exception:
            return pids
        for line in out.splitlines():
            line = line.strip().strip('"')
            if not line or line.startswith("INFO:"):
                continue
            parts = line.split('","')
            if len(parts) >= 2:
                try:
                    pids.add(int(parts[1].strip('"')))
                except ValueError:
                    continue
    else:
        try:
            flag = "-x" if exact else "-f"
            out = subprocess.check_output(
                ["pgrep", flag, name], stderr=subprocess.DEVNULL, timeout=10
            ).decode()
            for line in out.splitlines():
                if line.strip().isdigit():
                    pids.add(int(line.strip()))
        except Exception:
            pass
    return pids


def kill_pid_tree(pid: int):
    if IS_WINDOWS:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
                timeout=10,
            )
        except Exception:
            pass
    else:
        try:
            os.kill(pid, signal.SIGTERM)
            time.sleep(0.5)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        except Exception:
            pass


def kill_pids(pids: Set[int]):
    for pid in pids:
        kill_pid_tree(pid)


# Linux 运行 QQ + NapCat 所需的全套系统依赖（DS 整合版）
LINUX_RUNTIME_DEPS = [
    "libatspi2.0-0",
    "libgtk-3-0",
    "libgbm1",
    "libasound2t64",
    "libnss3",
    "libnotify4",
    "libsecret-1-0",
    "libxss1",
    "libxtst6",
    "libxkbfile1",
    "xvfb",
    "x11vnc",
    "openbox",
    "dbus-user-session",
    "fonts-wqy-zenhei",
    "libgl1-mesa-dri",
    "xauth",
]

"""本地源码自编译安装（可选高级模式）。

流程：下载本仓库固定源码包（带 SHA256 校验）-> 解压 -> 准备 Node / pnpm
工具链（系统自带优先，缺失时下载固定版本 Node）-> pnpm install ->
构建 webui / shell / plugin-builtin -> 安装生产依赖 -> 落盘到 napcat 目录。

设计要点：
- 只使用固定版本源码与固定版本 Node，全部可校验，不跟随上游更新；
- 构建产物与预编译包结构一致，安装后走同一套启动/注入流程；
- 构建日志实时回显到插件页面，失败时给出可读原因；
- 默认安装方式仍是预编译包，本模式需要用户显式开启。
"""

import asyncio
import os
import platform
import shutil
import tarfile
import time
import zipfile
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import logger

from .utils import (
    IS_LINUX,
    IS_WINDOWS,
    NAPCAT_BUILD_NODE_MAJOR_MIN,
    NAPCAT_BUILD_NODE_VERSION,
    NAPCAT_BUILD_PNPM_VERSION,
    NAPCAT_MIRROR_CANDIDATES,
    NAPCAT_PINNED_RELEASE_TAG,
    NAPCAT_PINNED_VERSION,
    NAPCAT_RELEASE_BASE,
    NAPCAT_SOURCE_ASSET,
    NAPCAT_SOURCE_SHA256,
    detect_node_toolchain,
    node_asset_for_platform,
    normalize_build_registry,
    normalize_install_mode,
)

# 构建期间至少需要的可用磁盘空间（MB）
BUILD_MIN_FREE_MB = 1024


class SourceBuildMixin:
    """给 NapCatManager 提供「下载固定源码 + 本机自编译」的安装能力。"""

    # ---------- 对外信息 ----------

    def _install_mode(self) -> str:
        return normalize_install_mode(self.plugin.config.get("napcat_install_mode"))

    def build_env_report(self, refresh: bool = False) -> Dict[str, Any]:
        """返回构建环境检测结果，供插件页面展示。

        探测要调用 node / pnpm 子进程，而页面会轮询状态，因此带 30 秒缓存；
        refresh=True 时强制重新探测。
        """
        now = time.time()
        cached = getattr(self, "_env_cache", None)
        cached_ts = float(getattr(self, "_env_cache_ts", 0.0) or 0.0)
        if not refresh and cached is not None and now - cached_ts < 30.0:
            return dict(cached)

        info = detect_node_toolchain()
        info["mode"] = self._install_mode()
        info["registry"] = normalize_build_registry(
            self.plugin.config.get("napcat_build_registry")
        )
        info["source_version"] = NAPCAT_PINNED_VERSION
        try:
            free = shutil.disk_usage(str(self.persistent_dir)).free
            info["disk_free_mb"] = int(free / 1024 / 1024)
        except Exception:
            info["disk_free_mb"] = -1
        info["ready"] = bool(info.get("system_ok") or info.get("bundled"))

        self._env_cache = dict(info)
        self._env_cache_ts = now
        return info

    # ---------- 主流程 ----------

    async def build_napcat_from_source(self, sudo_password: str = "") -> bool:
        """下载固定源码并本机编译安装，成功后 napcat 目录结构与预编译包一致。"""
        if getattr(self, "_downloading", False):
            return False
        self._downloading = True
        self._reset_download_state()
        st = self.download_state
        st["downloading"] = True
        st["phase"] = "downloading"
        st["message"] = "正在准备源码自编译"
        st["current_mirror"] = "本地自编译"

        work = self.persistent_dir / "build"
        src = work / "src"

        self.log_lines.append("=" * 8 + " 源码自编译安装 " + "=" * 8)
        self.log_lines.append(
            f"[build] 平台: {platform.system()} {platform.machine()}，构建目录: {work}"
        )
        self.log_lines.append(
            f"[build] 源码版本: NapCat {NAPCAT_PINNED_VERSION}（固定源码包，含 SHA256 校验）"
        )

        try:
            report = self.build_env_report()
            free_mb = report.get("disk_free_mb", -1)
            if isinstance(free_mb, int) and 0 <= free_mb < BUILD_MIN_FREE_MB:
                return self._build_fail(
                    f"磁盘空间不足（剩余 {free_mb} MB，至少需要 {BUILD_MIN_FREE_MB} MB）"
                )
            if not report.get("ready"):
                return self._build_fail(
                    f"构建环境不可用：{report.get('reason') or '缺少 Node.js'}；"
                    f"可安装 Node.js >= {NAPCAT_BUILD_NODE_MAJOR_MIN} 后重试"
                )

            if not await self._prepare_source(work, src):
                return self._build_fail("源码准备失败")

            toolchain = await self._prepare_toolchain(work)
            if toolchain is None:
                return self._build_fail("构建工具链准备失败")

            if not await self._build_pipeline(src, toolchain):
                return self._build_fail("编译失败")

            dist = src / "packages" / "napcat-shell" / "dist"
            if not await asyncio.to_thread(self._install_built_dist, dist):
                return self._build_fail("编译产物落盘失败")

            st["phase"] = "done"
            st["percent"] = 100
            st["message"] = "源码自编译安装完成"
            self.log_lines.append(
                f"[build] ✔ 源码自编译安装完成（NapCat {NAPCAT_PINNED_VERSION}）"
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[NapCat Go] source build failed: {e}", exc_info=True)
            return self._build_fail(f"异常: {e}")
        finally:
            self._downloading = False
            st["downloading"] = False

    def _build_fail(self, message: str) -> bool:
        self.download_state["phase"] = "failed"
        self.download_state["downloading"] = False
        self.download_state["message"] = message
        self.log_lines.append(f"[build] ✘ {message}")
        self.log_lines.append(
            "[build] 提示：可在「安装方式」里切回预编译包（推荐），或按上方提示补齐环境后重试"
        )
        return False

    def _progress(self, percent: int, message: str) -> None:
        self.download_state["percent"] = percent
        self.download_state["message"] = message
        self.download_state["current_mirror"] = "本地自编译"

    # ---------- 源码包 ----------

    async def _prepare_source(self, work: Path, src: Path) -> bool:
        work.mkdir(parents=True, exist_ok=True)
        archive = work / NAPCAT_SOURCE_ASSET

        official = (
            f"{NAPCAT_RELEASE_BASE}/{NAPCAT_PINNED_RELEASE_TAG}/{NAPCAT_SOURCE_ASSET}"
        )
        expected = (NAPCAT_SOURCE_SHA256 or "").lower() or None

        prefixes: List[str] = []
        user_mirror = (self.plugin.config.get("napcat_download_mirror") or "").strip()
        if user_mirror:
            prefixes.append(user_mirror)
        for m in NAPCAT_MIRROR_CANDIDATES:
            if m not in prefixes:
                prefixes.append(m)

        urls: List[Tuple[str, str]] = [
            (f"{p.rstrip('/')}/{official}", p) for p in prefixes
        ]
        urls.append((official, "official"))

        self._progress(5, "下载固定源码包")
        got_archive = False
        for idx, (url, label) in enumerate(urls, 1):
            self.log_lines.append(
                f"[build] [{idx}/{len(urls)}] 下载源码包（{label}）..."
            )
            ok, err = await self._download_mirror_file(url, archive, strict=True)
            if (
                not ok
                and label != "official"
                and any(k in err for k in ("SSL", "Cert", "certificate", "CERT"))
            ):
                self.log_lines.append(f"[build] [{idx}] {label} TLS 校验失败，降级重试")
                ok, err = await self._download_mirror_file(url, archive, strict=False)
            if not ok:
                self.log_lines.append(f"[build] [{idx}] {label} 失败: {err}")
                archive.unlink(missing_ok=True)
                continue
            if expected:
                actual = await asyncio.to_thread(self._sha256_file, archive)
                if actual != expected:
                    self.log_lines.append(
                        f"[build] [{idx}] ✘源码包 SHA256 不匹配（{label}），丢弃重试"
                    )
                    archive.unlink(missing_ok=True)
                    continue
                self.log_lines.append(f"[build] [{idx}] ✔源码包 SHA256 校验通过")
            got_archive = True
            break

        if not got_archive:
            self.log_lines.append("[build] ✘所有镜像均无法获取源码包")
            return False

        self._progress(12, "解压源码包")
        if src.exists():
            shutil.rmtree(src, ignore_errors=True)
        src.mkdir(parents=True, exist_ok=True)
        ok = await asyncio.to_thread(self._safe_extract_zip, archive, src)
        archive.unlink(missing_ok=True)
        if not ok:
            self.log_lines.append("[build] ✘源码包解压失败")
            return False

        if not (src / "package.json").is_file():
            self.log_lines.append("[build] ✘源码包结构异常（缺少 package.json）")
            return False
        self.log_lines.append(f"[build] ✔源码就绪: {src}")
        return True

    @staticmethod
    def _safe_extract_zip(archive: Path, dest: Path) -> bool:
        """解压 zip，并拒绝任何越出目标目录的条目。"""
        try:
            dest = dest.resolve()
            with zipfile.ZipFile(archive) as zf:
                for member in zf.infolist():
                    target = (dest / member.filename).resolve()
                    if target != dest and not str(target).startswith(
                        str(dest) + os.sep
                    ):
                        logger.warning(
                            f"[NapCat Go] 源码包存在越目录条目: {member.filename}"
                        )
                        return False
                zf.extractall(dest)
            return True
        except Exception as e:
            logger.error(f"[NapCat Go] extract source failed: {e}")
            return False

    # ---------- 工具链 ----------

    async def _prepare_toolchain(self, work: Path) -> Optional[Dict[str, Any]]:
        info = detect_node_toolchain()
        registry = normalize_build_registry(
            self.plugin.config.get("napcat_build_registry")
        )

        bin_dirs: List[Path] = []
        node_bin: Optional[Path] = None
        if info["node"] and info["node_major"] >= NAPCAT_BUILD_NODE_MAJOR_MIN:
            self.log_lines.append(
                f"[build] 使用系统 Node.js {info['node_version']}（{info['node']}）"
            )
        else:
            self.log_lines.append(
                f"[build] {info.get('reason') or '系统 Node 不可用'}，"
                f"下载内置 Node {NAPCAT_BUILD_NODE_VERSION}"
            )
            node_bin = await self._provision_node(work)
            if node_bin is None:
                return None
            bin_dirs.append(node_bin)

        shim_dir = work / "bin"
        pnpm_exe = self._which_pnpm(bin_dirs)
        if not pnpm_exe:
            if not await self._enable_corepack(work, shim_dir, node_bin, registry):
                return None
            bin_dirs.insert(0, shim_dir)
            pnpm_exe = self._which_pnpm(bin_dirs)
        if not pnpm_exe:
            self.log_lines.append(
                "[build] ✘未找到 pnpm；请先安装 pnpm（或安装含 corepack 的 Node.js >= 20）"
            )
            return None

        env = self._build_env(bin_dirs, work, registry)
        self._progress(18, "校验 pnpm")
        code, tail = await self._run_stream(
            [pnpm_exe, "--version"], work, env, "pnpm --version", 300
        )
        if code != 0:
            self.log_lines.append(f"[build] ✘pnpm 不可用: {tail[-200:]}")
            return None
        pnpm_version = (tail or "").strip().splitlines()[-1] if tail else ""
        if pnpm_version and pnpm_version != NAPCAT_BUILD_PNPM_VERSION:
            self.log_lines.append(
                f"[build] ⚠当前 pnpm 版本 {pnpm_version}（本地验证版本为 "
                f"{NAPCAT_BUILD_PNPM_VERSION}），若构建失败可安装该版本重试"
            )

        node_exe = self._which_in_dirs("node", bin_dirs) or info["node"]
        self.log_lines.append(f"[build] pnpm 就绪: {pnpm_exe}")
        self.log_lines.append(f"[build] npm 源: {registry}")
        return {"env": env, "pnpm": pnpm_exe, "node": node_exe, "registry": registry}

    @staticmethod
    def _which_in_dirs(name: str, dirs: List[Path]) -> str:
        for d in dirs:
            found = shutil.which(name, path=str(d))
            if found:
                return found
        return shutil.which(name) or ""

    @classmethod
    def _which_pnpm(cls, dirs: List[Path]) -> str:
        return cls._which_in_dirs("pnpm", dirs)

    def _build_env(
        self, bin_dirs: List[Path], work: Path, registry: str
    ) -> Dict[str, str]:
        env = os.environ.copy()
        parts = [str(d) for d in bin_dirs] + [env.get("PATH", "")]
        env["PATH"] = os.pathsep.join([p for p in parts if p])
        env.update(
            {
                "npm_config_registry": registry,
                "npm_config_store_dir": str(work / "pnpm-store"),
                "COREPACK_NPM_REGISTRY": registry,
                "COREPACK_HOME": str(work / "corepack"),
                "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
                "NAPCAT_VERSION": NAPCAT_PINNED_VERSION,
                "CI": "1",
                "NODE_OPTIONS": "--max-old-space-size=4096",
            }
        )
        return env

    async def _enable_corepack(
        self,
        work: Path,
        shim_dir: Path,
        node_bin: Optional[Path],
        registry: str,
    ) -> bool:
        corepack = ""
        if node_bin is not None:
            corepack = self._which_in_dirs("corepack", [node_bin])
        corepack = corepack or shutil.which("corepack") or ""
        if not corepack:
            self.log_lines.append("[build] ✘未检测到 corepack，无法自动准备 pnpm")
            return False

        shim_dir.mkdir(parents=True, exist_ok=True)
        env = self._build_env(
            [p for p in (node_bin, shim_dir) if p is not None], work, registry
        )

        self._progress(16, "准备 pnpm（corepack）")
        # corepack 默认解析 pnpm 的 latest，新版 pnpm 与旧 corepack 的 shim 不兼容，
        # 这里显式安装固定版本；失败不致命，后面仍会尝试 enable 与版本校验。
        code, tail = await self._run_stream(
            [corepack, "install", "-g", f"pnpm@{NAPCAT_BUILD_PNPM_VERSION}"],
            work,
            env,
            f"corepack install pnpm@{NAPCAT_BUILD_PNPM_VERSION}",
            900,
        )
        if code != 0:
            self.log_lines.append(
                f"[build] ⚠固定 pnpm 安装未成功，继续尝试默认版本: {tail[-200:]}"
            )

        code, tail = await self._run_stream(
            [corepack, "enable", "--install-directory", str(shim_dir), "pnpm"],
            work,
            env,
            "corepack enable pnpm",
            600,
        )
        if code != 0:
            self.log_lines.append(f"[build] ✘corepack 准备 pnpm 失败: {tail[-200:]}")
            return False
        return True

    async def _provision_node(self, work: Path) -> Optional[Path]:
        asset = node_asset_for_platform()
        if not asset:
            self.log_lines.append(
                f"[build] ✘当前平台（{platform.system()} {platform.machine()}）"
                "没有内置 Node，请手动安装 Node.js >= 20"
            )
            return None

        node_root = work / "node"
        existing = self._node_bin_dir(node_root)
        if existing:
            self.log_lines.append(f"[build] 复用已下载的 Node: {existing}")
            return existing

        archive = work / asset["file"]
        self._progress(13, "下载 Node 运行时")
        ok = False
        for url in asset["urls"]:
            self.log_lines.append(f"[build] 下载 Node: {url}")
            got, err = await self._download_mirror_file(url, archive, strict=True)
            if not got:
                self.log_lines.append(f"[build] ⚠Node 下载失败: {err}")
                archive.unlink(missing_ok=True)
                continue
            actual = await asyncio.to_thread(self._sha256_file, archive)
            if actual == asset["sha256"]:
                ok = True
                break
            self.log_lines.append("[build] ⚠Node 包 SHA256 不匹配，换下一个镜像")
            archive.unlink(missing_ok=True)
        if not ok:
            self.log_lines.append("[build] ✘Node 运行时下载失败")
            return None

        self._progress(14, "解压 Node 运行时")
        tmp = work / "node-extract"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True, exist_ok=True)
        if asset["kind"] == "zip":
            if not await asyncio.to_thread(self._safe_extract_zip, archive, tmp):
                return None
        else:
            if not await asyncio.to_thread(self._extract_tar, archive, tmp):
                return None
        archive.unlink(missing_ok=True)

        tops = list(tmp.iterdir())
        if len(tops) == 1 and tops[0].is_dir():
            if node_root.exists():
                shutil.rmtree(node_root, ignore_errors=True)
            shutil.move(str(tops[0]), str(node_root))
            shutil.rmtree(tmp, ignore_errors=True)
        else:
            node_root = tmp

        found = self._node_bin_dir(node_root)
        if not found:
            self.log_lines.append("[build] ✘Node 解压后未找到可执行文件")
            return None
        self.log_lines.append(f"[build] ✔内置 Node 就绪: {found}")
        return found

    @staticmethod
    def _node_bin_dir(node_root: Path) -> Optional[Path]:
        exe = "node.exe" if IS_WINDOWS else "node"
        for cand in (node_root / "bin", node_root):
            try:
                p = cand / exe
                if p.is_file():
                    return cand
            except Exception:
                continue
        return None

    @staticmethod
    def _extract_tar(archive: Path, dest: Path) -> bool:
        """解压 tar.xz，并拒绝越出目标目录的条目。"""
        try:
            dest = dest.resolve()
            mode = "r:xz"
            try:
                import lzma  # noqa: F401
            except ImportError:
                mode = "r:gz"
            with tarfile.open(archive, mode) as tf:
                for member in tf.getmembers():
                    target = (dest / member.name).resolve()
                    if target != dest and not str(target).startswith(
                        str(dest) + os.sep
                    ):
                        logger.warning(
                            f"[NapCat Go] Node 包存在越目录条目: {member.name}"
                        )
                        return False
                tf.extractall(dest)
            return True
        except Exception as e:
            logger.error(f"[NapCat Go] extract node runtime failed: {e}")
            return False

    # ---------- 编译 ----------

    async def _build_pipeline(self, src: Path, toolchain: Dict[str, Any]) -> bool:
        pnpm = toolchain["pnpm"]
        env = toolchain["env"]

        self._progress(25, "安装依赖（pnpm install）")
        code, tail = await self._run_stream(
            [pnpm, "install", "--frozen-lockfile"], src, env, "pnpm install", 2400
        )
        if code != 0:
            self.log_lines.append(
                "[build] ⚠ pnpm install 未通过，改用 --no-frozen-lockfile 重试"
            )
            code, tail = await self._run_stream(
                [pnpm, "install", "--no-frozen-lockfile"],
                src,
                env,
                "pnpm install（重试）",
                2400,
            )
        if code != 0:
            self.log_lines.append(f"[build] ✘依赖安装失败: {tail[-400:]}")
            return False

        steps = [
            (
                "构建 WebUI",
                [pnpm, "--filter", "napcat-webui-frontend", "run", "build"],
                1800,
                55,
            ),
            ("构建 Shell", [pnpm, "run", "build:shell"], 1800, 72),
            (
                "构建内置插件",
                [pnpm, "--filter", "napcat-plugin-builtin", "run", "build"],
                900,
                80,
            ),
        ]
        for label, args, timeout, percent in steps:
            self._progress(percent, label)
            code, tail = await self._run_stream(args, src, env, label, timeout)
            if code != 0:
                self.log_lines.append(f"[build] ✘{label} 失败: {tail[-400:]}")
                return False

        dist = src / "packages" / "napcat-shell" / "dist"
        if not (dist / "napcat.mjs").is_file():
            self.log_lines.append(f"[build] ✘构建产物缺失: {dist / 'napcat.mjs'}")
            return False

        self._progress(88, "安装生产依赖")
        # --ignore-workspace 很关键：dist 位于源码 workspace 内，不加这个参数
        # pnpm 会把整个 workspace 当成安装目标，dist/node_modules 不会生成。
        code, tail = await self._run_stream(
            [
                pnpm,
                "install",
                "--prod",
                "--node-linker=hoisted",
                "--no-frozen-lockfile",
                "--ignore-workspace",
            ],
            dist,
            env,
            "安装生产依赖",
            1800,
        )
        if code != 0:
            self.log_lines.append(f"[build] ✘生产依赖安装失败: {tail[-400:]}")
            return False

        for name in (
            "pnpm-lock.yaml",
            "package-lock.json",
            "node_modules/.modules.yaml",
        ):
            try:
                (dist / name).unlink(missing_ok=True)
            except Exception:
                pass
        self.log_lines.append("[build] ✔编译完成，准备落盘")
        return True

    async def _run_stream(
        self,
        args: List[str],
        cwd: Path,
        env: Dict[str, str],
        label: str,
        timeout: int,
        tail_size: int = 40,
    ) -> Tuple[int, str]:
        """执行命令并把输出实时写入插件日志，返回 (exit_code, 末尾输出)。"""
        self.log_lines.append(f"[build] ▶ {label}")
        try:
            proc = await asyncio.create_subprocess_exec(
                *args,
                cwd=str(cwd),
                env=env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except Exception as e:
            self.log_lines.append(f"[build] ✘无法启动 {args[0]}: {e}")
            return 127, str(e)

        tail: deque = deque(maxlen=tail_size)

        async def pump() -> int:
            assert proc.stdout is not None
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                text = raw.decode("utf-8", "ignore").rstrip()
                if not text:
                    continue
                tail.append(text)
                self.log_lines.append(f"[build] {text[:400]}")
            return await proc.wait()

        try:
            code = await asyncio.wait_for(pump(), timeout=timeout)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            self.log_lines.append(f"[build] ✘{label} 超时（{timeout}s）")
            return -1, "timeout"
        except asyncio.CancelledError:
            try:
                proc.kill()
            except Exception:
                pass
            raise

        if code == 0:
            self.log_lines.append(f"[build] ✔ {label}")
        return code, "\n".join(tail)

    # ---------- 落盘 ----------

    def _install_built_dist(self, dist: Path) -> bool:
        """把编译产物合并到 napcat 目录（保留用户 config/）。"""
        if not dist.is_dir():
            self.log_lines.append(f"[build] ✘编译产物目录不存在: {dist}")
            return False

        self._clean_old_napcat_install()
        self.napcat_dir.mkdir(parents=True, exist_ok=True)

        copied = 0
        try:
            for root, _dirs, files in os.walk(dist):
                rel = Path(root).relative_to(dist)
                target_dir = self.napcat_dir / rel
                target_dir.mkdir(parents=True, exist_ok=True)
                for name in files:
                    src_file = Path(root) / name
                    dst_file = target_dir / name
                    try:
                        if dst_file.exists() or dst_file.is_symlink():
                            dst_file.unlink()
                        shutil.copy2(src_file, dst_file)
                        copied += 1
                    except Exception as e:
                        self.log_lines.append(f"[build] ⚠写入 {dst_file} 失败: {e}")
        except Exception as e:
            self.log_lines.append(f"[build] ✘合并产物失败: {e}")
            return False

        self.log_lines.append(f"[build] ✔已写入 {copied} 个文件到 {self.napcat_dir}")

        if IS_LINUX:
            try:
                for sh in self.napcat_dir.rglob("*.sh"):
                    try:
                        st = sh.stat()
                        sh.chmod(st.st_mode | 0o555)
                    except Exception:
                        pass
                self._generate_launcher_files(self.napcat_dir, force=True)
            except Exception as e:
                self.log_lines.append(f"[build] ⚠后处理失败: {e}")

        if not self._find_entry():
            self.log_lines.append("[build] ✘未找到 NapCat 入口文件")
            return False

        entry = self.napcat_dir / "napcat.mjs"
        try:
            text = entry.read_text(encoding="utf-8", errors="ignore")
            if f'"{NAPCAT_PINNED_VERSION}"' in text:
                self.log_lines.append(
                    f"[build] ✔产物版本自检通过（包含 {NAPCAT_PINNED_VERSION}）"
                )
            else:
                self.log_lines.append(
                    f"[build] ⚠产物中未找到版本常量 {NAPCAT_PINNED_VERSION}，请留意"
                )
        except Exception:
            pass
        return True
                                                                                                                                                                                                                                                                                                                                                            
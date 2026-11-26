import asyncio
import json
import os
import platform
import shutil
import subprocess
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from astrbot.api import logger

from .utils import (
    IS_WINDOWS,
    IS_LINUX,
    INSTALL_MODE_SOURCE,
    NAPCAT_RELEASE_BASE,
    NAPCAT_PINNED_VERSION,
    NAPCAT_PINNED_RELEASE_TAG,
    NAPCAT_PINNED_SHA256,
    DEFAULT_NAPCAT_VERSION,
    NAPCAT_MIRROR_CANDIDATES,
    LINUXQQ_DEB_URLS,
    NAPCAT_SUPPORTED_QQ_MIN,
    NAPCAT_SUPPORTED_QQ_MAX,
    RECOMMENDED_LINUXQQ_VERSION,
    make_ssl_context,
    get_linux_qq_version,
    get_linux_qq_build_code,
    is_linux_qq_version_compatible,
    is_qq_installed,
    is_deb_build_compatible,
    DOCKER_WEBUI_PORT,
    LINUX_RUNTIME_DEPS,
)

from . import linux_tools


class DownloadMixin:
    """提供 NapCat / LinuxQQ 的下载与安装能力
    依赖宿主类的以下属方法    - self.plugin            : NapCatGoPlugin
    - self.napcat_dir        : Path
    - self.plugin_dir        : Path
    - self.log_lines         : deque
    - self.download_state    : dict
    - self._reset_download_state()
    - self._is_new_style_install(d)
    - self._find_entry()
    - self._find_new_style_root()
    - self._ensure_qq_loader(pw, napcat_mjs)
    - self._sudo_warm_async(pw)
    """

    # ---------- 通用下载 ----------

    async def _download_file(
        self,
        url: str,
        dest: Path,
        connect_timeout: int = 15,
        read_timeout: int = 60,
        progress_label: str = "",
        progress_index: int = 0,
        progress_total: int = 0,
        max_time: int = 900,
    ) -> bool:
        try:
            connector = aiohttp.TCPConnector(ssl=make_ssl_context(strict=False))
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(
                        total=max_time,
                        sock_connect=connect_timeout,
                        sock_read=read_timeout,
                    ),
                ) as resp:
                    if resp.status != 200:
                        self.log_lines.append(
                            f"[qq-install] {progress_label} HTTP {resp.status}"
                        )
                        return False
                    total = resp.content_length or 0
                    got = 0
                    t0 = time.time()
                    with open(dest, "wb") as f:
                        async for chunk in resp.content.iter_chunked(1024 * 64):
                            f.write(chunk)
                            got += len(chunk)
                            elapsed = time.time() - t0
                            if elapsed > 0:
                                self.download_state["downloaded_mb"] = got / 1024 / 1024
                                self.download_state["speed_kbps"] = got / elapsed / 1024
                                if total > 0:
                                    self.download_state["total_mb"] = (
                                        total / 1024 / 1024
                                    )
                                    self.download_state["percent"] = min(
                                        100, got * 100 // total
                                    )
                                else:
                                    self.download_state["total_mb"] = 0.0
                                self.download_state["current_mirror"] = progress_label
                                self.download_state["current_index"] = progress_index
                                self.download_state["total_mirrors"] = progress_total
                    return True
        except Exception as e:
            self.log_lines.append(f"[qq-install] {progress_label} 异常: {e}")
            return False

    async def _download_mirror_file(
        self, url: str, dest: Path, *, strict: bool
    ) -> Tuple[bool, str]:
        """Download one mirror URL to *dest*.

        Returns ``(ok, error)``. TLS verification is attempted first by the
        caller; mirrors that fail certificate checks are retried only because
        the final archive still has to pass SHA256 or ZIP integrity checks.
        """
        connector = aiohttp.TCPConnector(ssl=make_ssl_context(strict=strict))
        try:
            async with aiohttp.ClientSession(connector=connector) as session:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(
                        total=None, sock_connect=10, sock_read=30
                    ),
                ) as resp:
                    if resp.status != 200:
                        return False, f"HTTP {resp.status}"
                    total = resp.content_length or 0
                    downloaded = 0
                    start = time.time()
                    last_update = start
                    with open(dest, "wb") as f:
                        async for chunk in resp.content.iter_chunked(1024 * 128):
                            f.write(chunk)
                            downloaded += len(chunk)
                            now = time.time()
                            if now - last_update >= 0.4:
                                elapsed = now - start
                                speed = (
                                    downloaded / elapsed / 1024 if elapsed > 0 else 0
                                )
                                self.download_state["downloaded_mb"] = (
                                    downloaded / 1024 / 1024
                                )
                                self.download_state["speed_kbps"] = speed
                                if total > 0:
                                    self.download_state["total_mb"] = (
                                        total / 1024 / 1024
                                    )
                                    self.download_state["percent"] = (
                                        downloaded * 100 // total
                                    )
                                last_update = now
                    return True, ""
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

    async def _validate_deb(self, path: Path) -> bool:
        try:
            with open(path, "rb") as f:
                magic = f.read(7)
            return magic == b"!<arch>"
        except Exception:
            return False

    # ---------- 版本解析与完整性校验 ----------

    @staticmethod
    def _sha256_file(path: Path) -> str:
        import hashlib

        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 256), b""):
                h.update(chunk)
        return h.hexdigest()

    async def _resolve_napcat_release(self, version: str) -> Dict[str, Any]:
        """返回固定版本的下载信息（单一稳定版本供应）。

        插件只供应 NapCat 4.18.5：该版本由本仓库 Releases 长期备份，
        不再查询上游 GitHub API，也不跟随 latest，避免新版频繁触发
        QQ 登录失效。
        """
        zip_url = f"{NAPCAT_RELEASE_BASE}/{NAPCAT_PINNED_RELEASE_TAG}/NapCat.Shell.zip"
        return {
            "tag": NAPCAT_PINNED_VERSION,
            "zip_url": zip_url,
            "sha256": (NAPCAT_PINNED_SHA256 or "").lower() or None,
        }

    async def list_napcat_releases(self) -> List[Dict[str, Any]]:
        """返回可安装的 NapCat 版本列表（单一稳定版本：4.18.5）。"""
        return [
            {
                "tag": NAPCAT_PINNED_VERSION,
                "name": f"NapCat {NAPCAT_PINNED_VERSION}（稳定版）",
                "published_at": "",
                "prerelease": False,
            }
        ]

    # ---------- NapCat 下载 / 解压（Windows + Linux 共用----------

    # 与官NapCat-Installer/script/install.sh 对齐：用 xvfb-run 起虚拟屏
    LAUNCHER_SH_CONTENT = """#!/bin/bash
# napcat-go launcher v3
exec xvfb-run -a -s "-screen 0 1280x800x24" qq --no-sandbox --disable-gpu --disable-gpu-compositing --disable-dev-shm-usage
"""

    def _generate_launcher_files(self, root: Path, force: bool = False) -> bool:
        """生成/升级 launcher.sh。

        官方 Linux 安装脚本不编译 .so，而是 xvfb-run + qq；这里保持同样的启动
        方式。带版本标记，旧版 launcher.sh 会在启动时自动升级。
        """
        launcher = root / "launcher.sh"
        try:
            old = ""
            if launcher.exists():
                try:
                    old = launcher.read_text(encoding="utf-8", errors="ignore")
                except Exception:
                    old = ""
            if force or not launcher.exists() or "napcat-go launcher v3" not in old:
                launcher.write_text(self.LAUNCHER_SH_CONTENT, encoding="utf-8")
                launcher.chmod(0o755)
                self.log_lines.append(f"[download] ✔ 已生成 launcher.sh: {launcher}")
        except Exception as e:
            self.log_lines.append(f"[download] ✔生成 launcher.sh 失败: {e}")
            return False
        return True

    async def _extract_napcat(self, archive_path: Path) -> bool:
        try:
            self.napcat_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(archive_path, "r") as zf:
                zf.extractall(self.napcat_dir)

            # 官方 zip package.json 保持原样；NapCat 入口 QQ 侧的
            # loadNapCat.js 通过绝对 file:// URL 导入，不再需要改这里。
            if not IS_WINDOWS:
                if not (self.napcat_dir / "napcat.mjs").exists():
                    self.log_lines.append("[download] ✔压缩包内缺少 napcat.mjs")
                    return False

            if not IS_WINDOWS:
                try:
                    # 给所有 .sh 加可执行位
                    for sh in self.napcat_dir.rglob("*.sh"):
                        try:
                            st = sh.stat()
                            sh.chmod(st.st_mode | 0o555)
                        except Exception:
                            pass
                    # 生成/升级 launcher.sh（安装时强制更新）
                    self._generate_launcher_files(self.napcat_dir, force=True)
                    # napcat.mjs 保证可读
                    for name in ("napcat.mjs",):
                        p = self.napcat_dir / name
                        if p.exists():
                            try:
                                st = p.stat()
                                p.chmod(st.st_mode | 0o644)
                            except Exception:
                                pass
                except Exception as e:
                    self.log_lines.append(f"[download] ⚠ 后处理失败: {e}")

            if not self._find_entry():
                return False
            return True
        except Exception as e:
            logger.error(f"Extract failed: {e}")
            return False

    def _clean_old_napcat_install(self) -> None:
        """安装新版本前清理旧文件：删除 napcat_dir 下除 config/ 之外的所有内容。"""
        try:
            if not self.napcat_dir.exists():
                return
            kept = 0
            for child in self.napcat_dir.iterdir():
                if child.name == "config":
                    kept += 1
                    continue
                try:
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink()
                except Exception as e:
                    self.log_lines.append(f"[download] ⚠清理 {child.name} 失败: {e}")
            self.log_lines.append("[download] ✔ 已清理旧版本文件（保留 config 目录）")
        except Exception as e:
            self.log_lines.append(f"[download] ⚠ 清理旧版本异常: {e}")

    async def download_napcat(self, version: Optional[str] = None) -> bool:
        if getattr(self, "_downloading", False):
            return False
        self._downloading = True
        self._reset_download_state()
        self.download_state["downloading"] = True
        self.download_state["phase"] = "downloading"
        self.download_state["message"] = "正在下载 NapCat.Shell.zip"
        self.download_state["current_mirror"] = "准备下载"
        self.log_lines.append("[download] 开始下载 NapCat.Shell.zip ...")
        self.log_lines.append(
            f"[download] 平台: {platform.system()}，目标目录: {self.napcat_dir}"
        )

        try:
            self.napcat_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            self.log_lines.append(f"[download] ✔无法创建目录 {self.napcat_dir}: {e}")
            self._downloading = False
            self.download_state["downloading"] = False
            self.download_state["phase"] = "failed"
            return False

        # 安装新版本前清理旧文件（保留 config 配置目录）
        self._clean_old_napcat_install()

        try:
            # 单一稳定版本供应：忽略外部传入的版本，始终安装固定版本 4.18.5
            requested = ""
            if version and str(version).strip():
                requested = str(version).strip()
            else:
                requested = str(
                    self.plugin.config.get("napcat_version", DEFAULT_NAPCAT_VERSION)
                    or ""
                ).strip()
            if requested and requested != NAPCAT_PINNED_VERSION:
                self.log_lines.append(
                    f"[download] 本插件仅供应 NapCat {NAPCAT_PINNED_VERSION}，已忽略请求版本 {requested}"
                )
            version = NAPCAT_PINNED_VERSION
            if self.plugin.config.get("napcat_version") != NAPCAT_PINNED_VERSION:
                self.plugin.config["napcat_version"] = NAPCAT_PINNED_VERSION
                try:
                    self.plugin._save_config(self.plugin.config)
                except Exception:
                    pass

            filename = "NapCat.Shell.zip"

            for local_zip in [
                self.napcat_dir / filename,
                self.napcat_dir / "napcat.shell.zip",
                self.plugin_dir / filename,
                self.plugin_dir / "napcat.shell.zip",
            ]:
                if local_zip.exists():
                    self.log_lines.append(f"[download] 发现本地压缩包: {local_zip}")
                    ok = await self._extract_napcat(local_zip)
                    if ok:
                        self.download_state["phase"] = "done"
                        self.download_state["percent"] = 100
                        self.log_lines.append("[download] ✔ 本地压缩包解压成功")
                    else:
                        self.download_state["phase"] = "failed"
                        self.log_lines.append("[download] ✘ 本地压缩包解压失败")
                    return ok

            # 固定版本：直接使用本仓库 release 资产，并附带固定 SHA256 基准
            self.log_lines.append(f"[download] 目标版本: {version}（单一稳定版本）")
            rel = await self._resolve_napcat_release(version)
            tag = rel.get("tag") or version
            official_zip = (
                rel.get("zip_url")
                or f"{NAPCAT_RELEASE_BASE}/{NAPCAT_PINNED_RELEASE_TAG}/{filename}"
            )
            expected_sha = (rel.get("sha256") or "").lower() or None
            self.log_lines.append(f"[download] 目标版本: {tag}（固定稳定版）")
            if expected_sha:
                self.log_lines.append(
                    f"[download] 校验基准 SHA256: {expected_sha[:16]}..."
                )
            else:
                self.log_lines.append(
                    "[download] ⚠ 未配置 SHA256 基准，将仅做 zip 完整性校验"
                )

            user_mirror = (
                self.plugin.config.get("napcat_download_mirror") or ""
            ).strip()
            prefixes: List[str] = []
            if user_mirror:
                prefixes.append(user_mirror)
            for m in NAPCAT_MIRROR_CANDIDATES:
                if m not in prefixes:
                    prefixes.append(m)

            urls: List[Tuple[str, str]] = []
            for p in prefixes:
                urls.append((f"{p.rstrip('/')}/{official_zip}", p))
            urls.append((official_zip, "official"))

            download_path = self.napcat_dir / filename
            self.download_state["total_mirrors"] = len(urls)

            for idx, (url, label) in enumerate(urls, 1):
                self.log_lines.append(f"[download] [{idx}/{len(urls)}] 尝试: {label}")
                self.download_state["current_mirror"] = label
                self.download_state["current_index"] = idx
                # 先严格校验证书；镜像证书异常时才降级重试，且下载结果仍需
                # 通过 SHA256 或 ZIP 完整性校验才算成功。
                ok, err = await self._download_mirror_file(
                    url, download_path, strict=True
                )
                if (
                    not ok
                    and label != "official"
                    and any(k in err for k in ("SSL", "Cert", "certificate", "CERT"))
                ):
                    self.log_lines.append(
                        f"[download] [{idx}/{len(urls)}] {label} TLS 校验失败({err})，降级重试（仍会校验哈希）"
                    )
                    ok, err = await self._download_mirror_file(
                        url, download_path, strict=False
                    )
                if not ok:
                    self.log_lines.append(
                        f"[download] [{idx}/{len(urls)}] {label} 失败: {err}"
                    )
                    try:
                        if download_path.exists():
                            download_path.unlink()
                    except Exception:
                        pass
                    continue

                # ---- SHA256 校验（防中间人投毒）----
                if expected_sha:
                    actual_sha = self._sha256_file(download_path)
                    if actual_sha != expected_sha:
                        self.log_lines.append(
                            f"[download] [{idx}/{len(urls)}] ✘ SHA256 不匹配（来源 {label}），疑似被篡改，丢弃"
                        )
                        try:
                            download_path.unlink()
                        except Exception:
                            pass
                        continue
                    self.log_lines.append(
                        f"[download] [{idx}/{len(urls)}] SHA256 校验通过"
                    )
                else:
                    # 无官方哈希时，至少做 zip 结构完整性测试
                    try:
                        with zipfile.ZipFile(download_path) as zf:
                            bad = zf.testzip()
                        if bad is not None:
                            self.log_lines.append(
                                f"[download] [{idx}/{len(urls)}] ✘ zip 损坏: {bad}"
                            )
                            try:
                                download_path.unlink()
                            except Exception:
                                pass
                            continue
                    except Exception as e:
                        self.log_lines.append(
                            f"[download] [{idx}/{len(urls)}] ✘ 非有效 zip: {e}"
                        )
                        try:
                            download_path.unlink()
                        except Exception:
                            pass
                        continue

                success = await self._extract_napcat(download_path)
                if success:
                    try:
                        download_path.unlink()
                    except Exception:
                        pass
                    self.download_state["phase"] = "done"
                    self.download_state["percent"] = 100
                    self.log_lines.append(
                        f"[download] ✔ 下载并解压成功（版本 {tag}，来源: {label}）"
                    )
                    return True
                try:
                    if download_path.exists():
                        download_path.unlink()
                except Exception:
                    pass

            self.log_lines.append("[download] ✔所有镜像均失败")
            self.download_state["phase"] = "failed"
            return False
        finally:
            self._downloading = False
            self.download_state["downloading"] = False

    # ---------- LinuxQQ ----------

    def _build_linuxqq_candidate_urls(self) -> List[Tuple[str, str]]:
        """QQ deb 候选源：先套用户配置和内置加速镜像，最后回退 GitHub 直链。"""
        candidates: List[Tuple[str, str]] = []
        seen = set()

        def add(u: str, label: str):
            if u and u not in seen:
                seen.add(u)
                candidates.append((u, label))

        user_mirror = (self.plugin.config.get("napcat_download_mirror") or "").strip()
        mirror_order: List[str] = []
        if user_mirror:
            mirror_order.append(user_mirror)
        for m in NAPCAT_MIRROR_CANDIDATES:
            if m not in mirror_order:
                mirror_order.append(m)

        for raw in LINUXQQ_DEB_URLS:
            if "github.com/" in raw or "githubusercontent.com/" in raw:
                for m in mirror_order:
                    add(f"{m.rstrip('/')}/{raw}", m)
                add(raw, "nc-go-releases")
            else:
                add(raw, "qq-cdn")
        return candidates

    async def _purge_linuxqq(self, pw: str = "") -> None:
        if not pw or not shutil.which("sudo"):
            return
        await self._sudo_warm_async(pw)
        for args in (["dpkg", "-r", "linuxqq"], ["dpkg", "--purge", "linuxqq"]):
            self.log_lines.append(f"[qq-compat] 执行: sudo {' '.join(args)}")
            try:
                code, text = await linux_tools.run_sudo(
                    self.plugin, args, pw, timeout=180
                )
                for ln in (text or "").splitlines()[-5:]:
                    if ln.strip():
                        self.log_lines.append(f"[qq-compat] {ln.strip()}")
                if code != 0:
                    self.log_lines.append(f"[qq-compat] ⚠ 返回码 {code}")
            except Exception as e:
                self.log_lines.append(f"[qq-compat] ⚠dpkg 卸载异常: {e}")

    async def ensure_linux_qq_compatible(self, pw: str = "") -> bool:
        cur_ver = get_linux_qq_version()
        cur_code = get_linux_qq_build_code()

        if is_qq_installed() and is_linux_qq_version_compatible():
            self.log_lines.append(
                f"[qq-compat] ✔当前 QQ {cur_ver} (build {cur_code}) "
                f"在支持范围 [{NAPCAT_SUPPORTED_QQ_MIN}, {NAPCAT_SUPPORTED_QQ_MAX}] 内，跳过"
            )
            return True

        if is_qq_installed():
            self.log_lines.append(
                f"[qq-compat] ⚠当前 QQ {cur_ver} (build {cur_code}) 不兼容："
                f"PacketBackend 要求 build ∈[{NAPCAT_SUPPORTED_QQ_MIN}, {NAPCAT_SUPPORTED_QQ_MAX}]"
            )
            self.log_lines.append(
                f"[qq-compat] 将自动卸载并安装推荐版本 {RECOMMENDED_LINUXQQ_VERSION}"
            )
            await self._purge_linuxqq(pw)
            if is_qq_installed():
                self.log_lines.append(
                    "[qq-compat] ⚠purge 后仍检测到 QQ，可能卸载失败，继续尝试安装"
                )
        else:
            self.log_lines.append("[qq-compat] 未检测到 LinuxQQ，准备安装推荐版本 ...")

        for stale in list(self.napcat_dir.glob("linuxqq*.deb")) + list(
            self.napcat_dir.glob("QQ*.deb")
        ):
            try:
                self.log_lines.append(f"[qq-compat] 移除旧 deb 缓存: {stale.name}")
                stale.unlink()
            except Exception:
                pass

        ok = await self.ensure_linux_qq(pw)
        if not ok:
            return False

        new_ver = get_linux_qq_version()
        new_code = get_linux_qq_build_code()
        if is_linux_qq_version_compatible():
            self.log_lines.append(
                f"[qq-compat] ✔ 安装完成，当前 QQ {new_ver} (build {new_code}) 已兼容"
            )
            return True
        self.log_lines.append(
            f"[qq-compat] ✘ 安装后 QQ {new_ver} (build {new_code}) 仍不兼容，"
            f"请手动下载 build ∈ [{NAPCAT_SUPPORTED_QQ_MIN}, {NAPCAT_SUPPORTED_QQ_MAX}] "
            f"的 deb 放到: {self.napcat_dir}/"
        )
        return False

    async def ensure_linux_qq(self, pw: str = "") -> bool:
        if is_qq_installed():
            self.log_lines.append("[qq-install] ✔LinuxQQ 已安装，跳过")
            return True

        self.log_lines.append(
            f"[qq-install] 开始安装 LinuxQQ（目标版本 {RECOMMENDED_LINUXQQ_VERSION}）..."
        )

        if not pw:
            self.log_lines.append("[qq-install] ✘ 未提供 sudo 密码，无法安装 QQ")
            return False
        if not shutil.which("sudo"):
            self.log_lines.append("[qq-install] ✘ 系统无 sudo 命令")
            return False

        deb_path = self.napcat_dir / "linuxqq.deb"
        downloaded = False

        manual = list(self.napcat_dir.glob("linuxqq*.deb")) + list(
            self.napcat_dir.glob("QQ*.deb")
        )
        if manual:
            for m in manual:
                if not await self._validate_deb(m):
                    self.log_lines.append(f"[qq-install] ⚠ 本地 deb 无效: {m}，忽略")
                    continue
                ok_build, ver_str, build_code = is_deb_build_compatible(m)
                if ok_build:
                    deb_path = m
                    self.log_lines.append(
                        f"[qq-install] ✔使用本地 deb: {deb_path} "
                        f"(version={ver_str}, build={build_code})"
                    )
                    downloaded = True
                    break
                else:
                    self.log_lines.append(
                        f"[qq-install] ⚠ 本地 deb 的 build 不兼容，跳过: "
                        f"{m.name} (version={ver_str}, build={build_code})"
                    )

        if not downloaded:
            candidates = self._build_linuxqq_candidate_urls()
            total_urls = len(candidates)
            self.download_state["downloading"] = True
            self.download_state["phase"] = "downloading"
            self.download_state["message"] = "正在下载 LinuxQQ"
            self.download_state["current_mirror"] = "下载 LinuxQQ"
            self.download_state["total_mirrors"] = total_urls
            self.download_state["percent"] = 0

            for idx, (url, label) in enumerate(candidates, 1):
                short = url[:90] + ("..." if len(url) > 90 else "")
                self.log_lines.append(
                    f"[qq-install] [{idx}/{total_urls}] 尝试 ({label}): {short}"
                )
                self.download_state["current_index"] = idx
                self.download_state["current_mirror"] = (
                    f"LinuxQQ ({idx}/{total_urls}) - {label}"
                )
                try:
                    if deb_path.exists():
                        try:
                            deb_path.unlink()
                        except Exception:
                            pass
                except Exception:
                    pass

                ok = await self._download_file(
                    url,
                    deb_path,
                    connect_timeout=15,
                    read_timeout=60,
                    progress_label=f"LinuxQQ ({idx}/{total_urls})",
                    progress_index=idx,
                    progress_total=total_urls,
                    max_time=900,
                )
                if not ok:
                    continue
                if not deb_path.exists() or deb_path.stat().st_size < 1024:
                    self.log_lines.append(
                        f"[qq-install] [{idx}/{total_urls}] ✔文件过小"
                    )
                    continue
                if not await self._validate_deb(deb_path):
                    self.log_lines.append(
                        f"[qq-install] [{idx}/{total_urls}] ✘ 不是有效 deb，换下一个"
                    )
                    try:
                        deb_path.unlink()
                    except Exception:
                        pass
                    continue

                ok_build, ver_str, build_code = is_deb_build_compatible(deb_path)
                if not ok_build:
                    if ver_str is None:
                        self.log_lines.append(
                            f"[qq-install] [{idx}/{total_urls}] ✘ 无法读取 deb 版本，换下一个"
                        )
                    else:
                        self.log_lines.append(
                            f"[qq-install] [{idx}/{total_urls}] ✘ deb 的 build 不兼容，"
                            f"跳过: version={ver_str} build={build_code}"
                        )
                    try:
                        deb_path.unlink()
                    except Exception:
                        pass
                    continue

                size_mb = deb_path.stat().st_size / 1024 / 1024
                self.log_lines.append(
                    f"[qq-install] [{idx}/{total_urls}] ✔下载成功 "
                    f"({size_mb:.1f} MB, version={ver_str}, build={build_code})"
                )
                downloaded = True
                break

            self.download_state["downloading"] = False

        if not downloaded:
            self.log_lines.append(
                "[qq-install] ✘ 所有 LinuxQQ 下载源均失败或均不兼容。"
                "请手动下载 build 号 ∈ ["
                f"{NAPCAT_SUPPORTED_QQ_MIN}, {NAPCAT_SUPPORTED_QQ_MAX}] 的 deb 放到: "
                + str(self.napcat_dir)
            )
            self.log_lines.append("[qq-install] 手动下载地址（浏览器打开，任选其一）：")
            self.log_lines.append(
                "[qq-install]   https://github.com/shou-lu/NC-Go/releases"
            )
            self.log_lines.append(
                "[qq-install]   https://github.com/Rodert/qq-versions/releases"
            )
            self.download_state["phase"] = "failed"
            self.download_state["message"] = "LinuxQQ 下载失败"
            return False

        self.download_state["phase"] = "extracting"
        self.download_state["message"] = "正在安装 LinuxQQ"
        self.download_state["current_mirror"] = "安装 LinuxQQ"
        self.download_state["percent"] = 0

        if not await self._sudo_warm_async(pw):
            self.log_lines.append("[qq-install] ✔sudo 密码验证失败")
            self.download_state["phase"] = "failed"
            return False

        try:
            self.log_lines.append("[qq-install] 执行: sudo apt-get update")
            await linux_tools.run_sudo(
                self.plugin, ["apt-get", "update"], pw, timeout=300
            )

            self.log_lines.append(f"[qq-install] 执行: sudo dpkg -i {deb_path.name}")
            dpkg_rc, text = await linux_tools.run_sudo(
                self.plugin, ["dpkg", "-i", str(deb_path)], pw, timeout=300
            )
            for ln in (text or "").splitlines()[-8:]:
                if ln.strip():
                    self.log_lines.append(f"[qq-install] {ln.strip()}")

            if dpkg_rc != 0:
                self.log_lines.append(
                    "[qq-install] dpkg 返回非 0，执行 apt-get -f install -y 补依赖 ..."
                )
                rc2, text = await linux_tools.run_sudo(
                    self.plugin,
                    [
                        "env",
                        "DEBIAN_FRONTEND=noninteractive",
                        "apt-get",
                        "-f",
                        "install",
                        "-y",
                    ],
                    pw,
                    timeout=600,
                )
                for ln in (text or "").splitlines()[-8:]:
                    if ln.strip():
                        self.log_lines.append(f"[qq-install] {ln.strip()}")
                if rc2 != 0:
                    self.log_lines.append(
                        "[qq-install] ⚠ apt-get -f install 未成功，继续检测安装结果"
                    )

            if is_qq_installed():
                installed_ver = get_linux_qq_version()
                installed_code = get_linux_qq_build_code()
                self.log_lines.append(
                    f"[qq-install] ✔LinuxQQ 安装成功: {installed_ver} (build {installed_code})"
                )
                try:
                    deb_path.unlink()
                except Exception:
                    pass
                self.download_state["phase"] = "done"
                self.download_state["downloading"] = False
                self.download_state["percent"] = 100
                self.download_state["current_mirror"] = ""
                self.download_state["message"] = "LinuxQQ 已安装"
                return True
            else:
                self.log_lines.append("[qq-install] ✔安装后仍未检测到 /opt/QQ/qq")
                self.download_state["phase"] = "failed"
                self.download_state["downloading"] = False
                self.download_state["message"] = "LinuxQQ 安装失败"
                return False
        finally:
            pass

    # ---------- Linux 本地安装（不再下install.sh----------

    async def _backup_inner_napcat_if_needed(self) -> bool:
        inner = self.napcat_dir / "napcat"
        if not inner.exists():
            return True
        try:
            has_content = any(inner.iterdir())
        except Exception:
            has_content = False
        if not has_content:
            return True

        if self._is_new_style_install(inner) or self._is_new_style_install(
            self.napcat_dir
        ):
            self.log_lines.append(f"[install] {inner} 已包含 launcher，跳过备份")
            return True

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak = self.napcat_dir / f"napcat.bak.{ts}"
        try:
            shutil.move(str(inner), str(bak))
            self.log_lines.append(
                f"[install] ⚠检测到 {inner} 已存在且不为空，已备份为 {bak.name}"
            )
            return True
        except Exception as e:
            self.log_lines.append(f"[install] ⚠备份 {inner} 失败: {e}")
            try:
                shutil.rmtree(inner)
                self.log_lines.append(f"[install] ✔ 已删除 {inner}")
                return True
            except Exception as e2:
                self.log_lines.append(f"[install] ✔删除 {inner} 也失败: {e2}")
                self.log_lines.append("[install] 请手动执行：")
                self.log_lines.append(f"[install]   rm -rf {inner}")
                self.log_lines.append("[install] 或带 sudo：")
                self.log_lines.append(f"[install]   sudo rm -rf {inner}")
                return False

    async def install_linux_napcat(
        self, version: Optional[str] = None, sudo_password: str = ""
    ) -> bool:
        """Linux native 一键安装（与官方 NapCat-Installer 对齐）：
        装 QQ -> 装依赖 -> 下载 NapCat.Shell.zip(SHA256) -> 解压
        -> 写 resources/app/loadNapCat.js -> 改 QQ package.json 的 main -> 生成 launcher.sh。
        不编译 .so，也不创建任何 napcat/napcat.mjs 软链接。sudo 密码仅在本次调用内使用。
        """
        pw = (sudo_password or "").strip()
        self.napcat_dir.mkdir(parents=True, exist_ok=True)
        self._reset_download_state()
        self.download_state["downloading"] = True
        self.download_state["phase"] = "downloading"
        self.download_state["message"] = "正在准备 Linux 安装"
        self.download_state["current_mirror"] = "准备中"

        # 1) 校验系统 LinuxQQ（dpkg -i，需sudo；不兼容则自purge 后装推荐版）
        try:
            ok_qq = await self.ensure_linux_qq_compatible(pw)
        except Exception as e:
            self.log_lines.append(f"[install] ✔LinuxQQ 安装异常: {e}")
            self.download_state["phase"] = "failed"
            self.download_state["downloading"] = False
            self.download_state["message"] = f"LinuxQQ 安装失败: {e}"
            return False
        if not ok_qq:
            self.log_lines.append("[install] ✔LinuxQQ 未就绪，中止 NapCat 安装")
            self.download_state["phase"] = "failed"
            self.download_state["downloading"] = False
            self.download_state["message"] = "LinuxQQ 未就绪"
            return False

        # 1.5) 确保全套系统依赖（已装的 apt 会快速跳过）
        self.log_lines.append("[install] 检查系统依赖 ...")
        if pw and await self._sudo_warm_async(pw):
            code, out = await linux_tools.run_sudo(
                self.plugin,
                [
                    "env",
                    "DEBIAN_FRONTEND=noninteractive",
                    "apt-get",
                    "install",
                    "-y",
                    *LINUX_RUNTIME_DEPS,
                ],
                pw,
                timeout=600,
            )
            if code == 0:
                self.log_lines.append("[install] ✔系统依赖就绪")
            else:
                self.log_lines.append(f"[install] ⚠依赖安装返回非零: {out[-200:]}")
        else:
            self.log_lines.append("[install] ⚠ 无 sudo 密码，跳过依赖自动安装")

        # 2) 清理旧目录
        if not await self._backup_inner_napcat_if_needed():
            self.download_state["phase"] = "failed"
            self.download_state["downloading"] = False
            self.download_state["message"] = "无法清理旧的 napcat 目录"
            return False

        # 3) 按安装方式获取 NapCat 程序文件
        #    - prebuilt（默认）：下载固定 NapCat.Shell.zip + SHA256 校验 + 解压
        #    - source（可选）：下载固定源码包，本机用 Node + pnpm 自编译
        if self._install_mode() == INSTALL_MODE_SOURCE:
            self.log_lines.append(
                "[install] 安装方式：本地源码自编译（固定源码包，含 SHA256 校验）..."
            )
            try:
                ok_zip = await self.build_napcat_from_source(pw)
            except Exception as e:
                self.log_lines.append(f"[install] ✔NapCat 源码自编译异常: {e}")
                self.download_state["phase"] = "failed"
                self.download_state["downloading"] = False
                self.download_state["message"] = f"源码自编译失败: {e}"
                return False
            if not ok_zip:
                self.log_lines.append("[install] ✔NapCat 源码自编译失败")
                self.download_state["phase"] = "failed"
                self.download_state["downloading"] = False
                self.download_state["message"] = (
                    self.download_state.get("message") or "源码自编译失败"
                )
                return False
        else:
            self.log_lines.append(
                "[install] 开始下载 NapCat.Shell.zip（固定 4.18.5 稳定版，含 SHA256 校验）..."
            )
            try:
                ok_zip = await self.download_napcat(version=version)
            except Exception as e:
                self.log_lines.append(f"[install] ✔NapCat 下载异常: {e}")
                self.download_state["phase"] = "failed"
                self.download_state["downloading"] = False
                self.download_state["message"] = f"NapCat 下载失败: {e}"
                return False
            if not ok_zip:
                self.log_lines.append("[install] ✔NapCat.Shell.zip 下载/校验失败")
                self.download_state["phase"] = "failed"
                self.download_state["downloading"] = False
                self.download_state["message"] = "NapCat 下载或 SHA256 校验失败"
                return False

        # 4) 写入 QQ 注入入口：官方方案是 resources/app/loadNapCat.js +
        #    package.json main 指向它，不再使用 LD_PRELOAD/.so
        self.log_lines.append("[install] 正在写入 QQ 注入入口（loadNapCat.js）...")
        try:
            ok_inject = await self._ensure_qq_loader(pw, self.napcat_dir / "napcat.mjs")
        except Exception as e:
            self.log_lines.append(f"[install] ✔写入注入入口异常: {e}")
            ok_inject = False
        if not ok_inject:
            self.download_state["phase"] = "failed"
            self.download_state["downloading"] = False
            self.download_state["message"] = "QQ 注入入口写入失败"
            return False

        # 5) 校验结构：launcher.sh + napcat.mjs
        ok = self._is_new_style_install(self.napcat_dir)
        if ok:
            self.log_lines.append(
                "[install] ✔安装完成（launcher.sh + napcat.mjs + loadNapCat.js 已就位）"
            )
            self.download_state["phase"] = "done"
            self.download_state["downloading"] = False
            self.download_state["percent"] = 100
            self.download_state["current_mirror"] = ""
            self.download_state["message"] = "安装完成"
        else:
            self.log_lines.append("[install] ✔安装后未找到 launcher.sh / napcat.mjs")
            self.download_state["phase"] = "failed"
            self.download_state["downloading"] = False
            self.download_state["message"] = "安装后未找到启动器"
        return ok

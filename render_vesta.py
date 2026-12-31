import asyncio
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Optional

import numpy as np
from nonebot.log import logger

from .config import config
from .mp_api import get_cif


def compute_vesta_rotation(structure, view: str):
    h, k, l = int(view[0]), int(view[1]), int(view[2])

    # pymatgen 的 lattice.matrix 行向量为 a, b, c
    lat = np.array(structure.lattice.matrix)
    # 倒格基：列向量为 a*, b*, c*
    recip = np.linalg.inv(lat).T

    # (hkl) 晶面法线方向在笛卡尔坐标中的向量
    normal = h * recip[:, 0] + k * recip[:, 1] + l * recip[:, 2]
    norm = np.linalg.norm(normal)
    if norm < 1e-12:
        return 0.0, 0.0, 0.0
    vx, vy, vz = normal / norm

    # 步骤 1：绕 x 轴旋转 a，使 vy -> 0
    a = float(np.degrees(np.arctan2(vy, vz)))

    # 步骤 2：绕 y 轴旋转 b，使 vx -> 0
    v_z_after_x = float(np.sqrt(vy ** 2 + vz ** 2))
    b = float(np.degrees(np.arctan2(-vx, v_z_after_x)))

    return a, b, 0.0


def _is_executable(path: str) -> bool:
    return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)


def resolve_vesta_exec(configured: str = "") -> Optional[str]:
    """定位 VESTA 可执行文件。

    支持直接填写可执行文件、填写安装目录（如 /opt/VESTA），或只写
    命令名（依赖 PATH）。Linux 上同时兼容 VESTA / VESTA-gui 两种命名。
    """
    candidates: list[str] = []
    value = (configured or "").strip()
    if value:
        expanded = os.path.expanduser(value)
        if os.path.isdir(expanded):
            candidates.extend(
                os.path.join(expanded, name)
                for name in ("VESTA", "VESTA-gui", "vesta", "vesta-gui")
            )
        else:
            candidates.append(expanded)
    candidates.extend(["VESTA", "vesta", "VESTA-gui", "vesta-gui"])

    for candidate in candidates:
        expanded = os.path.expanduser(candidate)
        if os.path.dirname(expanded):
            if _is_executable(expanded):
                return os.path.abspath(expanded)
            continue
        found = shutil.which(expanded)
        if found:
            return found
    return None


def _prepare_launch(
    vesta_exec: str, args: list[str]
) -> tuple[Optional[list[str]], dict[str, str], Optional[str]]:
    """组装启动命令与运行环境。

    无桌面的 Linux 服务器没有 DISPLAY，VESTA 的 -export_img 属于需要图形
    窗口的命令，因此自动用 xvfb-run 提供虚拟 X11，并启用 Mesa 软件渲染。
    """
    env = os.environ.copy()
    command = [vesta_exec, *args]
    error: Optional[str] = None

    if sys.platform.startswith("linux"):
        # 官方 Linux 包把 libVESTA.so 放在可执行文件旁边。
        exe_dir = os.path.dirname(os.path.realpath(vesta_exec))
        ld_paths = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
        if exe_dir and exe_dir not in ld_paths:
            env["LD_LIBRARY_PATH"] = ":".join([exe_dir, *ld_paths])

        if not env.get("DISPLAY"):
            xvfb_run = shutil.which("xvfb-run")
            if not xvfb_run:
                error = (
                    "未检测到 DISPLAY 且找不到 xvfb-run，无法在无桌面环境导出图片；"
                    "请安装 xvfb（apt install xvfb xauth x11-xkb-utils xkb-data）"
                )
                return None, env, error
            command = [
                xvfb_run,
                "-a",
                "-s",
                "-screen 0 1600x1200x24",
                *command,
            ]
            env.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")

    return command, env, error


def _stop_process(proc: subprocess.Popen) -> None:
    """结束 VESTA 及其子进程（xvfb-run 会额外拉起 Xvfb）。"""
    if proc.poll() is not None:
        return

    if os.name == "posix":
        try:
            # Popen 使用了 start_new_session=True，进程组 ID 即 pid。
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.warning("VESTA 进程在强制结束后仍未退出")
    else:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _file_size(path: str) -> int:
    try:
        return os.path.getsize(path) if os.path.exists(path) else 0
    except OSError:
        return 0


def _sync_render_vesta(
    cif_path: str,
    output_png: str,
    view: Optional[str] = None,
    vesta_exec: str = "VESTA",
) -> bool:
    from pymatgen.core import Structure

    resolved = resolve_vesta_exec(vesta_exec)
    if not resolved:
        logger.error(
            "VESTA 可执行文件未找到（VESTA_EXEC={!r}）。"
            "Debian 上请设置 VESTA_EXEC=/opt/VESTA/VESTA 并确认有执行权限。",
            vesta_exec,
        )
        return False

    args = ["-open", cif_path]

    if view:
        try:
            structure = Structure.from_file(cif_path)
            rx, ry, rz = compute_vesta_rotation(structure, view)
            logger.info(
                f"(hkl)={view} 计算得到的旋转角: "
                f"rotate_x={rx:.3f}°, rotate_y={ry:.3f}°, rotate_z={rz:.3f}°"
            )
            args += ["-rotate_x", f"{rx:.3f}", "-rotate_y", f"{ry:.3f}"]
            if abs(rz) > 1e-3:
                args += ["-rotate_z", f"{rz:.3f}"]
        except Exception as e:
            logger.opt(exception=e).error("计算投影角度失败")
            return False

    args += ["-export_img", output_png, "-close"]

    command, env, error = _prepare_launch(resolved, args)
    if error or command is None:
        logger.error(error or "VESTA 启动参数生成失败")
        return False

    popen_kwargs: dict = {}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True

    proc: Optional[subprocess.Popen] = None
    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            **popen_kwargs,
        )

        deadline = time.monotonic() + max(int(config.image_timeout), 1)
        last_size = -1
        stable_checks = 0

        while time.monotonic() < deadline:
            size = _file_size(output_png)
            if size > 0:
                # 等到文件大小连续两次不变，避免读到还没写完的 PNG。
                if size == last_size:
                    stable_checks += 1
                else:
                    last_size = size
                    stable_checks = 0
                if stable_checks >= 1:
                    logger.info(
                        f"VESTA 图片已生成: {output_png}，正在终止进程..."
                    )
                    _stop_process(proc)
                    return True

            if proc.poll() is not None:
                logger.warning(
                    "VESTA 进程提前退出（returncode={}），未生成 {}",
                    proc.returncode,
                    output_png,
                )
                return False

            time.sleep(0.5)

        logger.warning(f"VESTA 图片生成超时: {output_png}")
        _stop_process(proc)
        return False

    except FileNotFoundError:
        logger.error(f"VESTA 可执行文件未找到: {resolved}")
        return False
    except Exception as e:
        logger.opt(exception=e).error("VESTA 渲染失败")
        return False
    finally:
        if proc is not None and proc.poll() is None:
            _stop_process(proc)


async def render_crystal_vesta(
    material_id: str,
    view: Optional[str] = None,
) -> Optional[str]:
    cif_text = await get_cif(material_id)
    if cif_text is None:
        return None

    tmpdir = tempfile.mkdtemp(prefix="mp_vesta_")
    cif_path = os.path.join(tmpdir, f"{material_id}.cif")
    png_path = os.path.join(tmpdir, f"{material_id}.png")

    with open(cif_path, "w", encoding="utf-8") as f:
        f.write(cif_text)

    success = await asyncio.to_thread(
        _sync_render_vesta,
        cif_path,
        png_path,
        view,
        config.vesta_exec or "VESTA",
    )

    if success and os.path.exists(png_path):
        return png_path

    shutil.rmtree(tmpdir, ignore_errors=True)
    return None

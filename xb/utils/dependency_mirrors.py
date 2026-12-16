"""xb 和生成项目共用的依赖源选择。只给安装子进程传环境变量，不写用户配置。"""

import os
import re
import shutil
import subprocess
import time
import urllib.request
from concurrent import futures

UV_MIRRORS = (
    ("aliyun", "https://mirrors.aliyun.com/pypi/simple"),
    ("huawei", "https://mirrors.huaweicloud.com/repository/pypi/simple"),
    ("tencent", "https://mirrors.cloud.tencent.com/pypi/simple"),
    ("lzu", "https://mirrors.lzu.edu.cn/pypi/web/simple"),
    ("sjtu", "https://mirror.sjtu.edu.cn/pypi/web/simple"),
    ("ustc", "https://mirrors.ustc.edu.cn/pypi/web/simple"),
    ("pku", "https://mirrors.pku.edu.cn/pypi/web/simple"),
    ("tuna", "https://pypi.tuna.tsinghua.edu.cn/simple"),
    ("bfsu", "https://mirrors.bfsu.edu.cn/pypi/web/simple"),
    ("pypi", "https://pypi.org/simple"),
)


def _probe_mirror(url: str) -> float:
    request = urllib.request.Request(f"{url}/click/", headers={"User-Agent": "uv-mirror-probe"})
    start = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=6) as response:
            if response.status == 200:
                return time.monotonic() - start
    except (OSError, ValueError):
        pass
    return float("inf")


def uv_mirror_fastest() -> dict[str, str]:
    if any(os.environ.get(k) for k in ("UV_DEFAULT_INDEX", "UV_INDEX_URL", "UV_OFFLINE")):
        return {}
    with futures.ThreadPoolExecutor(max_workers=len(UV_MIRRORS)) as pool:
        times = pool.map(_probe_mirror, (url for _, url in UV_MIRRORS))
        seconds, (name, url) = min(zip(times, UV_MIRRORS, strict=True))
    if seconds == float("inf"):
        print("没找到可用的镜像，继续使用原来的 Python 下载源。")
        return {}
    print(f"这次安装 Python 依赖使用 {name} 镜像，测速用时 {seconds:.2f} 秒。")
    return {"UV_DEFAULT_INDEX": url}


def _pick_fastest_from_nrm_output(output: str) -> tuple[str, int | None]:
    best_name, best_ms = "", None
    for line in output.splitlines():
        match = re.match(r"^\s*\*?\s*(\S+)\s+-+\s+(\d+)\s+ms\b(.*)$", line)
        if not match or "Fetch error" in match.group(3):
            continue
        elapsed = int(match.group(2))
        if best_ms is None or elapsed < best_ms:
            best_name, best_ms = match.group(1), elapsed
    return best_name, best_ms


def npm_mirror_env() -> dict[str, str]:
    nrm = shutil.which("nrm")
    if not nrm or any(k.lower() == "npm_config_registry" for k in os.environ):
        return {}
    try:
        def query(command):
            return subprocess.run(
                [nrm, command], capture_output=True, text=True, timeout=180, check=True
            ).stdout

        name, _ = _pick_fastest_from_nrm_output(query("test"))
        if name:
            match = re.search(rf"^\s*\*?\s*{re.escape(name)}\s+-+\s+(https://\S+)", query("ls"), re.M)
            if match:
                print(f"这次安装前端依赖使用 {name} 镜像。")
                return {"npm_config_registry": match[1]}
    except (OSError, subprocess.SubprocessError, UnicodeError):
        print("网络测速没有完成，继续使用原来的 npm 下载源。")
    return {}

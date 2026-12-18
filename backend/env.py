# -*- coding: utf-8 -*-
"""运行环境与模型管理。

依赖装进数据卷的 `deps/<py-platform>/`，模型放 `models/<name>/`；
工具包本身不带 wheels、不带模型。模型下载直接用标准库走 Hugging Face 兼容镜像
（默认 hf-mirror.com），不依赖 huggingface_hub / Xet 通道，装依赖前后都能用。
"""
import json
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import tasks as _tasks
from .tasks import Cancelled

DEFAULT_HF_ENDPOINT = "https://hf-mirror.com"
USER_AGENT = "mybooks-audiobook-srt/0.1"
REQUIRED_MODEL_FILES = ("config.json", "model.bin", "tokenizer.json")
VOCAB_FILES = ("vocabulary.txt", "vocabulary.json")
# faster-whisper 1.2.1 仍调用 av.open(..., metadata_errors="ignore")；
# PyAV 19 移除了该参数（报 open() got an unexpected keyword argument）。
AV_MIN_MAJOR = 16
AV_MAX_MAJOR = 18

MODEL_CATALOG = {
    "tiny": {
        "repo": "Systran/faster-whisper-tiny",
        "size": 75 * 1000 * 1000,
        "label": "tiny",
        "note": "只用于验证链路，质量差",
    },
    "base": {
        "repo": "Systran/faster-whisper-base",
        "size": 145 * 1000 * 1000,
        "label": "base",
        "note": "质量一般",
    },
    "small": {
        "repo": "Systran/faster-whisper-small",
        "size": 486 * 1000 * 1000,
        "label": "small",
        "note": "ARM CPU 日常推荐",
    },
    "medium": {
        "repo": "Systran/faster-whisper-medium",
        "size": 1530 * 1000 * 1000,
        "label": "medium",
        "note": "质量更好，速度更慢",
    },
    "large-v3": {
        "repo": "Systran/faster-whisper-large-v3",
        "size": 3090 * 1000 * 1000,
        "label": "large-v3",
        "note": "中文质量最好，ARM CPU 可能慢于实时",
    },
}
DEFAULT_MODEL = "small"

_CHUNK = 1024 * 1024
_probe_cache = {}
_probe_lock = threading.Lock()
_interpreter_cache = {}
_interpreter_lock = threading.Lock()
_INTERPRETER_ERROR_TTL = 30.0
_CHILD_ENV_STRIP = (
    "_PYI_", "PYINSTALLER_RESET_ENVIRONMENT", "PYTHONHOME", "PYTHONPATH",
)
# 桌面冻结后端运行时会为自身设置动态库搜索路径；独立的 tool-python 不应继承，
# 否则 pip 安装的 manylinux wheel 可能误加载后端 _internal 里的同名库。
_LOADER_ENV_STRIP = (
    "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FALLBACK_LIBRARY_PATH",
    "LD_PRELOAD", "DYLD_INSERT_LIBRARIES",
)


class EnvError(RuntimeError):
    pass


def _check_cancel(op):
    if op is not None and op.is_cancelled():
        raise Cancelled("已取消")


def _windows_no_window():
    """Windows 无控制台进程里起子进程（pip/probe/worker）时避免弹黑框。"""
    if os.name != "nt":
        return {}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def _uses_bundled_python(environ):
    return bool(
        str(environ.get("MYBOOKS_TOOL_PYTHON") or "").strip()
        or environ.get("MYBOOKS_DESKTOP") == "1"
    )


def _child_env(base=None):
    """给工具子进程的干净环境：剥离宿主 PyInstaller 标记与 Python 路径污染。

    桌面态（``MYBOOKS_DESKTOP``/``MYBOOKS_TOOL_PYTHON``）额外剥离 PyInstaller 注入的
    动态库搜索/预加载变量，避免污染随包工具 Python 及其依赖；容器/源码态保留用户
    原有环境。统一禁用字节码写入，避免在只读安装目录里尝试写 ``__pycache__`` 或
    改动已签名的 macOS 应用包。
    """
    env = dict(os.environ if base is None else base)
    strip_loader = _uses_bundled_python(env)
    for key in list(env):
        if key.startswith("_PYI_") or key in _CHILD_ENV_STRIP:
            env.pop(key, None)
        elif strip_loader and key in _LOADER_ENV_STRIP:
            env.pop(key, None)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def python_executable():
    """实际使用的 Python 解释器。

    桌面版后端是 PyInstaller 冻结 exe（``sys.executable`` 不是 Python），宿主通过
    ``MYBOOKS_TOOL_PYTHON`` 指向随包独立解释器；容器/开发态未设置时回退当前进程
    解释器，行为与旧版一致。读入时统一去引号/展开 ~/转绝对路径，避免 worker 的
    cwd 与后端不同导致相对路径失效。
    """
    explicit = str(os.environ.get("MYBOOKS_TOOL_PYTHON") or "").strip()
    if len(explicit) >= 2 and explicit[0] == explicit[-1] and explicit[0] in ("'", '"'):
        explicit = explicit[1:-1].strip()
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    return sys.executable


def _query_interpreter(python_exe):
    code = (
        "import json, platform, sys; "
        "print(json.dumps({"
        "'version': sys.version.split()[0], "
        "'version_info': [sys.version_info[0], sys.version_info[1]], "
        "'platform': sys.platform, "
        "'machine': platform.machine()}))"
    )
    try:
        result = subprocess.run(
            [python_exe, "-I", "-B", "-c", code],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=30, env=_child_env(),
            **_windows_no_window(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    output = result.stdout.decode("utf-8", "replace").strip()
    if not output:
        return None
    try:
        data = json.loads(output.splitlines()[-1])
    except (TypeError, ValueError):
        return None
    if not _valid_interpreter_info(data):
        return None
    return data


def _valid_interpreter_info(data):
    if not isinstance(data, dict):
        return False
    version_info = data.get("version_info")
    if not isinstance(version_info, (list, tuple)) or len(version_info) < 2:
        return False
    try:
        int(version_info[0])
        int(version_info[1])
    except (TypeError, ValueError):
        return False
    if not isinstance(data.get("platform"), str) or not data.get("platform"):
        return False
    if not isinstance(data.get("machine"), str):
        return False
    version = data.get("version")
    return version is None or isinstance(version, str)


def _same_executable(left, right):
    try:
        return os.path.normcase(os.path.abspath(left)) == os.path.normcase(
            os.path.abspath(right))
    except (OSError, ValueError):
        return False


def _interpreter_key(python_exe):
    try:
        stat = os.stat(python_exe)
        return (os.path.abspath(python_exe), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(python_exe), 0, 0)


def interpreter_info(python_exe=None):
    """描述所选解释器（版本/平台标签/展示用）；本地解释器不额外起子进程。"""
    exe = python_exe or python_executable()
    if _same_executable(exe, sys.executable):
        return {
            "exe": exe,
            "version": sys.version.split()[0],
            "version_info": [sys.version_info[0], sys.version_info[1]],
            "platform": sys.platform,
            "machine": platform.machine(),
        }
    key = _interpreter_key(exe)
    with _interpreter_lock:
        cached = _interpreter_cache.get(key)
        if cached is not None:
            data, expires_at = cached
            if expires_at is None or time.time() < expires_at:
                return dict(data)
    data = _query_interpreter(exe)
    if _valid_interpreter_info(data):
        data = dict(data)
        data["exe"] = exe
        with _interpreter_lock:
            _interpreter_cache[key] = (dict(data), None)
        return data
    # 查询失败不要伪装成宿主平台并永久缓存：短 TTL 后重试，版本字段留空。
    data = {
        "exe": exe,
        "version": "",
        "version_info": [sys.version_info[0], sys.version_info[1]],
        "platform": sys.platform,
        "machine": platform.machine(),
        "error": "无法查询解释器信息",
    }
    with _interpreter_lock:
        current = _interpreter_cache.get(key)
        if current is not None and current[1] is None:
            # 并发查询里已有成功结果，不要用失败覆盖成功缓存。
            return dict(current[0])
        # TTL 从查询完成时刻起算，避免查询自身耗时（最长 30s）吃掉整个缓存期。
        _interpreter_cache[key] = (
            dict(data), time.time() + _INTERPRETER_ERROR_TTL)
    return data


def platform_tag(python_exe=None):
    info = interpreter_info(python_exe)
    version_info = info.get("version_info") or [
        sys.version_info[0], sys.version_info[1]]
    machine = (info.get("machine") or "unknown").lower().replace("amd64", "x86_64")
    return "py%d%d-%s-%s" % (
        int(version_info[0]), int(version_info[1]),
        info.get("platform") or sys.platform, machine)


def data_root(tool_data_root, tool_id):
    return os.path.join(tool_data_root, tool_id)


def deps_root(base):
    return os.path.join(base, "deps")


def vendor_dir(base):
    return os.path.join(deps_root(base), platform_tag())


def models_root(base):
    return os.path.join(base, "models")


def jobs_root(base):
    return os.path.join(base, "jobs")


def tmp_root(base):
    return os.path.join(base, "tmp")


def ensure_dirs(base):
    for path in (deps_root(base), models_root(base), jobs_root(base), tmp_root(base)):
        os.makedirs(path, exist_ok=True)


def requirements_path(tool_dir):
    return os.path.join(tool_dir, "backend", "requirements.lock")


def normalize_endpoint(endpoint):
    value = (endpoint or "").strip().rstrip("/")
    if not value:
        return DEFAULT_HF_ENDPOINT
    if not value.startswith(("http://", "https://")):
        raise EnvError("模型下载地址必须以 http:// 或 https:// 开头")
    return value


def pip_available(python_exe):
    try:
        result = subprocess.run(
            [python_exe, "-m", "pip", "--version"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=30, env=_child_env(),
            **_windows_no_window(),
        )
    except (OSError, subprocess.SubprocessError):
        return False, ""
    text = result.stdout.decode("utf-8", "replace").strip()
    return result.returncode == 0, text


_PROBE_CODE = r"""
import json, sys
if len(sys.argv) > 1 and sys.argv[1]:
    sys.path.insert(0, sys.argv[1])
info = {"python": sys.version.split()[0], "packages": {}}
try:
    import faster_whisper
    info["packages"]["faster-whisper"] = getattr(faster_whisper, "__version__", "?")
except Exception as err:
    info["error"] = "faster_whisper: %s" % err
try:
    import ctranslate2
    info["packages"]["ctranslate2"] = getattr(ctranslate2, "__version__", "?")
except Exception as err:
    info.setdefault("error", "ctranslate2: %s" % err)
try:
    import av
    info["packages"]["av"] = getattr(av, "__version__", "?")
except Exception as err:
    info.setdefault("error", "av: %s" % err)
try:
    import onnxruntime
    info["packages"]["onnxruntime"] = getattr(onnxruntime, "__version__", "?")
except Exception:
    pass
try:
    import opencc
    version = getattr(opencc, "__version__", None)
    if not version:
        try:
            from importlib.metadata import version as _dist_version
            version = _dist_version("opencc-python-reimplemented")
        except Exception:
            version = "?"
    info["packages"]["opencc"] = str(version)
except Exception as err:
    info["warnings"] = ["opencc: %s" % err]
print(json.dumps(info, ensure_ascii=False))
"""


def av_compatible(version):
    try:
        major = int(str(version).strip().split(".", 1)[0])
    except (TypeError, ValueError):
        return False
    return AV_MIN_MAJOR <= major <= AV_MAX_MAJOR


def probe_env(python_exe, vendor, timeout=90):
    """在子进程里试 import faster_whisper；返回 {ok, ...}。"""
    if not os.path.isdir(vendor):
        return {"ok": False, "vendor": vendor, "error": "依赖目录不存在"}
    meta_path = os.path.join(vendor, "env.json")
    try:
        stat = os.stat(meta_path)
        meta_key = (stat.st_mtime, os.path.getsize(meta_path))
    except OSError:
        meta_key = (0, 0)
    try:
        dir_key = os.stat(vendor).st_mtime
    except OSError:
        dir_key = 0
    cache_key = (vendor, meta_key, dir_key, python_exe, _interpreter_key(python_exe))
    with _probe_lock:
        if cache_key in _probe_cache:
            return dict(_probe_cache[cache_key])

    env = _child_env()
    env["PYTHONPATH"] = vendor
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        result = subprocess.run(
            [python_exe, "-B", "-c", _PROBE_CODE, vendor],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=timeout, env=env,
            **_windows_no_window(),
        )
        output = result.stdout.decode("utf-8", "replace").strip()
        error = result.stderr.decode("utf-8", "replace").strip()
        data = json.loads(output.splitlines()[-1]) if output else {}
        if result.returncode != 0:
            data["error"] = error or ("退出码 %s" % result.returncode)
        av_version = (data.get("packages") or {}).get("av")
        if av_version and not av_compatible(av_version):
            data["error"] = (
                "PyAV/av 版本 %s 不兼容：faster-whisper 1.2.1 需要 av 16–18"
                "（av 19 移除了 metadata_errors）；请重新安装依赖" % av_version
            )
        data["ok"] = not bool(data.get("error")) and "faster-whisper" in (data.get("packages") or {})
    except (OSError, ValueError, subprocess.SubprocessError, json.JSONDecodeError) as err:
        data = {"ok": False, "error": str(err)}
    data["vendor"] = vendor
    with _probe_lock:
        _probe_cache[cache_key] = dict(data)
    return data


def read_env_meta(vendor):
    path = os.path.join(vendor, "env.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


def _write_env_meta(vendor, meta):
    with open(os.path.join(vendor, "env.json"), "w", encoding="utf-8") as handle:
        json.dump(meta, handle, ensure_ascii=False, indent=2)


def _read_last_lines(path, limit=40):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
        return "".join(lines[-limit:]).strip()
    except OSError:
        return ""


def install_deps(python_exe, tool_dir, vendor, pip_index, op):
    """pip install --target 到 staging，验证通过后原子换入。"""
    ok, pip_text = pip_available(python_exe)
    if not ok:
        raise EnvError("当前镜像没有可用的 pip：%s" % (pip_text or "python -m pip 失败"))

    requirements = requirements_path(tool_dir)
    if not os.path.isfile(requirements):
        raise EnvError("工具包缺少 backend/requirements.lock")

    parent = os.path.dirname(vendor)
    os.makedirs(parent, exist_ok=True)
    staging = vendor + ".installing"
    if os.path.isdir(staging):
        shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging, exist_ok=True)

    argv = [
        python_exe, "-m", "pip", "install",
        "--target", staging,
        "--upgrade", "--ignore-installed", "--no-cache-dir",
        "--disable-pip-version-check", "--prefer-binary",
    ]
    if pip_index:
        argv.extend(["--index-url", pip_index])
    argv.extend(["-r", requirements])

    env = _child_env()
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    op.log("开始安装依赖：%s" % " ".join(argv))
    if pip_index:
        op.log("pip 源：%s" % pip_index)
    else:
        op.log("pip 源：使用镜像/系统的默认配置")

    log_path = os.path.join(tmp_root(os.path.dirname(os.path.dirname(vendor))), "install.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    try:
        with open(log_path, "w", encoding="utf-8") as log_handle:
            proc = _tasks.popen_group(
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, bufsize=1,
                encoding="utf-8", errors="replace", env=env,
            )
            op.attach_process(proc)
            for line in proc.stdout:
                text = line.rstrip()
                if not text:
                    continue
                log_handle.write(text + "\n")
                lower = text.lower()
                if lower.startswith("collecting"):
                    op.set_progress(10, "正在解析依赖…")
                elif lower.startswith("downloading"):
                    op.set_progress(35, "正在下载依赖包…")
                elif "installing collected packages" in lower:
                    op.set_progress(70, "正在安装依赖…")
                elif lower.startswith("successfully installed"):
                    op.set_progress(95, "依赖安装完成，正在验证…")
                if len(op.logs) == 0 or text != list(op.logs)[-1]:
                    op.log(text[:300])
                _check_cancel(op)
            returncode = proc.wait()
            op.attach_process(None)
        if op.is_cancelled():
            raise Cancelled("已取消")
        if returncode != 0:
            tail = _read_last_lines(log_path)
            raise EnvError("pip 安装失败（退出码 %s）：%s" % (returncode, tail or "无输出"))

        _check_cancel(op)
        check = probe_env(python_exe, staging, timeout=120)
        if not check.get("ok"):
            raise EnvError("依赖装好了但 import faster_whisper 失败：%s" % check.get("error"))

        info = interpreter_info(python_exe)
        meta = {
            "installed_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "platform": platform_tag(python_exe),
            "python": info.get("version") or sys.version,
            "python_exe": python_exe,
            "pip_index": pip_index or "",
            "packages": check.get("packages") or {},
        }
        _write_env_meta(staging, meta)

        old = vendor + ".old"
        if os.path.isdir(old):
            shutil.rmtree(old, ignore_errors=True)
        if os.path.isdir(vendor):
            os.replace(vendor, old)
        os.replace(staging, vendor)
        if os.path.isdir(old):
            shutil.rmtree(old, ignore_errors=True)
        clear_probe_cache()
        op.log("依赖安装完成：%s" % vendor)
        op.set_progress(100, "依赖可用")
        return meta
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def model_dir(root, name):
    return os.path.join(root, name)


def model_complete(path):
    if not os.path.isdir(path):
        return False
    for name in REQUIRED_MODEL_FILES:
        target = os.path.join(path, name)
        if not os.path.isfile(target) or os.path.getsize(target) <= 0:
            return False
    return any(os.path.isfile(os.path.join(path, name)) for name in VOCAB_FILES)


def dir_size(path):
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:
                pass
    return total


def list_models(root):
    result = []
    for name, info in MODEL_CATALOG.items():
        path = model_dir(root, name)
        complete = model_complete(path)
        result.append({
            "name": name,
            "repo": info["repo"],
            "label": info["label"],
            "note": info["note"],
            "expected_size": info["size"],
            "installed": complete,
            "path": path,
            "size": dir_size(path) if os.path.isdir(path) else 0,
        })
    return result


def delete_model(root, name):
    if name not in MODEL_CATALOG:
        raise EnvError("未知模型")
    path = model_dir(root, name)
    removed = False
    if os.path.isdir(path):
        shutil.rmtree(path)
        removed = True
    staging = model_dir(root, ".%s.staging" % name)
    if os.path.isdir(staging):
        shutil.rmtree(staging, ignore_errors=True)
        removed = True
    return removed


def _http_json(url, timeout=60):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _download_file(url, target, expected_size, op, on_bytes):
    part = target + ".part"
    os.makedirs(os.path.dirname(target), exist_ok=True)
    existing = os.path.getsize(part) if os.path.isfile(part) else 0
    if expected_size and existing == expected_size:
        os.replace(part, target)
        on_bytes(existing)
        return
    if expected_size and existing > expected_size:
        os.remove(part)
        existing = 0

    headers = {"User-Agent": USER_AGENT}
    if existing:
        headers["Range"] = "bytes=%d-" % existing
    request = urllib.request.Request(url, headers=headers)
    try:
        response = urllib.request.urlopen(request, timeout=60)
    except urllib.error.HTTPError as err:
        if err.code == 416 and existing:
            try:
                os.remove(part)
            except OSError:
                pass
            return _download_file(url, target, expected_size, op, on_bytes)
        raise
    status = getattr(response, "status", 200)
    if status == 206:
        # 续传：已存在的部分也要计入总进度
        on_bytes(existing)
        mode = "ab"
    else:
        # 服务端不认 Range，整文件重下
        existing = 0
        mode = "wb"
    written = 0
    with response, open(part, mode) as handle:
        while True:
            _check_cancel(op)
            chunk = response.read(_CHUNK)
            if not chunk:
                break
            handle.write(chunk)
            written += len(chunk)
            on_bytes(len(chunk))
    final_size = existing + written
    if expected_size and final_size != expected_size:
        raise EnvError("文件大小不符：%s（期望 %s，实际 %s）"
                       % (os.path.basename(target), expected_size, final_size))
    os.replace(part, target)


def _model_files(endpoint, repo, op):
    url = "%s/api/models/%s/tree/main?recursive=true" % (endpoint, repo)
    op.log("读取模型文件列表：%s" % url)
    tree = _http_json(url)
    files = []
    for item in tree:
        if item.get("type") != "file":
            continue
        path = item.get("path") or ""
        if not path or path.startswith(".") or path.lower().endswith(".md"):
            continue
        rel = path.replace("\\", "/")
        if rel.startswith("/") or ".." in rel.split("/"):
            continue
        files.append({"path": rel, "size": int(item.get("size") or 0)})
    if not files:
        raise EnvError("镜像没有返回可下载的模型文件")
    return files


def download_model(name, root, endpoint, op):
    if name not in MODEL_CATALOG:
        raise EnvError("未知模型")
    endpoint = normalize_endpoint(endpoint)
    repo = MODEL_CATALOG[name]["repo"]
    final = model_dir(root, name)
    if model_complete(final):
        raise EnvError("模型已安装：%s" % name)
    staging = model_dir(root, ".%s.staging" % name)
    os.makedirs(staging, exist_ok=True)

    files = _model_files(endpoint, repo, op)
    total = sum(item["size"] for item in files)
    done = 0
    for item in files:
        full = os.path.join(staging, item["path"])
        if os.path.isfile(full) and (not item["size"] or os.path.getsize(full) == item["size"]):
            done += item["size"]
            continue

    op.log("共 %d 个文件，约 %.1f MB" % (len(files), total / 1000000.0))

    def on_bytes(count):
        nonlocal done
        done += count
        if total:
            op.set_progress(done * 100.0 / total, "下载模型 %s：%.1f%%"
                            % (name, done * 100.0 / max(1, total)))

    for item in files:
        _check_cancel(op)
        target = os.path.join(staging, item["path"])
        if os.path.isfile(target) and (not item["size"] or os.path.getsize(target) == item["size"]):
            continue
        url = "%s/%s/resolve/main/%s" % (
            endpoint, repo, urllib.parse.quote(item["path"], safe="/"))
        op.set_message("下载 %s" % item["path"])
        op.log("下载 %s" % url)
        _download_file(url, target, item["size"], op, on_bytes)

    _check_cancel(op)
    if not model_complete(staging):
        raise EnvError("模型文件不完整（缺 config.json / model.bin / tokenizer.json / vocabulary）")
    with open(os.path.join(staging, "_source.json"), "w", encoding="utf-8") as handle:
        json.dump({
            "repo": repo,
            "endpoint": endpoint,
            "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, handle, ensure_ascii=False, indent=2)

    old = final + ".old"
    if os.path.isdir(old):
        shutil.rmtree(old, ignore_errors=True)
    if os.path.isdir(final):
        os.replace(final, old)
    os.replace(staging, final)
    if os.path.isdir(old):
        shutil.rmtree(old, ignore_errors=True)
    op.set_progress(100, "模型可用：%s" % name)
    op.log("模型下载完成：%s" % final)
    return final


def clear_interpreter_cache():
    with _interpreter_lock:
        _interpreter_cache.clear()


def clear_probe_cache():
    with _probe_lock:
        _probe_cache.clear()
    clear_interpreter_cache()


def _remove_entry(path, is_dir):
    size = dir_size(path) if is_dir else os.path.getsize(path)
    if is_dir:
        shutil.rmtree(path)
    else:
        os.remove(path)
    return size


def purge_runtime(base, deps=True, models=True):
    """卸载数据卷里的依赖和/或模型；不动 jobs/config/音频字幕。"""
    ensure_dirs(base)
    freed = 0
    deps_removed = []
    models_removed = []
    if deps:
        root = deps_root(base)
        for entry in os.scandir(root):
            is_dir = entry.is_dir(follow_symlinks=False)
            freed += _remove_entry(entry.path, is_dir)
            deps_removed.append(entry.name)
    if models:
        root = models_root(base)
        for entry in os.scandir(root):
            is_dir = entry.is_dir(follow_symlinks=False)
            freed += _remove_entry(entry.path, is_dir)
            models_removed.append(entry.name)
    ensure_dirs(base)
    clear_probe_cache()
    return {
        "freed": freed,
        "deps_removed": sorted(deps_removed),
        "models_removed": sorted(models_removed),
    }


def disk_usage(path):
    try:
        usage = shutil.disk_usage(path)
        return {"total": usage.total, "free": usage.free}
    except OSError:
        return {"total": 0, "free": 0}

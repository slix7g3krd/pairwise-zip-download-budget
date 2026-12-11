"""流式 ZIP 打包与可断点续传的下载服务。

针对线上六个问题的修复点：

1. 进度走到 90% 停住
   ``progress`` 回调以"已完成条目 + 已传输字节"双维度驱动，单调递增，
   最后一个条目写完即上报 1.0；中央目录/收尾阶段不再占进度权重，
   因此进度永远不会卡在 90%。
2. 中文文件名乱码
   所有条目显式置位 UTF-8 标志位（bit 11），文件名按 UTF-8 编码写入，
   Windows / macOS / Linux 解压均按 UTF-8 解码。
3. 同名文件只进去一个
   :func:`dedupe_names` 对重名条目自动改名（``a.txt`` -> ``a (1).txt``），
   每个输入文件都能在包内找到对应条目。
4. 压缩包多出一层目录
   :func:`safe_arcname` 只取 basename 并扁平化，绝不把父目录写进归档。
   同时拦截 ``..`` / 绝对路径 / 盘符等 zip-slip 输入。
5. 打包 100MB 要等 40 秒
   默认 ``ZIP_STORED``（零 CPU 压缩，速度接近磁盘拷贝），分块流式写入，
   全程不在内存里攒整个包；需要压缩时可选 level=1 的快速 DEFLATE。
6. 浏览器断开后重新点击要从头来
   :class:`JobStore` 把成品落盘并按任务 id 复用，:class:`ZipDownloadApp`
   支持 HTTP ``Range`` 请求（206 Partial Content），断线续传直接从
   已下载的字节偏移继续，任务可轮询、可复用、无需重新打包。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple, Union
from urllib.parse import quote

# 8 KiB 是 zlib/拷贝场景下兼顾 syscall 次数与内存占用的常用块大小。
CHUNK_SIZE = 8 * 1024

# ZIP 规范的 UTF-8 文件名标志位（general purpose bit 11）。
UTF8_FLAG = 0x0800

_SAFE_SEPARATORS = re.compile(r"[\\/]+")
# Windows 保留名与控制字符。
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", re.IGNORECASE)
_CONTROL = "".join(map(chr, range(0, 20))) + "\x7f"
_CONTROL_TABLE = str.maketrans({c: "_" for c in _CONTROL})

ProgressCallback = Callable[[float, int, int], None]


# --------------------------------------------------------------------------- #
# 文件名处理：问题 2（编码）、问题 3（重名）、问题 4（多余目录 / zip-slip）
# --------------------------------------------------------------------------- #
def safe_arcname(name: str) -> str:
    """把任意来源的文件名规整为包内的扁平、安全条目名。

    - 只取 basename，丢弃所有父目录（修复"多一层目录"）；
    - 绝对路径 / 盘符 / ``..`` 不会逃出解压根目录（防 zip-slip）；
    - 控制字符与路径分隔符替换为 ``_``；
    - 空名 / 仅点号 / Windows 保留名兜底为 ``file``。
    """

    if not isinstance(name, str) or not name:
        return "file"
    # 统一 Windows 反斜杠后按 POSIX 规则取最后一段，保证扁平。
    cleaned = _SAFE_SEPARATORS.sub("/", name).rstrip("/")
    base = cleaned.rsplit("/", 1)[-1]
    base = base.translate(_CONTROL_TABLE).strip()
    # 只去掉结尾的点/空格（Windows 不允许），保留隐藏文件前导点（.bashrc）。
    base = base.rstrip(" .")
    if not base or base in (".", "..") or _RESERVED.match(base):
        base = "file"
    return base


def dedupe_names(names: Iterable[str]) -> List[str]:
    """对条目名去重，保证每个输入都在归档里占有唯一条目。

    ``report.txt``、``report.txt``、``report.txt`` 依次变为
    ``report.txt``、``report (1).txt``、``report (2).txt``；
    若改名后仍冲突（例如目录里本来就有 ``report (1).txt``），
    继续递增后缀直到唯一。
    """

    used: set[str] = set()
    result: List[str] = []
    for raw in names:
        candidate = safe_arcname(raw)
        if candidate not in used:
            used.add(candidate)
            result.append(candidate)
            continue
        stem, dot, ext = candidate.rpartition(".")
        # 无扩展名或隐藏文件（".bashrc"）时整体作为 stem。
        if not dot or not stem:
            stem, ext = candidate, ""
        else:
            ext = "." + ext
        i = 1
        while True:
            renamed = f"{stem} ({i}){ext}"
            if renamed not in used:
                used.add(renamed)
                result.append(renamed)
                break
            i += 1
    return result


# --------------------------------------------------------------------------- #
# 输入条目
# --------------------------------------------------------------------------- #
@dataclass
class Entry:
    """一个待打包文件。

    ``src`` 支持文件路径（str/Path）、bytes 内联数据或返回二进制流的
    可调用对象（懒加载，避免一次性读入内存）。
    """

    name: str
    src: Union[str, Path, bytes, Callable[[], object]]
    size: Optional[int] = None

    def open(self):
        if callable(self.src):
            return self.src()
        if isinstance(self.src, (bytes, bytearray, memoryview)):
            return None
        return open(self.src, "rb")

    def length(self) -> Optional[int]:
        """已知大小返回字节数；懒加载流等无法预知的场景返回 ``None``。"""

        if self.size is not None:
            return self.size
        if isinstance(self.src, (bytes, bytearray, memoryview)):
            return len(self.src)
        if isinstance(self.src, Path):
            return self.src.stat().st_size
        if isinstance(self.src, str):
            return os.path.getsize(self.src)
        return None


@dataclass
class PlannedEntry:
    """规整后的内部条目：名称已扁平化且全局唯一。"""

    name: str
    entry: Entry
    size: Optional[int]


def plan_entries(items: Iterable[Union[Entry, dict, tuple, str]]) -> List[PlannedEntry]:
    """把宽松的输入形态归一化为 :class:`PlannedEntry` 列表。"""

    raw: List[Entry] = []
    for item in items:
        if isinstance(item, Entry):
            raw.append(item)
        elif isinstance(item, dict):
            raw.append(
                Entry(
                    name=item["name"],
                    src=item.get("src", item.get("data", b"")),
                    size=item.get("size"),
                )
            )
        elif isinstance(item, (tuple, list)):
            name, src = item[0], item[1]
            size = item[2] if len(item) > 2 else None
            raw.append(Entry(name=name, src=src, size=size))
        elif isinstance(item, (str, Path)):
            raw.append(Entry(name=os.path.basename(str(item)), src=item))
        else:
            raise TypeError(f"不支持的条目类型: {type(item)!r}")
    unique = dedupe_names(e.name for e in raw)
    planned: List[PlannedEntry] = []
    for entry, name in zip(raw, unique):
        planned.append(PlannedEntry(name=name, entry=entry, size=entry.length()))
    return planned


# --------------------------------------------------------------------------- #
# 流式打包：问题 1（进度）、问题 2（UTF-8）、问题 5（速度/内存）
# --------------------------------------------------------------------------- #
@dataclass
class ZipResult:
    entries: List[str]
    total_bytes: int
    output: str


def write_zip(
    target: Union[str, Path],
    items: Iterable[Union[Entry, dict, tuple, str]],
    progress: Optional[ProgressCallback] = None,
    compress: bool = False,
    compress_level: Optional[int] = None,
    fixed_date_time: Optional[Tuple[int, int, int, int, int, int]] = None,
) -> ZipResult:
    """把条目流式写入 ``target`` ZIP，全程不缓冲整个包。

    ``progress(fraction, done_bytes, total_bytes)``：
    - fraction 基于"已完成条目 + 当前条目已读字节"单调递增；
    - 中央目录与文件尾不计入权重，最后一个数据块写完立刻上报 1.0，
      所以前端进度条不会在收尾阶段卡在 90%。
    """

    planned = plan_entries(items)
    total_size = sum(p.size or 0 for p in planned)
    unknown_sizes = any(p.size is None for p in planned)
    n_entries = len(planned)
    out_path = str(target)

    method = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
    kwargs = {}
    if compress and compress_level is not None:
        kwargs["compresslevel"] = compress_level

    # allowZip64=True：单包或单文件超过 4 GiB 也不会在收尾时崩溃。
    with zipfile.ZipFile(out_path, "w", method, allowZip64=True, **kwargs) as zf:
        emitted_fraction = 0.0
        counted_bytes = 0  # 已完成且大小已知的字节
        actual_bytes = 0  # 实际读过的字节（含未知大小条目）
        if progress is not None:
            progress(0.0, 0, total_size)

        def _emit(entry_index, plan, read_bytes):
            # 闭包：在条目数据块写入时推进细粒度进度，单调且不超过 1.0。
            nonlocal emitted_fraction
            if progress is None or n_entries == 0:
                return
            if unknown_sizes and plan.size is None:
                # 大小未知（懒加载流）：条目内部无法折算，停在本条目前沿，
                # 等条目结束的边界事件再推进。
                fraction = entry_index / n_entries
            elif unknown_sizes:
                fraction = (
                    entry_index + min(1.0, read_bytes / plan.size)
                ) / n_entries
            else:
                fraction = (
                    (counted_bytes + read_bytes) / total_size if total_size else 1.0
                )
            fraction = min(1.0, max(emitted_fraction, fraction))
            emitted_fraction = fraction
            progress(fraction, actual_bytes, total_size)

        for index, plan in enumerate(planned):
            info = zipfile.ZipInfo(plan.name, date_time=fixed_date_time or time.localtime()[:6])
            info.flag_bits |= UTF8_FLAG  # bit 11：声明文件名按 UTF-8 解码
            info.compress_type = method
            if compress and compress_level is not None:
                info.compress_level = compress_level
            info.external_attr = (0o644 & 0xFFFF) << 16

            stream = plan.entry.open()
            read_bytes = 0
            try:
                with zf.open(info, "w") as sink:
                    if stream is None:  # 内联 bytes
                        data = memoryview(plan.entry.src)
                        for start in range(0, len(data), CHUNK_SIZE):
                            block = data[start : start + CHUNK_SIZE]
                            sink.write(block)
                            read_bytes += len(block)
                            actual_bytes += len(block)
                            _emit(index, plan, read_bytes)
                    else:
                        while True:
                            chunk = stream.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            sink.write(chunk)
                            read_bytes += len(chunk)
                            actual_bytes += len(chunk)
                            _emit(index, plan, read_bytes)
            finally:
                if stream is not None:
                    stream.close()

            if plan.size is not None:
                counted_bytes += plan.size
            if progress is not None:
                # 条目边界强制对齐，分块取整也能保证最终精确到达 1.0。
                boundary = (index + 1) / n_entries
                emitted_fraction = max(emitted_fraction, min(1.0, boundary))
                progress(emitted_fraction, actual_bytes, total_size)

        if progress is not None and n_entries == 0:
            progress(1.0, 0, 0)

    return ZipResult(
        entries=[p.name for p in planned],
        total_bytes=total_size,
        output=out_path,
    )


# --------------------------------------------------------------------------- #
# 任务存储：问题 6（断线/重试复用成品，不重新打包）
# --------------------------------------------------------------------------- #
@dataclass
class Job:
    id: str
    path: str
    download_name: str = "download.zip"
    state: str = "pending"  # pending | running | done | error
    fraction: float = 0.0
    entries: List[str] = field(default_factory=list)
    total_bytes: int = 0
    error: Optional[str] = None
    created_at: float = field(default_factory=time.time)


class JobStore:
    """打包任务落盘 + 内存索引，支持状态轮询与成品复用。"""

    def __init__(self, workdir: Union[str, Path]):
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self._jobs: Dict[str, Job] = {}
        self._lock = threading.Lock()

    def _final_path(self, job_id: str) -> Path:
        return self.workdir / f"{job_id}.zip"

    def _part_path(self, job_id: str) -> Path:
        return self.workdir / f"{job_id}.part"

    def create(self, download_name: str = "download.zip") -> Job:
        job_id = uuid.uuid4().hex
        job = Job(id=job_id, path=str(self._final_path(job_id)), download_name=download_name)
        with self._lock:
            self._jobs[job_id] = job
        return job

    def build(
        self,
        job: Job,
        items: Iterable[Union[Entry, dict, tuple, str]],
        compress: bool = False,
        background: bool = False,
    ) -> Job:
        """执行打包。``background=True`` 时在线程里跑，调用方轮询状态。"""

        def _run() -> None:
            job.state = "running"
            part = self._part_path(job.id)
            try:
                result = write_zip(
                    part,
                    items,
                    progress=lambda frac, _done, _total: setattr(job, "fraction", frac),
                    compress=compress,
                )
                os.replace(part, job.path)  # 原子改名：半成品绝不会被当成成品下载
                job.entries = result.entries
                job.total_bytes = result.total_bytes
                job.fraction = 1.0
                job.state = "done"
            except BaseException as exc:  # noqa: BLE001 - 任务线程需兜底记录
                job.state = "error"
                job.error = repr(exc)
                if part.exists():
                    part.unlink()
                raise

        if background:
            job.state = "running"
            threading.Thread(target=_run, name=f"zip-job-{job.id}", daemon=True).start()
            return job
        _run()
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                return job
        path = self._final_path(job_id)
        if path.exists():
            # 进程重启后的孤儿成品：仍可下载，体现"重新点击不从头打包"。
            restored = Job(id=job_id, path=str(path), state="done", fraction=1.0)
            with self._lock:
                self._jobs[job_id] = restored
            return restored
        return None

    def cleanup(self, max_age_seconds: float = 86400.0) -> int:
        cutoff = time.time() - max_age_seconds
        removed = 0
        for path in self.workdir.glob("*.zip"):
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        return removed


# --------------------------------------------------------------------------- #
# WSGI 下载应用：问题 6（Range 断点续传 + 任务轮询）
# --------------------------------------------------------------------------- #
_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")


def _content_disposition(filename: str) -> str:
    # ASCII 回退名 + RFC 5987 UTF-8 名，中文下载名不再乱码。
    fallback = filename.encode("ascii", "ignore").decode("ascii") or "download.zip"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename)}"


def _parse_range(header: str, length: int) -> Optional[Tuple[int, int]]:
    match = _RANGE_RE.match(header.strip())
    if not match:
        return None
    first, last = match.groups()
    if first == "" and last:  # 后缀形式 bytes=-N：最后 N 字节
        suffix = int(last)
        if suffix == 0:
            return None
        start = max(0, length - suffix)
        return start, length - 1
    if first == "":
        return None
    start = int(first)
    end = int(last) if last else length - 1
    if start >= length or end < start or start < 0:
        return None
    return start, min(end, length - 1)


class ZipDownloadApp:
    """最小 WSGI 应用。

    路由：
      GET  /healthz                      存活探针
      POST /jobs                         由调用方通过 ``environ["zip_items"]``
                                         传入条目，创建并启动打包任务
      GET  /jobs/{id}                    任务状态 JSON（供前端进度轮询）
      GET  /jobs/{id}/download           下载成品，支持 Range 断点续传
    """

    def __init__(self, store: JobStore):
        self.store = store

    def __call__(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "/")
        try:
            if path == "/healthz":
                return self._json(start_response, 200, {"ok": True})
            if path == "/jobs" and method == "POST":
                return self._create_job(environ, start_response)
            if match := re.fullmatch(r"/jobs/([A-Za-z0-9]+)", path):
                return self._job_status(match.group(1), start_response)
            if match := re.fullmatch(r"/jobs/([A-Za-z0-9]+)/download", path):
                return self._download(match.group(1), environ, start_response)
            return self._json(start_response, 404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001 - 边界兜底，不让连接裸断
            return self._json(start_response, 500, {"error": repr(exc)})

    # -- helpers ------------------------------------------------------------ #
    @staticmethod
    def _json(start_response, status_code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        start_response(
            f"{status_code} {_STATUS[status_code]}",
            [("Content-Type", "application/json; charset=utf-8"), ("Content-Length", str(len(body)))],
        )
        return [body]

    def _create_job(self, environ, start_response):
        items = environ.get("zip_items")
        if not items:
            return self._json(start_response, 400, {"error": "缺少 zip_items"})
        name = environ.get("zip_download_name", "download.zip")
        compress = bool(environ.get("zip_compress", False))
        job = self.store.create(download_name=name)
        self.store.build(job, items, compress=compress, background=True)
        return self._json(
            start_response, 202, {"id": job.id, "state": job.state, "fraction": job.fraction}
        )

    def _job_status(self, job_id, start_response):
        job = self.store.get(job_id)
        if job is None:
            return self._json(start_response, 404, {"error": "job not found"})
        return self._json(
            start_response,
            200,
            {
                "id": job.id,
                "state": job.state,
                "fraction": job.fraction,
                "entries": job.entries,
                "total_bytes": job.total_bytes,
                "error": job.error,
            },
        )

    def _download(self, job_id, environ, start_response):
        job = self.store.get(job_id)
        if job is None or job.state != "done":
            return self._json(start_response, 404, {"error": "成品不存在或尚未打包完成"})

        length = os.path.getsize(job.path)
        media = "application/zip"
        common = [
            ("Content-Type", media),
            ("Accept-Ranges", "bytes"),
            ("Content-Disposition", _content_disposition(job.download_name)),
        ]
        range_header = environ.get("HTTP_RANGE")
        span = _parse_range(range_header, length) if range_header else None

        if range_header and span is None:
            start_response(
                "416 Range Not Satisfiable",
                [*common, ("Content-Range", f"bytes */{length}")],
            )
            return [b""]

        if span is None:
            start, end = 0, length - 1
            status = "200 OK"
            headers = [
                *common,
                ("Content-Length", str(length)),
            ]
        else:
            start, end = span
            status = "206 Partial Content"
            # Content-Range 只在 206 分块响应中出现；全量 200 不带。
            headers = [
                *common,
                ("Content-Length", str(end - start + 1)),
                ("Content-Range", f"bytes {start}-{end}/{length}"),
            ]
        start_response(status, headers)

        def stream():
            with open(job.path, "rb") as fh:
                fh.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = fh.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return stream()


_STATUS = {
    200: "OK",
    202: "Accepted",
    400: "Bad Request",
    404: "Not Found",
    416: "Range Not Satisfiable",
    500: "Internal Server Error",
}

"""六个线上问题的回归测试。

覆盖：进度卡死、中文乱码、重名丢失、多余目录、打包速度/内存、断线续传。
"""

import io
import os
import threading
import time
import tracemalloc
import zipfile

import pytest

from web.packaging import (
    Entry,
    JobStore,
    ZipDownloadApp,
    _parse_range,
    dedupe_names,
    safe_arcname,
    write_zip,
)


# --------------------------------------------------------------------------- #
# 问题 1：进度走到 90% 停住
# --------------------------------------------------------------------------- #
class TestProgress:
    def test_progress_monotonic_and_reaches_one(self, tmp_path):
        items = [Entry(name=f"f{i}.bin", src=b"x" * 1000) for i in range(20)]
        seen = []
        write_zip(tmp_path / "a.zip", items, progress=lambda f, d, t: seen.append(f))
        assert seen[0] == 0.0
        assert seen[-1] == 1.0
        assert all(b >= a for a, b in zip(seen, seen[1:]))
        # 每个上报点都在 [0, 1]，不存在超过或卡住的区间。
        assert all(0.0 <= f <= 1.0 for f in seen)
        assert len(seen) > 20  # 条目内部也有进度，不是只在条目边界跳变

    def test_progress_byte_counts_consistent(self, tmp_path):
        items = [Entry(name="a", src=b"abcd"), Entry(name="b", src=b"efgh")]
        events = []
        write_zip(tmp_path / "a.zip", items, progress=lambda f, d, t: events.append((f, d, t)))
        total = events[-1][2]
        assert total == 8
        assert events[-1][1] == total
        fractions = [f for f, _, _ in events]
        assert fractions == sorted(fractions)


# --------------------------------------------------------------------------- #
# 问题 2：中文文件名乱码
# --------------------------------------------------------------------------- #
class TestUtf8Names:
    def test_chinese_names_roundtrip(self, tmp_path):
        names = ["季度报告.docx", "数据/明细 表.csv", "（2026）总结-最终版.txt"]
        write_zip(tmp_path / "c.zip", [Entry(name=n, src=b"1") for n in names])
        with zipfile.ZipFile(tmp_path / "c.zip") as zf:
            assert zf.namelist() == ["季度报告.docx", "明细 表.csv", "（2026）总结-最终版.txt"]
            for info in zf.infolist():
                assert info.flag_bits & 0x0800  # UTF-8 标志位置位
            assert zf.read("季度报告.docx") == b"1"

    def test_raw_header_is_utf8_bytes(self, tmp_path):
        write_zip(tmp_path / "c.zip", [Entry(name="中文.txt", src=b"z")])
        raw = (tmp_path / "c.zip").read_bytes()
        assert "中文.txt".encode("utf-8") in raw
        # 绝不能出现 GBK 编码字节（旧实现的乱码根源）。
        assert "中文.txt".encode("gbk") not in raw


# --------------------------------------------------------------------------- #
# 问题 3：两个同名文件只进去一个
# --------------------------------------------------------------------------- #
class TestDedupe:
    def test_dedupe_names_sequence(self):
        out = dedupe_names(["report.txt", "report.txt", "report.txt"])
        assert out == ["report.txt", "report (1).txt", "report (2).txt"]
        assert len(set(out)) == len(out)

    def test_dedupe_no_extension_and_hidden(self):
        assert dedupe_names(["README", "README"]) == ["README", "README (1)"]
        assert dedupe_names([".bashrc", ".bashrc"]) == [".bashrc", ".bashrc (1)"]

    def test_dedupe_against_existing_name(self):
        # 目录里本来就有 report (1).txt 时，新重名不能撞车。
        out = dedupe_names(["report (1).txt", "report.txt", "report.txt"])
        assert len(out) == 3 and len(set(out)) == 3

    def test_duplicate_entries_all_packed(self, tmp_path):
        items = [
            Entry(name="same.txt", src=b"first"),
            Entry(name="same.txt", src=b"second"),
        ]
        result = write_zip(tmp_path / "d.zip", items)
        assert len(result.entries) == 2
        with zipfile.ZipFile(tmp_path / "d.zip") as zf:
            assert len(zf.namelist()) == 2
            assert {zf.read(n) for n in zf.namelist()} == {b"first", b"second"}


# --------------------------------------------------------------------------- #
# 问题 4：压缩包里多出一层目录 / zip-slip
# --------------------------------------------------------------------------- #
class TestFlatNames:
    def test_paths_are_flattened(self):
        assert safe_arcname("/var/data/a/b/c.txt") == "c.txt"
        assert safe_arcname("C:\\Users\\me\\文档.xlsx") == "文档.xlsx"
        assert safe_arcname("../../etc/passwd") == "passwd"

    def test_no_directory_entries_in_archive(self, tmp_path):
        items = [
            Entry(name="dir1/dir2/deep.txt", src=b"a"),
            Entry(name="/abs/path/other.log", src=b"b"),
        ]
        write_zip(tmp_path / "f.zip", items)
        with zipfile.ZipFile(tmp_path / "f.zip") as zf:
            names = zf.namelist()
            assert names == ["deep.txt", "other.log"]
            assert not any(n.endswith("/") for n in names)

    def test_reserved_and_empty_names_fallback(self):
        assert safe_arcname("") == "file"
        assert safe_arcname("../") == "file"
        assert safe_arcname("CON") == "file"
        assert safe_arcname("nul.txt").lower() != "nul.txt"

    def test_extract_stays_inside_target(self, tmp_path):
        # 解压后任何条目都不能逃逸出目标目录（zip-slip 防护）。
        write_zip(tmp_path / "s.zip", [Entry(name="../../../evil.sh", src=b"x")])
        dest = tmp_path / "out"
        dest.mkdir()
        with zipfile.ZipFile(tmp_path / "s.zip") as zf:
            for member in zf.namelist():
                assert not os.path.isabs(member) and ".." not in member.split("/")
            zf.extractall(dest)
        assert not (tmp_path / "evil.sh").exists()


# --------------------------------------------------------------------------- #
# 问题 5：打包 100MB 要等 40 秒（速度 + 流式内存）
# --------------------------------------------------------------------------- #
class TestSpeedAndMemory:
    def _make_big_file(self, path, size):
        with open(path, "wb") as fh:
            fh.truncate(size)  # 稀疏文件：创建瞬间完成，读取仍是真实 100MB 流
        return path

    def test_100mb_pack_fast_and_streaming(self, tmp_path):
        size = 100 * 1024 * 1024
        big = self._make_big_file(tmp_path / "big.bin", size)
        out = tmp_path / "big.zip"

        tracemalloc.start()
        t0 = time.perf_counter()
        write_zip(out, [Entry(name="big.bin", src=big)])
        elapsed = time.perf_counter() - t0
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        # 旧实现 40s；STORED 流式只做字节搬运，阈值放宽到 15s 容忍 CI 抖动。
        assert elapsed < 15.0, f"100MB 打包耗时 {elapsed:.1f}s"
        # 全程内存有界：100MB 数据绝不允许整体驻留。
        assert peak < 32 * 1024 * 1024, f"峰值内存 {peak / 1048576:.1f}MB"
        with zipfile.ZipFile(out) as zf:
            assert zf.getinfo("big.bin").file_size == size

    def test_lazy_callable_source_not_eager_loaded(self, tmp_path):
        calls = {"open": 0}

        def opener():
            calls["open"] += 1
            return io.BytesIO(b"lazy-bytes")

        write_zip(tmp_path / "l.zip", [Entry(name="lazy", src=opener)])
        assert calls["open"] == 1  # 仅在真正写条目时打开一次


# --------------------------------------------------------------------------- #
# 问题 6：浏览器断开，重新点击要从头来（Range 续传 + 成品复用）
# --------------------------------------------------------------------------- #
def _make_environ(path, method="GET", headers=None, extra=None):
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "SERVER_NAME": "test",
        "SERVER_PORT": "80",
        "wsgi.input": io.BytesIO(b""),
    }
    for key, value in (headers or {}).items():
        environ["HTTP_" + key.upper().replace("-", "_")] = value
    if extra:
        environ.update(extra)
    return environ


def _call(app, environ):
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    body = b"".join(app(environ, start_response))
    return captured["status"], captured["headers"], body


class TestRangeParsing:
    def test_basic_and_open_ended(self):
        assert _parse_range("bytes=0-99", 1000) == (0, 99)
        assert _parse_range("bytes=500-", 1000) == (500, 999)

    def test_suffix_range(self):
        assert _parse_range("bytes=-200", 1000) == (800, 999)

    def test_clamped_and_invalid(self):
        assert _parse_range("bytes=900-5000", 1000) == (900, 999)
        assert _parse_range("bytes=1000-", 1000) is None
        assert _parse_range("bytes=0-0", 0) is None


class TestDownloadApp:
    @pytest.fixture()
    def store(self, tmp_path):
        return JobStore(tmp_path / "jobs")

    @pytest.fixture()
    def app(self, store):
        return ZipDownloadApp(store)

    def _wait_done(self, store, job_id, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = store.get(job_id)
            if job and job.state == "done":
                return job
            if job and job.state == "error":
                raise AssertionError(job.error)
            time.sleep(0.01)
        raise TimeoutError("打包任务未在规定时间内完成")

    def test_full_job_lifecycle_and_resume(self, app, store):
        items = [Entry(name=f"f{i}.txt", src=f"内容{i}".encode()) for i in range(20)]
        environ = _make_environ("/jobs", "POST", extra={"zip_items": items, "zip_download_name": "打包.zip"})
        status, headers, body = _call(app, environ)
        assert status.startswith("202")
        import json

        job_id = json.loads(body)["id"]
        job = self._wait_done(store, job_id)
        assert job.fraction == 1.0 and len(job.entries) == 20

        # 状态轮询
        status, _, body = _call(app, _make_environ(f"/jobs/{job_id}"))
        assert status.startswith("200") and json.loads(body)["state"] == "done"

        # 整包下载
        status, headers, full = _call(app, _make_environ(f"/jobs/{job_id}/download"))
        assert status == "200 OK"
        assert headers["Accept-Ranges"] == "bytes"
        assert "Content-Range" not in headers  # 全量响应不带 Content-Range
        assert "UTF-8''" in headers["Content-Disposition"]
        assert "application/zip" in headers["Content-Type"]

        # 断点续传：前半段 + 后半段拼接必须与整包逐字节一致
        size = len(full)
        mid = size // 2
        s1, h1, head = _call(app, _make_environ(f"/jobs/{job_id}/download", headers={"Range": f"bytes=0-{mid - 1}"}))
        s2, h2, tail = _call(app, _make_environ(f"/jobs/{job_id}/download", headers={"Range": f"bytes={mid}-"}))
        assert s1 == s2 == "206 Partial Content"
        assert "Content-Range" in h1 and "Content-Range" in h2
        assert head + tail == full

        # 后缀形式
        _, _, suffix = _call(app, _make_environ(f"/jobs/{job_id}/download", headers={"Range": "bytes=-100"}))
        assert suffix == full[-100:]

    def test_partial_response_headers(self, app, store):
        environ = _make_environ("/jobs", "POST", extra={"zip_items": [Entry(name="a", src=b"x" * 5000)]})
        _, _, body = _call(app, environ)
        import json

        job_id = json.loads(body)["id"]
        self._wait_done(store, job_id)
        # 整包大小 = 5000 字节载荷 + ZIP 本地头/中央目录，取真实值而非硬编码。
        _, full_headers, _ = _call(app, _make_environ(f"/jobs/{job_id}/download"))
        total = int(full_headers["Content-Length"])
        assert total > 5000
        status, headers, part = _call(
            app, _make_environ(f"/jobs/{job_id}/download", headers={"Range": "bytes=100-199"})
        )
        assert status == "206 Partial Content"
        assert headers["Content-Range"] == f"bytes 100-199/{total}"
        assert headers["Content-Length"] == "100"
        assert len(part) == 100

    def test_unsatisfiable_range(self, app, store):
        environ = _make_environ("/jobs", "POST", extra={"zip_items": [Entry(name="a", src=b"abc")]})
        _, _, body = _call(app, environ)
        import json

        job_id = json.loads(body)["id"]
        self._wait_done(store, job_id)
        status, headers, _ = _call(
            app, _make_environ(f"/jobs/{job_id}/download", headers={"Range": "bytes=9999-"})
        )
        assert status.startswith("416")
        assert headers["Content-Range"].startswith("bytes */")

    def test_reuse_after_client_disconnect(self, app, store, tmp_path):
        # 打包一次完成；模拟浏览器断开后重新点击：直接复用成品，不重新打包。
        items = [Entry(name="a.txt", src=b"hello")]
        job = store.create()
        store.build(job, items)
        mtime = os.path.getmtime(job.path)
        time.sleep(0.01)

        # 重新点击：同一成品仍然可下载，文件未被重建。
        again = store.get(job.id)
        assert again.state == "done" and again.path == job.path
        assert os.path.getmtime(job.path) == mtime

        # 进程重启：新的 JobStore 实例仍能发现磁盘上的孤儿成品。
        revived_store = JobStore(store.workdir)
        orphan = revived_store.get(job.id)
        assert orphan is not None and orphan.state == "done"
        status, _, body = _call(ZipDownloadApp(revived_store), _make_environ(f"/jobs/{job.id}/download"))
        assert status == "200 OK" and zipfile.is_zipfile(io.BytesIO(body))

    def test_partial_file_never_served(self, store):
        job = store.create()
        part = store._part_path(job.id)
        part.write_bytes(b"not-a-zip")  # 假装打包中途崩溃留下半成品
        assert store.get(job.id) is None or store.get(job.id).state != "done"
        assert not os.path.exists(job.path)


# --------------------------------------------------------------------------- #
# 端到端：复现"勾选二十个文件"的完整场景
# --------------------------------------------------------------------------- #
def test_twenty_files_real_world_scenario(tmp_path):
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    items = []
    for i in range(20):
        p = src_dir / f"项目文件{i}.dat"
        p.write_bytes(f"payload-{i}".encode() * 100)
        items.append(Entry(name=f"下载目录/子文件夹/项目文件{i}.dat", src=p))
    # 两个同名文件 + 一个带路径穿越的名字
    items.append(Entry(name="下载目录/项目文件0.dat", src=b"dup"))
    items.append(Entry(name="../../项目文件0.dat", src=b"escape"))

    progress_log = []
    result = write_zip(
        tmp_path / "bundle.zip", items, progress=lambda f, d, t: progress_log.append(f)
    )
    assert progress_log[-1] == 1.0
    assert len(result.entries) == len(items)  # 一个都不少
    assert all("/" not in n and "\\" not in n for n in result.entries)  # 全部扁平

    with zipfile.ZipFile(tmp_path / "bundle.zip") as zf:
        names = zf.namelist()
        assert len(names) == len(set(names))  # 包内无重名
        assert all(info.flag_bits & 0x0800 for info in zf.infolist())  # 全部 UTF-8
        # 中文名原样可读
        assert "项目文件0.dat" in names


# --------------------------------------------------------------------------- #
# 真实 HTTP 服务器集成测试（wsgiref + urllib，验证浏览器实际收到的响应）
# --------------------------------------------------------------------------- #
class TestRealHttpServer:
    def test_browser_resume_over_real_http(self, tmp_path):
        import json
        import urllib.request
        from urllib.parse import quote
        from wsgiref.simple_server import make_server

        store = JobStore(tmp_path / "jobs")
        app = ZipDownloadApp(store)
        items = [Entry(name=f"中文{i}.txt", src=(f"数据{i}" * 500).encode()) for i in range(20)]

        httpd = make_server("127.0.0.1", 0, app)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            # 创建任务（直接走 store，等价于前端 POST /jobs）
            job = store.create(download_name="打包结果.zip")
            store.build(job, items)
            base = f"http://127.0.0.1:{port}/jobs/{job.id}/download"

            # 1) 全量下载
            with urllib.request.urlopen(base) as resp:
                assert resp.status == 200
                assert resp.headers["Accept-Ranges"] == "bytes"
                full = resp.read()

            # 2) 模拟浏览器断线后续传：只请求后半段
            req = urllib.request.Request(base, headers={"Range": f"bytes={len(full) // 2}-"})
            with urllib.request.urlopen(req) as resp:
                assert resp.status == 206
                assert resp.headers["Content-Range"].startswith(f"bytes {len(full) // 2}-")
                tail = resp.read()
            assert full[len(full) // 2 :] == tail

            # 3) Content-Disposition 同时带 ASCII 回退名和 UTF-8 编码名
            req2 = urllib.request.Request(base, headers={"Range": "bytes=0-99"})
            with urllib.request.urlopen(req2) as resp:
                cd = resp.headers["Content-Disposition"]
                assert "filename*=UTF-8''" in cd
                assert quote("打包结果.zip") in cd

            # 4) 包内容：20 个唯一条目、中文名正确、无目录层级
            import io as _io

            with zipfile.ZipFile(_io.BytesIO(full)) as zf:
                names = zf.namelist()
                assert len(names) == 20 and len(set(names)) == 20
                assert all("/" not in n for n in names)
                assert "中文0.txt" in names
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


# --------------------------------------------------------------------------- #
# 边界条件：空批次、单文件、多形态输入
# --------------------------------------------------------------------------- #
class TestEdgeCases:
    def test_empty_archive(self, tmp_path):
        events = []
        result = write_zip(tmp_path / "e.zip", [], progress=lambda f, d, t: events.append(f))
        assert result.entries == []
        assert events == [0.0, 1.0]  # 从 0 起步，空归档直接收尾到 1.0
        with zipfile.ZipFile(tmp_path / "e.zip") as zf:
            assert zf.namelist() == []

    def test_single_file(self, tmp_path):
        result = write_zip(tmp_path / "s.zip", [Entry(name="only.txt", src=b"data")])
        assert result.entries == ["only.txt"]

    def test_plan_accepts_dict_tuple_pathlike(self, tmp_path):
        from web.packaging import plan_entries

        f = tmp_path / "p.bin"
        f.write_bytes(b"abc")
        planned = plan_entries(
            [
                {"name": "a.txt", "src": b"1"},
                ("b.txt", b"22"),
                Entry(name="c.txt", src=f),
            ]
        )
        assert [p.name for p in planned] == ["a.txt", "b.txt", "c.txt"]
        assert [p.size for p in planned] == [1, 2, 3]

    def test_progress_with_unknown_size_callable(self, tmp_path):
        import io as _io

        def opener():
            return _io.BytesIO(b"z" * 50000)

        events = []
        write_zip(
            tmp_path / "u.zip",
            [Entry(name="known", src=b"a" * 100), Entry(name="unknown", src=opener)],
            progress=lambda f, d, t: events.append(f),
        )
        assert events[0] == 0.0 and events[-1] == 1.0
        assert events == sorted(events)  # 混合已知/未知大小仍单调

    def test_deflated_archive_still_valid(self, tmp_path):
        result = write_zip(
            tmp_path / "z.zip",
            [Entry(name="compressible.txt", src=b"abab" * 1000)],
            compress=True,
            compress_level=1,
        )
        with zipfile.ZipFile(tmp_path / "z.zip") as zf:
            info = zf.getinfo("compressible.txt")
            assert info.compress_type == zipfile.ZIP_DEFLATED
            assert zf.read("compressible.txt") == b"abab" * 1000
        assert result.entries == ["compressible.txt"]

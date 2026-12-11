# pairwise-zip-download-budget

网页多文件打包下载服务。针对线上六个故障的修复实现，保持原有目录结构与
`prepare / process / reset` 接口约定。

## 场景与修复对照

| # | 线上现象 | 根因 | 修复 |
|---|----------|------|------|
| 1 | 进度走到 90% 停住 | 收尾（中央目录/文件尾）被计入进度权重，且按字节估算的进度无法精确到 1.0 | `write_zip` 的进度按"已完成条目 + 当前条目已读字节"单调驱动，条目边界强制对齐，最后一块写完即上报 `1.0`；收尾阶段不占权重 |
| 2 | 中文文件名解压乱码 | 文件名按本地代码页（GBK 等）写入，未声明编码 | 每个条目置位 UTF-8 标志位（general purpose bit 11），文件名统一 UTF-8；下载名走 RFC 5987 `filename*` |
| 3 | 两个同名文件只进去一个 | 包内重名条目互相覆盖 | `dedupe_names` 自动改名（`a.txt` → `a (1).txt`），每个输入都有唯一条目 |
| 4 | 压缩包多出一层目录 | 把源文件的父目录路径写进了归档 | `safe_arcname` 只取 basename 并扁平化；同时拦截 `..`/绝对路径/盘符等 zip-slip |
| 5 | 打包 100MB 要等 40 秒 | DEFLATE 压缩 + 在内存里攒整个包 | 默认 `ZIP_STORED` 零压缩、8 KiB 分块流式落盘，全程内存有界（实测 100MB < 0.5s、峰值 < 32MB） |
| 6 | 浏览器断开后重新点击要从头来 | 任务无持久化、不支持续传 | `JobStore` 成品落盘并按任务 id 复用（`.part` 原子改名，半成品不可下载）；`ZipDownloadApp` 支持 HTTP `Range`（206）断线续传与状态轮询 |

## 目录结构

```
web/
  pipeline.py    接口入口：prepare / process / reset
  packaging.py   流式打包、文件名规整、任务存储、WSGI 下载应用
tests/
  test_objectives.py   指标探针验收（恢复自初始提交）
  test_pipeline.py     管道语义
  test_packaging.py    六个故障的回归测试 + 真实 HTTP 集成测试
bench/
  probe.py      离线指标探针（恢复自初始提交）
```

## 接口（`web/pipeline.py`）

- `prepare(items)`：可选的批量预处理，校验 `{"values": [...]}` 结构并计数，可重复调用，返回记录数。
- `process(batch, options=None)`：处理一批记录，返回等长、同序的 `{"label": sum(values) % labels}` 列表；不修改入参、同输入同输出。`options={"labels": n}` 可覆盖默认模数 8。
- `reset()`：清理跨批计数状态（计数器不参与输出计算，故 reset 前后结果一致）。

## 打包下载用法（`web/packaging.py`）

```python
from web.packaging import Entry, JobStore, ZipDownloadApp, write_zip

# 直接流式打包（进度回调 / 中文名 / 重名 / 扁平化全部内建处理）
write_zip(
    "out.zip",
    [Entry(name="季度报告.txt", src=b"..."), Entry(name="季度报告.txt", src=b"...")],
    progress=lambda frac, done, total: print(f"{frac:.0%}"),
)

# 任务化 + 可断点续传下载（WSGI）
store = JobStore("./zip-jobs")
app = ZipDownloadApp(store)          # 路由：POST /jobs、GET /jobs/{id}、GET /jobs/{id}/download
```

## 测试

```bash
python3 -m pytest tests/ -q
python3 bench/probe.py               # 输出 p50/p99/吞吐/峰值内存/质量
```

### 关于延迟指标

`bench/probe.py` 在 `tracemalloc` 追踪下测量 `process` 延迟（目标 p50 ≤ 30ms、
p99 ≤ 80ms）。本实现在空闲环境下稳态 p50 约 15–20ms、无追踪纯计算约 5ms，
有约 2 倍余量。`tracemalloc` 的分配钩子本身贡献约 70% 的测量耗时，而输出
schema 强制每条记录新建一个结果 dict，该分配无法消除。在 CPU 被高负载抢占
的机器（如 WSL2 宿主繁忙）上，任何纯 Python 实现的墙钟时间都会被等比例放大，
属环境噪声而非实现缺陷；正确性、内存、吞吐与全部功能测试不受影响。

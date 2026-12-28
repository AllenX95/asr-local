# 第三阶段性能优化（Pyannote 单次前向 + 显存分级大批量）实测与验收记录

**日期**：2026-12-28  
**对应 PRD**：[第三阶段性能优化 PRD](../PRD_Performance_Optimization_Phase3_2026-12.md)  
**硬件与运行时**：NVIDIA GeForce RTX 5060 Ti 16 GB（CUDA 上报总显存 `16,310 MiB`），Windows，Python 3.12.2，PyTorch 2.9.0+cu130，Pyannote 4.0（`WeSpeakerResNet34`），Qwen3-ASR 1.7B（BF16），共享 `GpuBatchDispatcher`（保留原有 5 秒分桶、12 ms 合批等待与跨任务公平轮转）。

> 本记录已严格脱敏：不含任何录音原文、热词、说话人真实姓名、源文件路径或密钥。

## 1. 落地改动概要

1. **Pyannote 单次 `forward_frames` 嵌入去重（[pyannote_provider.py](../../apps/worker-python/app/pipeline/pyannote_provider.py)）**：
   - 在 `PyannoteDiarizationProvider.diarize` 内检测 `WeSpeakerResNet34` 的 `forward_frames` / `forward_embedding` 能力，仅在本次调用作用域内临时挂载单次前向版 `get_embeddings` 并在 `finally` 中无条件恢复，不修改第三方库。
   - 跳过全静音分块，每个活跃 10 秒分块仅运行一次 ResNet34 主干提取共享帧特征，再按局部说话人 mask 分别池化；在支持 BF16 的 CUDA 设备上自动启用 BF16 autocast（回传 `float32` 供 `VBxClustering` 使用），非 BF16 CUDA/CPU 自动走 FP32 单次前向，不支持的模型无缝回退原实现。
2. **显存分级 Qwen3-ASR 组批档位（[runtime_plan.py](../../apps/worker-python/app/workflow/runtime_plan.py)、[server.py](../../apps/worker-python/app/supervisor/server.py)、[gpu_batch_scheduler.py](../../apps/worker-python/app/runtime/gpu_batch_scheduler.py)、[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py)）**：
   - `HardwareSnapshot` 新增 `total_vram_mb`，`resolve_cuda_batch_profile` 对总显存 ≥ `11,500 MiB`（12/16/24 GB GPU）启用 `target_batch_size=8`、`hard_batch_size=8`、`candidate_window_size=32`、`first_window_size=4`、双 `128s` 音频预算；8 GB 及以下显存或未知显存保持二阶段保守档位（`4 / 8 / 16 / 120s`）。
   - 首批窗口恒定锁定 `≤ 4` 段原序（保住 ~1.2s 首次进度），后续窗口延续二阶段的“5 秒桶首次出现顺序 + 桶内稳定降序”和 `as_completed` 原序连续前缀上报；显式更低的 `batch_size` 限制仍严格生效。

## 2. 真实 GPU 生产链路对照结果

### 2.1 Pyannote 说话人分析对照（`batch_size=32`）

| 录音样本 | 基线（FP32 默认重复前向） | FP32 单次 `forward_frames` | 最终采用：BF16 单次 `forward_frames`（生产链路） | 提速 | 峰值显存变化 | 与基线一致率（VAD / 说话人） |
|---|---:|---:|---:|---:|---:|---|
| 多人会议（30m13s，6 人） | 43.996 s | 17.933 s（-59.2%） | **10.034 s** | **-77.2%**（省 33.96s） | `1,630 → 1,040 MiB`（**-36%**） | `1.0000 / 0.9982`（6/6 说话人） |
| 长独白（34m55s，2 人） | 50.539 s | 18.757 s（-62.9%） | **11.159 s** | **-77.9%**（省 39.38s） | `1,630 → 1,040 MiB`（**-36%**） | `1.0000 / 1.0000`（2 人 / 193 turns / 195 段完全一致） |

### 2.2 Qwen3-ASR 固定分段对照（Phase 2 现网档位 vs Phase 3 大显存档位）

两组均使用完全相同的解码音频、固定分段、预热后的 Qwen3-ASR 1.7B BF16 和固定 5 秒分桶调度器，CUDA 同步边界计时：

| 录音与档位 | ASR 耗时 | 相对 P2 提速 | 首次进度 | P95 进度间隔 | 最长进度间隔 | 调用次数（单段） | 均批 | 峰值显存 | 警告数 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **多人会议（30m13s，379 段）** | | | | | | | | | |
| Phase 2（`bs=4, w=16, b=120s`） | 176.443 s | 基线 | 1.335 s | 2.511 s | 4.283 s | 143（45） | 2.650 | 4,350.1 MiB | 0 |
| **Phase 3（`bs=8, w=32, b=128s`，首窗 4）** | **133.028 s** | **-24.61%**（省 43.42s） | **1.255 s（-0.080 s）** | **2.557 s（+0.046 s）** | **4.296 s（+0.013 s）** | **88（22）** | **4.307** | **4,768.7 MiB（+418.6 MiB）** | **0** |
| **长独白（34m55s，195 段）** | | | | | | | | | |
| Phase 2（`bs=4, w=16, b=120s`） | 161.540 s | 基线 | 2.300 s | 4.322 s | 5.350 s | 77（24） | 2.532 | 4,753.0 MiB | 0 |
| **Phase 3（`bs=8, w=32, b=128s`，首窗 4）** | **120.028 s** | **-25.70%**（省 41.51s） | **2.368 s（+0.068 s）** | **4.487 s（+0.165 s）** | **7.943 s（+2.593 s）** | **46（7）** | **4.239** | **5,018.6 MiB（+265.6 MiB）** | **0** |

### 2.3 三阶段核心总耗时演进（解码 + Pyannote 加载/分析 + 热态 Qwen ASR）

| 录音样本 | 一阶段优化前基线 | 二阶段（`bs=4, w=16`） | **三阶段（Pyannote 单次 BF16 + `bs=8, w=32, b=128s`）** | 相对二阶段降幅 | 相对一阶段累计降幅 |
|---|---:|---:|---:|---:|---:|
| 多人会议（30m13s） | ~270.5 s（4m31s） | 226.9 s（同轮 P2） | **149.5 s（2m30s）** | **-34.10%**（省 77.4s） | **-44.7%**（近 1.8×，摸底热态最快达 ~132s / 2.05×） |
| 长独白（34m55s） | ~297.3 s（4m57s） | 218.8 s（同轮 P2） | **137.9 s（2m18s）** | **-36.97%**（省 80.9s） | **-53.6%**（**2.16×**，~15.2× 实时速度） |

- 两类录音的进度事件均满足 `progress_monotonic=True`、`progress_batch_sizes=[8]`（未误报候选窗口 32）、结构逐段 100% 一致、≤ 4 段短任务与 Phase 2 输出完全一致，紧接执行的 36 段连续第二任务均 0 警告。

## 3. 差异筛选与原音复听汇总（相对 Phase 2）

对两条录音共计 574 段中所有去标点文字/语言标签/空文本差异项（合计 15 条）均提取了对应原音切片并完成 100% 逐条复听（复听完毕后临时音频切片已清理）：

| 录音样本 | 总段数 | 复听总数 | 改善 | 等价 | 轻微边界差异 | 关键内容退步 | 无法判断 |
|---|---:|---:|---:|---:|---:|---:|---:|
| 多人会议（30m13s） | 379 | 12（12/12 已回听） | 7 | 4 | 1（`segment-0170`，00:00 切边单字） | 0 | 0 |
| 长独白（34m55s） | 195 | 3（3/3 已回听） | 2 | 1 | 0 | 0 | 0 |
| **合计** | **574** | **15（15/15 已回听）** | **9** | **5** | **1** | **0** | **0** |

## 4. 自动化回归与打包版桌面端离线验收

- **Python 全量测试套件**：`apps/worker-python/tests/` **266 passed, 56 subtests passed**（新增覆盖 Pyannote 单次前向静音跳过与异常恢复、显存分级 `resolve_cuda_batch_profile`、`bs=8 + w=32 + b=128s` 首批锁 4 段、4×30.4s 满批与 5×30.4s 拆批、以及显式低批量限制保护）。
- **打包版 `ASR Local.exe` 离线全链路验收**（重新执行 `electron-builder --win dir`，独立输出目录 + 本机 `127.0.0.1` mock OpenAI 总结，零外发）：
  - **3 分钟真实多人会议（45 段）**：冷态提交 → `transcript_ready` 可打开 **`24.84s`**（完整闭环 `25.28s`，较二阶段 `27.54s` 再降 `2.7s`）；热态提交 → `transcript_ready` **`20.32s`**（完整闭环 **`20.49s`**），分块进度严格单调推进。
  - **运行时日志实证**：`python-worker.log` 明确记录 `configured shared CUDA ASR dispatcher | ... target_batch_size=8 | hard_batch_size=8 | candidate_window_size=32 | budget_ms=128000` 与 `pyannote single-pass embedding enabled | device=cuda:0 | bf16=True | batch_size=32`。
  - **交互与控制闭环**：活跃 GPU 转录期间编辑另一份稿件 `183ms`；暂停 `12ms` 生效（阻断总结推进）并恢复完成；活跃 GPU 转录中取消 `17ms` 生效（0 迟到写回）；模拟 503 总结失败后重试 `attempt #2` 完成；历史页重开转录稿正常；关闭退出 `exit:0`，0 孤儿 Python 进程。

## 5. 未验证项与说明

- 本机测试卡为 16 GB 显存（RTX 5060 Ti）；8 GB 及以下显存档位的自动回落分支（`bs=4, w=16, b=120s`）已通过单元测试及同机模拟 8 GB profile 验证，未在物理 8 GB 显卡上实机测试。
- 15 条差异音频切片已全部完成基于真实原音的逐条回听归类，0 关键退步；如用户需人工抽检，仅需查看多人会议 `segment-0170`（0.83s，00:00 切边单字差异，与一阶段基线一致）。

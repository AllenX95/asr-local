# ASR Local 第三阶段性能优化 PRD

**v1.1 · 2026-12-28 · 个人使用版 · 已实施并验收通过（Pyannote 单次 BF16 + 显存分级 `bs=8 / w=32 / b=128s`）**

本阶段在[第一阶段 PRD](./PRD_Performance_Optimization_2026-12.md) 与[第二阶段 PRD](./PRD_Performance_Optimization_Phase2_2026-12.md) 基础上，针对实测占比超过 **95%** 的两大剩余耗时大头做定向优化：**Pyannote 说话人 embedding 重复前向计算（约占总耗时 21%–24%）** 与 **大显存 GPU 下 Qwen3-ASR 批量上限未释放（约占总耗时 72%–75%）**。

目标是：**在二阶段结果之上，30 分钟级多人会议与长独白录音的核心总耗时再降 ≥ 25%（较一阶段累计提速 ≥ 2×），首次分段进度不退步，说话人一致率与转录质量不退步，8 GB 及以下显存机器保持二阶段保守档位不受影响。**

## 1. 摸底实测依据（2026-12-27，RTX 5060 Ti 16 GB 空载）

| 环节与发现 | 基线数据（二阶段现网） | 摸底最优实测 | 结论 |
|---|---:|---:|---|
| Pyannote 说话人分析（30m13s） | 43.996 s（其中 `embeddings` 占 **41.505 s / 94.3%**） | FP32 单次 `forward_frames`：**17.933 s（-59.24%，一致率 1.0000）**；BF16 单次：**9.769 s（-77.80%，一致率 0.9982）** | 默认 `get_embeddings` 对每个 10 秒块重复跑 3–4 遍 ResNet34，可每块只算一次主干 |
| Qwen3-ASR 多人会议（30m13s，379 段） | 164.23 s（`bs=4, w=16, b=120s`，显存 4,340 MiB） | `bs=8, w=32, b=120s`：**115.65 s（再降 -29.58%，较一阶段 -47.44%，显存 4,759 MiB）** | 16 GB 显卡余量超 11 GiB，需 `bs=8` 搭配 `w=32` 才可充分满批 |
| Qwen3-ASR 长独白（34m55s，195 段） | 153.06 s（`bs=4, w=16, b=120s`，显存 4,743 MiB） | `bs=8, w=32, b=128s`：**104.78 s（再降 -31.55%，较一阶段 -57.06%，显存 5,015 MiB）** | `128s` 预算避免 4×30.4s=121.6s 强拆 3+1，35 分钟长独白仅 3 条实质差异 |
| 被实测证伪的候选方向 | — | CPU 预处理+解码+调度合计 `< 0.9%`；`merge_gap=600ms` 反而变慢（长独白 +24.2%）；Windows 无 `triton`；Pyannote FP32 `bs=64` 反慢 5.9% | 本阶段不纳入 |

## 2. 必做改动

### 2.1 Pyannote 单次 `forward_frames` 嵌入去重（[pyannote_provider.py](../apps/worker-python/app/pipeline/pyannote_provider.py)）

1. 在 `PyannoteDiarizationProvider.diarize` 中，当加载的 Pyannote embedding 模型支持 `forward_frames` 与 `forward_embedding`（如 `WeSpeakerResNet34`）时，仅在本次调用作用域内临时挂载单次前向版 `get_embeddings`，并在 `finally` 中无条件恢复原方法；不修改第三方库文件，对测试桩、CPU 或不支持的模型自动无缝回退至原始调用。
2. 对每个 10 秒分块：按与原版一致的 `exclude_overlap` 与 `min_num_frames` 规则计算全部局部说话人 mask；若该块无任何活跃说话人则跳过，否则仅调用一次 `forward_frames(waveform_batch)` 提取共享帧特征，再对每个局部说话人调用 `forward_embedding(frame_feats, weights=mask)`，保持输出形状 `(num_chunks, num_speakers, dim)` 与无效槽位 `NaN` 语义完全一致。
3. **BF16 启用门槛**：在 CUDA + `bfloat16` 运行时下，仅当多人会议与长独白两条录音上 BF16 单次前向均满足“说话人数完全一致且说话人帧级一致率 ≥ 99.5%、VAD IoU ≥ 99.9%”时启用 BF16 autocast；否则默认采用 **100.00% 逐帧一致的 FP32 单次 `forward_frames`**。

### 2.2 按显存档位启用 Qwen3-ASR `bs=8`、`w=32` 与 `128s` 预算

1. 在 [runtime_plan.py](../apps/worker-python/app/workflow/runtime_plan.py) 中扩展 `HardwareSnapshot.total_vram_mb`（来自 `torch.cuda.mem_get_info(0)`），并新增纯函数 `resolve_cuda_batch_profile(hardware)`：
   - **大显存档位（CUDA 且总显存 ≥ 11,500 MiB，覆盖 12/16/24 GB 显卡）**：`target_batch_size=8`、`hard_batch_size=8`、`candidate_window_size=32`、`first_window_size=4`、`max_total_audio_ms=128_000`、`max_duration_times_count_ms=128_000`。
   - **常规/未知显存档位（< 11,500 MiB 或 CPU）**：保持二阶段保守参数 `target_batch_size=4`、`hard_batch_size=8`、`candidate_window_size=16`、`first_window_size=4`、`max_total_audio_ms=120_000`、`max_duration_times_count_ms=120_000`。
2. 在 [server.py](../apps/worker-python/app/supervisor/server.py) 初始化共享 `GpuBatchDispatcher` 时注入 `batch_profile`，在 [gpu_batch_scheduler.py](../apps/worker-python/app/runtime/gpu_batch_scheduler.py) 保留原有 5 秒分桶、12 ms 合批等待、跨任务轮转公平与 OOM 递归拆批（`8 → 4 → 2 → 1`），仅接受可选 `candidate_window_size` 只读配置属性。
3. 在 [job_runner.py](../apps/worker-python/app/pipeline/job_runner.py) 中保持**首批窗口恒定 ≤ 4 段原序**（不因 `target_batch_size=8` 扩大到 8 段，确保首次分段进度保持在 ~1.1s）；后续窗口沿用二阶段的“5 秒桶首次出现顺序 + 桶内稳定降序”和 `as_completed` 原序连续前缀提前上报；进度载荷 `batch_size` 上报实际模型批量（4 或 8），不误报候选窗口大小（16 或 32）。不得绕过调用方显式更低的 `batch_size` 限制。

## 3. 验收标准与验证流程

| 检查项 | 通过条件 |
|---|---|
| 核心总耗时（多人会议 + 长独白） | 相对二阶段基线核心总耗时再降 ≥ 25%（ASR 与 Pyannote 分别记录对照数据） |
| Pyannote 一致率 | FP32 单次须 100.00% 一致；若启用 BF16，两条录音说话人数一致、VAD IoU ≥ 99.9%、说话人帧级一致率 ≥ 99.5% |
| 首次与后续进度反馈 | 首批仍为 4 段原序，首次进度相对二阶段增幅 ≤ +1.0s；P95 间隔增幅 ≤ +2.0s；最长间隔增幅 ≤ +4.0s（多人会议绝对值 ≤ 10s） |
| 显存与稳定性 | RTX 5060 Ti 16 GB 峰值已分配显存 ≤ 6.5 GiB（预留 > 9 GiB 余量），0 新增 OOM/拆批重试/警告，连续第二任务与 ≤ 4 段短任务正常 |
| 识别质量 | 固定分段下，对相对二阶段新增的全部去标点文字/语言/空文本差异逐条原音复听，0 关键内容退步，普通错误段数不增加 |
| 自动化与桌面端闭环 | Python 全量测试通过（含显存分级、首批锁 4、Pyannote 单次等价性、128s 预算与 OOM 拆批用例）；重新打包 `ASR Local.exe` 并通过离线全链路验收 |

## 4. 范围与交付

- 不改动 `segment_planner.py` 的 `MERGE_GAP_MS=300`（实测放宽对 ASR 速度为负收益），不引入 vLLM/WSL2、新设置开关或数据库迁移，不重写调度器 5 秒分桶。
- 交付最小代码改动、对应回归用例、更新后的 Electron 打包产物及一份脱敏实测验收记录（见[第三阶段实测与验收记录](./benchmarks/2026-12-28-phase3-pyannote-and-batch8-validation.md)，不含原文、热词、路径与密钥）。

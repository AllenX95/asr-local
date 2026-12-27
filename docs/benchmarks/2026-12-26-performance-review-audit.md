# ASR Local 性能评审复核与独立全栈审计报告

**审计日期**：2026-12-26　**基线**：`main` 分支 `6d2875e` 加审计时的工作区改动　**状态**：审计报告，尚未实施  
**对照文档**：[2026-12-26-performance-review.md](./2026-12-26-performance-review.md)

---

## 总体结论

Codex 的这份评审是一份**代码定位准确、实验方法克制、安全边界清晰**的高质量初评：12 项建议全部对应真实代码路径，没有编造问题，且明确守住了“不以降低模型精度、削弱安全校验或破坏恢复语义换速度”的底线。

但对照全栈源码与 [worker-contract-v2.md](../worker-contract-v2.md) 做完独立核查后，原评审存在 **4 个系统性盲区与优先级偏差**：

1. **冷启动关键路径完全遗漏**：`Electron` 启动时在调用 `new BrowserWindow()` **之前**同步阻塞等待 Python 冷启动（含 `torch` / `pyannote.audio` / `qwen_asr` 预加载，实测冷导入可达 ~30s+）、`PRAGMA quick_check`、`workflow.list` 全量读取与数百次同步 `realpathSync.native`，导致用户双击启动后长时间看不到窗口。
2. **局部实验掩盖了真实生产瓶颈**：
   - Codex 把正常交互下**几乎零调用**的 `#02`（`workflow.get` timeline）排在 P0；
   - 因 `#04` 使用了内存 SQLite，低估了真实 Windows 磁盘下缺少 `PRAGMA synchronous=NORMAL` 造成的逐条 `fsync` 阻塞，以及 `job_runner` + `supervisor` 导致的**每批 4 次重复写入**；
   - `#08`（GPU 组批）只指出了调度器队头阻塞，漏掉了与之强耦合的 `job_runner` **4 段同步阻塞提交栏栅**和 **`30_400 × 4 = 121_600 > 120_000` 的 padding 预算悬崖**——不联动修复这三点，单改调度器收益会被压缩到极小。
3. **遗漏了多个“零协议改动、极高投入产出比”的 P0 止血项**：例如 `encode_response`/`encode_event` 对每条出站消息递归深拷贝后直接丢弃拷贝、每次启动 `_migrate_to_v2` 无条件重写全部历史 `workflow.clear` 记录、每个本地转录任务执行 3 次 `gc.collect() + cuda.empty_cache()`（其中 2 次操作 `None` 且 1 次无锁冲刷并发 Qwen 显存池）。
4. **未充分利用 Contract v2 已定义的轻量读模型**：[worker-contract-v2.md](../worker-contract-v2.md#L677) 与 [#L789-L820](../worker-contract-v2.md#L789-L820) 本身就规定 `timeline`、`workflow.list` 不返回大正文，`workflow.event` 不重复不可变 `Spec`。很多原本被归入第二阶段的大改造，其实可以拆出零风险的第一阶段快赢。

---

## 第一部分：对 Codex 12 项建议的逐项评估与优先级重校

### 总览对比

| 编号 | 优化项 | Codex 优先级 | 建议优先级 | 评估结论 |
|---|---|---|---|---|
| 01 | 直接读取 float32 音频 | P0 | **P0（维持）** | 完全准确、零风险；可延伸至 FFmpeg 管道直读省掉 220 MiB/h 磁盘 I/O |
| 02 | 精简任务时间线查询 | P0 | **拆分：裁剪字段 P0 / 改条数 P2** | 正常路径几乎不调 `get()`；不剥离 `state`，8 条仍占 0.89 MiB，剥离后仅 ~1.5 KiB |
| 03 | 复用总结分块字符计数 | P0 | **P0/P1（维持）** | 完全准确；可用整数等价式做到 O(N) 时间 + O(1) 内存，无需前缀数组和二分 |
| 04 | 降低进度快照存储与传输 | P0 | **P0（维持，实际影响更大）** | 真实磁盘下叠加 `synchronous=FULL`、4× 重复提交、7× 全量遍历；Phase 1 可先从 `workflow_events` 剥离 `state` |
| 05 | 源文件 SHA256 移出事件循环 | P1 | **P1（维持，补充阻断项）** | 准确，但遗漏 `server._defer_events` 全局锁阻断、提交后立刻重算第二遍、以及同步 `shutil.rmtree` |
| 06 | 历史文件按需加载、增量刷新 | P1 | **P1（维持，方案可更优）** | `readdir` 已返回 `.json` 列表，可直接做到关联 JSON **0 syscall**；需补跳 `.workflow` |
| 07 | 任务列表轻量化和分页 | P1 | **P1（维持，可拆出 P0 快赢）** | 前端与主进程零处读取列表项的参考文档正文与 prompt，先裁剪字段即可立刻减重 95%+ |
| 08 | 提高 GPU 批次利用率 | P1 | **P0（上调，需联动改造）** | 仅改 `_plan_locked` 不够，必须联动扩大 `job_runner` 提交窗口、修正 `120_000 ms` 预算悬崖和 `_take_locked` |
| 09 | 优化 Markdown 编辑和预览 | P1 | **P1（维持，问题范围更大）** | 遗漏 `largeMode` 为空壳、切文件污染 Undo 栈泄漏内存、主线程 `DOMPurify` + `v-html` 瓶颈、`previewTimer` 泄漏 |
| 10 | 主进程异步写日志 | P1 | **P1（维持，补退出排空）** | 建议改为常驻文件句柄+批量合并；`main.ts` 直接调用 `app.exit(0)`，退出前必须显式 `flush` |
| 11 | 合并重复初始化请求 | P2 | **P0/P1（上调并改方案）** | 4 次 `environment_snapshot()` 是错峰串行发生的，单纯“合并在途 Promise”拦不住，需缓存 `hello.capabilities` |
| 12 | 评估 Pyannote 模型复用 | P2 | **P2（维持，伴生 Bug P0）** | 实测权重仅 31.3 MB，显存风险被高估；但每任务 3 次 `release_gpu_resources` 的 Bug 应立即 P0 修复 |

---

### 逐项详细核查

#### 01 · 直接读取 float32 音频（维持 P0）
- **核实**：[audio.py](../../apps/worker-python/app/audio.py#L181-L193) 的 `sf.read(wav_path, always_2d=False)` 确实先分配 `float64`（8 B/采样点）再在 `_ensure_float32_mono` 转为 `float32`（峰值 12 B/采样点）。对于 `pcm_s16le`，`int16 / 32768.0` 仅需 16 bit 尾数，直接读 `dtype="float32"` 逐点无损，4 小时录音可省 ~1.72 GiB 峰值内存（3 路并发时可达 ~5.16 GiB）。
- **补充建议**：
  - 长远看，[audio.py](../../apps/worker-python/app/audio.py#L91-L109) 写盘 `normalized.wav`（110 MiB/h）→ `sf.read` 读回 → [pyannote_provider.py](../../apps/worker-python/app/pipeline/pyannote_provider.py#L40-L42) 直接用内存张量 → [job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L307) 删除该文件，整套磁盘往返可改为 FFmpeg `-f f32le pipe:1` 管道直读（保留 WAV 写盘仅在 `ASR_LOCAL_KEEP_NORMALIZED_WAV=1` 或兼容旧测试接口时使用）；若输入已是 16 kHz 单声道 WAV，更可跳过 FFmpeg。

#### 02 · 精简任务时间线查询（拆分：剥离 `state` P0 / 改条数 P2）
- **高估原因**：全仓 `rg` 证实 [workflowStore.ts](../../apps/desktop-electron/src/stores/workflowStore.ts#L78-L91) / [#L119](../../apps/desktop-electron/src/stores/workflowStore.ts#L119) / [#L164](../../apps/desktop-electron/src/stores/workflowStore.ts#L164) 的 `runtime.get()` 在正常交互中**几乎从不被调用**（冷启动时 `selectedWorkflowId` 为 `null`，点击任务或展开“产物与诊断信息”均不调 `get()`；仅在事件序号跳跃/异常对账时触发）。因此单纯把 `timelineLimit` 从 200 改为 8 不足以列为 P0。
- **遗漏的真正根因**：[registry.py](../../apps/worker-python/app/workflow/registry.py#L420-L425) 直接返回原始 `event_json`（每条都嵌套了完整 `state` 含 100 KiB+ 参考文档），而 [worker-contract-v2.md §10.5](../worker-contract-v2.md#L805-L820) 与前端类型 [types.ts](../../apps/desktop-electron/src/workflows/types.ts#L105-L112) 明确规定 `timeline` 仅含 `{ sequence, attempt_id, type, stage, occurred_at, detail }`。**只把条数降到 8 仍要传 0.89 MiB；按契约剥离 `state` 后 8 条仅 ~1.5 KiB（缩小 ~600 倍）**，且可防止 Vue 深度 `ref` 代理 8 份重复快照。
- **伴生缺陷**：`reconcileWorkflow`（[workflowStore.ts](../../apps/desktop-electron/src/stores/workflowStore.ts#L78-L91)）缺少按 `workflowId` 的在途去重，连续丢序时会并发打爆多个 `workflow_v2_get`；`registry.py` 的 `timeline(limit=0)` 未短路返回 `[]` 且读方法均未加 `self._lock`。

#### 03 · 复用总结输入的字符计数（维持 P0/P1）
- **核实**：[openai_compatible.py](../../apps/worker-python/app/summary/openai_compatible.py#L2402-L2460) 的二分查找确实在每次迭代拼接全文与参考材料并做逐字符 `_is_cjk` 扫描，且 `remaining = text[cursor:]` 每块复制一次剩余后缀。由于运行在 asyncio 事件循环上，4 小时会议（25 万字+参考稿）会同步卡住事件循环数秒。
- **更优实现**：观察 [_estimate_tokens](../../apps/worker-python/app/summary/openai_compatible.py#L2365-L2370)，当 `user` 非空时：
  `cjk + ceil(non_cjk / 4) <= R` 与 `4 * cjk + non_cjk <= 4 * R` **严格逐位整数等价**。
  因此根本不需要二分查找，也不需要分配数 MB 的前缀和整数数组：用合并后的 C 引擎正则 `[\u2E80-\u30FF\u3400-\u4DBF\u4E00-\u9FFF\uAC00-\uD7AF\uF900-\uFAFF]+`（原 `2E80..2FFF`、`3000..303F`、`3040..30FF` 连续可合并）做单遍 O(N) 线性推进，即可做到 **O(1) 额外内存、~1–2 ms**。此外，调用方（[#L133](../../apps/worker-python/app/summary/openai_compatible.py#L133)、[#L226](../../apps/worker-python/app/summary/openai_compatible.py#L226)）在进入分块前已扫描过全文一次，可消除重复预检。

#### 04 · 避免重复存储和传输任务快照（维持 P0，实际影响远大于内存测试）
- **核实与放大器揭示**：Codex 仅在内存 SQLite 测得 200 次更新耗时 136.56 ms，但真实 Windows 环境下单次进度更新实际上叠加了 **4 个未被提及的放大器**：
  1. **每次提交同步 `fsync`**：[registry.py](../../apps/worker-python/app/workflow/registry.py#L40-L41) 开启了 WAL 但未设 `PRAGMA synchronous=NORMAL`（默认 `FULL`），每次进度提交都在事件循环上同步触发 `FlushFileBuffers()`。
  2. **每批 4 次完全相同的重复提交 + 竞态**：见独立审计 P0 新 06。
  3. **单次进度经历 7 次完整 100 KiB+ 快照遍历**：`registry.get_snapshot` 反序列化 → [supervisor.py](../../apps/worker-python/app/workflow/supervisor.py#L780) 无意义的 `json.loads(json.dumps(current))`（`current` 本就是刚解析的新对象）→ `_dump(snapshot, sort_keys=True)` → `_dump(event, sort_keys=True)`（再次序列化整个 `snapshot`）→ [codec.py](../../apps/worker-python/app/ipc/v2/codec.py#L526) `validate_envelope` 调用 `normalize_json` 完整深拷贝并丢弃 → `json.dumps(event)` → Electron 主进程 `JSON.parse` + IPC 结构化克隆。
  4. **10s 无条件心跳污染**：[supervisor.py](../../apps/worker-python/app/workflow/supervisor.py#L769-L772) 即使 100 ms 前刚上报过 `phase_progress` 仍强制落库一条完整心跳快照，不仅膨胀 DB，还会把 UI 仅展示的最后 8 条时间线全部挤成无意义的 `heartbeat`。
- **零协议破坏的 Phase 1 捷径**：全仓检索证实 `workflow_events` **仅被 `timeline()` 读取，从不用于任务恢复**（恢复读 `workflows.snapshot_json`）。因此在 Phase 1 就可以直接把 `workflow_events` 改成仅存轻量事件元数据，不改任何 IPC 协议即可立刻削减 ~99% 的数据库膨胀。至于 Phase 2 精简 IPC `workflow.event` 中的不可变 `Spec`，[worker-contract-v2.md](../worker-contract-v2.md#L677) 本身已允许，只需同步调整 [codec.py](../../apps/worker-python/app/ipc/v2/codec.py#L371) 与 [reducer.ts](../../apps/desktop-electron/src/workflows/reducer.ts#L51-L80)。

#### 05 · 源文件摘要计算移出事件循环（维持 P1，补出关键阻断项）
- **核实**：[supervisor.py](../../apps/worker-python/app/workflow/supervisor.py#L831)（提交时）和 [#L1130](../../apps/worker-python/app/workflow/supervisor.py#L1130)（执行前）都在事件循环上同步计算整文件 SHA256——而且任务一旦提交进队列，几毫秒后 `_run_workflow` 就会**背靠背同步重算第二遍**；若音频/视频为 4 GB+ 位于机械盘/外接盘，提交阶段还可能触碰 [workflowRuntimeClient.ts](../../apps/desktop-electron/electron/workflowRuntimeClient.ts#L153) 默认 30 秒 RPC 超时。
- **Codex 漏掉的关键阻断点**：[server.py](../../apps/worker-python/app/supervisor/server.py#L159-L160) / [#L360-L363](../../apps/worker-python/app/supervisor/server.py#L360-L363) 的 `self._defer_events` 是挂在服务器实例上的**单个共享布尔值**。
  - 当前即使是串行循环，只要 `workflow.submit` 在线程中算 SHA256，期间 `self._defer_events = True` 会**全局卡住所有其他运行中任务的进度事件推送**；
  - 若直接把 `_handle_line` 改成并发分发而不改造 `_defer_events`，请求 B 结束时会提前把请求 A 尚未发响应的 `submitted` 事件冲刷出去，直接违反 [Contract v2 §10.3](../worker-contract-v2.md#L764)（response 必须先于对应事件）。必须先将延迟事件队列改为按请求上下文（`ContextVar` 或 `operation_id`）隔离。
- **其他同步阻塞事件循环的 I/O**：[supervisor.py](../../apps/worker-python/app/workflow/supervisor.py#L543) 结束任务时同步 `shutil.rmtree()` 删除 `.jobs/<wf>`（可能含数百 MB 临时文件），以及 `register_revision` 的同步文件哈希与原子替换，均应一并 `asyncio.to_thread`。

#### 06 · 历史文件按需加载、增量刷新（维持 P1，方案可升级）
- **核实**：[hostServices.ts](../../apps/desktop-electron/electron/hostServices.ts#L603-L637) 全量递归扫描输出目录、逐个串行 `await stat()`、检查伴随 `.json`，且在 [appStore.ts](../../apps/desktop-electron/src/stores/appStore.ts#L70) 启动和 [#L112](../../apps/desktop-electron/src/stores/appStore.ts#L112) 保存普通 Markdown 时强制触发。
- **补充细节**：
  1. **伴随 `.json` 检查可做到零 syscall**：第 631 行当前用的是**主线程同步 `existsSync(companion)`**，但第 614 行 `readdir(directory, { withFileTypes: true })` 已经拿到了该目录的全部文件名。按目录先收集 `.json` 文件名 `Set`，即可彻底消除 100% 的伴随文件 syscall，比“截取前 100 条后再查”更彻底。
  2. **阻塞启动健康探测**：`appStore.ts:64-76` 先 `await Promise.allSettled([..., this.refreshHistory()])`，结束后才调用 `refreshRuntimeHealth()`，大目录会拖慢运行时就绪状态显示。
  3. **漏跳过目录与跨平台去重**：`skipped`（[#L612](../../apps/desktop-electron/electron/hostServices.ts#L612)）遗漏了 `.workflow`（SQLite WAL 目录）；`roots` 未在遍历前去重相同目录；受管产物保存（[MarkdownView.vue](../../apps/desktop-electron/src/features/markdown/MarkdownView.vue#L159-L198)）未刷新历史，而普通保存却阻塞全盘扫描；[HistoryView.vue](../../apps/desktop-electron/src/features/history/HistoryView.vue#L27-L30) 双击刷新无在途防重入。

#### 07 · 任务列表轻量化和分页（维持 P1，先裁剪正文可零风险减重 95%+）
- **核实**：[main.ts](../../apps/desktop-electron/electron/main.ts#L264) 传了 `limit: 100`，但 [server.py](../../apps/worker-python/app/supervisor/server.py#L399-L401) 和 [registry.py](../../apps/worker-python/app/workflow/registry.py#L404-L415) 直接忽略并吐出全量快照。Codex 指出的 3 个分页前置依赖（输出路径授权、Pinia 删除语义、Markdown 产物绑定）全部属实且非常关键。
- **补充的快赢路径与遗漏项**：
  1. **无需等分页即可砍掉 95–99% 传输量**：全仓检索确认 `apps/desktop-electron/src/` 和 `electron/` **没有任何代码**从 `workflow.list` 读取 `spec.summary.reference_document(s).content`、`spec.summary.template.prompt_snapshot` 或 `spec.transcription.prompt_snapshot.compiled_text`（路径授权仅读 `spec.output.directory` 和 `artifacts[].path`）。先按 [Contract v2 §10.4](../worker-contract-v2.md#L789) 在 `workflow.list` 剥离这三块大文本，零风险且完全不破坏 3 个分页依赖。
  2. **缺少排序索引**：`workflows` 表（[registry.py](../../apps/worker-python/app/workflow/registry.py#L116)）只有 `(status, created_at DESC)` 索引，无过滤全表 `ORDER BY created_at DESC, workflow_id DESC` 会走全表扫描 + 临时 B-Tree 排序。需补建 `workflows(created_at DESC, workflow_id DESC)` 索引。
  3. **`workflow_v2_clear` 附带一次隐藏的全量 `workflow.list`**：[main.ts](../../apps/desktop-electron/electron/main.ts#L271-L272) 每次清除单条记录都会拉全量列表重建授权并丢弃返回值。

#### 08 · 提高 GPU 批次利用率（**上调为 P0**，需补全 3 个致命联动瓶颈）
- **核实**：[gpu_batch_scheduler.py](../../apps/worker-python/app/runtime/gpu_batch_scheduler.py#L330-L352) 确实在分桶不匹配时 `continue` 而不递增 `offsets[key]`，导致队列队头阻塞。
- **为什么仅按 Codex 方案改造收益会大幅缩水**：
  1. **4 段同步提交栏栅**：[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L697-L754) & [#L1025-L1027](../../apps/worker-python/app/pipeline/job_runner.py#L1025-L1027) 每次只向 `batch_executor` 提交 **4 段**，然后同步 `future.result()` 等全部 4 段跑完才提交下一批。说话人分段范围 `0.8s–30.4s` 跨 **7 个 5s 桶**，队列里最多只有 4 条时，即使修复了队头阻塞，按抽屉原理单任务平均批量依然只有 **~1.3–1.6**，且每 4 段之间 GPU 要空等 Python 落库进度、切下一批音频和再等一轮 12ms 合并窗口。
  2. **隐蔽的 `120_000 ms` Padding 预算悬崖（实锤 Bug 级瓶颈）**：
     - [job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L36) 切段上限 `MAX_SEGMENT_MS = 30_000`，但 v2 启用 `force_external_diarization = True` 后，[#L717-L718](../../apps/worker-python/app/pipeline/job_runner.py#L717-L718) 给每段前后各加 `200 ms` padding，使实际送入调度器的 `duration_ms` 变成 **`30_400 ms`**。
     - 而 [gpu_batch_scheduler.py](../../apps/worker-python/app/runtime/gpu_batch_scheduler.py#L65-L66) 默认 `max_total_audio_ms = 120_000`、`max_duration_times_count_ms = 120_000`。
     - **`4 × 30_400 = 121_600 > 120_000`**（首段 `30_200` + 后三段 `30_400` 也是 `121_400 > 120_000`）。结果长独白/演讲录音里**每一组 4 个 30s 片段都因为超预算 1.3% 被强拆成 `[3, 1]`**，GPU 推理调用直接翻倍；同时 `30_400 // 5_000 = 6`，导致 30s 片段被孤立在 6 号桶，无法与 25–29.5s 片段（5 号桶）组批。
  3. **硬编码上限 + `_take_locked` 强假设队头出队**：[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L40) & [#L677](../../apps/worker-python/app/pipeline/job_runner.py#L677) 用 `min(ASR_SEGMENT_BATCH_SIZE=4, ...)` 锁死了上限，即便 GPU 显存充裕（16 GB 显存加载 4.48 GB Qwen 后余 ~11 GB）也无法逼近 `hard_batch_size=8`；同时 [gpu_batch_scheduler.py](../../apps/worker-python/app/runtime/gpu_batch_scheduler.py#L365-L367) 的 `_take_locked()` 只接受 `queue[0]`，若只改 `_plan_locked()` 做非队头扫描而不改 `_take_locked()`，选中的非队头元素会被静默跳过。
- **建议**：扩大 `job_runner` 的滑窗提交规模（如 16–32 段或窗口内按时长分桶排序，[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L927) 本就已按 `(start_ms, end_ms)` 最终排序且 Qwen 段间无状态），放宽预算至覆盖 ±200ms padding（如按 `effective_duration` 或调整预算为 `128_000+ ms` / 以未 padding 长度或合理桶宽分桶），同步重构 `_take_locked`。这是**本地 ASR 端到端提速 1.5×–3× 的第一杠杆**。

#### 09 · 优化 Markdown 编辑和预览（维持 P1，遗漏 5 个实质卡顿点）
- **核实**：[MarkdownEditor.vue](../../apps/desktop-electron/src/features/markdown/MarkdownEditor.vue#L39-L63) 确实存在本地编辑后 `doc.toString()` 回传再比对一次的冗余。
- **Codex 遗漏的 5 个更严重问题**：
  1. **`largeMode` 完全是空壳**：[appStore.ts](../../apps/desktop-electron/src/stores/appStore.ts#L102) 超过 2 MB 标记 `largeMode = true`，但 [MarkdownEditor.vue](../../apps/desktop-electron/src/features/markdown/MarkdownEditor.vue#L72) 仅加了 `.large` 类名，且 [styles.css](../../apps/desktop-electron/src/styles.css#L926-L933) 中 `.markdown-editor.large` 与默认样式**一字不差**。大文件下仍全开 Lezer `markdown()` 语法解析、`highlightSelectionMatches()`（每次移动光标全量扫描全文匹配）和 `EditorView.lineWrapping`。
  2. **切文件把整篇 MB 级文档泄漏进 Undo 栈**：[MarkdownEditor.vue](../../apps/desktop-electron/src/features/markdown/MarkdownEditor.vue#L55-L61) 外部载入新文件时用 `view.dispatch({ changes: ... })` 而不是 `view.setState(EditorState.create(...))`，导致所有切换过的历史大文档都滞留在 CodeMirror `history()` 内存中、可跨文件按 `Ctrl+Z`，且额外触发一轮 `updateListener`。
  3. **每击键仍发生全文字符串分配与比对**：即便实施 Codex Phase 1，每次输入仍调用 `doc.toString()` 写入 `store.markdown.content`，随后 [appStore.ts](../../apps/desktop-electron/src/stores/appStore.ts#L55) 的 `markdownDirty` 做全量字符串对比 `content !== savedContent`。建议用文档 revision 计数跟踪脏状态，仅在防抖/保存/失焦时导出全文。
  4. **仅把 `MarkdownIt` 放入 Web Worker 治标不治本**：大文档预览卡顿的 70%+ 来自主线程 `DOMPurify.sanitize`（DOMParser 解析 + 遍历 + 序列化）与 `v-html`（再次解析 HTML + 渲染数千个段落节点）。此外 [MarkdownView.vue](../../apps/desktop-electron/src/features/markdown/MarkdownView.vue#L19-L23) 每次挂载都新建 `MarkdownIt` 实例且默认启用较重的 `linkify: true` + `typographer: true`。给 `.markdown-body > *` 加 `content-visibility: auto` 并考虑大文档按块增量预览或分屏按需开关预览，体感收益远高于单拆 Worker。
  5. **`previewTimer` 未清理**：[MarkdownView.vue](../../apps/desktop-electron/src/features/markdown/MarkdownView.vue#L36) 未在 `onBeforeUnmount` 中 `clearTimeout`。

#### 10 · 主进程异步写日志（维持 P1，补全 Windows 与退出细节）
- **核实**：[sessionLogger.ts](../../apps/desktop-electron/electron/sessionLogger.ts#L36) & [#L43](../../apps/desktop-electron/electron/sessionLogger.ts#L43) 均使用 `appendFileSync`。
- **补充细节**：
  - 在 Windows NTFS 上，`appendFileSync` 每次都要走 `CreateFile` → 写 → `CloseHandle`（且易触发 Defender 实时扫描），而 [workflowRuntimeClient.ts](../../apps/desktop-electron/electron/workflowRuntimeClient.ts#L87-L91) 收到每个 `stderr` 分片不仅调用 `workerStderr`，还同步执行 `process.stderr.write`。应改用常驻 `WriteStream` / 打开的 `FileHandle` + 定时/定量合并刷写。
  - 当前 `rotate()` 只在启动时跑一次，长会话无运行时轮转；且缺少 `try/catch`，一旦日志文件被外部编辑器或杀软短暂锁住（`EBUSY`/`EPERM`）会直接抛出未捕获异常导致主进程崩溃。
  - **关键退出注意点**：[main.ts](../../apps/desktop-electron/electron/main.ts#L371) 在 `before-quit` 中调用 `app.exit(0)` 会直接强杀进程、跳过 Node 流排空，异步日志必须暴露 `flush()` 并在 `app.exit(0)` 前 `await`。

#### 11 · 合并重复初始化请求（**上调为 P0/P1**，且原方案拦不住错峰调用）
- **核实并给出精确冷启动调用账单**：
  - Python `environment_snapshot()`（包含 `load_models_config()`、5 次 `find_spec`、`import torch` 与 3 次 CUDA 查询）在冷启动期间被调用 **3–4 次**：
    1. `auto` 模式下 [server.py](../../apps/worker-python/app/supervisor/server.py#L518)（`resolve_pipeline_mode`）；
    2. `runtime.hello` 响应（[server.py](../../apps/worker-python/app/supervisor/server.py#L353)）——但 [workflowRuntimeClient.ts](../../apps/desktop-electron/electron/workflowRuntimeClient.ts#L113) 拿到 `hello.capabilities` 后**直接丢弃**；
    3. `workflowStore.reconcileRuntime()`（[workflowStore.ts](../../apps/desktop-electron/src/stores/workflowStore.ts#L110)）；
    4. `appStore.initialize()`（[appStore.ts](../../apps/desktop-electron/src/stores/appStore.ts#L76)）。
  - `workflow.list` 在冷启动被调用 **2 次**（[main.ts](../../apps/desktop-electron/electron/main.ts#L298) + [workflowStore.ts](../../apps/desktop-electron/src/stores/workflowStore.ts#L110)）。
  - `summary_profiles.toml` 与 `summary_templates.toml` 被读取解析 **4 次**：`host.initialize()` → `appStore.initialize()` → [WorkflowView.vue](../../apps/desktop-electron/src/features/workflow/WorkflowView.vue#L217)（`appStore.ts:63` 过早置 `initialized = true`）→ [WorkflowView.vue](../../apps/desktop-electron/src/features/workflow/WorkflowView.vue#L237)（`summaryProfiles` 返回时再次触发）。
  - 另外 [appStore.ts](../../apps/desktop-electron/src/stores/appStore.ts#L66) 仍会在启动时预加载已禁用的 Cloud ASR profiles。
- **为什么 Codex 的“在途 Promise 共享”不够**：上述第 2、3、4 次 `capabilities` 调用在时间轴上是**错峰串行**的（#2 在建窗前结束，#3 在挂载时发起，#4 在 `refreshHistory` 完成后才发起），共享在途 Promise 几乎一次也合并不掉。正确做法是：**缓存 `hello.capabilities`（退出/重启/改模型路径/手动体检时失效）+ 合并 `workflowStore.capabilities` 与 `appStore.settings.health` + Python 端 `_model_readiness` 跳过 `_torch_runtime_snapshot()`**。

#### 12 · 评估 Pyannote 的受控复用（维持 P2，伴生 Bug 上调为 P0）
- **核实与纠偏**：实测 `models/pyannote/speaker-diarization-community-1/` 磁盘总权重仅 **31.30 MB**（embedding 25.41 MB + segmentation 5.63 MB + PLDA 0.26 MB），在 16 GB GPU 上显存占用约 ~32–42 MB（约 0.2%）。Codex 把风险评为“中至高”明显高估了显存压力——即使做 CPU 常驻复用，也仅占 ~32 MB 内存，每次任务 `.to("cuda:0")` 仅需 ~5 ms。注意 [test_pipeline_phase3_guards.py](../../apps/worker-python/tests/contract_v2/test_pipeline_phase3_guards.py) 存在顺序断言，且 Pyannote `Pipeline` 非线程安全，复用时需保持序列化调用。
- **真正紧迫的伴生问题**：比“是否复用”更紧急的是每任务 3 次 `gc.collect() + cuda.empty_cache()`（含 2 次无保护空清理）及持 GPU 锁做 `from_pretrained()`（见下文独立审计 P0 新 04 和 P1 新 12）。

---

## 第二部分：独立全栈 Review 发现的遗漏优化项

以下均为 Codex 报告**未提及或仅触及表层**、经源码定位（部分附本机实测）确认的优化点。

### P0 · 高收益 / 强体感 / 止血级

#### 新 01 · 冷启动窗口阻塞链（Electron + Python 启动关键路径）
- **位置**：[main.ts](../../apps/desktop-electron/electron/main.ts#L283-L325)、[workflowRuntimeClient.ts](../../apps/desktop-electron/electron/workflowRuntimeClient.ts#L112-L117)、[server.py](../../apps/worker-python/app/supervisor/server.py#L121-L265)、[supervisor.py](../../apps/worker-python/app/workflow/supervisor.py#L94)、[App.vue](../../apps/desktop-electron/src/App.vue#L10)
- **机制与实测影响**：
  1. `createWindow()` 在调用 `new BrowserWindow()` 之前同步 `await runtime.request('workflow.list', ...)`。这会触发 Python 子进程启动，而 `V2StdioServer.__init__` 在进入 stdio 循环响应 `runtime.hello` 之前，先在主线程同步导入 `torch`、`pyannote.audio.Pipeline`、`qwen_asr.Qwen3ASRModel`（本机冷导入实测约 **~36 秒**，热缓存仍需数秒，正因如此客户端被迫把 `hello` 超时调到 120s），随后再跑 `PRAGMA quick_check`、`_migrate_to_v2`、全量 `workflow.list` 和同步 `realpath` 写盘——期间用户**完全看不到窗口**。
  2. `server.py:205` 调用 `profile_hardware()` 后未把 `hardware` 传给 `WorkflowSupervisor`（[#L240](../../apps/worker-python/app/supervisor/server.py#L240)），导致 `supervisor.py:94` **二次探测 CUDA**；且 `--pipeline-mode fake` 也会误调 `profile_hardware()` 与 `_torch_runtime_snapshot()` 导入 `torch`（实测白耗 ~2s + 300–500 MB 内存）。
  3. `server.py:173` 导入 `pyannote.audio` 未像 [manager.py](../../apps/worker-python/app/models/manager.py#L179-L184) 那样屏蔽 `torchcodec` DLL 探测警告，启动即向 `stderr` 倾倒 ~100 行报错日志（触发 `sessionLogger` 同步刷盘）。
  4. `main.ts:315` 在 `loadFile` / `ready-to-show` 之前调用 `mainWindow.maximize()`，在 Windows 上会破坏 `show: false` 导致白屏闪烁；`App.vue:10` 又把默认首屏 `WorkflowView`（仅 36.6 KB）包成 `defineAsyncComponent` 制造一次额外 chunk 瀑布。
- **建议改法**：
  - `createWindow()` 立即建窗并加载页面（`maximize()` 移入 `ready-to-show` 并设 `backgroundColor: '#f4f5f2'`），`App.vue` 同步导入 `WorkflowView`；
  - 将 `output-path-grants` 初始对账改为异步进行（`save_text_file` 仅在初始对账未完成时 `await` 该 Promise 即可保证受管产物不可变安全语义）；
  - Python 端先进入事件循环快速响应 `runtime.hello` 与 `workflow.list`（使首屏 <1s 可用），再利用事件循环空闲回调或首次本地转录前**仍在 `MainThread`** 执行 `_preload_production_dependencies()`（严守 Windows 子线程导入 `torch/transformers` 死锁约束）；透传 `hardware` 参数，`fake` 模式跳过 `torch`，`_model_readiness()` 传 `include_torch_runtime=False` 并屏蔽 `torchcodec` 警告。

#### 新 02 · SQLite WAL `synchronous=FULL` + 启动无条件重写 `_migrate_to_v2` + 全库 `quick_check` + 缺索引
- **位置**：[registry.py](../../apps/worker-python/app/workflow/registry.py#L38-L54), [#L69-L165](../../apps/worker-python/app/workflow/registry.py#L69-L165), [#L328](../../apps/worker-python/app/workflow/registry.py#L328), [#L350-L460](../../apps/worker-python/app/workflow/registry.py#L350-L460)
- **机制与影响**：
  1. 开启 `PRAGMA journal_mode=WAL` 但未设 `PRAGMA synchronous=NORMAL`（默认 `FULL`），每次进度提交都同步 `FlushFileBuffers()`，Windows 磁盘延迟放大 5×–50×。同时缺少 `busy_timeout`、`temp_store=MEMORY`、`cache_size`。
  2. `_initialize()` 未判断 `user_version == SCHEMA_VERSION`，每次启动都跑 `_migrate_to_v2()`。而 `clear_workflow_with_operation`（[#L328](../../apps/worker-python/app/workflow/registry.py#L328)）写入的 `workflow.clear` 记录恰恰满足 `workflow_id IS NULL`。于是**以后每次启动都会把所有历史清除记录全部 `JSON.loads` + `SELECT` + `UPDATE` 重写一遍**，再写 `PRAGMA user_version=2` 脏写页 1 并触发 WAL fsync。
  3. 每次启动用独立连接做全库 `PRAGMA quick_check`（扫描所有 B-Tree 页），数据库膨胀后显著拖慢冷启动。
  4. 每次进度/心跳都冗余 upsert `attempts` 和循环 `_dump` 所有 `artifacts`（而全仓从未 `SELECT` 过这两张表）；`_dump` 多余地开了 `sort_keys=True`；`workflows` 缺 `(created_at DESC, workflow_id DESC)` 索引；读方法（`get_snapshot` / `list_snapshots` / `timeline`）均未加 `self._lock`。
- **建议改法**：
  - 连接初始化加 `PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000; PRAGMA temp_store=MEMORY; PRAGMA cache_size=-16000;`；
  - 仅在 `version < SCHEMA_VERSION` 时执行建表/迁移/写 `user_version`；
  - 建索引 `workflows(created_at DESC, workflow_id DESC)`；进度更新仅在 `attempts`/`artifacts` 实际变化时写子表；移除数据库 `_dump` 的 `sort_keys=True`；为所有读方法补加 `self._lock`；用单条条件 `UPDATE ... WHERE workflow_id=? AND sequence < ?` 省掉先行 `SELECT sequence`；评估在 `close()` 时做 `PRAGMA wal_checkpoint(TRUNCATE)` 或 `auto_vacuum=INCREMENTAL` 并为 `operations` 设置保留期。

#### 新 03 · `encode_response` / `encode_event` 全量递归深拷贝后立即丢弃
- **位置**：[codec.py](../../apps/worker-python/app/ipc/v2/codec.py#L357), [#L520](../../apps/worker-python/app/ipc/v2/codec.py#L520), [#L526](../../apps/worker-python/app/ipc/v2/codec.py#L526)、[canonical.py](../../apps/worker-python/app/ipc/v2/canonical.py#L11-L45)
- **机制与影响**：`encode_response()` 和 `encode_event()` 调用 `validate_envelope(obj)` 但**丢弃其返回值**，而 `validate_envelope` 最后执行 `return normalize_json(message)`——对整个响应/事件（可达 10–20 MiB）的每一层 `dict`/`list` 全量递归分配副本，紧接着被 GC 回收，再把原对象交给 `json.dumps`。同样，`canonical_json()` 也先拷贝一棵树再 `json.dumps(..., allow_nan=False)`（C 层本身就会校验有限浮点与合法类型）。
- **建议改法**：将“校验”与“规范化深拷贝”解耦，`encode_response` / `encode_event` 仅做轻量结构校验，直接交由 `json.dumps(..., allow_nan=False)` 序列化，立刻省掉出站 IPC 约 40%–60% 的 Python CPU 与临时对象分配。

#### 新 04 · 每任务 3 次 `gc.collect() + cuda.synchronize() + cuda.empty_cache()` 与跨任务无锁 CUDA 冲刷
- **位置**：[manager.py](../../apps/worker-python/app/models/manager.py#L212-L232)、[chunked_local.py](../../apps/worker-python/app/pipeline/chunked_local.py#L244)、[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L200)、[gpu_lifecycle.py](../../apps/worker-python/app/runtime/gpu_lifecycle.py#L42-L78)
- **机制与影响**：
  1. `job_runner.py:200` 释放 Pyannote 时调用 1 次 `release_gpu_resources`（2 次 `gpu_snapshot` + `gc.collect` + `cuda.synchronize` + `cuda.empty_cache`，把常驻共享 Qwen 的 PyTorch 显存缓存池一并冲空）。
  2. 任务结束 `chunked_local.py:244` 调 `manager.close_local_models()`：
     - `close_qwen_model()` 在 CUDA 路径下 `self._qwen_model` 恒为 `None`，却**没有 `if model is None: return` 守卫**，且**没有获取 `GpuExecutionGate`**，直接并发执行第 2 次 `gc.collect() + cuda.synchronize() + cuda.empty_cache()` 干扰其他正在跑推理的工作流；
     - `close_pyannote_pipeline()` 此时 `self._pyannote_pipeline` 也早已被第 200 行置为 `None`，同样没有空值守卫，再抢一次 `GpuExecutionGate` 跑第 3 次全套 GC + CUDA 同步清缓存。
- **建议改法**：在 `close_qwen_model()` 与 `close_pyannote_pipeline()` 开头加上 `if model is None: return` / `if pipeline is None: return`（5 行改动，极低风险），并评估仅在真正卸载大模型或发生 OOM 时才触发 `empty_cache()`。

#### 新 05 · GPU 批处理三大隐藏杀手：4 段阻塞提交 + `120_000 ms` 预算悬崖 + `_deliver()` 线程风暴
- **位置**：[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L36-L40), [#L673-L754](../../apps/worker-python/app/pipeline/job_runner.py#L673-L754), [#L1013-L1027](../../apps/worker-python/app/pipeline/job_runner.py#L1013-L1027)、[gpu_batch_scheduler.py](../../apps/worker-python/app/runtime/gpu_batch_scheduler.py#L60-L66), [#L300-L381](../../apps/worker-python/app/runtime/gpu_batch_scheduler.py#L300-L381), [#L567-L583](../../apps/worker-python/app/runtime/gpu_batch_scheduler.py#L567-L583)
- **机制与影响**：除第一部分 #08 已详述的“4 段同步栏栅 + `4 × 30_400 > 120_000` 预算悬崖 + 硬编码 `batch_size=4`”外，还有一个极隐蔽的开销：
  - `GpuBatchDispatcher._deliver()`（[#L567-L583](../../apps/worker-python/app/runtime/gpu_batch_scheduler.py#L567-L583)）每次批次完成（哪怕只有 1 条）都要**创建 `N` 个全新的 OS 守护线程 + `threading.Barrier(N)`** 来调用 `future.set_result(outcome)`。1 小时会议凭空创建销毁 200–400+ 个 Windows 线程，取消大队列时还会瞬间爆建几十上百线程。
- **建议改法**：
  - 将 `_deliver()` 改为复用小型固定 `ThreadPoolExecutor`（保留回调并发隔离与防死锁语义）；
  - 结合 #08 扩大 `job_runner` 提交窗口（16–32 段或窗口内分桶）、修复 `120_000 ms` padding 预算悬崖、解除 `ASR_SEGMENT_BATCH_SIZE=4` 死锁（按显存动态允许 4–8）并同步改造 `_take_locked()`。

#### 新 06 · 每批 4 次重复进度提交 + 无锁 `latest_progress` 竞态 + 10s 无条件心跳
- **位置**：[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L790-L907)、[supervisor.py](../../apps/worker-python/app/workflow/supervisor.py#L602-L611), [#L769-L825](../../apps/worker-python/app/workflow/supervisor.py#L769-L825)
- **机制与影响**：一批 4 段 ASR 推理完成后，`job_runner` 在 `<1 ms` 的紧循环中连调 4 次 `_emit()`；`report_progress` 在工作线程无锁修改共享字典 `latest_progress` 并向事件循环投递 4 个回调；等事件循环唤醒时，`latest_progress` 已被覆写成第 4 段的值，导致 **4 个 `asyncio.Task` 串行争抢 `_mutation_lock`，连续写入 4 条完全相同的 SQLite 快照（4 次 fsync）并广播 4 条 100 KiB+ IPC 事件**。
- **建议改法**：`job_runner` 改为每批汇总上报 1 次进度（出错段可附带 warning 计数）；同时在 `supervisor.py` 侧用带锁最新状态 + 单在途合并任务（250–500 ms 节流，阶段切换/错误/终态立即刷出），并在每次真实进度写入时重置 10s 心跳计时器。零协议改动即可立降 **4×–8×** 进度写库与 IPC 开销。

---

### P1 · 中长期高价值优化

#### 新 07 · Vue 深度响应式 + 每次进度 `localeCompare` 全表重排 + `MarkdownView` `{ deep: true }` 监听卡顿
- **位置**：[workflowStore.ts](../../apps/desktop-electron/src/stores/workflowStore.ts#L14), [#L24-L28](../../apps/desktop-electron/src/stores/workflowStore.ts#L24-L28), [#L61-L76](../../apps/desktop-electron/src/stores/workflowStore.ts#L61-L76)、[MarkdownView.vue](../../apps/desktop-electron/src/features/markdown/MarkdownView.vue#L43-L58), [#L102-L112](../../apps/desktop-electron/src/features/markdown/MarkdownView.vue#L102-L112)
- **机制与影响**：
  1. `workflowsById` 是深层 `ref`，把每份大快照的嵌套字段全部包进 Vue Proxy；每次收到进度事件都触发 `workflows` computed 对全部任务做 `Object.values().sort(localeCompare)`（ICU 排序比 ISO-8601 字符串直接 `<` / `>` 慢 10–50×，且 `created_at` 在进度更新时从不变），导致所有依赖 `workflows` 的视图级联重算。
  2. 当用户打开 `MarkdownView` 且后台有任务在转录时，每次进度事件都会重建 `artifactOptions`（对所有任务重跑 `latestArtifact` 排序和 `new Date().toLocaleString('zh-CN')`），而 **`watch(artifactOptions, ..., { deep: true })` 会递归遍历每个选项里嵌套的整份 `WorkflowSnapshot`**，导致编辑/滚动持续掉帧。
- **建议改法**：对快照使用 `markRaw` + `shallowRef`，维护仅在增删任务时更新的有序 ID 列表并用原生 `<`/`>` 比较 ISO 时间；去掉 `MarkdownView` 的 `{ deep: true }` 且不在 `artifactOptions` 里挂整份 `workflow` 对象；模块级复用 `Intl.DateTimeFormat`。

#### 新 08 · 主进程同步 `realpathSync.native` 风暴与无条件写盘
- **位置**：[pathAccess.ts](../../apps/desktop-electron/electron/pathAccess.ts#L4-L25)、[outputPathGrants.ts](../../apps/desktop-electron/electron/outputPathGrants.ts#L18-L40), [#L67-L78](../../apps/desktop-electron/electron/outputPathGrants.ts#L67-L78)、[main.ts](../../apps/desktop-electron/electron/main.ts#L53-L87)
- **机制与影响**：
  - `replaceOutputRootsFromSnapshots` 未对原始目录字符串先去重就对每个任务调同步 `realpathSync.native`（100 任务同目录 → 100 次同步系统调用），进 `saveOutputPathGrants` 再规范化第 2 遍，且**哪怕授权目录集合毫无变化也无条件写临时文件 + `rename` 覆盖 `output-path-grants.json`**；同时对所有任务的每个产物路径同步跑 `realpathSync.native`（100 任务 × 4 产物 = 400+ 次阻塞调用）。
  - `isPathWithinRoots()` 对已规范化的 `target` 与已规范化的 roots 集合（`persistentOutputRoots` 等）逐一重新调用 `canonicalizeAccessPath`，且把对话框选中的 `grantedPaths` 排在列表最后，每次校验文件都要先把前面所有根目录全跑一遍同步 `realpath`。
- **建议改法**：静态根目录启动规范化一次；已规范化集合免重算；`assertAllowedPath` 先 `O(1)` 查 `grantedPaths.has(resolved)`；对原始目录先 `Set` 去重再规范化；根目录集合未变化时跳过 `output-path-grants.json` 写盘。

#### 新 09 · 分层总结每块重复鉴权（SQLite/DPAPI 抖动）与 HTTP 无连接复用
- **位置**：[openai_compatible.py](../../apps/worker-python/app/summary/openai_compatible.py#L119-L123), [#L347-L362](../../apps/worker-python/app/summary/openai_compatible.py#L347-L362), [#L2479-L2493](../../apps/worker-python/app/summary/openai_compatible.py#L2479-L2493)
- **机制与影响**：
  1. **零连接复用**：`_request_json()` 使用 `urllib.request.urlopen()`，强制 `Connection: close`，分层总结的每一块及合并请求都重做 DNS + TCP + TLS 握手（单次 100–500 ms，走代理更高）。同时 `__init__` 接收的 `self.timeout_seconds` 从未被传入 `_request_json()`（硬编码 `timeout=600`），且 `_system_prompt()` 在每块重复拼接。
  2. **每块重复触发 Secret Broker 往返**：`_call_provider` 每发 1 块请求就调一次 `secret_provider.provide()`。10 块 + 1 次合并 = 状态机在 `running ↔ waiting_for_secret` 间来回抖动 **11 次**（22 次 SQLite 提交/fsync + 22 次完整快照 IPC 广播 + 11 次 Windows DPAPI 解密）。
- **建议改法**：
  - 换用复用连接池的 HTTP 客户端（当前 `.venv` 已含 `httpx` / `urllib3`，或用标准库 `http.client` 持久连接，保持外部 API 串行调用约束不变），并接通 `self.timeout_seconds`、提升 `_system_prompt()` 到 `summarize()` 顶部；
  - **安全语义权衡提示**：[worker-contract-v2.md](../worker-contract-v2.md#L961-L968) 一方面规定 `lease_scope: "attempt"`，另一方面第 968 行写有“grant 使用后、attempt 结束……立即失效”。若确认同一次 `summarize()` attempt 面向同一已绑定 endpoint/model 的多个分段可共享一次 attempt 级临时密钥（仅存于 `summarize()` 局部变量、`finally` 立即清除且不落盘），即可彻底消除上述 22 次 DB 抖动与 11 次 DPAPI 调用。

#### 新 10 · `workflow.submit` 全链路 ~15× 拷贝 / 重验证 / 双重哈希放大
- **位置**：[main.ts](../../apps/desktop-electron/electron/main.ts#L233-L253)、[hostServices.ts](../../apps/desktop-electron/electron/hostServices.ts#L44-L50), [#L95](../../apps/desktop-electron/electron/hostServices.ts#L95), [#L120](../../apps/desktop-electron/electron/hostServices.ts#L120), [#L575](../../apps/desktop-electron/electron/hostServices.ts#L575)、[codec.py](../../apps/worker-python/app/ipc/v2/codec.py#L90), [#L288-L294](../../apps/worker-python/app/ipc/v2/codec.py#L288-L294), [#L326-L328](../../apps/worker-python/app/ipc/v2/codec.py#L326-L328)、[supervisor.py](../../apps/worker-python/app/workflow/supervisor.py#L169-L179), [#L832-L846](../../apps/worker-python/app/workflow/supervisor.py#L832-L846)、[state_machine.py](../../apps/worker-python/app/workflow/state_machine.py#L45)
- **机制与影响**：携带多份参考文档提交任务时，Electron 主进程先 `structuredClone(draft)` → 串行读取并 SHA256 冻结参考文档 → `trustedWorkflowDraft()` **再次 `structuredClone`** 并对刚冻结的文档**再算一遍 SHA256**；到达 Python 后，`codec.py` 深拷贝一次 + `content.encode("utf-8")` 编两次 + `copy.deepcopy(message)` 再拷贝整包 + `normalize_json` 拷贝一次 → `supervisor.submit` **第二次调用 `normalize_workflow_draft`（又一次深拷贝 + 双重 UTF-8 编码 + 重算 SHA256）** → `build_spec` 做 3 次 `json.loads(json.dumps)` → `create_initial_snapshot` 再 `deepcopy(spec)` → 写入 SQLite 3 张表。
- **建议改法**：主进程冻结后标记跳过二次克隆与重复哈希，多参考文档改 `Promise.all` 并发读；Python `_validate_reference_document` 只做一次 `raw = content.encode("utf-8")`，`codec.py:327` 用浅拷贝替换 `draft`，`supervisor.submit` 避免二次 `normalize_workflow_draft`，消除 15 处 `json.loads(json.dumps)` 中对不可变 `spec` 的深拷贝。

#### 新 11 · 短片段无上限跨静音合并，导致 GPU 识别数分钟纯静音
- **位置**：[segment_planner.py](../../apps/worker-python/app/pipeline/segment_planner.py#L44-L53)
- **机制与影响**：`if same_speaker and (small_gap or current.duration_ms < min_segment_ms):` 在当前片段短于 `800 ms` 时**没有任何静音间隔上限**。若说话人 A 在 `00:05` 发言后沉默 2 分钟，在 `02:05` 发出一个 0.5 秒的“嗯”，系统会把 `[00:05, 02:05.5]` 合并成 120.5 秒长段，再切出 **4–5 段 30 秒纯静音**送入 GPU 推理——既白烧 GPU 算力，又增加静音幻觉风险。
- **建议改法**：为短片段合并加上最大间隔约束（例如 `gap <= max_short_merge_gap_ms` 或仅合并相邻静音间隔有限的短片段），并补充边界单测验证不影响正常短句归并。

#### 新 12 · `GpuExecutionGate` 持有期间包含纯磁盘 I/O 与纯 CPU 操作
- **位置**：[pyannote_provider.py](../../apps/worker-python/app/pipeline/pyannote_provider.py#L36-L54)、[manager.py](../../apps/worker-python/app/models/manager.py#L197-L202), [#L220-L228](../../apps/worker-python/app/models/manager.py#L220-L228)
- **机制与影响**：`PyannoteDiarizationProvider.diarize()` 在进入 `with self._gate_context():` 后才调用 `Pipeline.from_pretrained()`（磁盘读文件 + CPU 构建模型，耗时 ~0.5–2s）并一直持锁到 Python 层 `annotation.itertracks()` 遍历结束；`close_pyannote_pipeline()` 也持锁执行 `gc.collect()`。在多任务并发（`max_inflight = 3`）时，这会直接饿死其他工作流正在进行的 Qwen GPU 批推理。
- **建议改法**：把 `Pipeline.from_pretrained()`（CPU 初始化）、`annotation.itertracks()` 结果提取与 `gc.collect()` 移出 `GpuExecutionGate`，仅对 `.to("cuda:0")`、GPU 前向推理与 `.to("cpu")` 持锁。

#### 新 13 · v2 管线多余的临时文件写删与转录稿 5 次磁盘往返
- **位置**：[exporters.py](../../apps/worker-python/app/exporters.py#L49-L57)、[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L262-L285), [#L309](../../apps/worker-python/app/pipeline/job_runner.py#L309)、[chunked_local.py](../../apps/worker-python/app/pipeline/chunked_local.py#L227-L230)、[supervisor.py](../../apps/worker-python/app/workflow/supervisor.py#L631-L676), [#L923](../../apps/worker-python/app/workflow/supervisor.py#L923), [#L1074](../../apps/worker-python/app/workflow/supervisor.py#L1074), [#L1116](../../apps/worker-python/app/workflow/supervisor.py#L1116)
- **机制与影响**：
  - `run_job()` 写完 `job.json`、`segments.json`（含全量 `to_dict()` + `indent=2`）后，**25 行后就被 `cleanup_job_workspace(job_dir)` 直接删除**；`transcript.json` 在 v2 也无人读取、任务结束即删；
  - `transcript.md` 被 `exporters` 写盘 → `chunked_local` 读盘 → `_materialize_artifact` 再写最终盘 → `_add_artifact` 立刻 `Path(path).read_bytes()` 读盘只为算刚写入字节的 SHA256 → 9 行后 `_select_transcript_artifact` 再读盘喂给总结器；
  - `_run_workflow` 在 `_wait_for_control` 查完一次快照后，3 行后立刻再调一次 `get_snapshot`（共 3 处重复查询）。
- **建议改法**：v2 适配器路径下默认跳过无消费者调试 JSON（除非设置 `KEEP_NORMALIZED_WAV_ENV`）并直接内存返回 `markdown` 文本；`_materialize_artifact` 直接返回编码后的 `bytes` 供计算 `len`/`sha256` 并将内存文本传给总结阶段；`_wait_for_control` 返回最新快照省去二次查库。

#### 新 14 · Stdio `readline` 大行拼接、大字段 IPC 透传与 Tab 切换无缓存销毁
- **位置**：[workflowRuntimeClient.ts](../../apps/desktop-electron/electron/workflowRuntimeClient.ts#L92), [#L171-L182](../../apps/desktop-electron/electron/workflowRuntimeClient.ts#L171-L182)、[main.ts](../../apps/desktop-electron/electron/main.ts#L334-L335)、[App.vue](../../apps/desktop-electron/src/App.vue#L43-L47)
- **机制与影响**：
  - `readline.createInterface` 面对 1–20 MiB JSON 单行会在 Windows 管道分片上反复字符串拼接与正则扫描（且退出时未显式 `close()`）；`main.ts:335` 缺少 `!mainWindow.isDestroyed()` 守卫，且将前端永不读取的大段参考文档/prompt 通过 IPC 结构化克隆发往渲染进程。
  - `App.vue` 切换视图无 `<KeepAlive>`，导致离开工作台即中止热词提取并丢失草稿、切回工作台或 Markdown 视图都要重读 TOML 目录并重建整套 CodeMirror + 同步重渲染预览。
- **建议改法**：用轻量 `Buffer` 找 `0x0a` 拆帧替换 `readline`；将 `catalogs` 提升至 Pinia Store（避免切页重复读盘）；保留 `WorkflowView` 状态或使用 `<KeepAlive>`；补全 `isDestroyed()` 守卫。

---

### P2 · 精细打磨与边缘场景优化

#### 新 15 · Cloud ASR 内存 2× 峰值与逐段 TLS 握手
- **位置**：[cloud_asr.py](../../apps/worker-python/app/pipeline/cloud_asr.py#L278), [#L303-L330](../../apps/worker-python/app/pipeline/cloud_asr.py#L303-L330), [#L409-L414](../../apps/worker-python/app/pipeline/cloud_asr.py#L409-L414)
- **说明**：当前 UI 默认关闭 Cloud ASR，故排 P2；但若后续重新开放，v2 `_request_multipart` 的 `source.read_bytes()` + `b"".join(chunks)` 会造成 2× 源文件体积内存峰值（大视频/WAV 可达 1–2 GB），v1 `CloudAsrClient` 的 `urllib.request.urlopen` 逐段建连在 1 小时录音下会产生 ~200 次完整 TLS 握手。建议改用流式上传 + Keep-Alive 连接池，并用 `memoryview` 减少 `audio_to_wav_bytes` / `encode_multipart` 临时拷贝。

#### 新 16 · 音频重采样精度过剩、双声道校验内存峰值与音频数组滞留
- **位置**：[audio.py](../../apps/worker-python/app/audio.py#L196-L208), [#L241-L269](../../apps/worker-python/app/audio.py#L241-L269), [#L281](../../apps/worker-python/app/audio.py#L281)、[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L217-L323)
- **说明**：
  - 本机实测 10 分钟 48kHz→16kHz：`soxr:precision=28`（175 dB 母带级，远超 `pcm_s16le` 的 96 dB）耗时 **400 ms**，`soxr:precision=20`（>120 dB，仍富余 24 dB）耗时 **229 ms（快 1.75×）**；
  - `_validate_distinct_stereo_channels` 的 `np.abs` + `np.allclose` 会分配 ~550 MiB/h 临时数组，改成分块早停通常在首个 4s 块内 <0.1 ms 结束；
  - `resolve_ffmpeg_executable()` 应按环境变量缓存；`run_job` 在 `transcribe_segments` 结束后 `del audio` 提前释放 220–880 MiB 内存；`slice_audio()` 返回 NumPy view，向跨线程队列提交 ≤30s 切片时 `.copy()` 避免单个挂起切片钉死整段多小时父数组。

#### 新 17 · 配置/元数据缓存、参考热词文件大小上限与微泄漏清理
- **位置**：[config.py](../../apps/worker-python/app/config.py#L57-L67)、[model_snapshot.py](../../apps/worker-python/app/workflow/model_snapshot.py#L16-L60)、[hostServices.ts](../../apps/desktop-electron/electron/hostServices.ts#L73), [#L255-L275](../../apps/desktop-electron/electron/hostServices.ts#L255-L275)、[main.ts](../../apps/desktop-electron/electron/main.ts#L197-L213)、[supervisor.py](../../apps/worker-python/app/workflow/supervisor.py#L103)
- **说明**：`load_models_config()` 和 `resolve_model_components()` 按 `(path, mtime_ns, size)` 缓存；`hostServices` 保存配置后直接返回内存中对象免二次读盘、启动迁移并行/短路、批量提取热词复用同批 Profile 校验与解密结果；给 `readReferenceDocumentSnapshot` 增设文件体积上限防误选几十 MB 文本撑爆主进程内存；在工作流完成和清除时 `pop` 掉 `supervisor._mutation_locks` 防止字典无限增长。

#### 新 18 · 前端热词输入 3× 解析、单体视图拆分与 CSS 合成层优化
- **位置**：[WorkflowView.vue](../../apps/desktop-electron/src/features/workflow/WorkflowView.vue#L71-L78), [#L639-L666](../../apps/desktop-electron/src/features/workflow/WorkflowView.vue#L639-L666), [#L894-L899](../../apps/desktop-electron/src/features/workflow/WorkflowView.vue#L894-L899)、[styles.css](../../apps/desktop-electron/src/styles.css#L9), [#L814-L821](../../apps/desktop-electron/src/styles.css#L814-L821), [#L944-L948](../../apps/desktop-electron/src/styles.css#L944-L948)
- **说明**：热词输入框每次击键跑 3 遍 `parseHotwordInput`（NFKC + 正则），合并成 1 次即可；将 995 行的 `WorkflowView` 拆出独立任务项子组件隔离进度重绘，提升 `PHASE_LABELS` 与 `Intl.DateTimeFormat` 为模块常量；CSS 进度条从 `transition: width` 改为 GPU 合成的 `transform: scaleX()`，移除全局 `text-rendering: optimizeLegibility`，给 `.markdown-body > *` 增加 `content-visibility: auto; contain-intrinsic-size: auto 48px;`。

#### 新 19 · 本地管线微热点与 TF32 候选
- **位置**：[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L385-L408), [#L455-L513](../../apps/worker-python/app/pipeline/job_runner.py#L455-L513), [#L753](../../apps/worker-python/app/pipeline/job_runner.py#L753), [#L873-L902](../../apps/worker-python/app/pipeline/job_runner.py#L873-L902), [#L1182-L1190](../../apps/worker-python/app/pipeline/job_runner.py#L1182-L1190)、[schemas.py](../../apps/worker-python/app/schemas.py#L152-L166)
- **说明**：v2 路径跳过无人使用的 `control.pause/cancel` 文件轮询；把 `_runtime_key_for` 提到批次循环外；给 `canonical_speaker_name` 加 `lru_cache(64)`（避免每段 2–3 次正则，含 `LOGGER.debug` 参数求值）；热路径用字面量 dict 替代 `dataclasses.asdict()`；`cleanup_job_cache` 避免二次 `stat()`。另外本机 RTX 5060 Ti（PyTorch 2.9+cu130）默认 `matmul.allow_tf32=False`，Pyannote 跑在 float32 上，可作为第三阶段真机对照候选验证开启 TF32 后的加速比与 DER 一致性。

#### 已核实“暂无需优化”的非瓶颈项（避免投入失焦）
- **`package.json` 中的 `"asar": false`**：实测构建产物 `dist/` 仅 14 文件（832 KB）、`dist-electron/` 仅 33 文件（208 KB），未散落 `node_modules`，冷启动影响仅 ~10–30 ms，无需为打包格式冒险折腾。
- **`openai_compatible.py` 第 651–2185 行的旧审校/修复正则热点**：虽然存在明显 O(N²) 正则与字符串拼接，但现代 `policy_snapshot` 路径（[#L277-L278](../../apps/worker-python/app/summary/openai_compatible.py#L277-L278)）已旁路该逻辑，仅在极少数旧任务恢复时触发，优先级低。

---

## 第三部分：整合后的推荐实施路线图

> [!IMPORTANT]
> 建议按“**先止血与提冷启动体感 → 再破 GPU 吞吐与前后端扩展瓶颈 → 最后做真机实验性加速**”三阶段推进，并沿用 [原评审第 5 节](./2026-12-26-performance-review.md#L159) 提出的固定样本对照基线与安全约束。

### 第一阶段：零协议破坏的快赢止血（工作量小，风险极低，收益最立竿见影）

1. **冷启动首屏提速（前端+主进程+Python 轻量项）**：
   - `main.ts` 立即创建并显示 `BrowserWindow`（异步做路径授权对账、`maximize()` 移入 `ready-to-show`、`App.vue` 同步加载 `WorkflowView`）；
   - 缓存 `hello.capabilities`、`workflowStore` 与 `appStore` 共享状态、`_model_readiness` 传 `include_torch_runtime=False`、透传 `hardware` 避免双次 CUDA 探测、屏蔽 `torchcodec` 警告。
2. **SQLite & IPC 减负 90%+**：
   - `PRAGMA synchronous=NORMAL` + `busy_timeout`/`cache_size` + `workflows(created_at DESC, workflow_id DESC)` 索引 + 仅在 `version < SCHEMA_VERSION` 跑 `_migrate_to_v2` + 读接口加锁；
   - `workflow_events` 仅存轻量事件元数据（`timeline()` 立即缩小 ~600 倍、DB 膨胀直降 ~99%），`workflow.list` 剥离前端未用的参考正文与 prompt（缩小 95%+）；
   - 删除 `encode_response`/`encode_event` 中被丢弃的 `normalize_json` 深拷贝，删除 `supervisor._record_transcription_progress` 中无意义的 `json.loads(json.dumps(current))`；
   - `job_runner` 改为每批上报一次进度 + `supervisor` 进度合并与心跳重置（消除 4× 重复提交与竞态）。
3. **音频/GPU 零风险止血**：
   - Codex `#01`：`sf.read(..., dtype="float32")`；
   - `close_qwen_model()` / `close_pyannote_pipeline()` 补空值守卫（消除每任务 2–3 次无效 GC 与无锁 CUDA 冲刷）；
   - `segment_planner.py:46` 限制短片段跨静音合并上限；
   - Codex `#03`：`_chunk_text_for_budget` 改写为 O(N) O(1) 内存精确线性扫描；
   - Codex `#10`：`sessionLogger` 改为常驻句柄异步批量写 + 运行时轮转 + `before-quit` `flush()`；
   - 同步清理 `MarkdownView` `{ deep: true }` 监听与 `workflowStore` `markRaw` + 快速排序、`pathAccess`/`outputPathGrants` 去重与条件写盘、`hostServices.history` 零 syscall 关联 `.json` 检测。

### 第二阶段：核心吞吐与大数据扩展性（工作量中，风险低至中）

1. **本地 ASR GPU 吞吐升级（Codex `#08` 完整版）**：
   - 联动改造：`job_runner` 扩大提交窗口（16–32 段或窗口内分桶）+ 修复 `120_000 ms` ±200ms padding 预算悬崖 + 解除 `ASR_SEGMENT_BATCH_SIZE=4` 硬上限 + 调度器 `_plan_locked`/`_take_locked` 非队头组批 + `_deliver()` 改用小型线程池；
   - 把 `Pipeline.from_pretrained()`、`itertracks()`、`gc.collect()` 移出 `GpuExecutionGate`；
   - 消除 v2 死文件写入（`job.json`/`segments.json`/`transcript.json`）与 `transcript.md` 5 次磁盘往返。
2. **冷启动深度提速（消除 30s+ ML 冷导入等待）**：
   - Python 端将 `_preload_production_dependencies()` 延迟至 `runtime.hello` 与 `workflow.list` 响应之后（仍在 `MainThread` 执行，首屏与历史/编辑器立即可用）。
3. **Markdown 大文档体验彻底重构（Codex `#09` 完整版）**：
   - 让 `largeMode` 真正生效（关闭 `highlightSelectionMatches` / 语法高亮 / 折行）、切文件改 `view.setState`、按 revision 判定脏状态、`content-visibility: auto`、必要时增量/按需预览。
4. **事件循环解阻塞、总结引擎优化与任务分页（Codex `#05`/`#06`/`#07`）**：
   - 改造 `server._defer_events` 为按请求隔离，再将 SHA256、`shutil.rmtree` 等移入线程池；
   - 总结引擎启用 HTTP Keep-Alive 连接池、接通 `timeout_seconds`、并在确认安全边界后做 attempt 级密钥复用；消除 `workflow.submit` ~15× 拷贝/双哈希放大；
   - 历史页按需/增量刷新，在补齐 3 个依赖后启用 `workflow.list` 游标分页；`workflowRuntimeClient` 改用 Buffer 拆帧。

### 第三阶段：真机实测驱动的进阶优化

1. **Pyannote 受控 CPU 缓存复用**（Codex `#12`，仅 31.3 MB）及 RTX 5060 Ti 上 **TF32 矩阵精度**对照实测（对比耗时与 DER/逐段文本）。
2. **FFmpeg `pipe:1` `f32le` 管道直读** + `soxr:precision=20`（实测快 1.75×，验证逐段转录一致性）。
3. **按 Contract v2 §9 精简 `workflow.event` 中的不可变 `Spec`**（同步更新 `codec.py` 与 `reducer.ts`），以及 Cloud ASR 流式上传与 Keep-Alive（如后续开放云端 ASR）。

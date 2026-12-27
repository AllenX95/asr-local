# ASR Local 性能评审与优化建议

**评审日期** 2026-12-26　**基线** `main` 分支 `6d2875e` 加评审时的工作区改动　**状态** 建议稿，尚未实施

优先减少音频读取时的临时数组、任务快照的重复传输和长文本的重复扫描。前三项可以保持当前模型、音频分段、提示词及安全策略。长期使用时，最值得关注的是参考文档随每次进度更新重复写入数据库并跨进程传输。

评审覆盖 Vue、Pinia、Electron Main / Preload、Python Workflow Runtime、SQLite、本地转录和总结生成。实验使用合成数据，没有读取用户录音和历史产物，没有调用外部总结服务。下文的局部耗时不能直接换算成整场会议的转录或总结提速。

## 1. 实施顺序

P0 表示优先处理，P1 表示按使用场景推进，P2 表示收益或资源代价还需验证。阶段按依赖与回归风险安排。进度快照涉及协议和恢复机制，建议在第一阶段先记录基线，第二阶段再调整结构。

| 编号 | 优先级 | 优化项 | 主要收益 | 风险 | 工作量 | 阶段 |
|---|---|---|---|---|---|---|
| 01 | P0 | 规范化音频直接读取为 float32 | 降低长录音读取峰值 | 极低 | 小 | 一 |
| 02 | P0 | 精简任务时间线查询 | 减少查询、编码和 IPC 数据量 | 低 | 小 | 一 |
| 03 | P0 | 复用总结输入的字符计数 | 缩短长文本分块时间 | 低 | 小 | 一 |
| 04 | P0 | 避免重复存储和传输任务快照 | 降低数据库增长和事件处理开销 | 中 | 中 | 二 |
| 05 | P1 | 源文件摘要计算移出事件循环 | 改善大文件处理期间的响应 | 低至中 | 小至中 | 二 |
| 06 | P1 | 历史文件按需加载、增量刷新 | 降低启动及保存后的磁盘访问 | 低 | 中 | 二 |
| 07 | P1 | 任务列表轻量化和分页 | 降低长期使用时的内存和渲染开销 | 中 | 中 | 二 |
| 08 | P1 | 提高 GPU 批次利用率 | 减少短长片段交错时的模型调用 | 中 | 中 | 三 |
| 09 | P1 | 优化 Markdown 编辑和预览 | 减少大文档输入卡顿 | 低至中 | 中 | 一、二 |
| 10 | P1 | 主进程异步写日志 | 减少日志高峰期的主线程阻塞 | 低 | 小 | 一 |
| 11 | P2 | 合并重复初始化请求 | 减少重复配置读取和环境探测 | 低 | 小 | 一 |
| 12 | P2 | 评估 Pyannote 模型复用 | 缩短连续任务的加载时间 | 中至高 | 中 | 三 |

## 2. 第一阶段 · 保持现有协议和模型行为

### 01 · 直接读取 float32 音频

[audio.py](../../apps/worker-python/app/audio.py#L181) 的 `_read_normalized_stream` 先用 SoundFile 默认的 float64 读取整条音轨，再转成 float32。当前 FFmpeg 已输出 16 kHz、单声道、PCM 16-bit WAV。建议读取时指定目标类型，保留现有单声道处理、采样率检查和双声道校验。

```python
audio, sample_rate = sf.read(wav_path, dtype="float32", always_2d=False)
audio = _ensure_float32_mono(audio)
```

**实测。** 在项目 Python 3.12.2 环境下，使用 NumPy 2.4.6、SoundFile 0.14.0，在内存中构造 10 分钟 WAV。9,600,000 个采样点覆盖全部 65,536 种 PCM 16-bit 取值。两种方式得到的 float32 数组逐点相同。

| 指标 | 原实现 | 直接读 float32 |
|---|---:|---:|
| 读取阶段分配峰值，tracemalloc | 109.86 MiB | 36.62 MiB |
| 读取耗时，5 次中位数 | 19.31 ms | 9.24 ms |

**推算。** 每小时单声道音频有 57,600,000 个采样点。省去每点 8 字节的 float64 临时数组，1、2、4 小时录音分别可少分配约 439 MiB、879 MiB、1.72 GiB。该估算只覆盖读取阶段，不含 FFmpeg、模型、显存或其他进程。

### 02 · 时间线按实际展示量请求

[Electron 适配器](../../apps/desktop-electron/src/workflows/adapters/electronWorkflowRuntime.ts#L13) 的 `get()` 请求 200 条事件，[任务中心](../../apps/desktop-electron/src/features/workflow/WorkflowView.vue#L977) 只展示最后 8 条。[Registry.timeline](../../apps/worker-python/app/workflow/registry.py#L420) 已支持按数量查询。

建议展示场景请求最近 8 条。仅为补齐状态而发起的查询可省略时间线，保留前端已加载的记录。明确区分“未请求时间线”和“已请求且为空”，避免清空现有界面数据。数据库保留完整历史，其他需要完整时间线的调用方继续按需获取。

**实测。** 在第 04 项的 100 KiB 参考文档样本上，查询并编码同一任务的快照和时间线。

| 指标 | 200 条 | 8 条 |
|---|---:|---:|
| 响应体积 | 19.87 MiB | 0.89 MiB |
| Python 内存数据库查询及响应编码 | 50.72 ms | 2.22 ms |

该样本响应体积减少约 95.5%。耗时不含真实磁盘、进程间传输和 Vue 渲染。验收时应逐条比对界面显示的序号、类型、阶段、时间及顺序。

### 03 · 复用总结分块所需的字符计数

[openai_compatible.py](../../apps/worker-python/app/summary/openai_compatible.py#L2402) 的 `_chunk_text_for_budget` 在二分查找中反复构建提示词并扫描模板、参考材料和候选正文。可在单次分块调用中预计算固定部分的字符数，为正文建立中日韩字符前缀计数，用区间差值估算候选片段。

保持现有算法的取整边界。系统提示词和用户提示词分别估算，用户提示词内部应先合并固定部分与片段的非中日韩字符数，再向上取整。保留段落回退、空白处理、参考材料、片段标识和超预算报错。

**原型实验。** 合成 10 万字符混合文本、5,000 字符参考材料，输入预算为 16,000 tokens。当前实现耗时 372.87 ms，内存验证版本耗时 19.70 ms。两者均输出 8 块，逐块内容和边界一致。约 19 倍的差异只适用于这次分块计算。正式实施还需覆盖多参考文档、中间摘要合并及预算临界值。

### 09 · 先消除编辑器重复转换，再处理预览

[MarkdownEditor.vue](../../apps/desktop-electron/src/features/markdown/MarkdownEditor.vue#L39) 在编辑后调用 `doc.toString()`，父组件回传时又完整转换一次。[MarkdownView.vue](../../apps/desktop-electron/src/features/markdown/MarkdownView.vue#L249) 已延迟刷新预览，刷新时仍解析和清洗全文。

- **第一阶段** 记录最近一次本地发出的值或文档版本，跳过自身回传引发的重复转换。保留外部文件切换、撤销重做和未保存状态判断。
- **第二阶段** 评估将 Markdown 解析放进 Web Worker。结果携带文件及内容版本，丢弃过期结果。保留主线程 DOMPurify 清洗，只有清洗后的内容才能进入 `v-html`。

CodeMirror 合成测试中，连续两次全文转换并比较的中位耗时在 20 万字符时约 0.36 ms，200 万字符时约 3.71 ms。该测试未包含浏览器布局、预览解析或清洗，实施前应分别记录这些阶段的耗时。

### 10 · 日志改为有序异步写入

[sessionLogger.ts](../../apps/desktop-electron/electron/sessionLogger.ts#L36) 对普通日志和 Worker stderr 使用 `appendFileSync`。建议使用单写入队列，先脱敏再入队，合并相邻写入。明确队列上限、背压、轮转、写入错误处理、关键日志刷新和退出排空策略。验证高频输出下的顺序、完整性和敏感信息保护。

### 11 · 合并启动期间的相同请求

[App.vue](../../apps/desktop-electron/src/App.vue#L31) 同时启动两个 Store。[appStore.ts](../../apps/desktop-electron/src/stores/appStore.ts#L58) 和 [workflowStore.ts](../../apps/desktop-electron/src/stores/workflowStore.ts#L107) 分别获取健康状态和运行能力，两者都映射到 `runtime.capabilities`。[WorkflowView.vue](../../apps/desktop-electron/src/features/workflow/WorkflowView.vue#L217) 的多个监听器也可能重复加载目录。

先统计冷启动调用次数。对于同一 Runtime 实例、相同参数且仍在执行的请求，可共享 Promise。请求完成后释放，配置变更、进程重启及手动刷新时重新获取。保持先订阅事件再初始化的顺序，不缓存凭据或复用授权结果。

## 3. 第二阶段 · 控制数据增长和主线程阻塞

### 04 · 降低进度事件的重复存储和传输

[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L891) 按片段上报进度。[Supervisor](../../apps/worker-python/app/workflow/supervisor.py#L774) 读取快照，通过 JSON 往返深拷贝，再更新进度。每个事件的 `state` 都带完整快照，包括冻结的参考文档和模板。[Registry](../../apps/worker-python/app/workflow/registry.py#L350) 在事务中更新快照并写入完整事件，[Server](../../apps/worker-python/app/supervisor/server.py#L434) 再编码发送。

**实测。** 使用真实 Supervisor、Registry 和事件编码器，在内存 SQLite 中创建精简合成任务，分别模拟无参考文档和带约 100 KiB 参考正文的 200 次进度更新。

| 指标 | 无参考文档 | 100 KiB 参考文档 |
|---|---:|---:|
| 200 次进度处理耗时 | 12.73 ms | 136.56 ms |
| 事件表中本次新增的 JSON 字节量 | 0.21 MiB | 19.77 MiB |
| 事件编码后的累计传输量 | 0.23 MiB | 19.79 MiB |

事件 JSON 字节量不含索引、WAL 和文件系统开销。测试未实际写入用户数据库，也未测量 Electron 接收时间。

**建议分两次变更。**

1. 保持现有协议。先消除不必要的整份 JSON 深拷贝，仅复制会被修改的字段。若实测存在重复进度，可在分配序号前合并同一任务、同一尝试、同一阶段的等价更新。需要逐条追溯的事件仍完整留存。阶段切换、心跳、警告、失败、凭据请求、控制响应和最终进度不得丢失。
2. 将不可变配置与可变状态分开保存。事件可引用对应配置版本，读取旧记录或恢复任务时能重建原始状态。先保证旧数据库可读、事务原子性和失败回滚，再评估增量传输。当前 [v2 协议](../worker-contract-v2.md)、[编码校验](../../apps/worker-python/app/ipc/v2/codec.py#L360) 和 [前端 reducer](../../apps/desktop-electron/src/workflows/reducer.ts#L33) 都依赖完整状态，不能直接删去 `state`。

验收重点是序号连续、重试不串任务、取消后无迟到产物、断线后可同步、恢复使用原始参考内容。禁止用重新读取可能已修改的参考文件替代冻结快照。

### 05 · 源文件完整性校验移出事件循环

[提交时建立指纹](../../apps/worker-python/app/workflow/supervisor.py#L828) 和 [执行前检查源文件](../../apps/worker-python/app/workflow/supervisor.py#L1121) 都会同步计算 SHA256。大文件可能延迟其他任务的进度和控制响应。

建议通过受限线程池执行文件读取和摘要计算，保留两个校验时点。等待结束后重新检查当前尝试、控制状态和源文件变化，避免旧结果覆盖取消或重试。[标准输入循环](../../apps/worker-python/app/supervisor/server.py#L266) 逐条等待请求处理完成，单独把计算放进线程仍可能让后续控制命令排队。若要并发分发，还需处理响应与事件顺序、凭据响应及幂等性。

### 06 · 历史文件按需加载和增量刷新

[HostServices.history](../../apps/desktop-electron/electron/hostServices.ts#L603) 遍历当前及旧版输出根目录，逐个查询 Markdown 文件属性并检查关联 JSON，最后排序并截取 100 条。[应用初始化和保存](../../apps/desktop-electron/src/stores/appStore.ts#L58) 都会触发刷新。

建议首次进入历史页时加载，或在启动后空闲时预取。保存和产物完成时增量更新，合并并发刷新。完整扫描时限制文件属性查询并发，去重并选出最近记录后再检查关联 JSON。保留手动完整刷新、旧目录兼容、跳过目录规则及外部增删改识别。

### 07 · 任务列表轻量化和分页

[Electron Main](../../apps/desktop-electron/electron/main.ts#L263) 传入 `limit: 100`，但 [Python Server](../../apps/worker-python/app/supervisor/server.py#L399) 目前只处理状态过滤，[Registry](../../apps/worker-python/app/workflow/registry.py#L404) 读取全部快照。任务中心默认只显示 6 个已结束任务，历史页和 Markdown 产物选择器也依赖全量数据。

建议先引入轻量列表，保留任务标识、状态、时间、尝试、版本和产物索引。活跃任务全量同步，已结束任务按创建时间和任务 ID 稳定分页，详情按需加载。分页前先解决三项依赖。

| 依赖 | 直接截断列表的后果 | 应保留的行为 |
|---|---|---|
| [输出路径授权](../../apps/desktop-electron/electron/main.ts#L53) | 未返回任务的授权目录、受管理文件可能被移除 | 用完整且可信的授权数据重建集合，清除任务后仍能正确撤销授权 |
| [Pinia 列表同步](../../apps/desktop-electron/src/stores/workflowStore.ts#L61) | 缺页可能被误判为任务删除 | 分页合并与全量同步分开，明确删除语义 |
| [Markdown 产物绑定](../../apps/desktop-electron/src/features/markdown/MarkdownView.vue#L43) | 旧产物可能无法选择或被误判为普通文件 | 支持跨页查询、版本保存和重新总结 |

## 4. 第三阶段 · 用真实 GPU 验证吞吐量

### 08 · 改善不同长度音频片段的组批

[转录批次](../../apps/worker-python/app/pipeline/job_runner.py#L673) 默认一次提交 4 段，模型上限为 8。[GPU 调度器](../../apps/worker-python/app/runtime/gpu_batch_scheduler.py#L311) 默认按 5 秒分桶，合并窗口 12 ms，最多考虑 3 个活跃工作流，并限制音频总时长和填充后的批次预算。队首片段不匹配当前桶时，同一队列中后续可匹配的片段可能无法入批。

使用真实调度器与模拟模型，单任务提交四段音频，得到以下结果。

| 输入时长，单位为秒 | 实际批次 | 调用次数 |
|---|---|---:|
| 2、12、3、13 | [2] [12] [3] [13] | 4 |
| 2、3、12、13 | [2, 3] [12, 13] | 2 |
| 2、3、2、3 | [2, 3, 2, 3] | 1 |

实验仅改变输入排列，说明当前调度对顺序敏感。建议在有限窗口内选择同桶片段，按原始任务、尝试和片段标识回填结果。保留公平调度、等待上限、显存预算、GPU 互斥、取消和 OOM 拆批隔离。真机对比平均批量、排队时间、显存峰值、转录耗时和逐段输出，确认无回归后再考虑启用。

### 12 · 评估 Pyannote 的受控复用

[本地转录适配器](../../apps/worker-python/app/pipeline/chunked_local.py#L161) 为任务创建模型管理器，[job_runner.py](../../apps/worker-python/app/pipeline/job_runner.py#L191) 在说话人分析后释放 Pyannote。CUDA Qwen 已由进程内共享调度器管理。

先测量连续任务中 Pyannote 加载、迁移和释放的耗时占比。若收益充分，优先评估有容量和空闲时限的 CPU 复用。模型路径、版本、设备或精度变化时失效。必须隔离任务状态，显存紧张或加载异常时恢复当前释放策略。未经真实多任务测试，不启用 GPU 常驻。

## 5. 实施前后的验收

建议固定同一台机器、模型版本、输入和配置，分别记录冷启动、热启动、单任务和多任务结果。耗时分开报告本地处理、模型推理和外部 API 等待。性能记录只采集必要的计数和时长，避免记录录音、正文、参考材料、密钥或完整路径。

| 场景 | 性能指标 | 必须保持的行为 |
|---|---|---|
| 短录音与 1、2、4 小时长录音 | 进程峰值内存、显存、各阶段耗时、处理耗时与音频时长之比 | 采样值、转录文本、时间戳、说话人、热词及替换结果 |
| 多参考文档与超长总结 | 分块耗时、请求次数、输入预算 | 分块边界、提示词、来源、审校规则和超预算报错，无静默截断 |
| 长任务、多任务和进程重启 | 控制响应时间、事件字节量、数据库增长 | 暂停、恢复、取消、重试、崩溃恢复、序列校验与凭据授权 |
| 超过 100 个任务、多个输出目录 | 启动可用时间、历史刷新时间、列表响应体积 | 旧任务可访问，清除后权限正确，旧版本可查，未授权路径仍拒绝 |
| 大文档快速编辑和切换 | 输入延迟、预览耗时、主线程长任务 | 最新内容可保存，撤销重做、版本绑定、未保存提示和 HTML 清洗有效 |
| 高频日志、轮转和退出 | 主进程阻塞时间、待写队列长度 | 保持日志顺序、脱敏和异常记录，退出无遗漏 |

**回归入口。** 实施时按改动范围选择以下现有测试，并为未覆盖的边界补充用例。

- Python 音频及调度可从 [音频规范化](../../apps/worker-python/tests/contract_v2/test_audio_normalization.py) 和 [GPU 调度器](../../apps/worker-python/tests/contract_v2/test_gpu_batch_scheduler.py) 开始。
- 工作流及总结可从 [Supervisor](../../apps/worker-python/tests/contract_v2/test_supervisor.py)、[Registry 原子性](../../apps/worker-python/tests/contract_v2/test_registry_atomicity.py) 和 [总结适配器](../../apps/worker-python/tests/contract_v2/test_summary_adapter.py) 开始。
- 桌面端可从 [Workflow Store](../../apps/desktop-electron/src/stores/workflowStore.spec.ts)、[输出授权](../../apps/desktop-electron/tests/outputPathGrants.spec.ts)、[主机服务](../../apps/desktop-electron/tests/hostServices.spec.ts) 和 [日志](../../apps/desktop-electron/tests/sessionLogger.spec.ts) 开始。涉及界面时补充实际渲染和交互验证。

**保留的约束。** 不通过降低模型精度、减少上下文、取消说话人分析、放宽显存限制或默认并发调用外部服务来换取速度。保留源文件摘要校验、IPC 调用方检查、路径授权、凭据隔离、HTML 清洗、SQLite 事务和历史恢复能力。任何改变模型输出或任务恢复行为的方案都应保持关闭，直到查明差异并通过回归。

**验证范围。** 本次完成代码评审和局部合成实验。尚未进行真实模型推理、完整 Electron 性能分析、生产数据库磁盘测试或端到端回归。以上数据作为优化选项的判断依据，实际收益以实施后的同环境对照为准。

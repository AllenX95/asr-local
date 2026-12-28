# ASR Local 文档索引

本目录按“当前参考资料”和“历史归档”区分。历史归档仅用于追溯设计、迁移和验证决策，不代表当前产品架构或操作方式。

## 当前参考资料

- [第三阶段性能优化 PRD（个人使用版）](./PRD_Performance_Optimization_Phase3_2026-12.md) 定义 Pyannote 单次 `forward_frames` 去重与显存分级 Qwen3-ASR `bs=8 / w=32 / 128s` 优化与验收标准。
- [第二阶段性能优化 PRD（个人使用版）](./PRD_Performance_Optimization_Phase2_2026-12.md) 定义 GPU 组批实验、转录质量与响应验收，以及按需推进的后续优化。
- [第一阶段性能优化与可靠性 PRD（个人使用版）](./PRD_Performance_Optimization_2026-12.md) 列出 5 项改动、长静音分段修复和日常验证方法。
- [Electron 迁移实现报告](./Electron_Migration_Implementation_Report.md)：当前 Electron + Vue + Python Runtime 架构及迁移结果。
- [Workflow Runtime v2 合同](./worker-contract-v2.md)：桌面端与 Python Runtime 的当前 JSONL 协议。
- [Workflow v2 Schema 与 Fixture](../contracts/workflow-v2/README.md)：跨层契约资产及兼容性测试说明。
- [代码库稳定化与清理 PRD](./PRD_Codebase_Stabilization_Optimization_Cleanup_2026-08.md)：当前稳定性、优化和清理工作清单。
- [领域词汇表](../CONTEXT.md)：当前领域对象与术语。
- [Electron Desktop README](../apps/desktop-electron/README.md)：开发、验证与打包入口。
- [Python Worker README](../apps/worker-python/README.md)：Runtime 开发与运行说明。
- [Prompt 评估工具](../scripts/eval/prompt/README.md)：本地总结 Prompt 生成、评分与对比脚本；产物只写入被忽略的 `outputs/`。

## 设计与验证记录

- [第三阶段 Pyannote 单次前向与显存分级大批量验收记录](./benchmarks/2026-12-28-phase3-pyannote-and-batch8-validation.md) 记录 Pyannote 单次 BF16 去重与 Qwen3-ASR `bs=8 / w=32 / b=128s` 的真实 GPU 对照、15 条差异全量原音复听及打包版桌面端离线验收结果。
- [第二阶段 CUDA 组批实测与验收记录](./benchmarks/2026-12-27-phase2-cuda-batching-validation.md) 记录方案 A/B/C 的真实 GPU 对照、桶首现顺序优化、全量差异原音复听及桌面端离线闭环验收结果。
- [性能评审与优化建议](./benchmarks/2026-12-26-performance-review.md) 汇总音频、工作流、桌面端与 GPU 调度的性能实验、实施顺序和回归标准。
- [性能评审复核与独立全栈审计](./benchmarks/2026-12-26-performance-review-audit.md) 对上述评审做逐项源码核查与优先级重校，并补充全栈遗漏项和三阶段路线图。
- [`superpowers/specs/`](./superpowers/specs/)：按日期保存的设计与实施记录；文件中的未来时态和阶段状态以当前代码及上方文档为准。
- [`benchmarks/`](./benchmarks/)：模型、性能和生产门槛记录。
- [`research/`](./research/)：专项技术研究。
- [`legacy/evidence/`](./legacy/evidence/)：已脱敏的历史迁移与运行时验证证据。

## 历史归档

[`legacy/`](./legacy/) 中的资料均为 historical/superseded，不作为当前实现依据：

- [早期 Rust + Slint 产品 PRD](./legacy/PRD_Qwen3_ASR_Local_Desktop.md)
- [早期 Rust + Slint 技术设计](./legacy/Technical_Design_Qwen3_ASR_Local_Desktop.md)
- [早期 Rust + Slint 开发任务拆解](./legacy/Development_Task_Breakdown_Qwen3_ASR_Local_Desktop.md)
- [Tauri + Vue + TypeScript 重构 PRD](./legacy/PRD_Tauri_Vue_TS_Refactor_ASR_Local_Desktop.md)
- [无 Rust / Electron 架构重构 PRD](./legacy/ASR_Local_无Rust架构重构_PRD.md)
- [Workflow Runtime v2 早期 PRD](./legacy/PRD_Workflow_Runtime_V2.md)
- [Workflow Runtime v2 早期实施计划](./legacy/Workflow_Runtime_V2_Implementation_Plan.md)
- [Phase 0 基线与 MOSS 双运行时记录](./legacy/Phase0_Baseline.md)

删除历史文档前应先确认不再需要迁移审计、设计依据或回归背景，并同步修复本索引及所有交叉链接。

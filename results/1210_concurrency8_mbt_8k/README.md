# 2026-12-10 至 11 单机 910C 双轮并发 8 对比

两遍均在同一台 910C A3 的 16 个逻辑 DIE 上顺序运行双 EP8 和 AFD 12A+4F。双 EP8 的两个 DP2/TP4 实例各使用 8 个 DIE。AFD 的 Attention 为 DP3/TP4、Eager + DBO，FFN 为 DP4/TP1/EP4、layered W4A8 GMM + FULL graph。双 EP8 每实例和 AFD 两侧的 MBT 均为 8,192，CWS 与 Prefix Cache 关闭。

| 轮次 | 双 EP8 完成请求/s | AFD 完成请求/s | AFD 请求吞吐增幅 | 双 EP8 输入 token/s | AFD 输入 token/s | AFD 输入吞吐增幅 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [第 1 遍](20261210T153812Z-457839/README.md) | 3.492 | 4.108 | +17.6% | 34,804 | 41,056 | +18.0% |
| [第 2 遍](20261210T155551Z-497666/README.md) | 3.504 | 4.124 | +17.7% | 34,906 | 41,073 | +17.7% |

每组先以 8 RPS 预热 16 条，再按总并发 8 回放 1,200 条冻结 WildChat 请求，每条输出 1 token。正式回放遵守请求间依赖，在就绪请求中按最长依赖链和冻结优先级调度。四组全部完成且零失败。

稳态窗口从第 101 条发出时刻开始，到第 1,101 条发出时刻结束，采用左闭右开区间。仅统计窗口内成功完成的请求，输入 token 使用服务端报告的计数。每组稳态窗口内均完成 1,000 条。

模型为 DeepSeek-V4-Flash W4A8 + DSpark。运行使用 Ascend v0.30.0 A3 镜像 `v0.30.0-a3-openeuler-20261111144231_aarch64`，驱动 25.5.1.1、CANN 9.2.1、torch-npu 2.10.0.post4。vLLM 为 `ced6857a`，vLLM-Ascend 为 `8d4409d6`，AFD 为 `0.30.0rc2+g98f45bb`。双 EP8 与 AFD 均加载了 SHA-256 前缀为 `84c3b0d452c1` 的 Ascend 自定义库，与 1128 报告一致。AFD 扩展和 AFD 自定义库使用本次运行记录的 `f486a139efb7` 与 `22d6d57b262f`。

复跑在验收仓 `v0.3.0`（`4922a133`）上应用证据包的 `benchmarks-steady.patch`，准备站点配置后执行 `./reproduce.sh --site site.env --concurrency-8`。

[上机指引](https://github.com/jiaran-king/afd-dsv4-performance-acceptance/blob/v0.3.0/docs/reproduce-910c.md) · [冻结负载](https://github.com/jiaran-king/afd-dsv4-performance-acceptance/releases/tag/v0.1.0)

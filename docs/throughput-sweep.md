# AFD 吞吐收益实验设计与执行指南（Throughput Sweep）

本文档说明如何在**不改动 `v0.3.0` 正式验收脚本**的前提下，通过 **Open-Loop RPS 扫频（吞吐-延迟 Pareto 曲线 / SLA Goodput）** 和 **Closed-Loop 并发饱和测试（极限吞吐）**，公平、直观地量化 AFD 12A+4F 相对双 EP8 的吞吐收益。

## 1. 实验设计要点

在固定 4 RPS 验收中，两组在未饱和前的实际完成吞吐都约等于 4.0 RPS，主要体现的是 **TTFT 延迟收益**。要展现**吞吐收益（同卡数下能多承载多少业务流量）**，需要沿着延迟 SLA 横向对比两组的最大有效吞吐（Goodput）：

1. **同机、同栈、同数据集**：
   - 复用同一台 Ascend 910C（16 DIE）、同一验收镜像、同一模型权重、以及 `v0.3.0` 冻结的 1,200 条 WildChat 请求（平均 10,027 input tokens，输出 1 token，关闭 Prefix Cache 与 CWS）。
   - 双 EP8 使用最优的 8K MBT，AFD 12A+4F 使用最优的 16K MBT（`results/1128` 已实证双 EP8 开 16K 反而慢 40% 且 4 RPS 崩盘）。
2. **相对原 `replay.py` 的 3 项吞吐实验专项修正**：
   - **解除多轮 turn 依赖锁**：原冻结负载中同会话两轮相隔 50 个 slot（4 RPS 时 12.5s，打到 6–8 RPS 只剩 6–8s）。因为 Prefix Cache 已关闭（两轮不共享 KV），高 RPS 扫频中保留 turn 依赖会人为触发 `missed_slots` 憋低实发速率。新客户端 [`scripts/throughput_client.py`](../scripts/throughput_client.py) 将 1,200 条冻结请求作为独立请求循环发压，确保每个高 RPS 点都能维持足够的稳态时长（默认 240s）。
   - **双 EP8 动态负载均衡**：原 `replay.py` 对双 EP8（7100/7101）做静态会话取模分发，在 4 RPS 下会导致 `p1` 比 `p0` 多分 ~7.9% token、延迟高 24%，高 RPS 下会过早拖垮单边实例。新客户端默认采用 **`least-inflight-tokens`** 动态路由，确保双 EP8 的吞吐上限测试公平无偏。
   - **稳态窗口与饱和判定**：剔除每个点前 15% 爬坡期和后 15% 收尾期，在中间 70% 稳态窗口计算 `achieved_rps`、`achieved_input_tok_s`、均值/P50/P95 TTFT 以及在途队列增长 `inflight_growth`，并自动标记该点是否真正稳态（`stable`）。

## 2. 默认实验设置（保持固定 RPS 发压口径）

与此前 `v0.3.0` 和 `results/1128` 保持完全一致的 **固定 RPS 开环发压（`--arrival fixed`）**，默认关闭闭环并发测试，两组跑完全相同的 RPS 网格：

| 对比维度 | 默认设置 | 回答的问题 |
| --- | --- | --- |
| **1. 同 RPS 直接吞吐对比** | 双 EP8 与 AFD 均扫 `4, 5, 6, 7 RPS`（每点 240s，不早停） | 在相同高发压（如 5 / 6 / 7 RPS，超过双 EP8 上限）下，双 EP8 顶在 ~4.2 RPS 上不去，AFD 实测能跑出多高 `Steady RPS` 与 `input tok/s`？ |
| **2. 同 TTFT SLA Goodput 对比** | 自动汇总全部已测 RPS 点 | 在相同平均 TTFT（≤ 1.5s / 2.0s / 3.0s）或 P95（≤ 5.0s）门限下，AFD 能多承载多少吞吐？ |

## 3. 上机执行

在已准备好 `site.env` 的验收容器根目录执行：

```bash
# 1. 标准运行：两组同扫固定 4, 5, 6, 7 RPS（每点 240 秒），输出同 RPS 吞吐对比表与 Pareto 图
./sweep.sh --site site.env --plot

# 2. 若想补齐低负载点画出完整曲线（与 1128 的 2/3/4 RPS 衔接）
./sweep.sh --site site.env \
  --baseline-rps 2,3,4,5,6,7 --afd-rps 2,3,4,5,6,7 --plot

# 3. 若想模拟泊松突发到达（固定种子可复现）
./sweep.sh --site site.env --arrival poisson --plot
```

## 4. 查看报告与离线出图

运行结束后，终端会打印产物目录 `runs/sweep-<timestamp>-<pid>/`，其中包含：
- `throughput-summary.md`：人类可读的 SLA Goodput 对比表、各 RPS 稳态明细表及极限并发吞吐表；
- `throughput-summary.json`：完整结构化指标（含每端口负载均衡统计、Prometheus 排队/Prefill 分解及环境指纹）；
- `ttft-vs-throughput.png` / `.svg`：双面板 Pareto 曲线（平均 TTFT 与 P95 TTFT vs 输入吞吐）。

如果容器内未安装 `matplotlib`，可在宿主机或本地开发机上离线重算并出图：

```bash
python3 scripts/throughput_report.py runs/sweep-<timestamp>-<pid> --plot
```

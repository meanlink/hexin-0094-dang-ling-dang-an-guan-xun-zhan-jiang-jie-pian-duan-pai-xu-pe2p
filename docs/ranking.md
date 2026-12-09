# 本季试听回执排序（秒 / 分钟双登记）

巡展收档后，值班员按本季试听回执为讲解片段排下期播放顺序。同一批回执曾有
两份旧登记：一份按秒、一份按分钟。直接对原始值求和或求均值，两张排序表的
名次会随登记口径翻转；只听过一两次的片段也可能凭一次完整听完压过几十次
稳定听完的片段。`domain/ranking.py` 把两份原始登记原样留存，重放时统一归一
到秒并按“稳定完成”计分，保证两种口径排出完全一致的名次。

## 口径与计分

- 每份登记有 `batch`（同一批回执的批次号）与 `unit`（`seconds` 或 `minutes`，
  也接受 `second/sec/s`、`minute/min/m` 等拼写）。分钟值乘以 60 归一到秒，
  归一结果保留 6 位小数以消除浮点噪声。
- 片段标准时长取数优先级：请求 `segments` 中显式给出的秒数 > 回执行内
  `seconds/segment_seconds` > 当前已签发录音修订 `takes.seconds`。
- 每条回执的完成比 `ratio = min(1, listened_seconds / 片段时长)`；达到
  `0.90` 记为一次**稳定听完**，计 1 分；未达到的回执按 `0.25 * ratio` 计质量
  分。片段得分是全部回执信用之和：一次完整听完贡献 1 分，几十次稳定听完
  贡献几十分，因此一两次试听在结构上不可能压过几十次稳定完成。
- 排序键依次为：得分降序、稳定完成数降序、回执数降序、累计收听秒数降序、
  片段编号升序。名次从 1 开始连续且唯一。
- 没有任何回执的片段（节目目录中未被本批回执覆盖、或在 `segments` 中显式
  声明）统一放在有回执片段之后，组内按片段编号升序。

## 命令（`POST /commands/<名>`，CLI：`python3 -m app call <名> --role operator`）

主命令名与常用别名都登记在 `domain/commands.py`，例如
`replay-ranking` 与 `replay-listening-ranking` 等价，`read-ranking` 与
`read-listening-ranking/ranking-board/get-ranking` 等价，原始回查用
`registration-raw`（别名 `raw-registration/legacy-registration/raw-receipts`）。

### 1. 原样录入两份旧登记（operator/admin）

```sh
python3 -m app --database ./data/desk.sqlite3 call ingest-ranking-receipts --role operator \
  --body '{"ranking":"NEXT-PLAYBACK","batch":"RIVER-2026Q3","unit":"seconds",
           "segments":[{"segment":"REC-DESK","seconds":85}],
           "rows":[{"receipt_id":"s1","segment":"REC-DESK","value":85}]}'
```

分钟登记把同一批值换成分钟（如 85 秒登记为 `1.4166666666666667`，或整分钟
口径下的 `1`），`unit` 设为 `minutes`。原始行整体存入 `raw_json`，原始数值
同时保存在 `raw_value/raw_value_text`，回查不做任何改写。重复提交完全相同的
登记返回 `idempotent:true`；同批次同口径已存在且内容不同时返回 409
`registration_exists`，晚到回执用 `"append":true` 追加（行号续编、回执号
唯一索引去重）。

20 万条规模的文件导入走流式 JSONL/JSON 入口，不全量驻留内存：

```sh
python3 -m app --database ./data/desk.sqlite3 rank-import \
  --file /path/to/receipts-200k.jsonl --batch RIVER-2026Q3 --unit seconds
```

JSONL 每行一条回执；`.json` 文件则为回执数组。

### 2. 重放并发布新版排序（operator/admin）

```sh
python3 -m app --database ./data/desk.sqlite3 call replay-ranking --role operator \
  --body '{"ranking":"NEXT-PLAYBACK","batch":"RIVER-2026Q3","unit":"seconds"}'
```

`replay` 流式扫描该登记的全部行（聚合状态只按片段数增长），写入一个不可变
`ranking_versions` 版本和 `ranking_entries` 名次行，并把 `ranking_current`
指针原子切到新版本。响应含 `version`、`order`（片段编号有序列表）、
`ranking`（每条带 `rank/rank_position/segment/recording/score/stable_count/
receipt_count/completion_rate` 等字段）。

- 同批重放可用 `"replay_key":"..."` 做领域级幂等：重试返回同一 `version`，
  不新增版本与名次行；HTTP/CLI 的 `Idempotency-Key`（`--request-key`）在
  命令层再兜一层。
- `"publish":false` 只生成 `draft` 版本，不移动当前指针；随后用
  `publish-ranking` 激活，可带 `"expected":<当前版本号>` 做乐观并发，版本
  不符返回 409 `version_conflict` 且不写入。
- 发布或重放事务失败时整体回滚，`ranking_current` 仍指向上一版；旧版本的
  名次行永久保留，可用 `read-ranking --body '{"version":2}'` 回读。

### 3. 回读当前排序（所有角色）

```sh
python3 -m app --database ./data/desk.sqlite3 call read-ranking --role viewer --body '{}'
python3 -m app --database ./data/desk.sqlite3 call ranking-versions --role viewer --body '{}'
```

### 4. 两份旧登记原始值回查（所有角色）

```sh
python3 -m app --database ./data/desk.sqlite3 call registration-raw --role operator \
  --body '{"batch":"RIVER-2026Q3"}'
```

不带 `unit` 时返回秒、分钟两份登记；每份含 `row_count/total` 与分页
`rows`（`limit` 默认 1000、上限 10000，`offset` 分页）。每行给出
`raw_value`（提交时的原始数值，如 `120` 与 `2.0`）、`raw`（原始行对象）、
`unit` 与归一化后的 `normalized_seconds`。

### 5. 双口径一致性核对（所有角色）

```sh
python3 -m app --database ./data/desk.sqlite3 call compare-ranking-units --role operator \
  --body '{"batch":"RIVER-2026Q3"}'
```

分别无写入重放秒、分钟两份登记，返回 `matches` 与逐名次 `differences`。

## 晚到回执与版本边界

已发布版本的名次是冻结快照：之后 `append` 进来的晚到回执不会改动当前版本
的 `receipt_count` 与名次；下一次 `replay` 生成新版本时才包含全部已登记
回执。值班流程因此是“录入本批登记 → 重放发布 → 回读排期”，晚到记录自然
落入下一榜。

## 性能与内存

20 万条回执、40 个片段的实测（Python 3.11.2，标准库 sqlite3，WAL）：

| 环节 | 结果 |
|---|---|
| 流式 JSONL 导入 200k | 约 3.5–4.2 s 进程墙钟（含解释器与建连） |
| `replay` 聚合 + 版本写入 | 约 0.65–0.85 s（进程内） |
| `read-ranking` 回读 40 条名次 | 约 0.1–0.2 ms（CLI 整进程约 86 ms） |
| 进程峰值 RSS | 约 103 MiB（上限 512 MiB） |

`scripts/bench_ranking.py` 可复现该预算并在超阈值时以非零码退出；
`RANKING_SCALE_TEST=1 python3 -m unittest tests.test_listening_ranking.ScaleBudgetTests`
会在测试进程内断言回读 < 2 s、峰值 RSS < 512 MiB。

## 自助演示

```sh
python3 -m app rank-demo
```

在临时库中完整走一遍：秒/分钟双登记 → 双口径名次一致 → 几十次稳定听完压过
一次听完 → 无回执片段垫底 → 发布失败保留旧版 → 晚到回执只进下一版 →
同 `replay_key` 重试返回同版本 → 两份原始值回查，并打印每项检查结果。

# pure-audit：不用检查程序的审核

让 [auditor](../../packages/auditor/README.md) 只凭条款和原件审，看它与对照的判定差在哪里、证据站不站得住、重复运行结论稳不稳，以及花多少时间和费用。对照有两种来源：

- `--revision m6 --draft`：UAES 规则库一个修订的基准批次，审的是这个修订目录里的规则主线工作稿（`<修订>/工作稿/条文`，签署条文加上之后已知的全部事实，见 [docs/rules.md](../../docs/rules.md)「规则主线」）；不加 `--draft` 审签署条文 `<修订>/条文`。参考判定是模型判定，按签署条文判出，汇总只列差异，不算准确率。工作稿改过的条款，参考可能还没跟上：这些条款上的差异先对照 `<修订>/变更记录.jsonl` 看是不是条文变了。基准由 main 维护，实验分支不自带改过的参考。
- `--corpus li`、`--corpus nio`：`assets/corpus` 里该客户的人工判定表（每份样本、每条条款一个人工结论）和已审条款。审核代理没有针对这两家调过，用来看换一家客户、不写任何程序时能做到什么程度。

对照的另一边是 [deep-audit](../deep-audit/README.md)（检查程序先判、模型再订正）。

## 给它什么、不给什么

- 给：条款原文（规则主线工作稿、修订的签署条文，或人工判定表旁的 `<客户>-reviewed-rules.json`）和批次的原件。条款原文之外不另给什么：判定细则就写在条文里。用的是哪一份条文记在运行的 `meta.json`（`draft`，以及条文的摘要 `clauses`）；工作稿改过就不能接着跑同一次运行。
- 两层各有来源（见 [docs/rules.md](../../docs/rules.md)「条文与判定细则」）：条文来自客户，判定细则来自客户答复或产品负责人同意的裁定；通用读法写在审核代理的固定要求 [AUDITOR.md](../../packages/auditor/src/auditor/agent/AUDITOR.md) 里，只放对所有客户的所有条款都成立的读法。看了这里的差异想补什么，只能补成要人裁定的问题；裁定后某一条专属的写进规则主线工作稿的判定细则，不把参考判定或运行结果直接写进条文或固定要求。
- 沿用别的运行的阅卷（`--reading-from`）时，那部分的时间和费用不计入这次运行的汇总。
- 不给：检查程序及其结论、表头线索、参考判定、人工判定、期望角色。
- 待审文件的文档类型取自基准，用来选条款；识别不是这里要测的。
- 文件在工作目录里改成中性名字（`01.xls`、`02.pdf`）：基准的文件名和目录名写着植入的缺陷，而文件名本来就不是证据。

## 运行

需要 Docker，主检出里的 `.pi/agent`（Pi 的模型配置）和 `.env`（视觉模型，用于转写）。模型与线上深度复核相同；视觉模型的推理强度取 `deploy/tke/current.yaml`。

```bash
uv run --no-sync python bench/pure-audit/eval.py run --revision m6 --draft --batch "F01R10DP4Z_名称待确认" --name trial
```

```bash
uv run --no-sync python bench/pure-audit/eval.py run --revision m6 --draft --batch "F01R20V040_磁性罩" --thinking high --repeat 3 --name v040-high
```

```bash
uv run --no-sync python bench/pure-audit/eval.py run --corpus nio --all --name nio-1
```

| 选项 | 含义 |
|---|---|
| `--revision` / `--corpus` | 对照的来源，二者取一 |
| `--draft` | 配 `--revision`：审这个修订目录里的规则主线工作稿，不审签署条文 |
| `--batch` / `--all` | 批次名（基准的 `batches.jsonl`，或人工判定表的组合ID），可重复；`--all` 是全部批次。几个批次在同一个容器里共用一组审核代理 |
| `--only PCE:2` | 只审这条条款，可重复；同一文件的其他条款不审也不对照。用来改一处、重跑一条 |
| `--rows 文件` | 只审文件里列出的行，每行一个 JSON 数组 `[批次, 原件路径, 条款]`；配 `--all` 时只跑有行的批次。用来重跑上一次有差异的行 |
| `--reading-from 运行名` | 沿用另一次运行对相同批次的阅卷，不重读 |
| `--resume` | 接着跑同名运行：已有结论的条款和读完的文件不再做 |
| `--thinking` / `--hard-thinking` | 阅卷、审核、质证的推理强度 / 专审、裁决的推理强度（默认 medium / high） |
| `--seconds` | 审一条条款的时限（默认 600）；专审和裁决同此，质证取三分之二 |
| `--read-seconds` | 阅卷一份文件的时限（默认 360） |
| `--concurrency` | 同时工作的审核代理数，所有批次合计（默认 12） |
| `--repeat` | 同样的输入重复几次，各成一次运行 |
| `--no-read` `--no-focus` `--no-transcribe` | 关掉阅卷、专审、准备阶段的预先转写，用来看每一步带来了什么 |
| `--challenge` | 打开质证和裁决。默认关：修订 4 基准全量 648 条里只改判 2 条，占三成费用 |
| `--experience 目录` | 审前读入、阅卷后追加同类文件的读法经验 |
| `--source` | 把工作区的 `packages/auditor/src` 挂进容器，改代码不用重建镜像 |
| `--build` | 先重建镜像 |

结果在 `runs/<名称>/`（不入库）：`results.jsonl`（每条结论及其要点、证据、第一遍结论、是否经质证改判）、`summary.md`、`summary.json`，以及每个批次的工作目录（Pi 事件、看过的范围、被退回的提交）。

## 看结果

```bash
uv run --no-sync python bench/pure-audit/eval.py report bench/pure-audit/runs/trial
```

```bash
uv run --no-sync python bench/pure-audit/eval.py report bench/pure-audit/runs/v040-high-r1 bench/pure-audit/runs/v040-high-r2 bench/pure-audit/runs/v040-high-r3
```

```bash
uv run --no-sync python bench/pure-audit/eval.py report bench/pure-audit/runs/trial --deep bench/deep-audit/runs/<名称>
```

给多个运行时，另列出结论不一致的行，以及其中通过与不通过互换的行。`--deep` 与一次深度复核运行逐行对照。

## 后台运行、暂停与续跑

一次运行是一个以运行名命名的容器（`pure-audit-<名称>`）。加 `--detach` 起了就返回，之后它不依赖启动它的终端或会话。

```bash
uv run --no-sync python bench/pure-audit/eval.py run --revision m6 --draft --all --reading-from m4-it1 --name m6-draft --detach
```

| 命令 | 作用 |
|---|---|
| `status <名称>` | 当前状态，JSON：正在审、收尾中、已停下待整理、已暂停、已跑完，以及各批次已有结论的条款数 |
| `pause <名称>` | 收尾暂停：正在审的条款审完，不再开始新的，容器自己退出。不浪费已花的费用 |
| `stop <名称>` | 立即停止：正在审的条款作废，下次重审 |
| `resume <名称>` | 用启动时的选项接着跑；已有结论的条款不重审。加 `--wait` 等它跑完 |
| `finish <名称>` | 容器自己退出后收日志、出汇总。`stop` 和 `resume` 会自己做这一步 |

状态都从容器和运行目录的文件推出，不另存。收尾暂停靠运行目录里的 `hold` 文件：容器里派发条款前先看它。续跑期间不要改固定要求，否则前后两段是两套规矩审出来的。

### 进度面板

[mod/](mod/) 是一个 Claude Code mod：在会话旁显示 `m6-draft` 这次运行的进度，带「开始/继续」「审完手上的再停」「立即停止」三个按钮。它只调用上面的命令，关掉会话不影响运行。运行名和首次启动的选项写在 [mod/hooks/register.tsx](mod/hooks/register.tsx) 开头。

```bash
claude --plugin-dir bench/pure-audit/mod
```

桌面应用启动的会话用环境变量 `CLAUDE_CODE_PLUGIN_DIRS` 指到这个目录的绝对路径。面板没出现时输入 `/pure-audit` 打开。

## 与检查程序用同一张表对照

每次出汇总时，运行目录里另写一份 `candidate-run.jsonl`，格式与 `corpus_contracts.candidate_run --benchmark --json` 的输出相同。用仓库对齐检查程序的同一个工具读它，纯审核代理和检查程序就落在同样的八类里（一致、程序通过而参考不通过、参考待确认而程序给了结论等）：

```bash
uv run --no-sync python -m corpus_contracts.benchmark_diff assets/uaes/rulebook/v1.0/candidates/m6/benchmark bench/pure-audit/runs/m6-draft/candidate-run.jsonl --out bench/pure-audit/runs/m6-draft/diff
```

没审出结论的条款在这份文件里没有行，工具把它算作“没有输出”。纯审核代理不做文件识别，文件类型和角色取自基准，所以工具里“文件识别”那张表对它没有意义。只跑了部分条款的运行（`--only`、`--rows`）也能读，但没跑的行会全部落在“没有输出”里，这张表只对全量运行有意义。

## 看会话

```bash
uv run --no-sync python bench/pure-audit/sessions.py bench/pure-audit/runs/trial
```

把一次运行的每个审核代理会话读一遍，写出 `sessions.md`：各步骤的耗时、请求数、到首次提交用了多久、没命中缓存的请求、打开了多少图片；工具给审核代理的坏消息按种类计数；审核代理绕开 `look` 自己跑的命令、走出自己工作目录的次数；最费时的会话。它只计数和列举，用来找工具和任务说明该改的地方。

| 汇总项 | 含义 |
|---|---|
| 按文件类型 | 每种文件类型的对照行数、一致行数、通过与不通过相反的行数、没有结论的行数 |
| 与参考一致（第一遍审核后） | 最终结论与第一遍结论各自等于参考判定的行数，差值是专审、质证和裁决带来的变化 |
| 未在时限内给出结论 | 所有步骤之后仍没有结论的条款，记为待确认 |
| 质证后改变结论 / 交裁决 | 第二个审核代理改判的条款，以及交第三个审核代理定夺的条款 |
| 提交被退回 | 引文对不上、声明查过的范围没看全、或结论与要点不符而被拒的提交次数 |
| 证据 | 逐字核对通过的引文数；所见类引文数，以及其中与视觉模型独立转写一致的数量 |
| 耗时 | 全程和各阶段的墙上时间；一条条款从开审到定论的中位和最长秒数；各步骤的会话秒数及其中花在工具上的秒数 |
| 用量与费用 | Pi 各步骤的 token，按 [prices.json](../deep-audit/prices.json) 的公开价计算，分步骤、分文件列出；不含转写 |

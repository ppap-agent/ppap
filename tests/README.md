# Tests

## 测试设计原则

**测试应让错误的改变变得困难，让正确的改变变得容易。** 限制实现方式的断言必须有独立依据。测试和生产代码同样需要审查必要性、正确性与维护成本。

### 写测试和评审测试

先从用户任务、业务规则、安全边界或技术契约确定预期。实现、截图和现有测试只能说明当前行为。用下面五问检查测试，通常从测试名、输入和断言就能看出答案。只在依据不明显时补充说明。

1. **保护对象**。谁依赖什么行为，依据在哪里？
2. **失败意义**。断言失败时，用户会失去什么，或哪项承诺被违反？
3. **检错能力**。举一个真正的错误，测试会在预期的断言处失败吗？
4. **实现自由**。换一种满足契约的实现，测试仍会通过吗？
5. **必要性**。删掉这项测试，哪种重要错误会漏过？

优先断言可观察的结果。列宽、组件数量、整段提示、内部调用顺序、SQL 和模型措辞通常可以改变。精确程度由契约决定。

| 场景 | 应验证的结果 | 何时需要精确断言 |
|---|---|---|
| 界面和交互 | 内容可辨认，操作可达，重排后保留有效输入 | 无障碍标准或宿主协议明确规定尺寸或角色 |
| 提示和交付 | 必要信息准确，用户知道如何行动 | 必须保留签字原话、法定声明或协议字段 |
| 服务和数据 | 结果、副作用、权限、事务边界与资源用量 | 禁止重复扣点、要求原子提交或有明确性能上限 |
| 审核和模型 | 结论、依据、来源与结构满足规则 | 固定回归标签、证据身份和已发布协议要求精确匹配 |

例如，重试导致重复扣点时，测试必须失败。更换存储实现或改变查询次数后，只要扣点结果、事务和性能仍满足约定，同一测试就应通过。

### 选择验证层次

选择能可靠发现该错误、依赖最少的层次。单元测试覆盖规则和边界，集成测试验证实际连接、事务与拒绝路径，端到端测试走少量关键用户任务。真实平台的权限和执行效果按[现网验收](#现网验收)核实。视觉品质、信息层级和操作负担还需设计评审。跨层重复验证须能捕获不同的错误。

### 处理失败和维护回归

- 先核对契约、输入和失败位置。实现违约就修实现。断言绑定偶然细节就改测结果。预期不清时查领域依据，不能从当前输出直接更新预期或快照。
- 修复缺陷时保留能触发错误的最小条件，验证修复前能检出、修复后能通过。保留复现所需的原始证据，遵守[受保护资产规则](../AGENTS.md#工作方式)。
- 契约经确认改变时，同步更新权威说明、实现和测试。删除失去保护对象的测试，合并没有独立检错价值的重复用例。不得为通过测试削弱有效保障。测试数量、覆盖率和全部通过都不能单独证明产品质量。

## Ownership

单一模块的测试随所属模块维护，通常放在 `packages/*/tests` 或 `apps/*/tests`。根目录 `tests/` 只放系统测试。

- `repository`: repository/build/config/tooling contracts
- `schema`: real PostgreSQL contracts
- `corpus`: assembled engine regression and regression fixtures
- `integration/product`: cross-owner production-store contracts
- `integration/runtime`: production runtime and backup/restore
- `e2e`: Python Playwright journeys on the real stack

CI 执行范围由 [Tests workflow](../.github/workflows/tests.yml) 按上述归属确定。GitHub Actions 依赖固定到完整的不可变 commit SHA，任务只使用 GitHub 托管的 `ubuntu-24.04`。

浏览器测试按角色和可访问名称定位，等待目标状态成立再断言。异步交互与排障见[浏览器测试要求](e2e/AGENTS.md)。

## Repository and Python modules

Repository contract、Distribution closure 与 Python modules 的命令分别以 [Tests workflow](../.github/workflows/tests.yml) 的 `repository`、`distribution_closure`、`python_modules` job 为准；模块分组由 `python3 -m scripts.ci_shards plan` 发现，不在这里另列。Pure Audit（`packages/auditor` 及 `tests/repository/test_pure_audit_*.py`）不在合并门禁内：它仅供开发，效果按基准运行评判，改动它的人在本地运行其测试。

API and Worker each need the real isolated-dev PostgreSQL fixture, in separate processes:

```sh
export COMPOSE_PROJECT_NAME=ppap-api
docker compose -f deploy/isolated-dev/compose.yaml up -d postgres --wait
docker compose -f deploy/isolated-dev/compose.yaml run --rm init-db
uv run --no-sync pytest apps/api/tests
export COMPOSE_PROJECT_NAME=ppap-worker
uv run --no-sync pytest apps/worker/tests
docker compose -f deploy/isolated-dev/compose.yaml down -v --remove-orphans
```

Cross-owner product integration owns PostgreSQL and Silo before starting any pytest
workers, and tears both down only after all workers exit. Each worker has its own
database and S3 bucket. Keep the Compose bridge stable while browsers are running:
creating/removing bridges mid-suite can invalidate Chromium's active connections,
even to localhost.

```sh
python3 -m scripts.ci_shards integration
```

For a focused direct pytest run, start the same services first and keep them up
until pytest exits (including every xdist worker). The explicit test-only endpoint
prevents a fixture from starting a new Docker network while another worker uses
Chromium. S3 buckets live in this disposable project's volume until teardown.

```sh
export COMPOSE_PROJECT_NAME=ppap-product-integration
compose=(docker compose -f deploy/isolated-dev/compose.yaml -f tests/integration/product/services.yaml)
"${compose[@]}" up -d postgres silo --wait
"${compose[@]}" run --rm init-db
export PGPORT=$("${compose[@]}" port postgres 5432 | sed 's/.*://')
export PPAP_TEST_S3_ENDPOINT=http://$("${compose[@]}" port silo 9000)
uv run --no-sync pytest tests/integration/product
"${compose[@]}" down -v --remove-orphans
```

## Corpus

`assets/corpus/` 保存样本索引、组合、固定回归标签和对应规则含义：

- 原件放在各公司目录 `assets/<公司>/samples/…`（`uaes`、`li`、`nio`），保留原测试分组和提交时的文件名。数据集名就是公司目录名，也是表名前缀。`templates` 保存空白模板。审核条文只从 `rulebook/HEAD/条文/` 编译。预检和正式审核的条款来源见[规则 SOP](../docs/rules.md#部署标准)。
- 各家客户的材料分开存放，不混在一张表里；每家一组三个文件，表内只能出现本家数据集。目前只有 `li` 和 `nio` 有这组表；UAES 按各修订的独立模型参考做差异分析（见 [assets/uaes/AGENTS.md](../assets/uaes/AGENTS.md)）。
- `<客户>-cases.csv`：一次提交包含的文件。列为数据集、组合ID、文件ID、原件、提交文件名、角色、Suite版本、Checker组、Binding。Suite版本是检查程序目录路径，例如 `li/L08` 或 `uaes/U05`；必须恰好对应一个 Suite 来源，没有 latest 或回退。Checker组是 Suite key，Binding 是显式条款 ID 集合。原 PDF、Excel、DOCX 使用同一来源的 Suite；完整内容摘要在构建执行快照时计算，仍写入不可变 Suite revision、程序和输入身份。缺失、歧义、组别或 Binding 不一致在加载完整表时失败。表驱动 runner 调用正式 guest 的 `run_audit` 函数，进程/授权/Worker 路径由 Runtime 集成测试覆盖。
- `<客户>-oracle.csv`：历史人工标注，用作固定回归期望，不是现实正确性的权威。为兼容现有格式，列为数据集、组合ID、文件ID、条款ID、人工真值、条款说明、人工判定依据、判定人、判定日期、已知差距。

- `<客户>-reviewed-rules.json`：本家每个已使用来源对应的可读人工判定上下文，保留完整规则正文、附录、文档类型、条款入口、实际方法／载体绑定和关联 Suite。加载时与当前来源逐项比较，仅忽略载体实现的 Python 类路径；支持的文件格式与条款到方法的绑定仍须一致。历史类路径保留为复核时的记录，不随实现重命名刷新；实际执行路径仍进入完整 Suite／程序摘要并接受测试。它不参与产品路由，也不会自动从当前实现重生成。

开发 checker 以适用条文与可定位的原件事实为依据。人工输入只作为可复核反馈；固定回归标签保护既定用例，不作为产品准确率的证明或调参目标。实现修改可保留人工判定上下文，但完整 Suite／程序／输入摘要仍改变。规则、附录或绑定改变时，旧回归标签不能直接沿用；须独立重审并在带 `Oracle-Basis:` 依据的单独提交中更新 `<客户>-reviewed-rules.json` 及必要的回归标签，不能与实现或原件内容改动混在一起。`<客户>-cases.csv` 里的原件／文件身份、角色和 Suite／Binding 关联修改也遵循同一独立复核流程，不能把旧标签直接改绑到另一个已存在的来源。行序与 Binding 条款顺序不改变关联。完整规则正文比较是有意保守的，正文里的描述或来源元数据变化也需要显式复核。运行时按显式 Binding 调用实现，不按规则文字猜测方法。

样本运行 [`test_samples.py`](corpus/test_samples.py)（[`uaes_samples`](corpus/contracts/src/corpus_contracts/uaes_samples.py)）把每个零件目录 `uaes/samples/<零件>/测试文件` 按产品路径整批提交一次：文件检查、上传识别、预检（含内容级）、已匹配文件全部审核，`比对文件/` 一并提交为比对件。每份缺陷样本单独成批，沿用正常批次并换掉它对应的正常件（缺陷样本是文件夹时换掉同类目的全部正常件）。它只确认整批跑通；结论与联电 HEAD 基准的差异用 `corpus_contracts.candidate_run --benchmark` 与 `benchmark_diff` 分析：

```sh
uv run --no-sync pytest tests/corpus/test_samples.py
```

本机直接跑样本、候选检查程序或回放读取时，先用 [`in-app-image.sh`](corpus/in-app-image.sh) 放进本地 `ppap-app` 镜像里跑。镜像提供与 Worker 相同的 LibreOffice 和转换沙箱，当前代码只读挂载。核对镜像依赖与当前 `uv.lock` 一致。平台模型取根目录 `.env` 的 `PPAP_MODEL_TEXT_*`、`PPAP_MODEL_VISION_*`。推理强度依次取显式环境变量、`.env`、`deploy/tke/current.yaml`，清单默认值可能与当前运行配置不同。

```sh
tests/corpus/in-app-image.sh -m corpus_contracts.candidate_run <候选叶子目录> --part F01R204778_水管内接头 --json
```

客户样本回放和审核基准都在联网容器中运行，使用已配置的文本和视觉模型。回放优先复用同一请求的录制，未命中就调用模型。运行前确认两种模型均已配置。模型不可用时，在结果中记录具体故障。

`replay/<客户>/<组合>.json` 是录制的模型回答，记录模型看到的文字、图片尺寸和回答，可以直接阅读。

这些 CSV 是带 BOM 的 UTF-8，可用 Excel 打开，改动在 PR 中逐行可审。CI 的 `check_oracle_changes` 守护理想、蔚来的全部六个文件，按两家合起来的标注、文件绑定和复核语义判断：只在文件之间搬动的行不算改动，任何答案、绑定或复核语义的变化都须单独提交并写明 `Oracle-Basis:`。缺原件、重复行、公式、未知取值都在执行前报错。

[`test_cases.py`](corpus/test_cases.py) 是唯一的表驱动 runner，每次执行完整组合。`--dataset` 选数据集，`--ftype` 按组合划分（含 PDF 的组合只属于 pdf），`-k` 选组合。[`regressions/`](corpus/regressions) 放针对具体原件或路径的回归，[`psw/`](corpus/psw) 在专用镜像中运行。

### 结果判定

现有固定用例断言仍按已登记的回归标签运行，没有比例容错：`UNABLE`、相反结论、ERR 和缺失都阻断。

程序与固定用例的已知差距不通过私改标签消除，写进“已知差距”，格式为 `<产品结果> <原因>`，例如 `UNABLE .xls 原件尚不能走视觉读取`。产品修好后这一列会让用例失败，提醒删除。

### 真实模型验收

1. 先固定待验入口、客户、原件摘要、文件角色、同批配套件、条款及预期证据，约定运行次数。核对目标环境实际使用的模型来源、端点和模型标识、两种推理强度、OCR 设置与运行镜像。只使用获准的模型和原件。配置不符时记录差别，不能据此签收目标环境。
2. 语料 pytest 最终复验使用 `PPAP_CORPUS_MODEL=live`，取消 `PPAP_CORPUS_OFFLINE`。文本和视觉两套配置各须提供端点、模型名和密钥。镜像脚本转发这两个模式变量。候选工具直接使用平台配置。直接调用审核内核时须绑定实际模型访问权限，并保留默认的模型工具。仅设置环境变量不能证明程序调用了模型。
3. 按产品实际路径执行。上传识别用真实分类，正式审核核对识别和选用的规则、原件位置、条款结论及整改。手选后通过须与自动识别分开报告。依赖本轮结果的报告还需核对最终展示。原生文字和确定性计算能完成的路径保留原行为，快速预检不替代正式审核。
4. 按样本记录实际调用的类型、模型标识与强度、成功或失败、是否命中录制及最终条款证据。可使用 `documents.model_calls.model_call_recorder` 汇总脱敏信息，避免在日志写入客户原文、图片、凭据或签名链接。保留所有运行结果。未触发预期路径、调用失败、取证不足和缺真实样本分别标记。模型返回成功也要独立核对事实，不能用模型自己的答案作验收依据。

代码回归可复用录制、禁用模型或注入受控结果，结论仅限对应逻辑。真实模型复验可以在隔离环境执行，无需创建生产收费轮次。涉及生产系统或新模型服务时仍按已有授权范围执行。

### 模型回答

默认回放：完整请求摘要与录制一致才复用回答，摘要包括图片内容、提示词、Schema、预算、视觉请求选项和独立观察编号；图片尺寸只用于可读展示。视觉选项是配置的推理强度 `PPAP_MODEL_VISION_REASONING_EFFORT`（语义见 [配置与模型来源](../deploy/tke/README.md#配置与模型来源)；语料镜像入口默认读仓库部署清单，同名环境项可覆盖）。复用录制的请求沿用当时的回答。缺少匹配录制时，只有显式配置测试模型才真实调用，用例通过后记录回答。用例失败时不记录，下次重新询问；因此通过用例的录制仅作逻辑回归样本，不作为准确率或稳定性统计。测试通过独立的 ModelAccess scope 授权 Core，真实调用按文本、视觉各自的配置解析；缺视觉配置不会借用文本配置。生产无凭据 scope 不受此测试逻辑影响。

`PPAP_CORPUS_OFFLINE=1` 只检查录制是否齐全，缓存缺失会直接报错。客户样本回放和审核基准不使用此选项。`PPAP_CORPUS_MODEL=live` 必须有完整测试配置，不能与 offline 同时使用。回放验证取证和判定逻辑，不验证新模型或部署的能力；真实视觉验收使用预先固定的样本和运行次数，并保留全部运行结果。

`PPAP_MODEL_VISION_REASONING_EFFORT` 只用于视觉请求。实际强度进入授权身份、OCR 配置摘要和 Replay 请求键；其他强度下录的回答不能用来验证新强度。当前 CI 专用 OpenRouter `deepseek/deepseek-v4.1-flash-1017` 已用合成图像核验 `reasoning.effort=none`，仍使用 4096 输出上限和零自动重试。更换端点或模型须先核对其支持的参数。

CI 把新回答放进任务产物的 `replay/`；产物里每个文件已含仓里原有录制加本次新回答，直接覆盖即可。下载后在联网环境重跑受影响的用例，核对录制命中情况，再提交新增回答：

```sh
gh run download <run-id> --pattern 'corpus-*' --dir /tmp/corpus-replay
for dir in /tmp/corpus-replay/*/replay; do cp -R "$dir"/. assets/corpus/replay/; done
```

改了发给模型的请求（提示词、条文摘录、文字抽取）或增减了用例文件，就用改动后第一次通过的 CI 补录。Corpus 产物里 `replay/` 不为空，说明这次有实时调用，该补录。不补的话每次 CI 都实时调用，模型服务偶发拒绝就会让无关提交变红，重跑后换一批文件失败。

识别失败时先看日志 `recognition step … failed: code=… http=…`：`provider_status http=429` 是限流，`http=5xx` 是服务端故障，`timeout` 才是超时。对策是补录回放或处理服务端问题，不加重试、不调大超时。

录制回答与原件不符时，保留录制资产和失败结果，定位输入或取证缺口；不要手改回答来匹配 Oracle。新的视觉验证使用明确的新运行，不能反复重试直到通过。

[`corpus-eval`](../.github/workflows/corpus-eval.yml) 每晚用 `PPAP_CORPUS_MODEL=live` 真实跑多轮，判定标准相同，并单独统计 UNABLE、错误 PASS 和同一文件答案不一致的条款。每轮结果独立保存，必须完整覆盖固定回归表的条款身份与期望标签；缺失、重复、错绑或执行失败都不能通过，后续轮次不会覆盖先前失败。提示词、裁图或模型变更后可手动触发。

`python -m scripts.corpus_report` 从 oracle 计算覆盖矩阵和缺 PASS 或 NG 样本的条款；加 `--results` 再汇总运行结果。

```sh
uv run --no-sync pytest tests/corpus/test_cases.py tests/corpus/regressions --ftype excel -q
uv run --no-sync pytest tests/corpus/test_cases.py tests/corpus/regressions --ftype pdf -q
uv run --no-sync python -m scripts.corpus_report

export PPAP_BUILD_SHA="$(git rev-parse HEAD)"
docker buildx bake app
docker build \
  --build-arg PPAP_APP_IMAGE="ppap-app:${PPAP_BUILD_SHA}" \
  --build-context psw-tests=tests \
  --build-context psw-assets="assets/li/samples/模拟测试文件V2-01/16-零件提交保证书" \
  -f tests/corpus/Dockerfile.psw \
  -t "ppap-psw-test:${PPAP_BUILD_SHA}" \
  .
docker run --rm \
  "ppap-psw-test:${PPAP_BUILD_SHA}" \
  pytest tests/corpus/psw -q
```

同一文档 PDF 和 Excel 的固定回归标签应一致，由 oracle 契约测试核对；两者各自与回归标签比较，不再单独配对运行。

## Schema

```sh
export COMPOSE_PROJECT_NAME=ppap-schema
docker compose -f deploy/isolated-dev/compose.yaml up -d postgres --wait
docker compose -f deploy/isolated-dev/compose.yaml run --rm init-db
uv run --no-sync pytest tests/schema
docker compose -f deploy/isolated-dev/compose.yaml down -v --remove-orphans
```

Schema tests use container-native `psql`. New real PostgreSQL schema contracts belong under `tests/schema/test_*.py`.

## Product integration and E2E

Production runtime/backup:

```sh
export PPAP_BUILD_SHA="$(git rev-parse HEAD)"
export COMPOSE_PROJECT_NAME=ppap-prod
docker buildx bake
bash scripts/run-compose-tests.sh tests/integration/runtime -f deploy/compose.yaml --env-file deploy/compose.env.example
docker compose -f deploy/compose.yaml --env-file deploy/compose.env.example down -v --remove-orphans
```

Browser E2E (`tests/e2e`) needs `uv sync --locked --group e2e` and `uv run --no-sync python -m playwright install chromium`. The journeys drive the baked API/Worker/Web/Controller images in isolated-dev through public HTTP; CI runs them in Product integration:

```sh
export PPAP_BUILD_SHA="$(git rev-parse HEAD)"
docker buildx bake release
bash scripts/run-compose-tests.sh tests/e2e -f deploy/isolated-dev/compose.yaml -f deploy/isolated-dev/deep-live.yaml
docker compose -f deploy/isolated-dev/compose.yaml -f deploy/isolated-dev/deep-live.yaml down -v --remove-orphans
```

Fact-answer and checker-workspace journeys under `tests/integration/product/` document their own scope and local-only overrides in their module docstrings; they run with the Product integration prerequisites above.

审核诊断的结果合同由 `packages/audit/tests/test_checker_core.py` 验证，发布边界由 agent、documents 和 product 的对应测试验证。这些测试属于现有 Tests 的 Python 模块分片及 CI Gate，无独立工作流。

## 现网验收

CI、语料回归和模拟宿主证明的是前提；用户在现网真的拿到结果，由 Story 的现网验收证明。

- **Story**：写在各产品自己的说明里（例如[飞书项目插件说明](../apps/meego-plugin/README.md)的「验收」），一个用户结果一个 Story：角色和目标、真实路径、Given/When/Then、不算完成的中间状态、证明不了什么、证明计划（前提、操作次数和点数上限、留哪些不泄密的证据）。每次验收的版本、时间、结果和脱敏证据只写入对应 Issue 或 PR。
- **执行**：部署后由执行人在真实入口亲自按 Story 操作，对照 Given/When/Then 判定，不另写验收脚本；能用合同测试和代码证明的部分不在现网操作。会扣点或改动现网的操作，先向负责人说明点数和影响。现网验收用到的样本放在 `tests/live/<产品>/`。
- **结果**：只有「证明了」和「没证明」两种。没证明时另判原因（我们这边、外部环境、说不清），不自动重跑；查原因是另一件事。

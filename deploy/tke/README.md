# TKE current PPAP

qcloud Ingress cannot cookie-split. `edition-proxy` sits behind `ppap.icoastline.com`:

- cookie `ppap_edition=current` → in-cluster `ppap-current-web`
- otherwise → existing `web-base`
- `/ppap/` and `/addon` always current
- `/meego-ui/` serves the Feishu Project UI directly
- `/enter-current` / `/enter-legacy` go to current API (gated there)

Do not change the load balancer ID, TLS secret, or `ppap.api.xixifusi.online`.

TKE qcloud Ingress only accepts NodePort / LoadBalancer Service. `edition-proxy` stays NodePort.

`kustomization.yaml` owns the Kubernetes manifests. CI renders them with the Kustomize version pinned in `render-current.sh` and validates them with kubeconform. Operators deploy with the native commands below.

## 版本入口

ppap-web 仍是未选择版本时的默认界面，不能把 edition proxy 的 `default legacy` 改为 current。新版选择入口 `/enter-current` 在登录和租户校验通过后，默认返回 `/tasks/new`。未放行的企业在登录页看到提示和回到原版的入口。可用 `return_to=<同源完整地址>` 保留任务、报告或历史轮次深链；外部地址及指回版本选择入口的地址回退到 `/tasks/new`。旧 `/audit` 和合法 Draft／Round／报告深链继续兼容。`/enter-legacy` 仍选择旧版并返回 `/`。版本 cookie 不是任务或报告的授权凭据。

## 飞书票据：暂以旧版为来源

切换回调之前，飞书只把 app_ticket 推给旧版 UAC，新版库里的票据会过期（过期后分享、完成通知、用量上报和 JSAPI 签名都拿不到企业令牌）。产品负责人决定：过渡期以旧版收到的票据为来源。

- CronJob `ppap-current-legacy-ticket-sync`（`current.yaml`）每 10 分钟运行 `legacy-ticket-sync.py`，用 API 镜像。
- 只读旧版 Redis（连接取自旧版 ConfigMap `redis`）第 11 库、Java 序列化的键 `feishu-app-ticket`。同库的普通字符串键和第 0 库的 `feishu:app:ticket` 都是失效旧值，不使用。
- 先用该票据向飞书做一次不产生业务效果的 `app_access_token` 交换，飞书确认有效才写入；写入走 `save_app_ticket`，不带事件时间（不伪造事件时间）。失效的旧版票据不会覆盖新版现有票据。
- 业务代码只读新版自己的 `product.app_tickets`，不知道票据来源。日志只记结果（`updated`、`unchanged`、`legacy_invalid` 等），不记票据、令牌或密码。
- 回调切到新版后，新版收到的票据带事件时间，同步任务写不进去（结果 `superseded_by_callback`）；确认后删除这个 CronJob 及其 ConfigMap。

## 飞书回调切换

尚未执行；计划与回滚步骤见 [#368](https://github.com/ppap-agent/ppap/issues/368)。现网回调仍指向旧版。

`edition-proxy.conf` is the only nginx configuration authority. `kustomization.yaml` generates the ConfigMap with `configMapGenerator`; the generated name hash updates the Deployment volume reference and rolls the proxy when the config changes.

## 飞书项目自托管界面

固定入口为 `https://ppap.icoastline.com/meego-ui/`。所有使用该入口的插件共享此版本。按[插件说明](../../apps/meego-plugin/README.md)构建单文件页面，确认目标空间和壳协议，保留上一版构建产物供回退。页面公开可读，只放界面代码和静态资源，不能写入凭据、会话或业务数据。

在仓库根目录按发布 SOP 设置 `KUBECONFIG`。发布或回退时，将 `html` 指向目标版本的文件。脚本生成独立的 `ppap-meego-ui` ConfigMap，压缩后上限 1 MiB。使用服务端应用，避免将整份页面写入注解。

```sh
set -o pipefail
html=apps/meego-plugin/hosted-dist/index.html
python3 deploy/tke/meego-ui.py "$html" | kubectl -n ppap-test apply --server-side --field-manager=ppap-meego-ui -f -
```

仅在首次接入或代理配置变化时更新代理。保持原有 Service 和 Ingress。

```sh
kubectl kustomize deploy/tke \
  | yq 'select((.kind == "ConfigMap" and (.metadata.name | test("^edition-proxy-"))) or (.kind == "Deployment" and .metadata.name == "edition-proxy"))' \
  | kubectl -n ppap-test apply -f -
kubectl -n ppap-test rollout status deployment/edition-proxy --timeout=180s
```

挂载目录由 kubelet 自动更新，有传播延迟。用 `curl -fsS --compressed https://ppap.icoastline.com/meego-ui/ | shasum -a 256` 与 `shasum -a 256 "$html"` 核对。摘要相同后在宿主重新打开对应入口复验。更新或回退页面无需重启代理或其他服务。页面缺失时仅此入口返回 404。

## Apply current stack

Secret `ppap-current` is not in git. Create it when absent, then update its managed keys from the confirmed production configuration on each release; creating it once is insufficient. It also contains passwords, Feishu secret and S3 keys, so never replace the entire Secret to update one capability. Host fields in the ConfigMap already point at in-cluster Services. Models, the endpoint whitelist, billing, Feishu Project credentials and the people lists are not in the deployment: they are back-office items, changed at `/ops` and loaded by API, Worker and Deep every minute (see [配置与模型来源](#配置与模型来源)). Direct calls and the Deep gateway use streaming Responses for the Codex endpoint and identify PPAP with the same User-Agent.

API reads only its API database password; Worker and Deep read only the Worker password. Runtime containers must use explicit `secretKeyRef` entries, not `envFrom` for the whole Secret. Bootstrap and migrator credentials belong to database initialization, not application processes. Adding a new secret setting requires an explicit reference in its owning container.

ONLYOFFICE Community 10.0 has a separate Deployment, ClusterIP Service and Secret
`ppap-current-office`; it does not replace the legacy instance or depend on
remote-dev. Create its JWT Secret once, without putting its value in Git:

```sh
openssl rand -hex 48 | tr -d '\n' | kubectl -n ppap-test create secret generic ppap-current-office --from-file=jwt-secret=/dev/stdin
```

The API and Document Server read the same key through `secretKeyRef`. The browser
uses `https://ppap.icoastline.com/office`; edition-proxy forwards that virtual path
including WebSocket upgrades independently of the edition cookie. Document Server
downloads exact originals from `http://ppap-current-api:8080/office/content` using
short-lived signed tickets. No Mac, port-forward, new DNS name or TLS certificate
is needed. Only preview caches are ephemeral; originals remain in PPAP storage.

## 配置与模型来源

- **线上配置以运营后台为准**（`/ops` 的「配置」，#390）：API 和 Worker（`worker`、`deep` 容器）读的配置，除下面的引导项和发布信息外，都取自库里的当前配置修订（`product.config_revisions`），改动在后台做，不改 `current.yaml` 或 Secret。每次改动存一份完整修订，记下修改人、时间和改了哪几项（密钥只记指纹），可撤回到任一旧修订（撤回同样受准入名单的保护，见下文）；保存时带上打开页面时的修订号，期间已有别的修订就拒绝。以 `PPAP_SERVICE` 启动的进程先加载当前修订再建 Settings，之后每分钟检查一次新修订、原地刷新（不重启，执行中的审核照常跑完），并把已加载的修订号报到 `product.config_loads`，后台按 Pod 和容器列出。修订里没有的配置名在进程里视为未设置，不回退到部署清单里的值。定时任务和一次性任务（`legacy-ticket-sync`、`seed-suites`）启动时同样从当前修订取值（它们不持有配置加密主密钥，取不到密钥项）。还没有任何修订时，部署里的值就是配置：API 启动时把它们按容器里的名称导入为修订 1（修改人记为「导入」）。
- **配置项名单**（代码里的名单是 `product.runtime_config`；合同测试核对 `current.yaml` 注入 API、Worker 容器的每个名称都已归类，镜像自带的、集群注入的服务发现变量、`HOSTNAME`、`KUBERNETES_*` 不算；新增配置名时随实现归入一类）：
  - **引导项**，留在部署清单或部署 Secret，后台只列名称和位置：数据库连接 `PPAP_PG_HOST`、`PPAP_PG_PORT`、`PPAP_PG_DATABASE`、`PPAP_PG_{BOOTSTRAP,MIGRATOR,API,WORKER}_USER`、`PPAP_PG_API_PASSWORD`、`PPAP_PG_WORKER_PASSWORD`；对象存储 `PPAP_S3_ENDPOINT`、`PPAP_S3_REGION`、`PPAP_S3_BUCKET`、`PPAP_S3_ACCESS_KEY`、`PPAP_S3_SECRET_KEY`；配置加密主密钥 `PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY`；飞书应用与登录 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_VERIFICATION_TOKEN`；签名与共享密钥 `PPAP_FEISHU_USAGE_SEARCH_SIGNING_KEY`、`PPAP_ONLYOFFICE_SECRET`；兜底运营人员 `PPAP_PLATFORM_OPERATORS`。
  - **发布与运行环境信息**，由部署清单记录，不进后台：`PPAP_BUILD_SHA`、`PPAP_DEEP_EXECUTOR_REVISION`、`PPAP_PROFILE`、`PPAP_SERVICE`、`PPAP_WEB_URL`、`PPAP_PUBLIC_API_URL`、`PPAP_ONLYOFFICE_URL`、`PPAP_ONLYOFFICE_API_URL`、`PPAP_DEEP_CONTROLLER_SOCKET`、`PPAP_DEEP_RUNTIME`、`PPAP_DEEP_SANDBOX_PROFILE`、`LOG_FORMAT`、`LOG_LEVEL`，以及进程启动时就定型、改了要重启的 `PPAP_DEEP_REVIEW_SECONDS`、`PPAP_DEEP_REVIEW_CONCURRENCY`（Deep 运行时的时限和并发槽）和 `PPAP_MCP_ENABLED`（是否装上 MCP 服务）。
  - **后台配置项**，只在后台查看和修改，不在部署清单里：暂停受理 `PPAP_INTAKE_PAUSED`；文本、识图、深度模式模型的端点、模型、密钥和推理强度 `PPAP_MODEL_{TEXT,VISION,CODING}_{BASE_URL,MODEL,API_KEY,REASONING_EFFORT}`（深度模式的端点、模型和密钥未设置时用文本模型，见 [Deep 部署](../deep/README.md)）；模型端点白名单 `PPAP_TENANT_MODEL_ALLOWED_BASE_URLS`；计费与额度 `FEISHU_AI_ITEM_ID`、`PPAP_USAGE_CHARGE_ENABLED`、`FEISHU_FREE_TRIAL_QUOTA_POINTS`、`FEISHU_TRIAL_QUOTA_OVERRIDES`、`PPAP_LEGACY_USAGE_SEARCH_URL`；企业准入名单 `PPAP_CURRENT_TENANT_ALLOWLIST`（飞书 tenant_key；生产环境没有名单时谁都进不来；改值和撤回都不能让名单变空或缺失，也不能关闭运营人员所在的企业）；飞书 `PPAP_FEISHU_NOTIFICATIONS_ENABLED`、`PPAP_MEEGO_PLUGIN_ID`、`PPAP_MEEGO_PLUGIN_SECRET`、`PPAP_MEEGO_PLUGINS`（插件 ID 到密钥）、`PPAP_MEEGO_EVENT_TOKENS`（插件 ID 到验签 token）；人员 `PPAP_CLAUSE_REVIEWERS`（条文审阅人）、`PPAP_OPS_OPERATORS`（后台添加的运营人员），都是用飞书登录过 PPAP 的人。飞书项目空间不是配置项，登记在库里的 `product.meego_spaces`，在企业页登记和停用（见[插件说明](../../apps/meego-plugin/README.md#3-登记空间)）。**密钥项**（`PPAP_MODEL_{TEXT,VISION,CODING}_API_KEY`、`PPAP_MEEGO_PLUGIN_SECRET`、`PPAP_MEEGO_PLUGINS` 里的各插件密钥、`PPAP_MEEGO_EVENT_TOKENS` 里的各验签 token）以及条文审阅人，用配置加密主密钥加密存储；密钥项后台只能写、不能读，只显示「已设置」或「未设置」和指纹（值按 UTF-8 编码后 SHA-256 的前 12 位十六进制；按插件分的密钥和 token 逐个算、逐个显示），接口和日志里都没有明文。插件 ID 不是密钥，后台显示原值，存储上仍和插件凭据一起加密。飞书项目插件的各项（含插件 ID）和条文审阅人只有 API 读：它们存在 Worker 数据库角色读不到的单独一列，也不下发到 Worker 容器；模型密钥 Worker 要用，存在 Worker 能读的一列。
- **改动的限制**：端点地址须是合法的 HTTPS 地址并列在模型端点白名单 `PPAP_TENANT_MODEL_ALLOWED_BASE_URLS` 里（与企业自带模型同一套检查）；保存不调用模型，配置能不能用在配置页「模型」点「检查」单独查。改模型、端点或推理强度（`PPAP_MODEL_{TEXT,VISION,CODING}_{BASE_URL,MODEL,REASONING_EFFORT}`），或从模型端点白名单里删掉地址（用它的企业自带模型随之不可用），会改变已受理轮次冻结的执行环境，后台按[发布门禁](#执行环境切换的发布门禁)把关：先暂停受理，等已受理还没处理完的审核和模型任务归零、各实例都加载了当前修订才能保存；各实例都加载了切换后的修订才能恢复受理。暂停期间新的审核、文件检查和识别在受理时就被拒绝（`intake_paused`），已受理的照常处理完；飞书项目的提交保留待受理，每分钟再试一次，恢复受理后接着处理。受理和切换用同一把数据库咨询锁：保存切换的那一笔事务等在途的受理提交后，再核对一次未处理完的工作。
- **运营人员**：能进运营后台的人 = 部署 Secret 里的兜底运营人员 + 后台添加的运营人员。后台只能添加用飞书登录过 PPAP 的人，删不掉兜底运营人员，也不允许删到一位不剩。增删、改配置和撤回只接受本人网页登录会话、登录不超过 30 分钟（超过先重新登录），改密钥另需二次确认。
- **本地与测试**：isolated-dev Compose 从仓库根的可选 `.env` 和 Compose 环境取配置，同样在 API 首次启动时导入为修订 1，之后在本地 `/ops` 修改；没有配置加密主密钥时用固定的开发密钥。测试和命令行工具（没有 `PPAP_SERVICE`）直接读进程环境，按显式 `Settings(...)` 参数、进程环境、默认值依次取值。新增配置项前先确认它是独立运行决策；可选能力缺配置只影响该能力：Deep 由 `PPAP_DEEP_CONTROLLER_SOCKET` 表示是否配置，未配置时审核执行明确失败。放行企业用 `PPAP_CURRENT_TENANT_ALLOWLIST`（飞书 tenant_key；本地开发空即不限，生产环境空即谁都进不来）。
- **模型来源**：客户不选模型。平台模型分文本 `PPAP_MODEL_TEXT_*`、视觉 `PPAP_MODEL_VISION_*`（缺少时不借用文本配置）、Deep 编码 `PPAP_MODEL_CODING_*`（回退规则见 [Deep runtime](../deep/README.md)）；企业 Key 存在时三种用途全部改用它。推理强度 `PPAP_MODEL_{TEXT,VISION,CODING}_REASONING_EFFORT`（按用途解析，线上值以后台当前修订为准）。普通模型请求统一经 `documents.ai.run_json`：最多一次输出校正，不做传输重试，失败只返回代码；Schema 合法不等于业务正确。Deep 的现行执行边界见 [Deep runtime](../deep/README.md)。
- **模型凭据**：平台 Key 在后台配置里加密存储（见上）；企业自带模型（BYOK：端点、三种用途的模型和推理强度、Key）由运营人员在 `/ops` 企业页「设置」设置，用 `PPAP_MODEL_CREDENTIAL_ENCRYPTION_KEY` 加密并绑定租户、地址、模型与修订，地址须在 `PPAP_TENANT_MODEL_ALLOWED_BASE_URLS` 精确批准（不跟随重定向、不用代理、不接受本机与特殊地址）。企业 Key 不可用时报告不可用，不回退平台模型；受理时冻结非秘密模型身份（含深度模式的推理强度，企业没设时按 medium），不一致即 `model_configuration_changed`，所以这家企业还有已受理、没处理完的工作时不能修改或删除它的模型。Deep guest 只拿本地网关的短期 Grant，接触不到真实 Key。
- **本地连现网**：本地 Web 或候选 API 可以连现网数据做联调，但写入是真实业务操作；不运行初始化、迁移、测试重置或额外 Worker，会收费、通知或受理的动作按联调范围控制。

## 回收飞书项目送审副本

只处理已结束且未受理的单笔提交。使用集群内具备迁移角色和对象存储权限的维护任务，先预演并核对企业、请求号和数量。

```sh
python -m product.meego_cleanup --tenant "$TENANT_ID" --request "$REQUEST_ID"
```

加 `--apply` 清除该请求独占的草稿、处理任务和 PPAP 导入副本。保留原回执，不改飞书附件、审核或用量。当天的草稿须等到次日 UTC 再处理，以免重用任务编号。有在途任务、共享引用或存储桶启用过版本控制时停止。

对象删除中断时，先用相同参数重新预演。确认范围后再执行，已删除的对象会跳过。完成后再次预演，草稿、文件和任务都应为零。

## 发布 SOP

[部署标准](../../docs/rules.md#部署标准)：从 GitHub `main` 的同一提交完整发布各客户最新条文及其正式检查程序。上线验收须按客户核对新受理实际读取的规则版本、条文摘要、程序摘要和绑定，与该提交逐项相符；仅运行 Job 成功或镜像启动不算发布完成。

- **推送前**：在本机跑受影响范围的 CI 等效测试，通过再推：`python3 -m scripts.ci_shards integration`（需要 Docker），`distributions --shard <n>`，以及相关单元测试。本地 API 测试用的开发数据库要先起来。
- **构建**：`deploy/tke/build-current.py <完整 SHA>` 在云效流水线构建，本机只是发起和等待（细节见下文「构建镜像」）。并发由云效自己排队；中断后用 `--run-id` 续读原运行，不盲目重发。构建期间不改 `deploy/tke/current.yaml`。改 `pyproject.toml` 或 `uv.lock` 会让依赖基础层失效、要求先重建基础层，非依赖改动不要碰这两个文件。
- **部署**（ppap-test，整套一起）：执行环境摘要改变时，先满足[发布门禁](#执行环境切换的发布门禁)，用命令暂停受理，部署完再用命令恢复。有新迁移时先更新 ConfigMap `ppap-current-migrations` 并重跑 Job `ppap-current-init-db`，读回 `product.schema_migrations`；再按下文「更新镜像或应用清单」先写入并核对本次规则与检查程序，再切换 Deployment；提交 `current.yaml` 的镜像版本。部署只带引导项和发布信息：引导项里的个人标识和密钥只放根目录 `.env`，按 key 同步到 Secret `ppap-current`，容器只按 key 引用，不进 git；其余配置在 `/ops` 修改，不随部署变化。
- **线上验证**：用真实客户端走真实路径，读回页面上看得到的结果；授权页和签字类提议的网页在内置浏览器里点。会改动真实客户数据、且无法撤回的步骤（如关闭真实问卷、往里加卡片），改在单独的测试版本上验证，并告诉产品负责人留下了哪些测试数据。扣点数的操作先说明点数；能用预检、报价、结果读取验证的，不发起新审核。

### 执行环境切换的发布门禁

Worker 会核对轮次冻结的执行环境摘要；应用提交、检查运行库或执行配置变了，即使条文未变，旧轮次也不会自动改用新环境。不能以新发布件可用为由直接切换。变更前按以下步骤执行：

1. 暂停受影响的受理；检查已受理、排队、执行中和可重试的轮次。用原环境完成它们，或验证它们仍会路由到能运行其冻结程序的环境。不能只看正在执行的任务数。
2. 发布件读回要与目标 `main` 的检查程序和规则一致。旧企业绑定不是新任务的受理依据；只检查已受理轮次需要的历史执行环境。
3. 历史执行环境或新发布件读回不一致，就不恢复受理。不要改写历史冻结记录。

只改后台配置里的模型、端点或推理强度时，后台替你执行第 1 步：先在「配置」里暂停受理，未处理完的审核和文件检查归零（运营后台「进行中」逐项列出）、各实例加载了当前修订后才能保存改动，各实例加载了新修订后才能恢复受理。

发布时第 1 步用 API 容器里的命令执行，不经运营后台和浏览器。它和后台的「暂停受理」「恢复受理」写的是同一项配置、过同一道门禁，修订的修改人记为「部署」；每次输出一行 JSON（修订号、是否暂停、未处理完的项数、报告中的实例数、还没加载当前修订的实例数），条件满足时退出码为 0：

```sh
# 暂停受理，至多等 60 分钟，直到已受理的工作归零、各实例都加载了暂停的修订
kubectl -n ppap-test exec deploy/ppap-current-api -c api -- python -m product.intake pause --wait 60
# 部署完成后恢复受理：各实例都加载了当前修订才写，至多等 10 分钟
kubectl -n ppap-test exec deploy/ppap-current-api -c api -- python -m product.intake resume --wait 10
# 只读当前状态
kubectl -n ppap-test exec deploy/ppap-current-api -c api -- python -m product.intake status
```

`pause` 等满仍没归零时退出码为 1，受理保持暂停：看运营后台「进行中」或 `status`，决定继续等还是恢复，不要强行部署。`resume` 只解除发布自己设的暂停：受理是在后台暂停的（`paused_by_someone_else`，输出里有暂停的人），发布不动它，由暂停的人恢复；`resume` 被拒（`instances_not_current`）时不写；期间有人写了别的修订（`config_revision_conflict`）时先读 `status` 再决定。

运行中的版本还没有这个命令时（例如回滚到更早的版本后再上线），先执行迁移，再在运行中的 API 容器里用 `product.runtime_config.write` 写一份只把 `PPAP_INTAKE_PAUSED` 改为 `true` 的修订，修改人 `("部署", None, None)`；部署后用新版本的 `resume` 恢复。

### 部署命令

本节是现有栈的部署入口。部署直接使用 `kubectl`；不运行 Python 部署编排、不自动预加载镜像、不创建临时测试环境。默认先执行本次需要的更新，遇到实际错误再诊断。构建与部署分开，配置变更不触发构建。

以下命令在仓库根目录执行，需要 `kubectl`、Python 3 和 Mike Farah `yq` v4。设置集群连接：

```sh
export KUBECONFIG="$HOME/Projects/work/hax/runtime/tke-cls-6e71r2cz/headscale-ipv6.kubeconfig"
```

主入口不通时，按 hax `runtime/tke-cls-6e71r2cz/OPS-KUBECTL.md` 的备用入口连接。不要把备用入口写成默认。

### 更新镜像或应用清单

每次发布同时同步最新的 ConfigMap、Secret 和容器配置引用，然后执行滚动更新。更新配置属于发布步骤，不能只更新镜像而遗漏新版本必需的凭据或端点。流程保持直接：**整理本次配置 → 按授权同步配置 → 应用清单／滚动更新**；失败后再诊断，不增加预演环境或完整预检。

配置来源使用用户本次指定或此前已确认的生产配置。现网由用户更新的模型、端点和 Secret 引用是有效变更，仓库旧默认值不能覆盖它们；先将这些最新值反映到本次部署清单。不要把开发 `.env` 全量当作生产配置，也不要用示例文件中的空值清除生产值。缺失项与明确删除是不同操作，删除或重命名必须有明确授权。

交互环境中，尚未获确认的配置变更可以在更新前展示并确认：公开参数列出旧值和新值；密钥只列 Secret 名、key 和是否变更，不展示值或散列。已获明确授权的配置不重复确认。非交互部署只自动同步已确认配置源中明确管理的 key，不猜测新凭据、不擅自切换模型。

当前配置归属：

| 配置项 | 存放位置 | 容器引用 |
|---|---|---|
| 后台配置项：模型（端点、模型、密钥、推理强度）、模型端点白名单、计费与额度、企业准入名单、飞书和飞书项目、条文审阅人、后台添加的运营人员；名单见[配置与模型来源](#配置与模型来源) | 配置库 `product.config_revisions`（密钥和条文审阅人用配置加密主密钥加密；飞书项目插件各项（含 ID，和插件凭据一起加密）和条文审阅人在只给 API 的一列，Worker 读不到；模型密钥在 Worker 能读的一列） | 在 `/ops` 修改；API、Worker、Deep 每分钟加载当前修订，部署清单不注入 |
| `PPAP_DEEP_REVIEW_SECONDS`、`PPAP_DEEP_REVIEW_CONCURRENCY` | ConfigMap `ppap-current` | API、Worker、Deep（深度复核单份时限，秒；一轮同时复核的文件数，1–8；改后重启即可）|
| 企业自带模型（企业 BYOK） | 表 `product.tenant_model_credentials`（Key 为密文），修改记录在 `product.tenant_model_changes`（只记指纹） | 在 `/ops` 企业页「设置」设置；无客户接口 |
| 飞书项目空间登记 | 表 `product.meego_spaces`，登记和停用的记录在同一处 | 在 `/ops` 企业页「入口」登记、停用；插件只放行这里生效的空间 |
| `PPAP_FEISHU_USAGE_SEARCH_SIGNING_KEY` | Secret `ppap-current`（值记在仓库根目录不入 Git 的 `.env`；与旧版 UAC 签名用的是同一把） | API（飞书用量对账查询的响应签名）|

已有 Secret 使用按 key 合并更新，保留其余数据。例如，`PPAP_SECRET_ENV_FILE` 指向权限为 `0600`、不入 Git 的生产文件，且**只包含本次已确认要更新到 `ppap-current` 的 key**。下面的管道自动更新这些 key，不将密钥放入命令参数或输出：

```sh
set -euo pipefail
set +x
kubectl -n ppap-test create secret generic ppap-current \
  --from-env-file="$PPAP_SECRET_ENV_FILE" --dry-run=client -o json \
  | python3 -c 'import json, sys; json.dump({"data": json.load(sys.stdin)["data"]}, sys.stdout)' \
  | kubectl -n ppap-test patch secret ppap-current --type=merge --patch-file=/dev/stdin
```

Secret 只放引导项；模型密钥、飞书项目插件凭据等后台配置项的密钥在 `/ops` 设置，不写进 Secret。值记在仓库根目录 `.env`（`0600`、不入 Git）里的 key，按名称只取本次要同步的那几个，不把整份开发 `.env` 当作生产配置。例如同步飞书用量对账的签名密钥：

```sh
set -euo pipefail
set +x
grep -E '^PPAP_FEISHU_USAGE_SEARCH_SIGNING_KEY=' .env \
  | kubectl -n ppap-test create secret generic ppap-current --from-env-file=/dev/stdin --dry-run=client -o json \
  | python3 -c 'import json, sys; json.dump({"data": json.load(sys.stdin)["data"]}, sys.stdout)' \
  | kubectl -n ppap-test patch secret ppap-current --type=merge --patch-file=/dev/stdin
kubectl -n ppap-test rollout restart deploy/ppap-current-api
```

Secret 不存在时，先用同一个已确认文件创建；其他 Secret 按表中归属分别更新。新配置 key 还必须出现在所属容器的明确 `secretKeyRef`／`configMapKeyRef` 中；只写入 Secret 而没有容器引用，同样属于未完成配置。

将本次镜像 digest、`PPAP_BUILD_SHA` 和非敏感配置写入 `current.yaml`。先应用 ConfigMap，再用同一应用镜像写入并读回发布件。Job 不可修改，每次部署先删再建：

```sh
kubectl kustomize deploy/tke | yq 'select(.kind == "ConfigMap" and .metadata.name == "ppap-current")' | kubectl -n ppap-test apply -f -
kubectl -n ppap-test delete job ppap-current-seed-suites --ignore-not-found
kubectl kustomize deploy/tke | yq 'select(.kind == "Job" and .metadata.name == "ppap-current-seed-suites")' | kubectl -n ppap-test apply -f -
kubectl -n ppap-test wait --for=condition=complete job/ppap-current-seed-suites --timeout=300s
kubectl -n ppap-test logs job/ppap-current-seed-suites | jq '.effective'
```

Job 使用 `product.seed_standard_suites --apply --verify-release`。核对完整的 `effective` 结果与目标提交：每个叶子的规则来源、规则摘要、程序摘要和条款绑定都应一致。切换后的各版 API 只按自己的镜像读取，缺本镜像的发布件时不会退回旧指针。

验收通过后再应用应用 Deployment：
```sh
kubectl kustomize deploy/tke \
  | yq 'select((.kind == "ConfigMap" and .metadata.name == "ppap-current") or (.kind == "Deployment" and (.metadata.name == "ppap-current-api" or .metadata.name == "ppap-current-worker" or .metadata.name == "ppap-current-web")))' \
  | kubectl -n ppap-test apply -f -
```

镜像变化会自动触发对应 Deployment 的滚动更新。命令成功表示更新已提交，不表示所有 Pod 已就绪。提交更新的目标时间为 20 秒内；下载镜像、调度和应用启动可能更久。

对受影响的 Deployment 各读取一次滚动结果；未受影响组件不检查。这一步仅能确认镜像滚动和 Pod 就绪，不能据此报告发布完成：

```sh
kubectl -n ppap-test rollout status deployment/ppap-current-worker --timeout=180s
kubectl -n ppap-test rollout status deployment/ppap-current-api --timeout=180s
kubectl -n ppap-test rollout status deployment/ppap-current-web --timeout=180s
```

API／Web readiness 和 Deep 本地通信探针由 Kubernetes 持续执行，不在发布命令中重复实现。Worker 当前没有独立 readinessProbe；Pod Ready 不等于已验证队列消费。仅在本次修改涉及消费链路或出现异常时检查 Worker 心跳。普通发布不调用真实模型或通知接口。

滚动完成后，在每个正在受理的 API Pod 运行 `python -m product.seed_standard_suites --verify-release`，对照本次构建提交及种子任务的读回结果。未核对规则、程序和逐条绑定时报告「镜像已就绪，审核内容未验证」。不为取回执发起收费审核。

此 apply 命令只更新应用的 ConfigMap 与 Deployment；Secret 已按前述步骤单独同步。不运行初始化 Job、数据库迁移，也不修改旧版入口、Office 或存储卷。变更 Worker 协议或数据库结构时，按该变更的兼容要求安排更新顺序。

### 仅修改配置或重启

后台配置项在 `/ops` 修改，不走这里。引导项和发布信息改 `current.yaml`（或按 key 同步 Secret）后执行上面的 apply 命令。ConfigMap 和 Secret 的环境变量需要重建 Pod 才能生效；仅配置内容变化、尚未触发滚动时，直接重启受影响的进程：

```sh
kubectl -n ppap-test rollout restart deployment/ppap-current-worker deployment/ppap-current-api
```

只有 Web 配置变化时才重启 Web：

```sh
kubectl -n ppap-test rollout restart deployment/ppap-current-web
```

不重建镜像，不等待完整验收。修改 Secret 时使用明确的 key 或新版本 Secret，通过 `secretKeyRef` 引用；密钥不写入 Markdown、Git 或命令输出。更新凭据引用后同样会触发滚动更新。

清单变更已经触发滚动时，不再重复 `rollout restart`；配置内容未变化时不为同步配置额外重启。配置注入完成表示服务具备调用条件，真实服务可达性和识别效果是另一项验收，不在默认发布中调用模型。

### 出错后诊断

更新命令报错、应用不可用或用户报告异常时，按受影响组件读取状态和日志：

```sh
kubectl -n ppap-test get pods
kubectl -n ppap-test rollout status deployment/ppap-current-worker --timeout=60s
kubectl -n ppap-test logs deployment/ppap-current-worker -c worker --since=10m --tail=100
kubectl -n ppap-test logs deployment/ppap-current-api -c api --since=10m --tail=100
```

日志仅用于本地诊断，对外引用前去除密钥和原文。命令响应丢失时，先读取对应资源确认结果，再决定是否补做。不要自动重试审核受理、收费、通知等业务写操作。

需要回退时，将已知兼容的镜像和配置恢复到 `current.yaml`，再执行同一 apply 命令；仅配置回退后也要重启受影响进程。不要删除 PVC 或重建初始化 Job 来强行恢复。

### 构建镜像

构建工具只负责构建和写入三个镜像 pin，不操作部署。源文件与测试由正常 CI 负责，不在每次部署前同步重跑。

默认使用云效 Flow 5339663，在香港 Runner 构建并发布到私有 TCR。只在操作进程中注入 `ALIYUN_DEV_OPS_TOKEN`，凭据来源见 hax 环境配置。

```sh
python3 deploy/tke/build-current.py <full-source-sha>
# 已有构建继续读取同一次运行，不重复发起：
python3 deploy/tke/build-current.py <full-source-sha> --run-id <run-id>
```

构建使用固定 Codeup 分支 `codex/ppap-current-release`；完整 SHA 通过单次运行参数传入，作业检出该 commit 后再构建。分支后续移动不改变本次源码，流水线允许并发，不按提交创建分支。`yunxiao.yaml` 变更时同步云效定义一次；普通构建只启动和读取自己的运行，不修改共享流水线。构建复用 `docker-bake.hcl` 的三目标图和缓存，核对构建回执与镜像源码身份、digest 后写入 `current.yaml`；若清单在构建期间被改动则保留新内容，不覆盖其他操作的选择。提交这些 pin 后，使用上面的原生部署命令。

依赖层单独构建（基础镜像，三级）：依赖层分三级，各自只在自己的输入（或下一级）变化时构建一次，推送为 `current-system`、`current-deps`、`current-deep-base`，标签是该级的输入摘要（`deploy/tke/bases.py`）；`deploy/tke/base-images.json` 记录每级的输入摘要与镜像 digest。

| 级 | 内容 | 大小 | 输入 |
|---|---|---|---|
| `system` | Debian 系统包（LibreOffice、中文字体）与 uv | 约 300MB | Dockerfile 的 `system` 阶段 |
| `deps` | Python 依赖与转换沙箱，建在 `system` 上 | 约 180MB | `converter-builder`、`deps` 阶段，`pyproject.toml`、`uv.lock`、沙箱 C 源码 |
| `deep-base` | Node 与 Pi，建在 `deps` 上 | 约 70MB | `pi`、`deep-base` 阶段与 `deploy/deep/` 的 Node、Pi 文件 |

每级摘要包含下一级的摘要，所以某级变了，它和上面的级重建，下面的级直接引用、不再上传。阶段里的注释和源码阶段不算输入。正式构建把 API/Worker 建在 `deps`、Deep 建在 `deep-base` 上，只构建、推送源码层（香港构建集群上传到 TCR 约 0.2MB/s）。

- 输入变化后，先运行 `python3 deploy/tke/build-current.py <full-source-sha> --bases`（只重建过期的级），提交更新后的 `base-images.json`，再对包含它的 commit 正式构建。
- 任一级记录与源码输入不一致时，`build-current.py` 和流水线都拒绝正式构建。
- 本地与 GitHub CI 仍按 Dockerfile 内的阶段原地构建（`PPAP_SYSTEM_BASE`、`PPAP_DEPS_BASE`、`PPAP_APP_BASE` 的默认值），不需要镜像仓库。

构建保持三组件统一源码 SHA，一次 Bake 共享步骤并按依赖调度；不增加按文件选择组件的发布分支。API、Worker、Deep 出自同一个 `deploy/app/Dockerfile`：基础镜像（按 digest 固定）→ uv → 系统包（`system`）→ 第三方依赖（`deps`，只随 `uv.lock` 变）→ Deep 的 Node/Pi（`deep-base`，只随 `deploy/deep` 的锁文件和 runner 变）→ 源码。转换沙箱在 `deps` 级编译放入（流水线的 inline 缓存不保存中间阶段，放在源码阶段会让每次发布都重装 gcc），只随它的 C 源码变。只改源码的发布只重推源码层。依赖校验和打包后的 import 检查继续保留。

云效公共 Runner 使用原生 Docker 驱动和 inline 缓存，导出到现有各组件的 `:build-cache` 镜像；缓存 tag 不能作为部署 pin。该节点实际拒绝 `docker-container` BuildKit 启动（`flow not support`），因此不启用依赖该驱动的 registry `mode=max` 中间阶段缓存，也不为缓存新增构建服务。中间阶段（转换沙箱编译、Pi 的 npm 安装、Web 的 pnpm 安装）每次重新执行，但它们的产物都放在依赖层之上，不会引起大层重推。镜像站或仓库连接中断时，构建在流水线内最多重试两次，已完成的步骤走缓存。临时 Runner 的本地 uv cache mount 不保证跨运行持久化；实际缓存收益由构建步骤耗时确认。

默认入口先验证该 SHA 的三个镜像；全部存在且身份正确则直接复用，不读取历史成功运行。仅有镜像明确缺失时直接发起构建，不查询其他运行：云效自己排队并发。历史运行通过 `--run-id` 显式恢复，不逐条读取成功历史。

每次保留 digest／config 字节、平台及源码身份验证；仓库匿名访问检查移至 TCR 创建或访问权限变更时，由权限维护者确认仓库及镜像不能匿名拉取。日常构建只执行正常认证拉取，不重复申请匿名 token、探测公开权限。网络、认证或身份验证失败不当作“镜像不存在”，不能据此重新触发构建。

工具先复用已存在且身份匹配的镜像，仅在确认镜像缺失时构建。未知写入结果先读回，不重复发起。云效拉取 Docker Hub 基础镜像时使用 `yunxiao.yaml` 中的镜像代理；这是构建传输设置，不是部署前检查。

## Deep 配置

Deep 的端点、模型和密钥未设置时沿用文本模型。要换 Deep 专用模型时，在 `/ops` 配置页的「深度模式模型」一组设置（属于执行环境，按[改动的限制](#配置与模型来源)先暂停受理）；回退与配置不完整的规则见 [deploy/deep](../deep/README.md)。

Worker 与 Deep Controller 共享 `/run/ppap-deep` 的 UDS。配置变更后直接重启其 Deployment；UDS 可用只表示进程连通，不证明真实 Deep 审核成功。当前 `container-only` / sandbox `off` 的能力边界仍见 `deploy/deep/README.md`。

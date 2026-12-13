# Product API

PPAP 唯一公开 HTTP API（含同进程的 `/mcp`）。isolated-dev 的构建与启动见 [deploy/isolated-dev](../../deploy/isolated-dev/README.md)。

- 路由与 JSON 形状：FastAPI OpenAPI（`app.openapi()`，Web 生成物 `apps/web/src/generated/openapi.ts`），不在此列举。
- 职责：身份/会话、租户与对象授权、文件版本、任务受理与幂等、上传准备草稿、结果与历史读取、人工复核、用量与飞书适配；共享产品编排归 `product`，持久化归 `product.store`。
- 不负责：OCR、LibreOffice 转换、长模型/审核执行和 Worker 租约，这些在 Worker。
- 生产 JSON 日志带 `request_id` / `tenant_id` / `round_id`，响应带 `X-Request-ID`；不记录 token 或客户内容。
- 已启用的飞书项目接口在 `http_request` 中记录 `meego_api_calls`。这是本次前台请求向配置的飞书项目 OpenAPI 发起的 HTTP 请求次数，含取凭证和未获成功回执的尝试。按同一 `request_id` 对应入口、HTTP 结果与耗时 `ms`。独立后台作业另计，套餐额度以飞书账单为准。
- MCP 服务合同见下文「MCP」；测试见 [tests/README](../../tests/README.md)。

## 授权与签字

- **授权**：访问必须通过租户与对象授权。API、Worker 和迁移各用自己的数据库角色，只拿所需权限（见 [数据库迁移](../../migrations/README.md)）。同一企业成员都能查看该企业的任务、轮次、原件和历史；只有创建人能修改它以及挂在上面的一切（确认与开始审核、人工复核、事实确认、显示更正、报告重生成、文件新版本）。创建人取自各表的 `created_by`，不另存授权表；他人可基于同一结果发起自己的重审。登录、UUID、幂等键和文档内容都不代表授权。飞书项目工作项入口的授权见下方[飞书项目](#飞书项目)。规则澄清的确认与作答按各自角色，见 [规则 SOP](../../docs/rules.md#部署标准)。未提交的上传准备只列给创建人；暂存上传完成前不能被受理。「补充模板」记在 `template_submissions`，同一 `request_id` 重放返回同一记录。
- **运营后台**（`/ops`，#390）：每个 `/ops` 接口只给平台运营人员（部署 Secret 里的兜底运营人员加后台添加的运营人员）本人的网页登录；`GET /ops/usage` 和 `GET /ops/usage/{tenant_key}` 是企业隔离唯一的例外，只读；MCP 委托、卡片按钮、云文档插件和飞书项目插件的会话（带 Bearer 或进程内会话）一律 `403 web_session_required`，其他登录者 `403 platform_operator_required`。每家企业的数用 `/audit-usage` 同一份账本读取和结算推导，范围是全部历史；口径见[审核细则](../../docs/audit.md)「用量与计费」。
- **线上配置**（`/ops/config`、`/ops/config/revisions`、`/ops/operators`、`/ops/operators/candidates`）：读出当前修订、各容器已加载的修订、修改记录和运营人员；密钥项只给是否已设置和指纹，引导项只给名称和所在位置。运营人员候选只列用飞书登录过 PPAP 的人的姓名和企业名称，这是平台配置，不是企业数据的例外。`PUT /ops/config`（改值、写密钥、增删运营人员、暂停或恢复受理）和 `POST /ops/config/revert` 是签字动作（`Depends(signing)`）：只接受本人网页会话，登录超过 30 分钟 `401 reauthentication_required`；改动的密钥须在 `confirm_secrets` 里逐项确认，否则 `409 secret_confirmation_required`；`base_revision` 不是当前修订 `409 config_revision_conflict`；值不合法 `422 config_invalid`（只列配置名）；模型调用检查失败 `422 model_check_failed`；切换门禁未满足 `409 execution_switch_not_ready`、恢复受理时还有实例没加载当前修订 `409 instances_not_current`。名单、热加载和门禁见[部署说明](../../deploy/tke/README.md#配置与模型来源)。暂停受理时，发起审核、文件检查和识别在受理时返回 `409 intake_paused`。
- **签字**：开始审核与重审、发布或写回飞书报告、报告分享、重新生成报告、签发与撤回签发、飞书项目空间的批准与撤回是签字时刻。这些接口带 `Depends(signing)` 标记（`api.signing`，合同测试从标记枚举）：代理令牌调用返回 `signing_requires_person`，只能由本人在网页（开始审核还可在飞书卡片按钮）完成；MCP 只记下提议并给出网页链接，流程见 [MCP](#mcp)「签字类提议」。谁、何时、经由什么做了什么只记在 `product.actions`。人工复核与事实确认不是签字，凭授权直接写；交付飞书报告文档后重试设置只读或附 PDF 只完成已签的那次交付，也不是签字。签发由发起这一轮的人做，有技术错误的轮次不能签发（复审后签发新一轮），待审核项签发后仍是待审核；签发后人工复核与事实确认只读，撤回签发（写明原因）后才能更正。
- **MCP 委托**绑定身份、客户端和固定资源地址；Scope 只缩小当前用户权限，每次调用和任务推进的每一步都重新检查授权。浏览器 Cookie 不能直接调 MCP。授权码用 S256 PKCE 且只能兑换一次；刷新令牌轮换，重用旧刷新令牌会撤销整个委托。飞书凭据续期先持久 claim，并发返回 `provider_refresh_in_progress`；中断后不释放刷新权，要求重新登录。
- `product.provider_authorizations` 是飞书凭据的唯一续期入口；浏览器会话与 MCP 委托各自有有效期和撤销，引用同一条凭据记录，不按用户找「最新令牌」替换。Worker 不可读。
- **通知**（审核任务、报告 ZIP、符合条件的规则答复提醒）复用 `engine.jobs`，意图与业务事务一起提交，只由 API 进程领取和发送；Worker 不领取通知，也不持有飞书凭据。发送前以当前 claim 持久化发送边界；越过边界后超时不能证明未送达，未知保留，不自动重发。有效消息 ID 才算发送成功，不代表已读。发规则卡片只写问卷，不直接发飞书通知。卡片格式和「确认规则并开始审核」按钮见 [飞书外部事实](#飞书外部事实)；并发模型见 [NotificationDispatch](../../docs/models/NotificationDispatch.tla)（只证明安全性，不证明送达）。

## 飞书项目

### 权限和受理

- 仅已登记的空间可用。会话身份的 `provider` 为 `meego`，从 `POST /integrations/meego/session` 获取的会话仅用于插件接口。飞书项目按本人权限验证工作项的每次访问。供应商只能从有权访问的工作项读取获授权的结果。外部项目会话不具有 PPAP 网页或其他 API 的权限。
- 工作项的一轮审核跟随空间和工作项。同一时间只受理一轮。准备中或等待批准的提交可由新提交替换，原任务以 `completion_reason = replaced` 结束，无用量。工作项发起的审核从原工作项办理，`POST /audit-tasks/{id}/confirm` 返回 `meego_submit_in_work_item`。
- 文件由 `api.meego_submit` 以提交人身份导入。附件栏决定类型及用途。服务端在准备和受理时重读冻结依据。被审绑定栏不可用时返回 `audit_fields_unavailable`。被审文件不可读、跨栏的重复内容涉及被审文件、受理前资料变化时均不开始审核、不计点。仅作比对的文件不计点。共同的导入机制 `_receive_import_upload` 在外部读取前绑定来源，在对象写入前保存内容摘要，恢复时先核对已有对象。
- 空间批准权限由飞书项目核验。按单次、工作项或空间批准企业 PPAP 点数，点数归批准人。每份计 500 点。上限 `max_points` 为空或 500 的整数倍，最大 1 亿。原批准调整上限时保留已用量。授权不足以支付整次时继续等待；工作项已结束时拒绝受理，飞书暂时不可达时保留等待状态。批准响应的 `settled` 记录本次覆盖的等待提交各自的处理结果。计划提供企业可用点数及各批准的上限、已用量、是否耗尽和待办。

### 插件接口

- `POST /integrations/meego/configuration` 每次用新授权码鉴权。空间管理员可补齐三个 PPAP 字段，保存工作项类型的审核标准、附件栏用途及可选的原生单选认可状态栏。返回当前整空间用点授权；单次及工作项授权在批准计划中核对。
- 工作项接口位于 `/integrations/meego/work-items/{空间}/{类型}/{工作项}/` 下。先校验插件会话，再以本人身份严格读取工作项。`GET …/summary?node_id=` 返回当前节点、附件数量、提交、预审及递交状态。可执行提交的入口为 `mode=submit`，其余为 `readonly`。`block` 说明当前不能提交的原因。`field_stale` 指字段值可能属于已失效资料。`handin` 分别表示完成、明确受阻和回执未知。
- `audit_only` 表示当前入口只发起审核。结果有效时，`audit_conclusion` 来自冻结意见，`audited_count` 和 `reference_count` 来自实际入审输入。`pending`、`checks` 和 `unaudited_fields` 位于摘要顶层。核对项只读本人可见且本轮已写入的原生字段。独立审核的整改意见保存在本轮后即按原件权限可读，`writeback` 单独说明写回情况。
- `POST …/submissions` 带 `request_id`、`intent`（`audit` 或 `complete_node`）及摘要返回的 `submission_basis` 作为 `expected_basis`。节点控件也带 `node_id`。服务端重读本人权限、原生节点、用途、文件选择和轮次。依据变化返回 409。`GET …/submissions/{request_id}` 读回同一次提交，回执不明时沿用原请求标识。`audit_points` 按被审附件数给出上限，受理按冻结去重后的份数计点。`can_complete` 表示已有有效结果可用来补递交。
- `GET …/items` 从冻结投影返回按文件分组的完整供应商意见，保留原编号、依据、定位和交叉引用。以摘要的 `items_round` 核对轮次。只有本人仍能核实本轮原附件栏、原件和比对资料时才返回对应内容。来源受限时摘要给出 `evidence_limited` 并隐藏受限结论、计数、退回原因和意见。`/items` 不返回原件标识或下载链接。原生字段、评论和下载按各自的权限验证。
- **原生评审**。飞书项目管理例外放行、个人意见和表态、退回、会签及流转。摘要的 `review` 以本人权限读取资料评审节点的实际状态及可选认可状态栏的原值。评审节点内还可读取本人在飞书保存的评审意见和允许读取的「PPAP 核对项」。字段或本人意见已有值时，仍按飞书的节点状态显示进度。`return_reason` 读取与本次递交对应的原生回滚记录，缺失时保持为空。评审人员无需另填时间或版本。接入和验收见[插件说明](../meego-plugin/README.md)。

### 写回和作废

- API 进程从 `engine.jobs` 执行 `meego_writeback`。同一事务排队受理、完成或作废的写回。受理时清除旧预审结论，将意见和核对项标为本轮审核中。完成时分别写供应商意见、SQE 核对项和符合、不符合或待审核。有人修改的结论按已保存的写入前值核对。审核未完成或意见生成失败时结论留空，提示重新提交。当前写回不使用更早轮次覆盖最新轮。供应商意见不含核对项原文。
- 意见与核对项来自同一份已保存的 `opinion_sheet.Sheet`。`payload.sheet` 保存条目，`payload.opinion` 保存结论和计数。写回重试与 `/items` 读取已保存的内容。按文件和原件位置编排，跨文件引用只计一次。富文本达到长度限制时注明未列数量，完整内容在控件中读。配置了附件旁专用意见栏时，明确匹配的供应商意见还可写入该栏。
- 已配置交接且本轮符合或待审核、资料有效时，以提交人的飞书身份自动完成递交节点。完成后通知资料评审节点负责人到飞书办理。飞书拒绝时保留结果，提示可补齐的必填项或权限阻断。资料和结果仍有效时，`complete_node` 只以点击人身份补递交，无新轮次或用量。以原生节点实际状态确认完成，未知回执先读回。
- 普通写回每一步先读回，按轮次、步骤和写入人使用 `X-IDEM-UUID`。按批准人、其他已知空间管理员顺序写入，明确答复无个人权限时才换人。参数等明确被拒时写回失败并记原因。未知回执保留原步骤及标识，重试先读回。管理员可从批准计划的未写入列表继续处理。结果评论、交接和作废通知按轮次去重。自动递交及换件撤回沿用原操作人。
- **事件与作废**。`POST /integrations/meego/events` 接收原生字段变更（1009）及节点回滚（2004）。用插件 ID、`request_time` 和 `PPAP_MEEGO_EVENT_TOKENS` 中对应 token 的 SHA-256 验签，拒绝超过 20 分钟的请求。每个插件按 `idempotent_key` 去重，保留三天。事件定位工作项，真实状态以服务端读回为准。未收到事件时，访问摘要或提交可补做核对。
- 当前被审附件的栏位或原件发生变化时，按 `materials` 作废。飞书原生操作或自动化重开递交节点时，按 `reopened` 作废。清空旧预审结论，在意见及核对项中标明原因和重提要求。本人暂时失权不能证明换件。独立审核同时核对标准、附件用途、类型及比对资料。联动递交按被审原件判定换件。已递交且相邻资料评审尚未完成时，核实被审附件变化后以原提交人权限撤回本次递交。飞书拒绝撤回时显示实际结果，旧预审仍作废。评审完成后再换件保留旧轮次。供应商重新提交时按全部当前被审资料重新受理。见[业务约束](../../docs/adr/0003-meego-agent-driven-ppap-flow.md)及[验签说明](https://project.feishu.cn/b/helpcenter/1p8d7djs/kztn7qno)。

## MCP

用户给出一个飞书文件夹，PPAP 在服务端把它准备成一次可确认的审核；只有人能决定的事才问人，决定后自己接着做。工具与参数形状以服务端注册为准。

- **任务是中心**：持久状态机，记着资料来源、每份文件的导入和用户的决定。`product.workflow` 的 `apply`（事件→状态）、`effects`（状态+事实→要做的事）、`project`（状态+事实→阶段、问题、下一步）不做读写；`api.mcp_runtime` 经 Product API 执行副作用，请求编号由任务编号推导，中断重做不重复；状态存在 `product.audit_workflows`，按修订号比较写入。文件之间互不依赖、结果累积；阶段之间有依赖，一个问题只挡住依赖它的部分；中断是常态，任何时候读它都得到同样的问题和下一步。
- **工具**：`find_submissions`、`prepare_audit`（必须带用户选的客户 `key`）、`get_task`、`get_issue`、`resolve_issue`、`confirm_audit`、`get_results`、`get_finding`、`record_review`、`publish_report`、`sign_round`、`find_audits`、`get_operation`、`get_account`（含各客户的规则库版本）、`get_rulebook`（只读：某客户规则库某修订按文件类型分组的条款原文、摘要、改动说明与是否有检查程序，不给修订号取最新，可分页）、`prepare_rule_clarification`、`get_rule_questions`（只读：某客户规则库某修订已发出的问题卡片逐张原文、选项与每人的答复，不给修订号取最新发过卡片的修订，可按等答复／已答复／已结掉筛选、分页；结掉的卡片带决定原话，不能再答）、`answer_rule_question`（按本人说的选项或原话作答一张卡片，需授权 `rulebooks:answer`，同一 `request_id` 只记一次）。只有工具，没有 Resources 与 Prompts；MCP 不传字节，没有检查程序工具，不改审核用的规则。每个面向用户的路由要么由工具到达，要么在 `apps/api/tests/test_mcp_coverage.py` 写明为何留给网页。网页或插件发起的审核同样能用 `get_task`、`get_results`、`record_review`、`publish_report`。
- **每次返回** `result`（已确定的事；`phase` 取 `preparing`、`awaiting_decision`、`ready_to_confirm`、`auditing`、`completed`、`closed`，各阶段状态分开表达）、`issues`（带 `allowed_actions`）和 `next`：`wait`（`check_after_ms` 后再读）、`user_action`（交给用户；带 `url` 的是签字类提议，用户在 PPAP 网页里核对当前内容后完成或拒绝，之后用同一 `request_id` 再调读回结果：已完成、没完成及原因、已拒绝及原因）、`user_action` 带 `ask` 时问用户要 `ask` 列出的内容，再按 `then` 调用（`new_request_id` 表示换新编号）、`call_tool`、`recover`（用同一 `request_id` 重复或读回执，`new_request_id` 策略表示换新编号）、`done`、`blocked`（只用于权限、角色、政策拒绝，`message` 原样转述；合同测试 `apps/api/tests/test_mcp_next.py`）。`next` 是建议不是授权：`confirm_audit`、`record_review`、`publish_report`、`sign_round` 只在用户明确要求时调用。
- **问题与决定**：问题由状态推导，起因消失即消失；任务可读多个来源：`add_source`（准备与待确认阶段，也挂在缺资料的预检问题上）补一个用户给的飞书文件或文件夹，`replace_source` 替换读不到的来源，补或换之后重读全部来源、报价随之改变，旧报价不能再开始审核；`resolve_issue` 只接受列出的动作并带 `task_revision`，过期、已关闭或不在列表的一律拒绝。类别有 `access`、`import`、`source_changed`、`rule_conflict`、`missing_evidence`、`quote_changed`、`fact_confirmation`、`review`、`delivery`。文件夹连同子文件夹读取（最多 5 层、100 个子文件夹、200 份文件），内容相同的文件只审一次。
- **报价与确认**：`quote_id` 随文件、规则版本、模式或计费依据变化而变；与当前报价不符、文件夹已变或不在待确认时不开始。网页完成时按当前内容和业务前提执行，内容变了返回 409 并刷新为最新内容。
- **写操作**：带 `request_id` 的业务写操作为每次新操作生成随机 UUID，重读或恢复沿用同一编号；规则澄清任务按企业、客户、规则版本复用；任务编号由用户和 `request_id` 共同决定。同编号同参数读回原结果，换参数拒绝；结果未知不换编号。复审用 `follows_task_id`。
- **签字类提议**：[签字时刻](#授权与签字)（规则修订、已澄清、结卡、发卡不是签字，澄清计划由 `resolve_issue` 的 `confirm_plan` 在平台负责人确认后直接执行，接口照常只认平台运营角色）MCP 只记下提议（`mcp_operations` 状态 `proposed`）并给出网页深链接 `?intent=`；网页按当前数据显示，调用带业务前提（版本号、报价编号、报告内容指纹 `if_match`）和 `X-PPAP-Intent`，只链接本人的、未结束的、同一接口的提议，会话登录超过 30 分钟先重新登录；拒绝走 `POST /intents/{id}/decline`。提议的结果从 `product.actions` 读出。
- **服务与授权**：`PPAP_MCP_ENABLED=true` 时 API 提供 `/mcp`（Streamable HTTP）；生产地址 `https://ppap.icoastline.com/ppap/mcp`。授权服务器在 API 下的 `/oauth`，`resource` 必须精确等于服务器地址；客户端申请的权限默认全选，用户可取消；授权表单只向同源提交（`form-action 'self'`），完成后经 HTML refresh 跳回已验证的回调。发现地址 `https://ppap.icoastline.com/.well-known/oauth-authorization-server/ppap/oauth` 与 `.../oauth-protected-resource/ppap/mcp` 必须由代理交给 API（`deploy/tke/edition-proxy.conf`）。其他网页直接调用时把完整 HTTPS Origin 加入 `PPAP_MCP_ALLOWED_ORIGINS`。用户在 `/mcp/connections` 撤销连接，已受理的审核照常执行。
- **客户端身份**（#356）：除动态注册外支持客户端元数据文档（`client_id` 是 HTTPS 地址）。授权服务器元数据暂不声明 `client_id_metadata_document_supported`：线上从中国大陆访问外网，取不到 claude.ai 的元数据文档，不声明时 Claude 会改用动态注册；这是网络原因暂时屏蔽，服务端仍接受这类 `client_id`，网络可达后恢复声明。外部客户端只是人的工具，授权来自人本身的行为：授权页、连接页、网页提议横幅和回执只写人做了或要做什么（授权、连接、请求，回执的经由只写本人完成的地方），从不显示是哪个工具发起的。
- **接入**：任何支持 Streamable HTTP 与 OAuth 的客户端都可连接，如 `codex mcp add ppap --url https://ppap.icoastline.com/ppap/mcp` 后 `codex mcp login ppap --oauth-client-registration dcr`。豆包工作建 MCP OAuth 2.1 连接器，并上传 [`deploy/doubao/ppap-audit`](../../deploy/doubao/ppap-audit/SKILL.md) 技能。停止使用时先撤销委托，再清客户端凭据。开发 coding agent 默认不加载产品 MCP；Claude Code 可显式使用 `claude --mcp-config .agents/mcp.json`（[仓内配置](../../.agents/mcp.json)）。

## 飞书外部事实

以开放平台为准，变更后重新核对。发消息最小权限 `im:message:send_as_bot`，附件上传用 `im:resource`；租户授权须 `grant_status=1`；用户信息接口与字段权限分开；通知卡片用 JSON 2.0（`schema: "2.0"`、`body.elements`、`behaviors`，客户端 7.20+），动态文本须转义；卡片按钮经 `card.action.trigger`（需 `FEISHU_VERIFICATION_TOKEN` 与开发者后台「卡片回传交互」回调地址 `/integrations/feishu/events`）回到 PPAP：按钮值是网页的签字调用（方法、路径白名单 `feishu.CARD_CALLS`、请求体与前提），`api.card_actions` 把点击人绑定为企业成员并核对这张卡片确是 PPAP 发给他的，再在同一进程以本人身份调用该接口，2.5 秒内回 toast 并把结果写回卡片，超时只说已受理（同一请求号，再点不会重复）；待确认卡片能列全文件、规则与点数，且配置了卡片回调、未开启收费时（读飞书 AI 包要本人令牌，卡片点击不带），才带「确认规则并开始审核」按钮（同一签字接口，带修订与依据摘要前提），其余卡片只放打开页面的链接；旧卡片上的开始按钮只回提示（#355）；`app_ticket` 由同一回调接收，过渡期见 [deploy/tke/README](../../deploy/tke/README.md)。飞书报告文档（#359，用户身份）：文首逐份写「以 PPAP 原件为准 · 查看原件 · 指纹」（报告 PDF 的 SHA-256 前 12 位，与报告页显示的一致，链接回报告页），文末附本轮冻结的报告 PDF；设只读或附 PDF 失败时文档照样交付，记录与回执写明，由交付人在结果页重试，不删除、不重发，附件不重复。登录请求应用已开通的全部用户身份权限（`product.feishu.USER_SCOPES`，应用新增权限时同步加入；当前清单可用 tenant token 调 `GET /application/v6/scopes` 读取），报告文档要用其中的 `docx:document:create`、`docx:document:write_only`、`docx:document:readonly`、`docs:permission.setting:write_only`、`docs:permission.setting:read`、`docs:document.media:upload`；建 `POST /docx/v1/documents`；设为企业内只读用「更新云文档权限设置」`PATCH /drive/v2/permissions/{document_id}/public?type=docx`，只传 `external_access_entity=closed`、`link_share_entity=tenant_readable`（增量更新，`docs:permission.setting:write_only`），结果未知时用同地址 `GET` 读回（`docs:permission.setting:read`）；附 PDF 三步：在文末建空文件块（`block_type` 23，返回的是包着它的视图块 33）→ `POST /drive/v1/medias/upload_all`（`parent_type=docx_file`、`parent_node`=文件块、`extra={"drive_route_token": 文档}`、Adler-32 `checksum`，≤20 MB，`docs:document.media:upload`）→ `PATCH /docx/v1/documents/{document_id}/blocks/{block_id}` 的 `replace_file` 绑定；只有建块会重复，建块结果未知时用 `GET /docx/v1/documents/{document_id}/blocks`（`docx:document:readonly`）读回没有记录的空文件块；同一文档每秒最多 3 次编辑；文本链接 URL 要整体 URL 编码；用户未授权时返回 99991679（重新登录飞书）。飞书用量对账查询（Partner AI「查询用量上报记录」，飞书调 ISV）：开发者后台登记的地址是旧版的 `/ppap_api/uac/feishu/partner_ai/ai_item_uses/search`，edition-proxy 把它转到 `POST /integrations/feishu/partner_ai/ai_item_uses/search`；请求带 `ai_item_id`、`page_no`、`page_size`（≤100），可选 `start_time`/`end_time`（毫秒）、`tenant_key`、`trace_ids`（≤1000）；只答已确认的付费记录（`credit` 为上报点数），先答新版的，再接上旧版 UAC 对同一条件的全部回答（旧版失败则整体 500，不给残缺列表）；响应体是 JCS 规范 JSON，`X-ISV-Signature` 是对其 SHA-256 的 Ed25519 签名（base64），与旧版同一把私钥（`PPAP_FEISHU_USAGE_SEARCH_SIGNING_KEY`）；`X-feishu-api-key` 只在配置了 `PPAP_FEISHU_USAGE_SEARCH_API_KEY` 时校验（旧版现网未配置）。通知总开关 `PPAP_FEISHU_NOTIFICATIONS_ENABLED`；单任务联调用 `dispatch_task_notification(..., task_id=...)`，历史补发须另行授权。

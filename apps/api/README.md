# Product API

PPAP 唯一公开 HTTP API（含同进程的 `/mcp`）。isolated-dev 的构建与启动见 [deploy/isolated-dev](../../deploy/isolated-dev/README.md)。

- 路由与 JSON 形状：FastAPI OpenAPI（`app.openapi()`，Web 生成物 `apps/web/src/generated/openapi.ts`），不在此列举。
- 职责：身份/会话、租户与对象授权、文件版本、任务受理与幂等、上传准备草稿、结果与历史读取、人工复核、用量与飞书适配；共享产品编排归 `product`，持久化归 `product.store`。
- 不负责：OCR、LibreOffice 转换、长模型/审核执行和 Worker 租约，这些在 Worker。
- 生产 JSON 日志带 `request_id` / `tenant_id` / `round_id`，响应带 `X-Request-ID`；不记录 token 或客户内容。
- 已启用的飞书项目接口在 `http_request` 中记录 `meego_api_calls`。这是本次前台请求向配置的飞书项目 OpenAPI 发起的 HTTP 请求次数，含取凭证和未获成功回执的尝试。按同一 `request_id` 对应入口、HTTP 结果与耗时 `ms`。独立后台作业另计，套餐额度以飞书账单为准。
- MCP 服务合同见下文「MCP」；测试见 [tests/README](../../tests/README.md)。

## 授权与签字

- **网页任务返回上传**时，创建人用 `PUT /drafts/{id}` 保存，`task_revision` 对应原任务的 `input_revision`，`expected_revision` 首次为 `0`，后续取上次返回的 `preparation_revision`。任务有 `pending_upload_revision` 时，从原草稿读取修改，不能按旧结果预检、送审或结束。重新识别或仅取消全部送审后就地结束时，提交相同的文件选择及 `expected_upload_revision`，服务端在同一事务中核对并更新。版本冲突时先读取已保存的资料。
- **网页确认**：`POST /audit-tasks/{id}/confirm` 以锁定的任务修订为准。同一零件号有多份同名被审文件时返回 `409 duplicate_target_name`，按请求编号可读回拒绝原因。通过 `GET /audit-tasks/{id}/precheck` 的 `blocks` 找到标为 `B02` 的文件，每组只保留一份有效文件，再用新请求确认。拒绝不建轮次、不排审核任务、不计点。飞书项目按下文的工作项提交流程受理。
- **授权**：访问必须通过租户与对象授权。API、Worker 和迁移各用自己的数据库角色，只拿所需权限（见 [数据库迁移](../../migrations/README.md)）。同一企业成员都能查看该企业的任务、轮次、原件和历史；只有创建人能修改它以及挂在上面的一切（确认与开始审核、人工复核、事实确认、显示更正、报告重生成、文件新版本）；例外是从飞书项目工作项发起的轮次，本企业已认证网页成员也可记录人工复核、处理复核提示与确认原件事实（`can_review`，#388），以及整包审核报告上线前结束的轮次，能读该任务的人都可以触发一次补生成（不收费、不改结果，见[审核细则](../../docs/audit.md#数据细则)「整包审核报告」）。创建人取自各表的 `created_by`，不另存授权表；他人可基于同一结果发起自己的重审。登录、UUID、幂等键和文档内容都不代表授权。飞书项目工作项入口的授权见下方[飞书项目](#飞书项目)。规则澄清的确认与作答按各自角色，见 [规则 SOP](../../docs/rules.md#部署标准)。未提交的上传准备只列给创建人；暂存上传完成前不能被受理。「补充模板」记在 `template_submissions`，同一 `request_id` 重放返回同一记录。
- **运营后台**（`/ops`，#390）：每个 `/ops` 接口只给平台运营人员（部署 Secret 里的兜底运营人员加后台添加的运营人员）本人的网页登录；企业隔离的例外只有这几类运营接口：`GET /ops/usage`、`GET /ops/usage/{tenant_key}`，`GET /ops/running`（各企业排队或执行中的审核和带模型身份的任务，审核自己的任务并入那条审核，#420），企业的入口（这家企业的飞书应用登录者、飞书项目空间和成员），企业设置（准入、单独额度、自带模型）的读写和总览，飞书项目空间的总览、候选、登记和停用，修改记录，以及「开通企业」（因未开通被拒的登录）；运营人员和条文审阅人的候选只列用飞书登录过 PPAP 的人的姓名和企业名，属于平台配置，不算例外；MCP 委托、卡片按钮、云文档插件和飞书项目插件的会话（带 Bearer 或进程内会话）一律 `403 web_session_required`，其他登录者 `403 platform_operator_required`。每家企业的数用 `/audit-usage` 同一份账本读取和结算推导，范围是全部历史；口径见[审核细则](../../docs/audit.md)「用量与计费」。
- **线上配置**（`/ops/config`、`/ops/operators`、`/ops/operators/candidates`）：读出当前修订、各容器已加载的修订、运营人员和条文审阅人（修改记录在 `/ops/changes`）；密钥项只给是否已设置和指纹，引导项只给名称和所在位置。运营人员和条文审阅人的候选只列用飞书登录过 PPAP 的人的姓名、企业名称和所在企业是否已开通（运营人员的企业须开通），这是平台配置，不是企业数据的例外。`PUT /ops/config`（改值、写密钥、增删运营人员和条文审阅人、暂停或恢复受理）、`POST /ops/config/plugins`（逐个插件添加、换密钥或验签、移除、设为默认，其他插件不动；设为默认时各插件的密钥和验签跟着插件走，只换默认不要求确认密钥；新插件没给密钥 `422 plugin_secret_required`，没有这个插件 `404 not_found`；有生效空间的插件 `409 plugin_serving_spaces`，默认插件 `409 plugin_default_kept`；四个插件配置项只经这里改，`PUT /ops/config` 带它们 `400 config_name_unknown`）和 `POST /ops/config/revert` 是签字动作（`Depends(signing)`）：只接受本人网页会话，登录超过 30 分钟 `401 reauthentication_required`；改动的密钥须在 `confirm_secrets` 里逐项确认，否则 `409 secret_confirmation_required`（附配置名，改到飞书项目插件时另附逐个插件的改动）；`base_revision` 不是当前修订 `409 config_revision_conflict`；值不合法 `422 config_invalid`（只列配置名；名单里重复同一个人也算）；保存不调用模型；切换门禁未满足 `409 execution_switch_not_ready`、恢复受理时还有实例没加载当前修订 `409 instances_not_current`。名单、热加载和门禁见[部署说明](../../deploy/tke/README.md#配置与模型来源)。暂停受理时，发起审核、文件检查和识别在受理时返回 `409 intake_paused`。
- **检查模型**（`POST /ops/config/model-check`、`POST /ops/tenant-models/{tenant_key}/check`，#421）：用已保存的配置把文本、结构化输出、识图、深度模式各调用一次（各按设的推理强度；深度模式没单独设置时用文本模型，推理强度默认 medium），四项同时进行、每项至多 60 秒，同步返回 `OpsModelCheck`：查的是哪一份（平台为当前修订号，企业为它那份设置的版本）及其保存时间、检查开始时间，和逐项结果（通过，或原因 `timeout`、`provider_status`（只带状态码，不带模型服务返回的文字）、`invalid_output`、`request_failed`、`unconfigured`）。运营人员本人网页会话即可，不是签字动作；不改配置、不写修改记录、不存结果，也不算没处理完的工作；和其他写方法一样，只留一条谁在何时点了检查的请求记录（`product.actions`，不含结果）。企业没有自带模型 `404 tenant_model_missing`。
- **企业准入与飞书项目空间**：准入名单 `PPAP_CURRENT_TENANT_ALLOWLIST` 是后台配置项，经 `PUT /ops/config` 开通、关闭；运营人员（含兜底）所在的企业不能关闭，名单不能变空或缺失，这两条对改值和撤回都成立（撤回到没有准入名单的修订被拒）；生产环境没有名单时谁都进不来。关闭后，这家企业在途的飞书项目提交和写回会结束、待发的通知会被压下，重新开通也恢复不了，所以页面在确认前列出它没处理完的工作。飞书登录、已登录的网页和云文档插件会话、MCP、卡片和飞书项目插件都按各服务已加载的名单判断。因未开通被拒的飞书登录记下企业标识、企业名、次数和最近时间（不记人），供运营人员开通。飞书项目空间以 `product.meego_spaces` 为准。登记和停用是签字动作，各留一条修改记录。登记时核对空间安装、在职管理员和付点企业。准备中的提交、运行中的审核或待执行的写回会阻止停用，返回 `space_work_unfinished` 和未完成数量。见[登记空间](../meego-plugin/README.md#3-登记空间)。
- **企业自带模型**（`/ops/tenant-models`，#421，页面在企业页「设置」）：`GET` 列出用飞书登录过 PPAP 的企业、已设自带模型的企业（端点、三种用途的模型和推理强度、Key 指纹，没有 Key）和修改记录。`PUT /ops/tenant-models/{tenant_key}` 新设或修改、`DELETE` 删除，都是签字动作，登录超过 30 分钟 `401 reauthentication_required`；`base_revision` 不是当前设置 `409 tenant_model_conflict`；这家企业有已受理、没处理完的工作 `409 tenant_work_unfinished`（附项数）；新 Key 没有 `confirm_key` `409 secret_confirmation_required`；与当前相同 `409 tenant_model_unchanged`；没填 Key 时只能沿用同一端点的原 Key，否则 `422 tenant_model_key_required`；端点不在白名单、模型名或推理强度不合法 `422`（附字段名）；保存不调用模型。门禁检查和写入在受理锁内同一事务里完成，修改记录同时写入。
- **签字**：开始审核与重审、发布或写回飞书报告、报告分享、重新生成报告、签发与撤回签发、飞书项目空间登记与停用是签字时刻。这些接口带 `Depends(signing)` 标记（`api.signing`，合同测试从标记枚举）：代理令牌调用返回 `signing_requires_person`，签字须由本人完成。网页是主入口，开始审核也可用飞书卡片按钮。MCP 只记下提议并给出网页链接，流程见 [MCP](#mcp)「签字类提议」。谁、何时、经由什么做了什么只记在 `product.actions`。人工复核、事实确认和补生成整包报告不是签字，凭授权直接写；签发的内容含本轮整包报告的 PDF 摘要，整包报告生成完（或生成失败）才能签发，还没有整包报告的旧轮次给 `package_report_not_made`（打开审核报告页补生成后再签；有技术错误的轮次一结束就给 `round_has_errors`，不等报告生成），已签发的内容不变；交付飞书报告文档后重试设置只读或附 PDF 只完成已签的那次交付，也不是签字。签发由发起这一轮的人做，有技术错误的轮次不能签发（复审后签发新一轮），待审核项签发后仍是待审核；签发后人工复核与事实确认只读，撤回签发（写明原因）后才能更正。
- **MCP 委托**绑定身份、客户端和固定资源地址；Scope 只缩小当前用户权限，每次调用和任务推进的每一步都重新检查授权。浏览器 Cookie 不能直接调 MCP。授权码用 S256 PKCE 且只能兑换一次；刷新令牌轮换，重用旧刷新令牌会撤销整个委托。飞书凭据续期先持久 claim，并发返回 `provider_refresh_in_progress`；中断后不释放刷新权，要求重新登录。
- `product.provider_authorizations` 是飞书凭据的唯一续期入口；浏览器会话与 MCP 委托各自有有效期和撤销，引用同一条凭据记录，不按用户找「最新令牌」替换。Worker 不可读。
- **通知**（审核任务、报告 ZIP、符合条件的规则答复提醒）复用 `engine.jobs`，意图与业务事务一起提交，只由 API 进程领取和发送；Worker 不领取通知，也不持有飞书凭据。发送前以当前 claim 持久化发送边界；越过边界后超时不能证明未送达，未知保留，不自动重发。有效消息 ID 才算发送成功，不代表已读。发规则卡片只写问卷，不直接发飞书通知。卡片格式和「确认规则并开始审核」按钮见 [飞书外部事实](#飞书外部事实)；并发模型见 [NotificationDispatch](../../docs/models/NotificationDispatch.tla)（只证明安全性，不证明送达）。

## 飞书项目

### 权限和受理

- `POST /integrations/meego/session` 用飞书项目的授权码创建 `provider=meego` 的插件会话。会话限已登记的空间和付点企业，仅可用于插件接口。核实工作项类型范围后，飞书项目按本人身份校验每次读取。仅空间管理员可读写插件配置和查看企业余额。
- 同一工作项的不同资料节点独立受理。同一范围正在准备或审核时拒绝新请求。回执内容受当前附件可见性限制。提交在原工作项发起。通过 `POST /audit-tasks/{id}/confirm` 发起时返回 `meego_submit_in_work_item`。提交已结束且未受理时，可以[回收准备资料](../../deploy/tke/README.md#回收飞书项目送审副本)。
- 服务端以提交人身份导入原生附件。附件栏决定文件类型与用途。准备和受理时重读依据。被审绑定栏失效、被审文件不可读、跨栏重复内容涉及被审文件，或受理前依据变化时，整次不开始、不计点。比对资料不单独计点。导入在外部读取前绑定来源，在对象写入前保存内容摘要。恢复时先核对已有对象。
- 工作项已结束时拒绝受理。正式受理在同一事务内冻结本轮输入、登记用量并扣减企业余额。用量归实际提交人。余额不足或无法核实时整包拒绝。能读原件的用户可查看所需点数。仅当前空间管理员可见本次实际差额。余额恢复后由提交人重新发起。

### 插件接口

- `POST /integrations/meego/configuration` 每次用新授权码核验空间管理员身份。响应中的 `space.points` 给出企业总额、已用和可用点数，未知值为 `null`。用 `operation` 区分 `read`、`save` 和 `disable`。管理员明确选择工作项表单或流程模板中的资料节点，绑定标准、送审及比对原件、结论选项、意见、核对项和可选的逐栏反馈。该接口仅读取飞书字段目录。保存和停用改变 PPAP 绑定，不修改飞书字段定义。保存与停用须带 `expected_revision`，首次为 0。完整定义见[插件契约](../meego-plugin/README.md)。
- 工作项接口位于 `/integrations/meego/work-items/{空间}/{类型}/{工作项}/`。节点控件传查询参数 `node_id`。页签首次读取 `summary` 可传空值选首个可见节点，通过 `available_nodes` 切换。多节点时，提交、回执、明细及报告均须明确节点。`GET …/summary` 返回当前附件范围、用点上限、提交、轮次、写回及可用操作。`materials.entries` 逐件列出本人可见的原件、来源附件栏、绑定用途 `purpose` 和点数上限 `max_points`。仅比对为 0 点。`unaudited_fields` 说明未纳入审核的附件，`block` 单独说明不能提交的原因。送审栏不可读时，仅向已核实的空间管理员列出受影响的用途。同一轮的文件行和意见按 `source_key` 关联，不能用文件名推断。本轮可见的逐件结果在 `materials.entries[].result`，`file_counts` 按被审文件版本计数，另列客户判断项和技术核对项。待核对条款不算通过，比对件不计入文件总评。`report_pending` 仅表示本轮整包正在生成。单件进度由各行的 `report_state` 表示。整包、单件和完整报告集分别按 `report_available`、逐件 `report_id`、`bundle_available` 开放。当前结论来自本轮审核内核。摘要返回标准和可监听的字段键，不含核对项原文。
- `materials.count`、`materials.references` 和 `audit_points` 描述当前表单及送审上限。本轮依据可见且仍适用时，`audited_count`、`reference_count` 按本轮实际采用的版本计数。仅在企业用量记录与本轮送审件逐件相符时返回实扣 `charged_points`。附件行的 `in_round=false` 表示未计入，`null` 表示不能逐份对应。两者都不关联单件结果和报告。未给出标记时仍以本轮结果和原件标识为准。
- `writeback` 单独说明结果交付。`pending`、`recovering`、`partial` 分别表示正在写回、自动恢复、部分字段已确认且其余仍在处理。`failed`、`partial_failed`、`configuration` 分别表示写回被拒绝、部分交付后被拒绝、等待恢复本轮原有输出绑定。`done` 表示写回任务已完成。交付状态不决定审核结论或节点能否办结。
- `POST …/submissions` 接收 `request_id` 和 `expected_basis`，后者使用摘要返回的 `submission_basis`。首次提交依据变化返回 409。重试须沿用原请求号、本人、范围和提交依据，任一冲突返回 `409 idempotency_conflict`。回执不明时用 `GET …/submissions/{request_id}` 读回原请求。摘要的 `audit_points` 是按所列被审附件数计算的上限，正式受理按同栏去重后的被审文件数计点。
- `GET …/items?round_id=…` 从当前轮次的有效投影返回按原件分组的整改明细，保留编号、依据、定位和交叉引用。轮次以摘要的 `items_round` 为准。无法核实本人仍可读取原件和比对资料时，隐藏结论、计数及明细。核对项要求本人当前能读取本轮实际写入的字段，内容吻合时返回结构化分组，人工修改后只返回可见原文。
- `GET …/report?round_id=…` 交付本工作项当前轮冻结的整包 PDF。可加 `report_id` 选择摘要中对应原件的单件 PDF，或指定 `bundle` 下载整包和本轮应有的全部单件报告 ZIP。每次下载都核实资料、轮次、结果版本及本人读取权限。报告包含核对项时重新验证本人能读取本轮写回内容。报告不含后续复核，不能作为原生流转许可。
- 同一付点企业的两个入口共用账本。Web 通过 `GET /audit-usage` 读取 `summary.free_remaining.value`，插件配置读取 `space.points.remaining`。各入口按自身权限读取。飞书用量上报见[用量与计费](../../docs/audit.md#用量与计费)。

### 写回和作废

- API 进程从 `engine.jobs` 执行 `meego_writeback`。轮次受理时清除旧结论，标记审核中。完成时分别写意见、核对项和结论。审核未完成时写明重提要求，结论留空。用已记录的写入前值保护审核期间由他人设置的结论。按工作项和范围确定最新轮次。仅后台写回之间按工作项互斥，核对归属、轮次、阶段和资料。复制来的字段文字不决定轮次。重试时先读回，保留首次尝试后人工改写的内容。提交时冻结配置和原件。更换输出后暂停未完成的交付，恢复原绑定后继续。新绑定仅影响后续送审。
- 意见与核对项来自同一份已保存的 `opinion_sheet.Sheet`。`payload.sheet` 保存条目，`payload.opinion` 保存结论和计数。原生栏分别显示本轮送审和整改摘要，以及待客户裁决、规则待澄清和技术原因未完成的数量。完整明细从同轮冻结记录读取，核对项的 `category` 区分 `customer`、`rule` 和 `technical`，缺少分类时保留原文。摘要接口相应给出 `customer_pending`、`rule_pending`、`technical_pending`，更早保存的轮次没有 `rule` 计数，按 0 读。明确对应单份原件的整改意见可以写入该附件栏旁的专用字段。
- 写回按轮次、步骤和写入人生成 `X-IDEM-UUID`。服务端依次尝试在该空间通过插件配置核验的管理员身份，飞书项目校验实际写入权限。权限不足时尝试下一人，无可用身份时保留进度并自动重试。请求参数被拒时记为失败。回执未知时先读回。管理员打开插件配置会更新写入身份，并唤起本空间待写入或可恢复的失败任务。恢复只完成原写回，不重新送审或计点。
- `POST /integrations/meego/events` 接收字段变更（1009），用插件 ID、`request_time` 和 `PPAP_MEEGO_EVENT_TOKENS` 对应 token 的 SHA-256 验签，时间窗口为 20 分钟。字段事件按插件和 `idempotent_key` 去重，保留三天。字段事件只定位工作项，摘要读取也可安排资料重查。 [验签说明](https://project.feishu.cn/b/helpcenter/1p8d7djs/kztn7qno)
- 作废以实际读回为准，比较已选标准、附件身份、栏位、类型和用途，包括比对资料。仅删除本轮明确未采用的附件时保留结果。部分权限下的读回不足以证明资料变更。确认依据变化后清空结论，在意见和核对项中标明重提要求。原轮次保留，只有新的明确提交可以重新受理和计点。 [业务约束](../../docs/adr/0003-meego-agent-driven-ppap-flow.md)

## MCP

用户给出一个飞书文件夹，PPAP 在服务端把它准备成一次可确认的审核；只有人能决定的事才问人，决定后自己接着做。工具与参数形状以服务端注册为准。

- **任务是中心**：持久状态机，记着资料来源、每份文件的导入和用户的决定。`product.workflow` 的 `apply`（事件→状态）、`effects`（状态+事实→要做的事）、`project`（状态+事实→阶段、问题、下一步）不做读写；`api.mcp_runtime` 经 Product API 执行副作用，请求编号由任务编号推导，中断重做不重复；状态存在 `product.audit_workflows`，按修订号比较写入。文件之间互不依赖、结果累积；阶段之间有依赖，一个问题只挡住依赖它的部分；中断是常态，任何时候读它都得到同样的问题和下一步。
- **工具**：`find_submissions`、`prepare_audit`（必须带用户选的客户 `key`）、`get_task`、`get_issue`、`resolve_issue`、`confirm_audit`、`get_results`、`get_finding`、`record_review`、`publish_report`、`sign_round`、`find_audits`、`get_operation`、`get_account`（含各客户的规则库版本）、`get_rulebook`（只读：某客户规则库某修订按文件类型分组的条款原文、摘要、改动说明与是否有检查程序，不给修订号取最新，可分页）、`prepare_rule_clarification`、`get_rule_questions`（只读：某客户规则库某修订已发出的问题卡片逐张原文、选项与每人的答复，不给修订号取最新发过卡片的修订，可按等答复／已答复／已结掉筛选、分页；结掉的卡片带决定原话，不能再答）、`answer_rule_question`（按本人说的选项或原话作答一张卡片，需授权 `rulebooks:answer`，同一 `request_id` 只记一次）。只有工具，没有 Resources 与 Prompts；MCP 不传字节，没有检查程序工具，不改审核用的规则。[工具测试](tests/test_mcp_tools.py)按请求方法和注册路径核对实际调用与签字提议，未开放给 MCP 的接口须说明原因。网页或插件发起的审核同样能用 `get_task`、`get_results`、`record_review`、`publish_report`。
- **每次返回** `result`（已确定的事；`phase` 取 `preparing`、`awaiting_decision`、`ready_to_confirm`、`auditing`、`completed`、`closed`，各阶段状态分开表达）、`issues`（带 `allowed_actions`）和 `next`：`wait`（`check_after_ms` 后再读）、`user_action`（交给用户；带 `url` 的是签字类提议，用户在 PPAP 网页里核对当前内容后完成或拒绝，之后用同一 `request_id` 再调读回结果：已完成、没完成及原因、已拒绝及原因）、`user_action` 带 `ask` 时问用户要 `ask` 列出的内容，再按 `then` 调用（`new_request_id` 表示换新编号）、`call_tool`、`recover`（用同一 `request_id` 重复或读回执，`new_request_id` 策略表示换新编号）、`done`、`blocked`（只用于权限、角色、政策拒绝，`message` 原样转述；合同测试 `apps/api/tests/test_mcp_next.py`）。`next` 是建议不是授权：`confirm_audit`、`record_review`、`publish_report`、`sign_round` 只在用户明确要求时调用。
- **问题与决定**：问题由状态推导，起因消失即消失；任务可读多个来源：`add_source`（准备与待确认阶段，也挂在需补换资料的预检问题上；同名重复文件阻断只给 `exclude` 移除动作，纯表内字段与数值类快速预审提示汇总在 `result.stages` 的 `precheck` 阶段摘要字段 `content_warnings` 与 `unreviewed` 中，不逐条展开为 `missing_evidence` 问题）补一个用户给的飞书文件或文件夹，`replace_source` 替换读不到的来源，补或换之后重读全部来源、报价随之改变，旧报价不能再开始审核；`resolve_issue` 只接受列出的动作并带 `task_revision`，过期、已关闭或不在列表的一律拒绝。类别有 `access`、`import`、`source_changed`、`rule_conflict`、`missing_evidence`、`quote_changed`、`fact_confirmation`、`review`、`delivery`。文件夹连同子文件夹读取（最多 5 层、100 个子文件夹、200 份文件），内容相同的文件只审一次。
- **报价与确认**：`quote_id` 随文件、规则版本、模式或计费依据变化而变；与当前报价不符、文件夹已变或不在待确认时不开始。网页完成时按当前内容和业务前提执行，内容变了返回 409 并刷新为最新内容。
- **写操作**：带 `request_id` 的业务写操作为每次新操作生成随机 UUID，重读或恢复沿用同一编号；规则澄清任务按企业、客户、规则版本复用；任务编号由用户和 `request_id` 共同决定。同编号同参数读回原结果，换参数拒绝；结果未知不换编号。复审用 `follows_task_id`。
- **签字类提议**：[签字时刻](#授权与签字)（规则修订、已澄清、结卡、发卡不是签字，澄清计划由 `resolve_issue` 的 `confirm_plan` 在平台负责人确认后直接执行，接口照常只认平台运营角色）MCP 只记下提议（`mcp_operations` 状态 `proposed`）并给出网页深链接 `?intent=`；网页按当前数据显示，调用带业务前提（版本号、报价编号、报告内容指纹 `if_match`）和 `X-PPAP-Intent`，只链接本人的、未结束的、同一接口的提议，会话登录超过 30 分钟先重新登录；拒绝走 `POST /intents/{id}/decline`。提议的结果从 `product.actions` 读出。
- **服务与授权**：`PPAP_MCP_ENABLED=true` 时 API 提供 `/mcp`（Streamable HTTP）；生产地址 `https://ppap.icoastline.com/ppap/mcp`。授权服务器在 API 下的 `/oauth`，`resource` 必须精确等于服务器地址；客户端申请的权限默认全选，用户可取消；授权表单只向同源提交（`form-action 'self'`），完成后经 HTML refresh 跳回已验证的回调。发现地址 `https://ppap.icoastline.com/.well-known/oauth-authorization-server/ppap/oauth` 与 `.../oauth-protected-resource/ppap/mcp` 必须由代理交给 API（`deploy/tke/edition-proxy.conf`）。其他网页直接调用时把完整 HTTPS Origin 加入 `PPAP_MCP_ALLOWED_ORIGINS`。用户在 `/mcp/connections` 撤销连接，已受理的审核照常执行。
- **客户端身份**（#356）：除动态注册外支持客户端元数据文档（`client_id` 是 HTTPS 地址）。授权服务器元数据暂不声明 `client_id_metadata_document_supported`：线上从中国大陆访问外网，取不到 claude.ai 的元数据文档，不声明时 Claude 会改用动态注册；这是网络原因暂时屏蔽，服务端仍接受这类 `client_id`，网络可达后恢复声明。外部客户端只是人的工具，授权来自人本身的行为：授权页、连接页、网页提议横幅和回执只写人做了或要做什么（授权、连接、请求，回执的经由只写本人完成的地方），从不显示是哪个工具发起的。
- **接入**：任何支持 Streamable HTTP 与 OAuth 的客户端都可连接，如 `codex mcp add ppap --url https://ppap.icoastline.com/ppap/mcp` 后 `codex mcp login ppap --oauth-client-registration dcr`。豆包工作建 MCP OAuth 2.1 连接器，并上传 [`deploy/doubao/ppap-audit`](../../deploy/doubao/ppap-audit/SKILL.md) 技能。停止使用时先撤销委托，再清客户端凭据。开发 coding agent 默认不加载产品 MCP；Claude Code 可显式使用 `claude --mcp-config .agents/mcp.json`（[仓内配置](../../.agents/mcp.json)）。

## 飞书外部事实

以开放平台为准，变更后重新核对。发消息最小权限 `im:message:send_as_bot`，附件上传用 `im:resource`；租户授权须 `grant_status=1`；用户信息接口与字段权限分开；通知卡片用 JSON 2.0（`schema: "2.0"`、`body.elements`、`behaviors`，客户端 7.20+），动态文本须转义；卡片按钮经 `card.action.trigger`（需 `FEISHU_VERIFICATION_TOKEN` 与开发者后台「卡片回传交互」回调地址 `/integrations/feishu/events`）回到 PPAP：按钮值是网页的签字调用（方法、路径白名单 `feishu.CARD_CALLS`、请求体与前提），`api.card_actions` 把点击人绑定为企业成员并核对这张卡片确是 PPAP 发给他的，再在同一进程以本人身份调用该接口，2.5 秒内回 toast 并把结果写回卡片，超时只说已受理（同一请求号，再点不会重复）；待确认卡片能列全文件、规则与点数，且配置了卡片回调、未开启收费时（读飞书 AI 包要本人令牌，卡片点击不带），才带「确认规则并开始审核」按钮（同一签字接口，带修订与依据摘要前提），其余卡片只放打开页面的链接；旧卡片上的开始按钮只回提示（#355）；`app_ticket` 由同一回调接收，过渡期见 [deploy/tke/README](../../deploy/tke/README.md)。飞书报告文档（#359，用户身份）：文首先写整包报告、再逐份写「以 PPAP 原件为准 · 查看原件 · 指纹」（报告 PDF 的 SHA-256 前 12 位，与报告页显示的一致，链接回报告页），正文按整包报告的结论与缺失、逐文件结果、问题简表（含待核对项）和问题明细组织，签发状态和人工复核记录照旧写入；文末先附本轮冻结的整包报告 PDF，再附逐文件报告 PDF；设只读或附 PDF 失败时文档照样交付，记录与回执写明，由交付人在结果页重试，不删除、不重发，附件不重复；还没有整包报告时 `GET` 和 `POST` 都返回 `409 report_pdf_not_ready`，MCP 提示先在网页打开报告页；整包报告上线前交付的文档按旧正文写成，留在交付人的云空间，不删，也不在报告页重试；上线后报告页按新正文交付。登录请求应用已开通的全部用户身份权限（`product.feishu.USER_SCOPES`，应用新增权限时同步加入；当前清单可用 tenant token 调 `GET /application/v6/scopes` 读取），报告文档要用其中的 `docx:document:create`、`docx:document:write_only`、`docx:document:readonly`、`docs:permission.setting:write_only`、`docs:permission.setting:read`、`docs:document.media:upload`；建 `POST /docx/v1/documents`；设为企业内只读用「更新云文档权限设置」`PATCH /drive/v2/permissions/{document_id}/public?type=docx`，只传 `external_access_entity=closed`、`link_share_entity=tenant_readable`（增量更新，`docs:permission.setting:write_only`），结果未知时用同地址 `GET` 读回（`docs:permission.setting:read`）；附 PDF 三步：在文末建空文件块（`block_type` 23，返回的是包着它的视图块 33）→ `POST /drive/v1/medias/upload_all`（`parent_type=docx_file`、`parent_node`=文件块、`extra={"drive_route_token": 文档}`、Adler-32 `checksum`，≤20 MB，`docs:document.media:upload`）→ `PATCH /docx/v1/documents/{document_id}/blocks/{block_id}` 的 `replace_file` 绑定；只有建块会重复，建块结果未知时用 `GET /docx/v1/documents/{document_id}/blocks`（`docx:document:readonly`）读回没有记录的空文件块；同一文档每秒最多 3 次编辑；文本链接 URL 要整体 URL 编码；用户未授权时返回 99991679（重新登录飞书）。飞书用量对账查询（Partner AI「查询用量上报记录」，飞书调 ISV）：开发者后台登记的地址是旧版的 `/ppap_api/uac/feishu/partner_ai/ai_item_uses/search`，edition-proxy 把它转到 `POST /integrations/feishu/partner_ai/ai_item_uses/search`；请求带 `ai_item_id`、`page_no`、`page_size`（≤100），可选 `start_time`/`end_time`（毫秒）、`tenant_key`、`trace_ids`（≤1000）；只答已确认的付费记录（`credit` 为上报点数），先答新版的，再接上旧版 UAC 对同一条件的全部回答（旧版失败则整体 500，不给残缺列表）；响应体是 JCS 规范 JSON，`X-ISV-Signature` 是对其 SHA-256 的 Ed25519 签名（base64），与旧版同一把私钥（`PPAP_FEISHU_USAGE_SEARCH_SIGNING_KEY`）；`X-feishu-api-key` 只在配置了 `PPAP_FEISHU_USAGE_SEARCH_API_KEY` 时校验（旧版现网未配置）。通知总开关 `PPAP_FEISHU_NOTIFICATIONS_ENABLED`；单任务联调用 `dispatch_task_notification(..., task_id=...)`，历史补发须另行授权。

## 读取网页任务预检

- 对有权查看的任务，`GET /audit-tasks/{task_id}/precheck` 和 `GET /audit-tasks/{task_id}/precheck/report` 共用同一个后台预检。两个接口都可传 `input_revision` 和 `confirmation_basis_digest`。支持进度的客户端传 `progress=true`，轮询预检时带上前次返回的 `job_id` 即可只查处理进度。交付结果前仍核对当前授权、修订和审核依据。未声明支持进度的客户端在未就绪时收到 `503` 和 `Retry-After`。与当前任务不符或存在待重新识别的修改时返回 `409 task_revision_conflict`。
- `202` 返回排队、运行或失败状态，`completed/total` 按已处理的目标文件计数，含明确留待正式审核的文件。关闭页面不中止计算。失败后普通读取保留失败原因，明确重试使用 `POST /audit-tasks/{task_id}/precheck/retry?attempt=N`，仅重排所见的失败尝试。就绪后返回 `200` 和原预检结果或 PDF。
- 受理仍独立核对文件门禁。只冻结当时已完成且输入一致的预检，不等待或重算。已有快照的轮次直接读取快照，旧轮次没有可用快照时按当前可见资料取得预检，保留原轮次记录。
- MCP 准备阶段等待预检完成后再给确认报价。失败时通过 `resolve_issue` 的 `retry_precheck` 重试。飞书项目只在受理前核对文件门禁，不调度条款预检。

## MCP 预检与待确认验收

写法遵循[现网验收](../../tests/README.md#现网验收)。

### 经 MCP 读取同源快速预检摘要与待确认报价而不将表内预审提示展开为缺资料问题

质量工程师通过已授权的 MCP 客户端读取一个停留在待确认阶段、无文件级受理阻断且命中表内快速预审提示的审核任务，一次拿到 `ready_to_confirm` 阶段、预检阶段摘要计数与待确认报价，且 `issues` 列表不把表内字段或数值类快速预审提示误报为要求补传资料的 `missing_evidence` 问题（#437）。

- **环境与边界**：ppap-test 外部 MCP Streamable HTTP 边界 `https://ppap.icoastline.com/ppap/mcp`（OAuth 2.1 Bearer 授权，不使用内部直连函数或网页会话接口替代）；使用该任务所属企业一位已认证可读该任务的成员本人授权的 MCP 连接。
- **前提**：被验提交已在 API、Worker（含 deep）和 Web 部署生效且验收结束时未变（变了记「没证明」）；本企业已有 1 个确由 MCP `prepare_audit` 准备完成并登记在 MCP 工作流中（`task_revision >= 1`，不可用网页新建的 `external` 待确认草稿替代）、停留在待确认阶段、无文件级受理阻断（`B01`～`B03`）、无无文字层文件提示（`SCAN`/`READ`）及缺件/异号 `supply` 提示、且至少 1 份被审文件命中纯表内字段或数值类快速预审提示（同时绑定规则含零模型未核实条款）的脱敏任务；记下操作前该任务状态、修订号与本企业 `/usage` 已用点数。现网无满足条件的既有 MCP 待确认任务时记「没证明」（若需准备前置样本，须另经负责人单独批准在本次只读验收前对获准脱敏飞书文件夹执行至多 1 次免费 `prepare_audit` 至 `ready_to_confirm`，准备未满足条件记「没证明」且不重跑）；本验收不触发正式送审。
- **Given / When / Then**：Given 上述成员已持有有效 MCP OAuth 访问令牌；When 经 `https://ppap.icoastline.com/ppap/mcp` 调用一次 `get_task` 读取该任务；Then 15 秒内返回成功响应，并且：
  - `phase` 为 `ready_to_confirm`，`result.quote` 给出非空 `quote_id`、`files_to_audit >= 1` 与预计点数，`next` 指向需用户明确同意后才执行的 `confirm_audit` 动作。
  - `result.stages` 中的 `precheck` 阶段 `state` 为 `completed`、`conclusion` 为 `pass`，并如实带出非零的表内快速预审提示数（`content_warnings >= 1`）与待正式审核核实条款数（`unreviewed >= 1`）。
  - `issues` 中不存在由表内字段/数值类快速预审提示展开的 `PRECHECK_*` / `missing_evidence` 条目（不向客户端索要 `add_source` 补传飞书资料）；返回文本与结构不露出内部路径或会话凭据。
- **不算完成**：绕过 `/ppap/mcp` 直接读取内部 Python `workflow.project` 或网页 `/audit-tasks/{id}/precheck` 代替 MCP 工具返回；`phase` 停在 `preparing` 或 `awaiting_decision`；`result.stages` 的 `precheck` 缺少表内预审提示计数或计数为 0；表内字段/数值类预审提示仍被逐条塞入 `issues` 并附带 `add_source`；调用触发了任何状态写入或扣点。
- **实质失败边界**：全过程只读、0 点免费，仅调用 `get_task` 1 次，不调用 `confirm_audit`、`resolve_issue` 或任何写工具；首次 `get_task` 失败、鉴权失败或返回不符合预期时当次验收记「没证明」，验收人不重试掩盖首次失败；操作前后任务阶段、修订号及 `/usage` 已用点数保持不变。
- **不证明**：文件级阻断（`B01`/`B03` 开放 `exclude` 与 `add_source`、同名重复 `B02` 仅开放 `exclude`）、无文字层文件提示（`SCAN`/`READ`）与缺关联件/异号 `supply` 提示在 `issues` 中开放 `add_source` 补资料并联动刷新 `quote_id`，以及确认提议网页签字跳转（均由前提合同与集成测试证明）。
- **证明计划**：
  - 前提（合同测试）：`packages/product/tests/test_workflow.py`、`apps/api/tests/test_mcp_tools.py`、`tests/integration/product/test_mcp.py`。
  - 预算：0 点；MCP `get_task` 只读调用 1 次，不重调。
  - 证据：被验提交 SHA；MCP `get_task` 返回 `phase == "ready_to_confirm"` 布尔值；`precheck` 阶段 `state == "completed"`、`conclusion == "pass"`、`content_warnings >= 1` 且 `unreviewed >= 1` 布尔值；`issues` 中表内 `PRECHECK_*` 条目数为 0 布尔值；操作前后任务修订号不变布尔值；前后 `/usage` 已用点数差值为 0。不留访问令牌、文件名、客户原文、内部标识或个人信息。
  - 反面证据：本次 MCP 会话除 `initialize` / `get_task` 外未调用任何写工具，任务未进入 `auditing` 且未产生 `mcp_operations` 新提议，`/usage` 无新增用量记录。

## 飞书报告文档验收

写法遵循[现网验收](../../tests/README.md#现网验收)。

### 恢复网页发起的飞书报告交付

在隔离环境，由原交付人在网页报告页用同一份冻结报告操作。每个故障场景只发起一次交付，在创建、追加正文、设只读或附 PDF 时断开，重新打开弹窗核对原交付，按提示恢复一次。待确认须与仍在执行区分。无法确认文档身份、已写内容或回执时，保留未知并提示人工核对，不得自动重建、重发或覆盖他人修改。能核实时只续原交付未完成的步骤。以接收端唯一文档、四章顺序及内容、权限与逐份 PDF 指纹为准。重复文档、漏写、重复写、变更原审核或新增受理均失败。记录版本、故障点、前后状态与脱敏计数。此项验证恢复机制，不替代下述首次交付或真实平台验收。

### 交付含整包结论、问题明细与整包 PDF 附件的飞书报告文档

质量工程师在已部署的网页报告页将一轮已完成、整包及逐文件报告 PDF 均已就绪的脱敏审核交付为企业内只读飞书云文档，使飞书云文档承载与整包报告同源的四章内容（整包结论与缺失、逐文件结果、问题简表含待核对项、问题明细）并在文末绑定整包与逐文件报告 PDF（#359、#385）。

- **环境与边界**：ppap-test（`https://ppap.icoastline.com/enter-current`）已部署网页报告页经 Product API 交付至飞书云文档外部边界（飞书 Docx 正文/文件块与 Drive 公开权限设置）；使用已授予飞书文档权限的本企业成员本人网页会话。
- **前提**：被验提交已在 API、Worker（含 deep）和 Web 部署生效且验收结束时未变（变了记「没证明」），第四章「问题明细」的飞书文档输出已在前提合同测试中通过；选定一轮当前登录成员（及本企业）尚未交付过飞书报告文档、无技术错误、含至少 1 条带整改动作与原件位置的不符合项、且整包报告（由含第四章问题明细且不含旧「预检警告」列/尾项的同契约构建冻结生成）与全部被审文件单份报告均已就绪的已完成脱敏任务，记下操作前 `/usage` 已用点数与报告页显示的整包及各单份报告 12 位指纹。这是一次外部云空间写入，每次现网执行前须经负责人批准；现网无满足条件的任务时记「没证明」，不擅自新建收费审核。
- **Given / When / Then**：Given 该成员在网页报告页打开上述任务，确认顶栏可见「在飞书里生成报告文档」按钮；When 点击「在飞书里生成报告文档」并在弹窗点击「生成」确认一次；Then 60 秒内弹窗显示「在飞书里打开」链接且标明只读与各 PDF 已附上，并且从飞书外部边界核验该云文档满足：
  - 文首第一条原件指引对应整包审核报告，含整包报告文件名、「查看原件」链接及与报告页一致的 12 位指纹（形如 `以 PPAP 原件为准 · <报告文件名> · 查看原件 · 指纹 <12位指纹>`），其后按轮次顺序逐份列出各单份报告及其一致的 12 位指纹。
  - 正文依次包含「整包结论与缺失」「逐文件结果」「问题简表」（含「待核对项」子节）和「问题明细」（若有已记录的人工复核则其后有「人工复核记录」），正文各章只呈现正式条款审核计数与明细（含整包结论与缺失在内全文不出现「预检警告」字样、计数或尾节），问题明细中的整改编号、怎么改与位置同整包报告 PDF 一致，全文无「零缺失」「资料齐全」或内部标识。
  - 从飞书接口或飞书文档侧独立读回：云文档公开权限为企业内只读（`GET /drive/v2/permissions/{document_id}/public?type=docx` 返回 `external_access_entity="closed"` 且 `link_share_entity="tenant_readable"`）；文档非空文件块数量等于 `1 + 被审文件数`，首个文件块下载为有效 PDF 且 SHA-256 前 12 位与报告页整包报告指纹一致。
- **不算完成**：脱离网页直接手调 `POST /integrations/feishu/rounds/{round_id}/report`；网页按钮不可见或弹窗未给出「在飞书里打开」链接；只凭 PPAP 交付接口自报或交付人所有者视角判只读/附件通过而未从飞书边界读回核实；飞书侧只读未生效或存在空文件块/缺失附件；文首缺整包指纹或首个文件块不是整包报告 PDF；正文缺少问题明细的整改编号、怎么改或位置；同一轮重复创建出第二篇云文档。
- **实质失败边界**：经网页报告页发起 1 次签字交付，0 点不计费；若首次交付中建文档、设只读或附 PDF 任一步失败或超时未知，当次验收记「没证明」，验收人不点击重试掩盖首次交付失败。
- **不证明**：同企业第二位成员在飞书客户端打开链接的界面体验（企业内只读以飞书公开权限独立读回为准）；缺整包报告时的 `409 report_pdf_not_ready` 拦截、部分步骤失败后的分步重试、MCP 提议深链接跳转（均由合同测试证明）。
- **证明计划**：
  - 前提（合同测试）：`packages/product/tests/test_report_blocks.py`、`packages/product/tests/test_feishu_writeback.py`、`apps/api/tests/test_report_routes.py`、`tests/integration/product/test_feishu_writeback.py`（均须在被验提交通过，覆盖四章正文含问题明细）。
  - 预算：0 点；网页报告页触发飞书云文档交付 1 次（在交付人云空间新建 1 篇企业内只读文档），不重调。
  - 证据：被验提交 SHA；网页「在飞书里生成报告文档」与「在飞书里打开」可见布尔值；飞书侧独立读回 `external_access_entity="closed"` 且 `link_share_entity="tenant_readable"` 布尔值；飞书非空文件块数（等于 `1 + 被审文件数`）及首个文件块 PDF 的 12 位 SHA-256 与报告页整包指纹一致布尔值；四章标题齐全及问题明细的整改编号、怎么改与位置同整包 PDF 一致布尔值；前后 `/usage` 点数差值为 0。不留云文档链接、token、文件名、内部标识或客户内容。
  - 反面证据：未绕过网页直接调用 `POST /integrations/feishu/rounds/{round_id}/report`；该轮仅产生 1 篇飞书报告文档且飞书文档块中无空文件块或重复文件块；`/usage` 无新增用量记录。

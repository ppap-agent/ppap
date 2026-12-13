# PPAP 飞书项目插件

将资料放入工作项的原生附件栏，按已选标准审核，再在同一工作项查看结论、位置、整改意见、核对项和未审范围。换件后重新送审。飞书项目负责表单、权限和流转。参见[业务约束](../../docs/adr/0003-meego-agent-driven-ppap-flow.md)及[开发 SOP](AGENTS.md#开发-sop)。

## 入口

| 入口 | 谁用 | 做什么 | 本地入口 |
| --- | --- | --- | --- |
| [插件配置（Configuration）](https://project.feishu.cn/b/helpcenter/1p8d7djs/2vwtbynb) | 空间管理员 | 按工作项类型选择标准、映射附件栏并核对写回字段 | `src/features/configuration/index.tsx` |
| [表单控件](https://project.feishu.cn/b/helpcenter/1p8d7djs/kui20z6a) | 有权使用该工作项的人 | 核对资料范围和点数，发起审核，在原工作项读回结果 | 网页 `src/features/ppap_node/index.tsx`，移动端 `src/features/ppap_node/mobile.tsx` |
| [导航页（Page）](https://project.feishu.cn/b/helpcenter/1p8d7djs/cgz5y882)「PPAP 批准计划」 | 空间管理员 | 批准用点，核对等待受理和待写回结果 | `src/features/approval_plan/index.tsx` |

PPAP 后端地址在 `src/shared/config.ts`。飞书项目托管插件资源。工作项控件和批准计划使用 `JSSDK.utils.getAuthCode()` 换取只在内存保留的插件会话，配置页每次用新的授权码。服务端按本人权限读取工作项及附件。配置、受理、用点和写回见 [API 合同](../api/README.md#飞书项目)。

## 平台规则与查证方法

核对能力时查官方原文和目标版本的 SDK 声明。用实际身份和客户端核对入口、操作权限、结果和故障恢复。

- 工作项权限须同时满足插件权限、空间安装和本人权限。服务端使用插件凭证及 `X-User-Key`，并加 `x-auth-mode: 1` 严格校验读权限。 [权限管理](https://project.feishu.cn/b/helpcenter/1p8d7djs/5bkub0oc) · [鉴权模式](https://project.feishu.cn/b/helpcenter/1p8d7djs/x7bjo7aw)
- 按实际加载的资源区分网页端与移动端。移动端须同时登记网页端资源。用实际账号核对控件、原附件栏和结果字段的可见性。 [表单控件](https://project.feishu.cn/b/helpcenter/1p8d7djs/kui20z6a) · [容器尺寸](https://project.feishu.cn/b/helpcenter/1p8d7djs/l1uyfrwa)
- 宿主渲染的提示、确认和导航按实际客户端核对。插件主题和反馈的实现见 [mount-entry](src/shared/mount-entry.tsx) 和 [feedback](src/shared/feedback.ts)。

用官方 CLI 检索时，先登录。结果可能截断，打开原文确认适用条件。

```sh
lpm ai docs --site-domain https://project.feishu.cn --format json "x-auth-mode 强制鉴权"
```

## 部署

默认插件及客户自建插件使用同一份源码。页面从资源地址的 `/pkg/<插件 ID>/` 取插件 ID，PPAP 用对应凭证调用飞书项目。

### 1. 建插件（每个企业一次）

1. 由有权限的企业成员在开发者平台创建企业插件，保管插件 ID 和 Secret。
2. 按[入口](#入口)登记资源。将当前插件的资源 ID 和对应入口填入未入库的 `plugin.config.json`。网页端和移动端单独登记，未开通的资源省略。 [配置示例](plugin.config.example.json)
3. 在权限管理申请读取人员、空间、工作项类型、字段定义、工作项和附件的权限，以及创建字段、更新字段选项和更新工作项字段的权限。动态登记还需读取租户信息及安装清单。在目标空间安装或更新后，用实际身份核对。
4. 订阅工作项「修改字段」（1009）。回调地址用部署的 API 地址加 `/integrations/meego/events`，事件 token 同步到 API 配置。字段变更提示 PPAP 重读工作项，确认审核依据变化后作废旧结论。 [监听事件](https://project.feishu.cn/b/helpcenter/1p8d7djs/lvojfwht)

### 2. 构建与发布

```sh
cp plugin.config.example.json plugin.config.json   # 填入这一份插件的 ID、Secret 和已配置构成各自的 resourceId；该文件不入库
npx -p @lark-project/cli@2.9.1 lpm start          # 本地调试，需要信任 CLI 生成的本地根证书，并允许浏览器访问本地网络
npx -p @lark-project/cli@2.9.1 lpm login --site-domain https://project.feishu.cn   # 首次发布前登录一次（浏览器授权），凭据存在 ~/.lpm
npx -p @lark-project/cli@2.9.1 lpm release --source-type remote   # 构建并上传产物，输出产物版本
npx -p @lark-project/cli@2.9.1 lpm publish --artifact-version <产物版本> --release-notes "<中文说明>"   # 创建并上架新版本
```

CLI 使用固定版本。`lpm publish` 不传 `--project-key` 时沿用上一版的使用范围（指定空间）和插件商店设置（不上架），版本号自动加一；它只支持手动升级，发布后由空间管理员在插件管理里点“更新插件”。配置里的 `app_type` 须为 `normal`。在开发者后台手工建版本时，发布为“企业插件”，插件商店“不发布”，已安装版本选“自动更新”；建好后在版本详情核对**产物版本**，选错会把插件退回旧构建。新版本通常几分钟后生效，可看插件 iframe 地址里 `/pkg/<插件 ID>/<编号>/` 的编号确认。

同一个工程目录给每一份插件各发一次：`plugin.config.json` 指向当前要发的那一份，另一份的配置放在同目录的 `.plugin.config.json.keep`（同样不入库），发之前打开核对 `pluginId`，拿错会把点位或版本推到另一份插件上。`plugin.config.json` 里只留[入口](#入口)表里的资源，开发者后台已删除的资源也从这里删掉。CLI 有四处会动本地文件，发布前后要收拾：

- `lpm update --source-type=local` 推送点位后，会把 `plugin.config.json` 里新资源的入口改成它生成的模板路径，并生成 `src/features/<resourceId>/` 模板目录：把入口改回[入口](#入口)表里的本地入口，删掉模板目录。
- `lpm update` 拉取点位时先把代码模板下载到 `.template/`，正常结束时自己删掉，中途失败会留下：不入库（已在 `.gitignore`），直接删掉。
- 推送点位留下的 `point.config.local.json` 不入库；`lpm check diff` 要读它，发布完再删。
- `lpm publish` 成功后会清空 `.lpm-cache/`，要留的东西不要放在里面。

联合发布先核实后端版本和会话、配置、摘要、明细、提交及批准接口，再发布对应插件并更新目标空间。只变更客户端时核实与已部署接口兼容。按[移动端控件说明](https://project.feishu.cn/b/helpcenter/1p8d7djs/kui20z6a)核对移动资源未配置概览尺寸和高度，避免内容无法滚动。按加载资源区分客户端，不按 UA 推断。按[空间设置](#4-空间设置)和[验收](#5-验收)读回版本、权限和结果。客户和 UAT 空间由各自管理员配置。

### 3. 登记空间

现网在 `/ops` 的「飞书」组配置，本地开发用仓库根目录未入库的 `.env`。现网配置保存后由进程重新加载。 [配置与模型来源](../../deploy/tke/README.md#配置与模型来源)

- `PPAP_MEEGO_PLUGIN_ID` 和 `PPAP_MEEGO_PLUGIN_SECRET` 是默认插件凭据。`PPAP_MEEGO_PLUGINS` 是其他插件的凭据，格式为插件 ID 到 Secret 的 JSON 对象。
- `PPAP_MEEGO_EVENT_TOKENS` 按插件 ID 配置事件验签 token。插件启用时配置的宿主域加入 CORS。
- `PPAP_MEEGO_CONFIGURATION_INSTALLATIONS` 是插件 ID 到空间登记列表的 JSON 对象。每条登记包含 `meego_tenant_key`、`project_key` 和付点的 `ppap_tenant_key`，可用 `work_item_type_keys` 限定类型。静态登记省略类型时，允许空间管理员配置该空间的可用类型。同一插件下每个空间只登记一次，每个飞书项目租户只对应一家 PPAP 企业。企业必须符合 `PPAP_CURRENT_TENANT_ALLOWLIST`。

运营人员可用 `python -m product.meego_installations verify` 核对已有插件的新空间。命令仅读取本进程的环境配置。运行前按部署的受控方式提供有效的 API 数据库配置、插件凭据和企业许可。进入 API 容器不会取得服务进程从 `/ops` 加载的凭据。用标准输入提交 JSON，包含 `plugin_id`、`installation` 及在职空间管理员的 `admin`。动态登记的 `installation.work_item_type_keys` 必须明确列出允许的类型。核对同时检查管理员身份、类型、付点租户和实际安装。 [租户信息](https://project.feishu.cn/b/helpcenter/1p8d7djs/x86fpblb) · [安装清单](https://project.feishu.cn/b/helpcenter/1p8d7djs/32vaett2)

- `enable` 使用同一输入，核对后启用。空间管理员再配置类型、字段及用点授权。
- 停用前完成在途审核并撤回有效批准。`disable` 使用 `plugin_id` 和 `installation`。停用优先于静态登记，重装后须重新核对并启用。新登记的会话和审核以启用时间为界。
- 动态登记在实际访问和后台执行时重查安装。安装事件只触发核对。接口错误时等待恢复。卸载后重装须由运营人员核对登记状态。

### 4. 空间设置

1. 安装或更新插件。在目标工作项类型的原生表单放置附件栏、审核控件和结果字段，用审核人员身份核对实际加载的控件。验收使用空白类型「PPAP 资料审核」。
2. 在插件配置选择工作项类型和审核标准，核对建议的附件映射后保存。每个被审类型使用一个原生附件栏。图纸、采购件质量计划和偏差认可汇总清单等可作为比对资料。一个栏只能有一种用途。未映射的栏只计未审范围。复合字段内的附件与富文本内的图片不进入审核。
3. 核对三个写回字段。需要时在配置页补齐，核对飞书返回的实际字段和选项。为执行写回的管理员授权编辑，为预期读者授权阅读。
4. 在「PPAP 批准计划」核对企业点数及单次、工作项或空间授权。每份被审资料计 500 点，同栏相同内容去重，比对资料免费。修改许可上限保留已用量。

| 字段 | 类型 | 对接标识 | 用途 |
| --- | --- | --- | --- |
| PPAP 审核结论 | 单选 | `ppap_conclusion` | 显示符合、不符合或待审核 |
| PPAP 审核意见 | 富文本 | `ppap_opinion` | 显示本轮进度、审核结果和整改意见 |
| PPAP 核对项 | 富文本 | `ppap_checks` | 显示有权读者可见的待判断内容 |

要将明确对应单份原件的整改意见写到附件栏旁，可添加原生富文本字段，别名为 `ppap_fix_` 加原附件栏的完整字段 ID。配置该栏读者时核对其原件和意见阅读权限。长记录在原生字段标出未列数量，完整明细从工作项控件读取。

### 5. 验收

#### 按一组资料发起审核并就地整改

目标是让有权使用资料的人在同一个飞书工作项中拿到完整结果。客户业务流程由飞书管理。审核只需要已登记的空间、已配置的工作项类型、附件来源及用途、审核标准和用点授权。

**准备**。在授权测试空间使用空白工作项类型。只放原生附件栏、审核入口及所需的结果字段。确认插件产物、服务版本、原件可读范围、标准、字段、余额和授权上限。用已知的脱敏合成件，记录工作项状态和用量基线。未确认环境、权限或费用时不送审。

**操作**。本人在原表单放入一份资料，核对范围和费用，发起一次审核后离页。重新打开原工作项，核对结果和原件。替换该附件，核实旧结论失效，再明确发起一次审核。每次最多一份、500 点。回执未知先查原请求和账目，不重复点击来制造成功。

**通过**。两次均能读回对应输入的结论、范围、逐条意见、位置、整改要求和可见的核对项。长内容与交叉引用可以完整查看。原生字段与可见结果一致。每次只受理和计点一次。只换件、打开页面或重放写回事件不计点。没有插件办理节点、代签、回滚或额外通知。未读到结果、仍在排队、写回未确认均不能证明完整交付。核实拒绝访问后无旧明细，技术失败不伪造结论。

**证据边界**。记录环境、时间、版本、受理数、计点、实际可见结果及工作项变化。只保存脱敏差异。一个身份和一种标准的验证不能代替多身份、不同标准、客户环境或已授权的自动触发验收。

#### 视觉验收

按[开发 SOP](AGENTS.md#开发-sop)检查对应 Story。从实际入口记录候选版本、身份、客户端、配置、窗口和宿主分配的可用尺寸。首屏和完整任务都要看。检查本人可办与不可办、加载、空数据、长内容、部分成功、重试和失权。分别核对原生区域和插件内容。用同前缀长文件、长字段名、长意见、多文件和多判断项验证可辨认性。

覆盖宽、中、窄容器及同一窗口连续重排。布局改变操作路径时按对应宽度重走。手机使用真实宿主和真机，桌面缩窄只证明网页表现。写入遵守 Story 预算。独立评审和最终读回分别记录预期、实际操作及结果，附脱敏整页和必要局部证据。缺口和实测结果放在 Issue 或 PR，不留凭据、签名链接、客户原文或个人信息。

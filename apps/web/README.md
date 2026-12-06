# Web Client

桌面浏览器与飞书 H5 使用同一个 PPAP 产品客户端（React + TypeScript，源码在 `src/`），桌面宽度（1280px 及以上）与窄屏（含飞书手机端）共用一套界面，窄屏做法见下文「窄屏不另起一套」；手机端只承诺在飞书内打开。不提供 PWA 或离线缓存。数据只通过 Product API 读取；JSON 类型由 OpenAPI 生成（见下文[接口类型](#接口类型)）。产品地址以 `src/audit/routes.ts` 为准；Docs-addon 的 `/addon` 宿主适配进入同一产品 API。

## 运行

在本目录运行 `pnpm install --frozen-lockfile`、`pnpm dev` 或 `pnpm build`。isolated-dev 的构建与启动见 [deploy/isolated-dev](../../deploy/isolated-dev/README.md)。开发服务器在 4173 提供本地生成的 runtime-config，并代理业务 API；Docker 构建运行同一套类型检查与 Vite 构建，将产物交给 nginx。

`pnpm typecheck`、`pnpm test`、`pnpm lint` 与 `pnpm build` 是前端合并门槛。页面直接使用 `src/components/ui` 中的 shadcn/ui 源码组件和 Tailwind v4 主题；`src/components/*.tsx` 只放 PPAP 共用的组合（加载提示、折叠、分页等）。跨栈浏览器路径由仓库根目录的 Python Playwright（`tests/e2e`）执行。

## 接口类型

FastAPI 的 OpenAPI 是 Web JSON 形状的唯一权威；在 `apps/web` 运行 `pnpm api-types` 生成 `src/generated/openapi.ts`，CI 拒绝差异。生成物只拥有类型，重试、文案、缓存和视图状态手写。没有运行时操作的界面合同标 `x-contract-stage: ui-draft`。

## 原件预览

PDF、图片直接预览；Office 格式可连接独立 OnlyOffice DocumentServer 只读查看，未配置或不可用时提示重读，下载入口取决于宿主能力。部分原件事实确认入口可直接在浏览器读支持的 Office 格式。本地可叠加 `deploy/isolated-dev/onlyoffice.yaml`，用同一个随机 `PPAP_ONLYOFFICE_SECRET` 启动 API 和 DocumentServer：

```sh
export PPAP_ONLYOFFICE_SECRET="$(openssl rand -hex 32)"
docker compose -f deploy/isolated-dev/compose.yaml -f deploy/isolated-dev/onlyoffice.yaml up -d --wait
```

DocumentServer 仅绑定本机 8082；生产需使用受信任的 DocumentServer、HTTPS 和独立密钥，不直接沿用此 overlay。

## 飞书授权

登录一次请求应用已开通的全部用户身份权限（`product.feishu.USER_SCOPES`，飞书内 H5 登录范围见 `hostLogin.ts`）：飞书只授予授权页上请求过的权限，漏一项，之后首次授权的人就都没有它。缺授权（飞书 99991679）的旧登录在报告文档、选飞书文件和上传到个人飞书时得到「重新登录飞书」。Cookie 与数据库会话上限 12 小时；会话内的飞书 access token 由 API 刷新，日志不输出凭据。

云文档插件（`/addon`）运行在飞书文档的内嵌框架里，浏览器不会带上本站 Cookie：它用 `POST /login/feishu/addon` 换取 2 小时的 Bearer 会话（只存在内存里，不能当作 Cookie 使用），页面的脚本、样式和 `runtime-config.json` 都从 `/addon/` 下加载。

## Boundary

产品业务状态和授权由 Product API 提供；飞书原生选择器和获授权的文档预览按各自入口加载。它不能调用 Worker、直接访问数据库、持有对象存储管理凭据、建立第二套业务台账，或嵌入服务端 Feishu / Partner AI Secret。

## 前端规则

- **设计依据**：以当前确认的设计稿为准，文案与设计稿一致。参考外部组件或示例时读它的源码并复制改写，不看截图仿制。
- **视觉值只有一个来源**：颜色、字体、圆角只改 `apps/web/tokens/`，`design.md` 的头部和运行时主题都由它生成，不手改；做法见 [tokens](tokens/README.md)，改页面按 [product-design-loop](../../.agents/skills/product-design-loop/SKILL.md)；委派时点名该技能，并在构建镜像里验收。
- **数据先找后端**：页面要的数据，先在现有接口和字段里找；找不到才用已有读取推导，最后才加后端。同一概念全站只有一个定义。
- **不给用户看内部信息**：内部 ID、诊断码、内部编号、命令、脚本内容、路径、日志原文都不显示，确需保留的放进补充信息（悬停提示，触屏上点按展开）。用户自己提供的内容（如上传的文件名）可以显示。
- **不让用户思考**：每屏一个主任务，每个区域只有一个主操作；同一信息只出现一次（标题、表头、徽标、面包屑之间不重复）；用用户的词命名，不用实现层面的术语。
- **等待与空态**：加载状态要有可见文字，不能先显示 0、— 之类的假值；长任务显示实时进度，进度窗口有上限，不刷屏。
- **折叠**：用显式按钮加计数，不用 `<details>`。名称被截断时，必须能看到全名（悬停提示，触屏上点按展开或换行显示）。
- **可访问名称**：控件的可访问名称只放主名称；状态、数量、说明通过 `aria-describedby` 作为描述提供。
- **一套界面**：替换时直接删除旧页面和旧组件，旧链接跳转到新页面，不保留新旧两版。唯一例外是页面外壳按打开位置区分：浏览器里是左侧导航，飞书客户端里是顶部导航；视觉值、组件和页面内容只有一套（见 design.md「Page Frame」）。
- **窄屏不另起一套**：窄于 1280px（含飞书手机端）与桌面共用同一套路由、接口、数据和页面组件，不建手机专用页面或路由。屏幕宽度只由少数布局组件处理，优先用 CSS 断点：外壳的多栏和逐级进入（当前显示哪一栏由网址参数决定）、列表（列定义只写一次，宽屏显示为表格，窄屏显示为卡片）、弹窗（窄屏全屏或底部弹出）、补充信息（点按展开，不依赖悬停）。业务组件里不判断是不是手机。对应实现：外壳在 `src/audit/intake.tsx`（窄屏的「审核」是 `/tasks` 任务列表页），列表用 `<Table stack>` 并给单元格 `label`/`lead`，分栏用 `ResizablePanelGroup`（窄屏自动上下排列），弹窗用 `Dialog`（手机宽度全屏），补充信息用 `Tooltip`（非按钮触发时点按展开）；只有这些布局件读 `src/components/narrow.ts`。某些功能手机上没有（如本地上传、浏览器下载），按宿主能力判断（`src/host.ts`），不按宽度判断。
- **验证**：先读代码判断交互，截图只做对照，不要反复刷新去截加载态；看效果时用真实构建产物，在实际运行的应用里检查；预览台和 fixture 不能作为验收依据。

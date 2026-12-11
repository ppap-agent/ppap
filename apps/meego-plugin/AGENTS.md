# 飞书项目插件：怎么开发

改 `apps/meego-plugin` 之前，先读本文件和[插件说明](README.md)。插件说明讲入口、身份、写回和已核实的平台规则。产品形态以 #389、#388 为准；资料递交和评审这一段的行为以 [ADR 0003](../../docs/adr/0003-meego-agent-driven-ppap-flow.md) 为准。

## 先从角色要办的事出发

设计任何界面或写回物之前，先写清楚供应商、SQE、空间管理员各自在这一步要办成什么，再判断最少需要看到什么、点什么。说不出为谁、解决什么的元素不做。画面和写回物的设计与审核标准见[设计说明](DESIGN.md)。

## 界面用飞书项目自己的组件

可以画界面，但组件按下面的顺序找，前一层有合适的，就不用后一层：

1. **宿主组件**：比如 `window.JSSDK.toast`、`window.JSSDK.modal.confirm`。它们由飞书项目渲染在插件 iframe 之外，外观和原生一致。见 [modal](https://project.feishu.cn/b/helpcenter/1p8d7djs/jj1uma7o)。
2. **客户端组件库 `@lark-project/ui-kit-plugin`**：飞书项目在运行时注入给插件。
   - 分两类：基础组件（如 Popover），业务组件（如人员选择 UserSelect、工作项选择 WorkItemFinder）。
   - 网页端从 `@lark-project/ui-kit-plugin` 引入，移动端从 `@lark-project/ui-kit-plugin/mobile` 引入。类型包装成 devDependency。
   - 见[使用客户端组件库](https://project.feishu.cn/b/helpcenter/1p8d7djs/aa6btca8)和[客户端官方示例插件](https://project.feishu.cn/b/helpcenter/1p8d7djs/g75kawcq)。
3. **Semi Design（`@douyinfe/semi-ui`）**：飞书项目本身就是基于 Semi 搭的。用法按官方的 [Semi 设计规范](https://project.feishu.cn/b/helpcenter/1p8d7djs/3tobqluh)，拼法照飞书项目自己的页面：
   - 列表用 Table，键值用 Descriptions，设置用 Form；
   - 空态用 Empty，成功反馈用轻提示；
   - 不要用一串标题加段落把页面排成文档。
4. **自写 CSS 只管布局**：颜色、字号、间距用 Semi 变量（`--semi-color-*` 等），跟随宿主的主题和深浅色。

能用飞书项目的字段、视图、待办、评论、流转条件表达的东西，不在插件里另画一份。

几条已经踩过的：

- 网页条目表按文件折叠用 Semi Table 的 `groupBy`、`renderGroupSection`、`clickGroupedRowToExpand`，不用 Collapse。Table 默认分页，会把一组拆到下一页，一定写 `pagination={false}`。手机整页没有表格，每份文件一个 List，要收起时用 Collapse 按组收起。
- 网页端节点控件的宽度不随窗口自适应（约 888px）；高度随 body 变（[客户端容器的自适应机制](https://project.feishu.cn/b/helpcenter/1p8d7djs/l1uyfrwa)），但宿主给控件框写了 `max-height: 800px`，超出时整框滚动，SDK 也没有设高度的接口（2026-12-11 在演示空间读到）。窗口 900 高时节点表单只露出约 690px，所以控件本身不超过约 640px，第一行和条目表的底边能同时看到：第一行不动，只有条目表的框在边框里上下滚动，表头留在框顶，滚到头不带动宿主页面（`overscroll-behavior: contain`）；确认的样子同理，第一行和底部的整体结果、「确认」不动，中间的内容在自己的框里滚动。长文本用 `scroll.x` 横向滚动和 Typography `ellipsis` 可展开，不缩小字号。
- 开发者后台的移动端控件不配概览尺寸：表单里只有飞书项目的「查看详情」，点开是能滚动的整页。移动端资源有自己的入口 `ppap_node/mobile.tsx`，直接画整页，不按 UA 猜，也不用 `getDisplayInfo`、`openFullScreenPlugin`；画成什么样见[设计说明](DESIGN.md)「手机」。手机效果只认真机。

## 代码在哪

节点控件在 `src/features/ppap_node/`。同一个控件放在递交节点和评审节点，是哪种样子由 PPAP 在摘要里说（`mode`），控件自己不判断。

| 文件 | 管什么 |
| --- | --- |
| `index.tsx`、`mobile.tsx` | 网页资源和移动端资源各自的入口；版式跟着宿主加载的资源走，不按浏览器猜 |
| `Control.tsx` | 进入后先换会话、读摘要并保持最新（转动中的状态每 5 秒读一次，回到页面时读，表单里的附件栏和「PPAP 审核结论」有变化时读），再按摘要选下面三种样子之一 |
| `Submit.tsx` | 提交的样子：第一行、「提交」、「放行」、退回的几项、本轮条目；提交和放行的回执丢失怎么读回 |
| `Confirm.tsx` | 确认的样子：评审节点负责人的总览、逐项表态、补一项、整体结果和「确认」，以及点了之后的几种结果 |
| `Readonly.tsx` | 只读的样子：结论标签和一句话 |
| `Frame.tsx` | 三种样子共用的外框（网页控件或手机整页，手机的底部操作栏）和第一行 |
| `Items.tsx` | 本轮条目：网页的条目表和手机的列表，只照 `GET …/items` 画 |
| `status.ts` | 摘要怎么变成第一行：提交的样子按先后取哪个状态、只读的样子说哪句话、要不要继续刷新。不引入运行时依赖，Node 测试直接加载 |
| `review.ts` | 确认表单的计算：整体结果取最严的一项、还缺什么、能不能点「确认」、发给后端的内容、点之前的预告。同样不引入运行时依赖 |

配置页在 `src/features/configuration/`：

| 文件 | 管什么 |
| --- | --- |
| `index.tsx` | 就绪清单，读取、补齐字段和保存的流程，五项手动说明的原文 |
| `Tables.tsx` | 客户下拉和两张表（文件放在哪个栏、评审结果写到哪） |
| `settings.ts` | 页面上的草稿和保存的设置怎么互相换算，以及保存前在本地查出的问题（一个栏选了两次、三种结果选了同一个选项、原来选的栏找不到了） |

批准计划在 `src/features/approval_plan/`。几个入口共用的在 `src/shared/`：调 PPAP 后端和把拒绝原因说成白话（`ppap.ts`）、宿主的轻提示和确认框（`feedback.ts`）、从宿主取当前工作项（`host.ts`）。界面上的句子改了，同步改[设计说明](DESIGN.md)里对应的表。

## 查平台能力

- 用 `lpm ai docs --site-domain https://project.feishu.cn "<问题>" --format json` 查，用法见插件说明「平台规则与查证方法」。结果缓存在 `.lpm-cache/mcp/`。
- 检索片段可能被截断，比如脚本模式支持哪些客户端接口。遇到截断，打开返回的链接读全文，不凭片段推断。

## 验收

- **类型检查**：在本目录运行 `npx --yes -p typescript@5.6.3 tsc -p tsconfig.json --noEmit`。
- **测试**：宿主界面测试在 `tests/host_ui.py`，前端单测是 `tests/*.test.mjs`（`submit-status.test.mjs` 对 `status.ts`，`review.test.mjs` 对 `review.ts`）。只跑受影响的。
- **实际看效果**：在演示空间的真实飞书项目里看，网页宽度 1440 和 900 都要看。
  - 演示空间：「PPAP 插件开发测试」`/ppap-plugin-dev`，「显然恒动-Megoo项目」`/evermoion`。
  - 手机端要用真机看。
  - 不动联电的空间和它的配置。
- **发布**：只改插件时，本地类型检查通过就可以发布，但发布前要负责人说「确认发布」。流程见插件说明「构建与发布」。

---
name: pdf-to-excel-optimization
description: 在 PPAP 中诊断并优化 PDF 到工作簿的转换，定位页分组、表区、字符与单元格归属、跨页拼接、生成表和原件定位的差异；通过同业务内容的配对及独立反例验收。适用于转换问题，不用于决定质量条文、匹配政策或参考真值。
---

# PPAP PDF 转表优化

目标是把原件业务事实和原件位置可靠地带到工作簿，不是让 PDF 与 Excel 的输出标签一致，也不是重做视觉版式。承接旧仓 [PDF Excel Optimization](https://github.com/ppap-agent/ppap-agent/tree/main/.agents/skills/pdf-to-excel-optimization) 的根因定位、小步验证和删除验证方法；执行只用 PPAP 当前入口，不复用旧仓命令、目录或固定基线。

## 先确认边界

- 先读适用仓库说明及直接相关测试。锁定原件字节、批次角色、调用方、实际 `PdfSpec` 和已选的转换路径。对照文件只有在确认为同一版本、同一业务内容时才是配对。同名不够；没有匹配文件，就用可回查 PDF 区域和已知预期的合成反例，别装成有配对。
- 先核原始页面和未经过 checker 的工作簿。若生成表和原件事实已对上，问题在调用方，回 [audit-checker-optimization](../audit-checker-optimization/SKILL.md) 追字段绑定、条款或报告。字段别名和业务裁定回 [audit-context](../audit-context/SKILL.md)。不能用 checker 补猜漏掉的单元格。
- 原生 PDF 文字与可用结构优先；只有关键文字位于图像中且原生读不到，才在已有获准路径上对相关页或区域 OCR。打不开、未形成可用网格和确实没有表是不同状态。保留部分转换、分表和错误诊断，不把空结果当作缺失证据或让模型自行补表。

## 把差异追到第一次损失

| 分歧 | 先查的证据 | 修复归属 |
|---|---|---|
| 页组、表区、节标题或分表不对 | 原件页范围、所用分组与区域规格、生成表名和分组诊断 | 已有文档类型的 [`PdfSpec`](../../../packages/documents/src/documents/pdf/spec.py) 与 [预设](../../../packages/documents/src/documents/pdf/presets.py)；不为单一供应商改全局默认 |
| 文字落错单元格、丢列、合并格结构不对 | 相关原件坐标与文字 span、行列分带、赋值结果、输出单元格 | 抽取与网格；按 [服务入口](../../../packages/documents/src/documents/pdf/service.py) 追到所用实现，不在最终工作簿补值 |
| 续页丢行或拼表错误 | 每页独立网格 → 分组拼接 → 输出；重复表头、真实首行、后页多列分别对照 | 拼接、组装或输出层中第一次失真的位置 |
| 值正确但原件引用错 | 原件页和区域、生成工作簿的对应单元格、映射 | [原件位置映射](../../../packages/documents/src/documents/pdf/observations.py)，不能用生成页号冒充原件定位 |
| 转换内容和出处都正确 | 调用方选的对端、字段、规则版本与比较结果 | 转交 checker 优化，不改转换 |

修改前用现有 PR 或运行说明写下：目标差异、两种可能原因、能排除另一原因的观察、首个出错的层、预期增加或保住的事实、不能退化的反例。只改一个可解释原因；共享逻辑要有跨版式反例。删除旧启发式前先在同一组配对上做有／无对比，能保住事实和原件位置再删。无法定位根因时先停，不用更多模板特例掩盖。

## 用 PPAP 当前入口验收

- [`documents.pdf`](../../../packages/documents/src/documents/pdf/__init__.py) 的 `extract_pdf_tables(source, spec=...)` 用于查看页与分组诊断；`convert_pdf_to_excel(source, output_path, spec=...)` 产出工作簿和提取结果。用该轮真实预设做诊断，不拿默认规格替代实际调用。要确认自动选路时，从 [`convert_pdf_to_excel_auto`](../../../packages/documents/src/documents/conversion/pipeline.py) 或实际调用方跑，而不是只验证手动指定的规格。
- 从仓库根目录，拼接影响用 `uv run --no-sync pytest packages/documents/tests/test_pdf_stitch.py`；图形保真受影响时选 [矢量图测试](../../../packages/documents/tests/test_pdf_vector_pictures.py)。这些测试可以保护跨页多列、重复标题与真正首行、生成值及原件位置，也适合增加针对性的负控。
- 只有需要验证实际审核下游时，才调用 [仓内镜像入口](../../../tests/corpus/in-app-image.sh)，按 [现行基准说明](../../../docs/rules.md) 对同一规则与配对原件运行受影响的检查。已有 [PSW 跨格式测试](../../../tests/corpus/psw/test_psw_cross_format_audit.py) 可参考其证据对齐；该测试包含受控视觉或真实视觉的不同路径，不把受控回放当作真实 OCR 成功。遵守模型、OCR 和原件发送授权。
- 先逐一确认原件事实、页／表归属、行和字段角色、生成值与定位，再看下游判定和整改。局部配对用来解释差异；未参与修复的原件、其他版式和反例用来防回归。两条路径可能一起错，同判也可能改错整改。没有真实配对或下游试跑时注明验证范围，不更新参考或基线来消除差异。

交付只报：确认的根因、改动归属、前后可回查证据、负控和未验证范围。中间工作簿与裁片留在临时目录，不提交生产数据。

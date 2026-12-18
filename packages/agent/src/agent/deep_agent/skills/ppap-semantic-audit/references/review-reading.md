# 复核时读取原件

优先使用内置只读查卷工具 `python -m agent.look`：它与宿主核对证据共用同一套加载器（`load_excel_workbook`、`printed_text`、`xlsx_pictures`、`xls_pictures`、`python-docx`），单次输出受控且会自动标明合并主格、无缓存公式、浮动图片锚点、未显示行列与扫描盲区。

## 首选：`python -m agent.look` 快速查卷

```sh
# 1. 先看结构概览（工作表行列/合并数/无缓存公式/复选框/图片数，或 PDF 文字页 vs 扫描页分布）
python -m agent.look outline "files/00-示例.xlsx"
python -m agent.look outline "files/01-示例.pdf"

# 2. 结构化扫描整张工作表（列投影、区分合并从格与无缓存公式的精准判空、唯一值分布、逐行公式/限值核算）
python -m agent.look scan "files/00-示例.xlsx" --sheet "PFMEA" --range A8:P200 --columns A,B,E,H,K,L --empty E,H,K --check "E * H * K = L"
python -m agent.look scan "files/00-示例.xlsx" --sheet "控制计划" --range A7:N120 --distinct G,M

# 3. 按坐标窗口读工作簿单元格（支持 --sheet '*' 一次横看多表，自动标明〔合并自 A5〕、〔复选框〕与〔图#1〕）
python -m agent.look cells "files/00-示例.xlsx" --sheet "控制计划" --range A1:N50

# 4. 跨单文件或整个 files/ 目录一次流式检索多个关键词，并同时列出无法文字检索的扫描页/图片盲区
python -m agent.look find "*" "F01R10Y776" "特殊特性" "异常处理"

# 5. 读取 PDF 指定页可见文字（与宿主 printed_text 完全一致）或 Word 段落与表格
python -m agent.look page "files/01-示例.pdf" 1
python -m agent.look page "files/02-示例.docx"

# 6. 列出或导出工作簿/PDF 内的浮动图片、印章、签名（零 LibreOffice 整本转换开销）
python -m agent.look pictures "files/00-示例.xlsx" --extract-dir pics/

# 7. 渲染 PDF 指定页或局部裁剪框为 PNG（可加 --grid 叠加 A1..J10 定位网格）
python -m agent.look render "files/01-示例.pdf" --page 3 --dpi 150 --grid -o page-3.png
python -m agent.look render "files/01-示例.pdf" --page 3 --dpi 300 --clip 40,100,480,290 -o detail.png
```

确需自定义脚本聚合核对时，用与宿主一致的底层库：

## Excel（.xlsx / .xlsm / .xls）

```sh
python - <<'PY'
from documents.excel import load_excel_workbook
wb = load_excel_workbook("files/00-示例.xls")   # .xls 也用它读取；得到的是缓存值
for ws in wb.worksheets:
    print(ws.title, ws.max_row, ws.max_column, [str(r) for r in ws.merged_cells.ranges][:20])
ws = wb["工作表名"]
for row in ws.iter_rows(min_row=1, max_row=15, max_col=12):
    print([f"{c.coordinate}={c.value!r}" for c in row if c.value is not None])
PY
```

- 合并单元格只在左上角有值；引用合并区域内的格子时，宿主按左上角取值。
- 公式无缓存时不猜数值。区分读取失败、原件未算出结果和原生公式错误，按本条核实结果要求。
- 大表先看表头和行数，再按需要的列扫描全部正文行，不要只看前几行就下结论。
- 工作簿内嵌图片、组合图形、内嵌 OLE 预览或图表 XML 优先从原件归档直接读取，**严禁对整本工作簿运行无范围的 `libreoffice --convert-to pdf`**：

```sh
python - <<'PY'
import zipfile
from pathlib import Path
from documents.excel.pictures import xls_pictures, xlsx_pictures
from documents.excel.visual import render_xlsx_pdf

# 1. 直接提取工作表上的图片、GroupShape、OLE 预览或 VML 图像及 (top, left, bottom, right) 锚点
for i, (anchor, raw) in enumerate(xlsx_pictures("files/00-示例.xlsx", "工作表名")):
    print(i, anchor, len(raw or b""))
    if raw:
        Path(f"sheet-pic-{i}.bin").write_bytes(raw)

# 2. 直接检查 .xlsx/.xlsm 内的原生图表或绘图 XML（零渲染开销）
with zipfile.ZipFile("files/00-示例.xlsx") as zf:
    for name in zf.namelist():
        if name.startswith(("xl/charts/", "xl/drawings/")):
            print(name, len(zf.read(name)))

# 3. 确需查看局部单元格与浮动标记的叠放版面时，必须限定单张工作表与最小 cell_range
pdf_bytes = render_xlsx_pdf(Path("files/00-示例.xlsx").read_bytes(), sheet_name="工作表名", cell_range="A1:H20")
PY
```


## PDF

```sh
python - <<'PY'
import fitz
from documents.files.printed import printed_text
doc = fitz.open("files/01-示例.pdf")
for page in doc:
    text = printed_text(page)
    print(page.number + 1, page.rect, len(text.strip()), len(page.get_image_info()))
print(printed_text(doc[2]))                         # 从第 3 页的可见文字摘录
doc[2].get_pixmap(dpi=110).save("page-3.png")       # 先看全页，确认版面、方向与各表位置
area = fitz.Rect(40, 100, 480, 290) & doc[2].rect  # 按原页定位需要复查的区域
doc[2].get_pixmap(dpi=300, clip=area).save("detail.png")
PY
```

- 用原页的最终画面核对可见文字和行列位置。隐藏文字层、被遮住的底图和透明像素不能作证。确认打码后保留未知，不移除遮挡或推算原值。
- 无文字层或只有页眉文字时查看页面图像。分开核对每张表的表头、列角色、合并区域和行边界。局部放大时对照全页，必要时改换裁剪范围查看上下文。
- 图像模糊、遮挡或行列对应不确定时，指出原页、位置及疑点。禁止借邻格补值或用计算结果倒推原文。图像观察交给内核的视觉读取算子核实。

## Word（.docx）

```sh
python - <<'PY'
import docx
d = docx.Document("files/02-示例.docx")
for i, p in enumerate(d.paragraphs, 1):
    if p.text.strip():
        print(i, p.text)
for t, table in enumerate(d.tables, 1):
    for r, row in enumerate(table.rows, 1):
        print(t, r, [cell.text for cell in row.cells])
PY
```

## 图片（.png / .jpg / .jpeg / .webp）

直接用读取工具查看图片文件。理由中写明观察位置和疑点。看不清的内容保持未知。

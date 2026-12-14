# Style Editor Neo

把 [chrisgoringe/Styles-Editor](https://github.com/chrisgoringe/Styles-Editor)（原作者已停止维护）
移植到 **Forge Neo / sd-webui-forge-classic**（Gradio 4，多 styles 文件）的简体中文版。

*An unofficial Simplified-Chinese port of Styles-Editor for Forge Neo (Gradio 4). Not affiliated with the original author.*

## 主要差异

| | 原版 | 本版 |
| --- | --- | --- |
| 平台 | A1111 + Gradio 3 | Forge Neo + Gradio 4 |
| 界面 | 英文 | 简体中文 |
| 编辑范围 | 所有 styles 混在一张表 | **一次编辑一个文件**，下拉框切换 |
| 多文件 | 靠文件名前缀 hack | 原生识别 `--styles-file`（含通配符） |
| 筛选 | 浏览器端隐藏行 | 服务端筛选（Gradio 4 表格是虚拟滚动的） |
| 备份加密 | pyAesCrypt | 已移除，备份即普通 CSV |

备份、备注、查找替换、自动排序、重名自动补 `x` 都保留。

## 安装

```bash
cd extensions
git clone https://github.com/MochizukiM/Styles-Editor-Neo
```

重启 WebUI。无额外依赖（`pandas` / `fastapi` / `gradio` 均为 WebUI 自带）。

## 多文件

Forge Neo 的 `--styles-file` 可写多次，也支持通配符：

```
--styles-file=".\styles\styles*.csv"
```

匹配到的文件都会出现在「编辑文件」下拉框里。新建的文件若不匹配该通配符，
面板会提示应该怎么改参数。

## 表格列

| 列 | 说明 |
| --- | --- |
| 排序 | 显示顺序。勾选「自动排序」后改数字会重排；保存按当前顺序写回。 |
| 名称 | 样式名。同一文件内重名自动补 `x`。 |
| 正向 / 负向提示词 | 对应 CSV 的 `prompt` / `negative_prompt`。 |
| 备注 | 存在插件目录 `notes.json`，**不写入 CSV**。 |

双击单元格编辑，改完立即写盘，旧版本存为 `<文件名>.bak`（内容没变则不写盘）。

## 操作

- **选中行**：右键，或 `Ctrl` / `⌘` + 左键（整行变橙）
- `Delete` / `Backspace` 删除选中，`D` 复制选中，`Ctrl` / `⌘` + `C` 复制单元格文本
- 工具栏另有「删除选中」「复制选中」「重新载入」

筛选在服务端完成，整个文件都参与匹配；筛选状态下编辑不会丢行。

备份：有改动时每 10 分钟一次，保留最近 60 份，存于插件目录 `backups/`。

## 已知限制

- 单元格里的换行会原样显示；编辑时无法输入换行。
- 表格虚拟滚动，选中高亮滚出视野后会丢失，选完即操作。
- 单选模式无法跨文件移动样式，需切到目标文件再新建。
- 跨文件重名不做处理（Forge 加载时后者覆盖前者）。

## 许可与声明

原作品 **Apache License 2.0**，本仓库为衍生作品，协议不变，全文见 [LICENSE](./LICENSE)。

改动说明（删除/新增/重写了哪些文件、行为上有哪些差异）见 [NOTICE](./NOTICE)。
本项目与原作者无关，未获其背书。

> 原仓库的 LICENSE 中版权人一栏仍是未填写的占位符（`Copyright [yyyy] [name of copyright owner]`），
> 本仓库按原样保留，未作改动。原仓库地址与作者为
> [chrisgoringe/Styles-Editor](https://github.com/chrisgoringe/Styles-Editor)。

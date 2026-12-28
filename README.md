
# **MindCanvas**  
### **一个离线优先、由 AI 增强的可视化知识工作台**

将思维导图、结构化知识探索与 AI 知识辅助融为一体。

[功能介绍](#-核心功能) · [快速开始](#-快速开始) · [Knowledge Copilot](#-knowledge-copilot) · [技术架构](#-技术架构)



---

## ✨ 项目简介

**MindCanvas** 不只是一个思维导图工具，而是一个帮助用户组织、理解和持续完善知识的可视化工作台。

你可以通过画布构建知识结构，通过阅读面板和大纲深入探索内容，并借助内置的 **Knowledge Copilot（知识副驾驶）**，让 AI 基于现有知识库回答问题、追溯知识依据，并提出新的知识节点建议。

MindCanvas 采用轻量化的原生 Web 技术构建，支持本地运行、离线编辑和多格式数据交换，不强制依赖后端服务。

## 🎯 核心功能

### 🧠 可视化知识组织

- 支持六种布局：向右逻辑图、双向思维导图、组织结构图、逻辑树、鱼骨图和时间轴。
- 通过节点、层级和关联线构建知识体系。
- 支持节点编辑、拖拽调整、多选与批量操作。
- 支持分支折叠、聚焦、搜索和大纲导航。
- 支持 Markdown、代码块、表格、链接和数学公式。

### 🗂️ 多知识库与导入保护

- 使用 IndexedDB 独立保存多个知识库，每个知识库拥有独立的 ID、名称、文档数据和创建/更新时间。
- 通过「文件 → 知识库管理…」（移动端位于「更多」菜单）新建、切换、重命名或删除知识库；最后一个知识库不可删除。
- 每个知识库在切换时保存并恢复自己的文档、脏状态与本次会话内的撤销/重做历史；刷新页面后恢复当前知识库，撤销/重做历史重置。
- 导入 PDF、DOCX、Markdown、TXT、OPML、XML 或文件夹时默认创建新知识库，不会覆盖或丢弃当前知识库。
- 导入 MindCanvas JSON 时可选择「创建新知识库」（默认）或「替换当前知识库」；替换前会再次确认，取消则当前知识库保持不变。
- 自动兼容迁移旧版 `mindcanvas.draft.v1` 和 `mindcanvas.autosave` 数据；仅在 IndexedDB 迁移写入成功后移除旧键，失败时保留旧数据并继续使用本地回退存储。

### 🕘 自动快照与持久化版本

- 每个知识库拥有独立的历史版本快照，严格按 `libraryId` 隔离；删除知识库时只清理该库快照，不影响其他知识库。
- 在导入前后、重要编辑前、保存后以及 Copilot 写入批次前后自动创建快照；可通过「文件 → 创建版本快照…」（移动端位于「更多」菜单）手动创建版本，记录名称、创建时间、来源与完整文档。
- 自动快照与同一知识库的最新快照按内容去重，内容相同则跳过写入；每个知识库最多保留 20 条自动快照，超出时清理最旧的自动快照。手动版本不参与自动清理。
- 快照读取或写入失败不会影响当前编辑、自动保存、撤销/重做或 Copilot 行为。
- 预留 `MindCanvas.versions` 接口：`list(libraryId?)`、`get(id, libraryId?)`、`create(name, opts?)`、`flush()`；当前仅提供基础快照存储与手动创建入口，完整的版本列表、对比和恢复 UI 尚未实现。

### 📖 知识阅读与探索

- 阅读面板：集中查看节点正文、标签、链接和子节点。
- 大纲视图：以层级结构快速浏览知识内容。
- 全文搜索：快速定位目标知识。
- 分支聚焦：围绕特定主题深入探索。
- 阅读导航：支持按照文档结构进行前后浏览。

### 🤖 Knowledge Copilot

Knowledge Copilot 是 MindCanvas 内置的 AI 知识副驾驶。

它能够理解当前知识库内容，让 AI 对话从普通问答转变为基于知识上下文的辅助探索。

**核心能力：**

- **知识上下文感知**：根据当前知识库、选中节点或指定章节组织上下文。
- **知识依据引用**：回答可引用知识库中的节点，点击引用即可返回画布定位。
- **信息来源区分**：区分知识库依据、模型补充与推测建议。
- **AI 知识创建**：根据对话提出新增子节点或同级节点的结构化提案。
- **人工审核机制**：用户可以修改、接受或拒绝提案，并在最终确认后执行写入。
- **多服务商支持**：支持 OpenAI 兼容 API，可配置 Base URL、API Key 和模型。
- **品牌识别**：内置多家 AI 服务商标识，同时支持自定义服务商名称和 Logo。

**AI 写入边界：**

Copilot 当前仅支持新增子节点和同级节点，不允许 AI 自行编辑、删除、移动已有节点。所有新增内容必须经过用户审核和最终确认，确认前不会修改知识库。

## 🚀 快速开始

### 直接运行

1. 下载或克隆本项目。
2. 使用 Chrome、Edge 等现代浏览器打开 `mindcanvas.html`。
3. 即可开始创建和管理自己的知识导图。

无需安装前端框架，无需启动后端服务。

### 启用 AI 助手

1. 点击页面左上角的 Knowledge Copilot 液态光球。
2. 打开对话面板中的 API 设置。
3. 填写兼容 API 的 Base URL、API Key 和模型名称。
4. 保存配置，即可开始 AI 知识对话。

> AI 功能需要网络连接，并取决于所配置服务商的 API 可用性、跨域策略和账户权限。

## 🔐 数据与隐私

MindCanvas 强调本地数据自主权。

- 多个知识库分别保存在浏览器本地 IndexedDB 数据库 `mindcanvas-libraries` 中；每个知识库记录包含独立 ID、名称、文档数据和时间戳。
- 历史版本快照保存在同一 IndexedDB 数据库（版本 2）的 `snapshots` 对象仓库中，以 `libraryId` 索引隔离；升级保留原有 v1 知识库数据。
- 浏览器不支持或无法使用 IndexedDB 时，知识库回退到 `localStorage` 的 `mindcanvas.libraries.fallback.v1`，快照回退到 `mindcanvas.snapshots.fallback.v1`，并保留旧版草稿键与草稿恢复提示。
- 旧版 `mindcanvas.draft.v1`、`mindcanvas.autosave` 会迁移为独立知识库；只有 IndexedDB 写入成功后才清理旧键。
- 切换知识库会清空 Copilot 当前对话、引用与待审核提案，并中止尚未完成的流式请求；Copilot 只读取当前知识库的上下文。
- 知识库支持本地编辑、导入和导出。
- 基础知识整理和阅读不需要联网。
- 使用 Copilot 时，相关知识上下文会随请求发送到用户配置的模型服务商。
- API Key 默认保存在当前浏览器标签页的会话存储中，不会写入知识库、导出内容或日志。
- Base URL 和模型配置保存在本地浏览器存储中。
- 自定义服务商品牌信息保存在本地 Copilot 配置中，不会写入知识库。
- 不会强制将知识库上传到 MindCanvas 自有服务器。

请勿向不信任的模型服务商发送敏感或机密知识。使用第三方 API 前，请阅读对应服务商的隐私政策和数据处理条款。

## 📦 导入与导出

MindCanvas 支持多种知识数据交换方式。

| 类型 | 格式 |
|---|---|
| 导入 | MindCanvas JSON（默认新建知识库，可选替换当前知识库并二次确认） |
| 导入 | PDF / DOCX |
| 导入 | OPML / XML |
| 导入 | Markdown / TXT 大纲 |
| 导入 | 文件夹（合并 `.json` 拆分文件，默认新建知识库） |
| 导出 | 自包含 HTML |
| 导出 | MindCanvas JSON |
| 导出 | Markdown 全文 |
| 导出 | Markdown 大纲 |
| 导出 | OPML |
| 图像导出 | PNG / SVG |

除 JSON 明确选择「替换当前知识库」并完成二次确认外，所有导入都会创建新的知识库，不会修改或覆盖当前知识库。导出的自包含 HTML 可以独立打开和继续使用。

## 🛠️ 技术架构

MindCanvas 采用轻量化原生 Web 技术实现。

| 技术 | 用途 |
|---|---|
| HTML / CSS | 页面结构与界面样式 |
| JavaScript | 核心交互与业务逻辑 |
| SVG | 知识画布与图形渲染 |
| JSON | 知识数据格式 |
| IndexedDB | 本地多知识库与版本快照存储（不可用时回退 `localStorage`） |
| KaTeX | 数学公式渲染 |
| SSE | AI 流式响应 |
| Python | 构建工具与自动化测试 |
| Playwright | 浏览器端测试 |

**设计原则：**

- 原生优先：不强制引入大型前端框架。
- 离线优先：基础知识管理无需后端。
- 数据自主：用户能够掌握自己的知识数据。
- AI 增强：AI 辅助理解和创建，而不是取代用户决策。
- 安全可控：AI 写入必须经过人工审核和确认。

## 🧪 开发与测试

### 环境要求

- Python 3.11+
- Chrome 或 Edge
- Playwright（浏览器自动化测试需要）

安装测试依赖：

```bash
python -m pip install playwright
````

### **运行测试**

在项目根目录执行：

```bash
python -X utf8 tools/build.py --check
python -X utf8 tools/build_katex.py --check
python -X utf8 tests/validate_data.py
python -X utf8 tests/smoke.py
python -X utf8 tests/multiselect.py
python -X utf8 tests/layouts.py
python -X utf8 tests/import_documents.py
python -X utf8 tests/libraries.py
python -X utf8 tests/snapshots.py
python -X utf8 tests/copilot.py
python -X utf8 tests/copilot_context.py
python -X utf8 tests/copilot_write.py
python -X utf8 tests/copilot_update.py
```

Copilot 常规自动化测试使用本地 Mock OpenAI 兼容服务，不等同于真实第三方模型 API 验收。

真实 DeepSeek API 测试为可选项，需要在本地配置 `DEEPSEEK_API_KEY`：

```bash
python -X utf8 tests/copilot_real_api.py
```

请勿将 API Key 提交到代码仓库。

## **📁 项目结构**

```plaintext
.
├── mindcanvas.html
├── tools/
│   ├── build.py
│   └── build_katex.py
├── vendor/
│   └── katex/
├── assets/
│   └── brands/
│       └── SOURCES.md
└── tests/
```

| 路径                | 说明              |
| ----------------- | --------------- |
| `mindcanvas.html` | 应用运行时           |
| `tools/`          | 构建与检查工具         |
| `vendor/`         | 本地第三方依赖         |
| `assets/brands/`  | AI 服务商品牌资源及来源记录 |
| `tests/`          | 自动化测试           |

## **🤝 参与贡献**

欢迎通过 Issue 和 Pull Request 参与 MindCanvas 的改进。

贡献建议：

1. 提交 Issue 描述问题或功能建议。
2. 修改前尽量了解现有实现，避免无关重构。
3. 保持项目原生、轻量和离线优先的技术方向。
4. 对界面改动检查浅色主题、深色主题和移动端适配。
5. 提交前运行相关测试，并如实说明测试结果。
6. 不要提交 API Key、个人知识库或其他敏感数据。


## License
MindCanvas is licensed under the **MIT License**.

Copyright © 2026 cnpetershen

> See the [`LICENSE`](./LICENSE) file for full license text.



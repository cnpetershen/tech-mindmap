<div align="center"

# MindCanvas

### 一个离线优先、由 AI 增强的可视化知识工作台

将思维导图、结构化知识探索与 AI 知识辅助融为一体。

[功能介绍](#-核心功能) · [快速开始](#-快速开始) · [Knowledge Copilot](#-knowledge-copilot) · [技术架构](#-技术架构)

</div>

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

- 知识库支持本地编辑、导入和导出。
- 基础知识整理和阅读不需要联网。
- 使用 Copilot 时，相关知识上下文会随请求发送到用户配置的模型服务商。
- API Key 默认保存在当前浏览器标签页的会话存储中。
- Base URL 和模型配置保存在本地浏览器存储中。
- 自定义服务商品牌信息保存在本地 Copilot 配置中，不会写入知识库。
- 不会强制将知识库上传到 MindCanvas 自有服务器。

请勿向不信任的模型服务商发送敏感或机密知识。使用第三方 API 前，请阅读对应服务商的隐私政策和数据处理条款。

## 📦 导入与导出

MindCanvas 支持多种知识数据交换方式。

| 类型 | 格式 |
|---|---|
| 导入 | MindCanvas JSON |
| 导入 | OPML / XML |
| 导入 | Markdown 大纲 |
| 导出 | 自包含 HTML |
| 导出 | MindCanvas JSON |
| 导出 | Markdown 全文 |
| 导出 | Markdown 大纲 |
| 导出 | OPML |
| 图像导出 | PNG / SVG |

导出的自包含 HTML 可以独立打开和继续使用。

## 🛠️ 技术架构

MindCanvas 采用轻量化原生 Web 技术实现。

| 技术 | 用途 |
|---|---|
| HTML / CSS | 页面结构与界面样式 |
| JavaScript | 核心交互与业务逻辑 |
| SVG | 知识画布与图形渲染 |
| JSON | 知识数据存储 |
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
python -X utf8 tests/validate_data.py
python -X utf8 tests/smoke.py
python -X utf8 tests/multiselect.py
python -X utf8 tests/layouts.py
python -X utf8 tests/copilot.py
python -X utf8 tests/copilot_context.py
python -X utf8 tests/copilot_write.py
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

Copyright © 2026 Your‑Name

> Third‑party dependencies (KaTeX, brand logo assets) follow their respective independent licenses.
> See the [`LICENSE`](./LICENSE) file for full license text.


```

**发布前提醒：** 这份 README 已经可以作为 GitHub 首页文案使用，但项目截图、许可证和第三方 Logo 许可仍需在正式公开前补齐或确认。
```

MindCanvas

一个离线优先、由 AI 增强的可视化知识工作台。

MindCanvas 将思维导图、结构化知识阅读与 AI 辅助知识创建整合在一个轻量的浏览器应用中。你可以用画布组织知识，用阅读与大纲视图深入理解内容，再通过 Knowledge Copilot 基于当前知识库提问、追溯依据，并在人工审核后将 AI 提议的新节点加入知识库。

不只是画出知识结构，也帮助你理解、连接和持续完善知识。

核心特点

可视化组织知识

- 使用节点、层级与关联线组织复杂主题。
- 提供六种布局：向右逻辑图、双向思维导图、组织结构图、逻辑树、鱼骨图和时间轴。
- 支持节点编辑、拖拽调整结构、多选与批量操作。
- 支持折叠分支、聚焦当前分支、搜索与大纲导航。
- 支持 Markdown 内容、代码块、表格、链接和 KaTeX 数学公式。

阅读与探索

- 选中节点即可在阅读面板中查看正文、标签、链接和子节点。
- 通过大纲导航在不同章节间跳转。
- 支持按文档顺序前后阅读、全文搜索和分支聚焦。
- 阅读视图与知识结构相互配合，适合整理、浏览和学习较大的知识主题。

Knowledge Copilot：知识副驾驶

Knowledge Copilot 是 MindCanvas 内置的 AI 助手。它不是独立于知识库的通用聊天窗口，而是围绕当前知识内容提供辅助。

- 基于知识提问：根据当前知识库、选中节点或用户指定章节组织上下文。
- 依据可追溯：回答可引用知识库中的节点，点击引用可定位回画布。
- 区分信息来源：尽可能区分知识库依据、模型补充与推测建议。
- AI 新增节点提案：可提出新增子节点或同级节点的结构化建议。
- 人工审核后写入：用户可以编辑、接受或拒绝提案；接受提案后仍需再次确认最终变更清单，确认前不会修改知识库。
- 服务商可配置：支持 OpenAI 兼容 Chat Completions 接口，可配置 Base URL、API Key 和模型；内置常见服务商标识，也支持自定义品牌名称与 Logo。

Copilot 的知识写入范围目前限定为新增子节点和同级节点。它不会自行编辑、删除或移动已有节点，也不会在未经用户最终确认时修改知识库。

快速开始

直接运行

1. 从 GitHub 下载或克隆项目。
2. 使用 Chrome、Edge 或其他现代浏览器打开 mindcanvas.html。
3. 即可开始创建、编辑和浏览知识导图。

MindCanvas 的核心编辑器采用原生 HTML、CSS、JavaScript、SVG 和 JSON 实现。核心页面及 KaTeX 资源内置在项目中，基础知识整理与阅读不需要启动后端服务，也不要求安装 Node.js 或前端构建环境。

使用 Knowledge Copilot

1. 打开页面左上角的液态光球入口。
2. 在 Copilot 面板的设置中填写兼容 API 的 Base URL、API Key 和模型名称。
3. 保存配置并开始提问。

Copilot 调用模型需要网络连接，并取决于所配置服务商的 API 可用性、跨域策略和账户权限。不同服务商的接口兼容性可能存在差异。

数据与隐私

- 知识库以 MindCanvas 文档数据保存，支持本地编辑、导入和导出。
- 基础画布编辑与阅读可在离线环境中使用；调用云端模型时需要网络。
- 只有在使用 Copilot 发起请求时，相关知识上下文才会随请求发送到用户配置的模型服务商。
- API Key 默认保存在当前浏览器标签页会话存储中；Base URL 和模型配置保存在本地浏览器存储中。
- 自定义服务商品牌信息保存在本地 Copilot 配置中，不属于知识库文档内容。
- 不要向不信任的模型服务商发送敏感或机密知识。使用第三方 API 前，请阅读对应服务商的隐私政策和数据处理条款。

导入与导出

MindCanvas 支持多种知识数据交换方式：

  类型  	支持内容                                    
  导入  	MindCanvas JSON、OPML/XML、Markdown 大纲    
  导出  	自包含 HTML、MindCanvas JSON、Markdown 全文、Markdown 大纲、OPML
  图像  	当前视图或全部展开视图的 PNG / SVG                  

导出的自包含 HTML 可独立打开和继续使用。具体文件读写能力会受到浏览器及本地文件访问权限的限制。

技术概览

- 运行时：单文件 mindcanvas.html
- 前端技术：原生 JavaScript、HTML、CSS、SVG
- 知识数据：JSON
- 数学公式：本地内置 KaTeX
- AI 接入：浏览器端 OpenAI 兼容 Chat Completions / SSE
- 自动化测试：Python、Playwright 与项目内测试脚本

项目刻意保持轻量：不依赖前端框架，不要求常驻后端，也不强制将知识数据上传到云端。

开发与测试

环境

- Python 3.11 或更高版本
- Playwright（浏览器自动化测试需要）
- 本机已安装 Chrome 或 Edge

安装测试依赖：

    python -m pip install playwright

如果系统浏览器未被自动识别，可通过 CHROME_PATH 指定 Chrome 或 Edge 的可执行文件。

运行测试

在项目根目录执行：

    python -X utf8 tests/validate_data.py
    python -X utf8 tests/smoke.py
    python -X utf8 tests/multiselect.py
    python -X utf8 tests/layouts.py
    python -X utf8 tests/copilot.py
    python -X utf8 tests/copilot_context.py
    python -X utf8 tests/copilot_write.py

Copilot 的常规自动化测试使用本地 Mock OpenAI 兼容服务验证请求与流式响应，不等同于真实第三方模型 API 验收。

真实 DeepSeek API 浏览器测试是可选项，需要先在本机设置 DEEPSEEK_API_KEY，再运行：

    python -X utf8 tests/copilot_real_api.py

请勿将 API Key 写入代码、测试文件、提交记录或公开日志。

项目结构

    .
    ├── mindcanvas.html          # 单文件应用运行时
    ├── tools/
    │   ├── build.py             # 默认数据构建与一致性检查工具
    │   └── build_katex.py       # KaTeX 内联构建与检查工具
    ├── vendor/
    │   └── katex/               # 本地 KaTeX 资源
    ├── assets/
    │   └── brands/              # 服务商 Logo 来源与许可记录
    └── tests/                   # 数据、界面、布局与 Copilot 测试

项目文件会随版本调整；以上结构列出主要目录，不代表完整文件清单。

参与项目

欢迎提交 Issue 反馈问题、提出功能建议，或通过 Pull Request 贡献代码。

提交前建议：

1. 说明问题的复现步骤或改动动机。
2. 尽量保持现有原生、轻量和离线优先的技术方向。
3. 对界面改动检查浅色/深色主题、窄屏布局与键盘可用性。
4. 运行与改动相关的测试，并在 PR 中如实说明测试结果。
5. 不要提交 API Key、个人知识库、敏感数据或本地环境文件。

许可证

本项目许可证信息将在仓库完成版权与第三方资源许可核查后补充。项目中的第三方依赖及品牌 Logo 资源应分别遵循其各自适用的许可证或使用条款。

# AGENTS.md

本文件是 `tech-mindmap` 的长期协作规则。开始工作前，先阅读 `README.md` 中与任务相关的章节并检查当前代码；功能、数据格式、命令和 API 的完整说明以 `README.md` 与源码为准。本文件不记录一次性任务计划，也不把规划中的能力写成已完成。

## 1. 架构与数据兼容

- 产品运行时是根目录的 `mindcanvas.html`：单文件，内联应用 CSS/JS、KaTeX 与 `#mindcanvas-data` 默认数据，必须可直接通过 `file://` 离线打开。不要随意拆分或重构运行时，不引入前端框架、打包器、CDN/远程资源或强制后端。
- KaTeX 本地资源在 `vendor/katex/`，由 `tools/build_katex.py` 内联；不要手工改写内联的 KaTeX 代码块。
- `mindcanvas.html` 必须保持恰好 3 个真实 `<script>` 元素：KaTeX JS、`#mindcanvas-data`、应用内联脚本；应用脚本体内不得出现字面量 `</script>`。
- 默认规范数据是 `tech-mindmap.mindmap.json`，由 `tools/build.py` 规范化并注入 `#mindcanvas-data`。修改默认数据后必须重新运行构建；不要直接编辑 HTML 里的内嵌 JSON，否则 `--check` 和静态校验会判定过期。
- 文档顶层仍然是 `format`、`version`、`meta`、`layout`、`root`，以及可选的 `relations`（`getData()` / 保存时规范化补全空数组）。`layout` 合法值为 `right`、`mindmap`、`org`、`logic`、`fishbone`、`timeline`；缺失、旧式对象、非字符串或未知值按 `mindmap` 兼容处理。
- 布局切换只修改 `doc.layout`（计入撤销栈、标脏并 `fit()`），不得改写节点树、`side`、`time`、`relations` 或自定义字段。不要为纯展示需求随意新增持久化字段或节点类型；节点上的未知/自定义字段必须通过导入、布局切换和 `MindCanvas.getData()` 原样保留。
- 维持 `window.MindCanvas` v2.0 公开 API 兼容：`version`、`load`、`getData`、`getState`、`toMarkdown`、`toMarkdownFull`、`toOpml`、`getLayout`、`setLayout`、`fit`、`exportSVG`、`exportHTML`、`select`、`focus`、`exitFocus`、`toggleOutline`、`stepReader`。`getData()` 返回文档数据，不混入 UI 状态。
- 维持 `postMessage` 协议兼容：`mindcanvas:load` 加载文档，`mindcanvas:get` 回复 `mindcanvas:data`，文档变化时向父窗口发送 `mindcanvas:change`（数据来自规范化序列化结果）。
- 数据结构、API、导出或兼容行为发生变化时，同步更新 `README.md` 与对应测试，避免文档和实现漂移。

## 2. 协作与工作区

- 修改前先查看相关实现、数据格式、现有测试和工作区状态；优先定位并扩展现有功能，做最小充分改动，不要基于猜测另起一套实现。
- 在当前仓库/工作区继续工作。不要擅自切换或删除分支、`reset`、`clean`、覆盖或回滚用户改动。
- 如果目录不是 Git 仓库，不要为了审计擅自执行 `git init`；如实说明无法检查 Git 差异。
- 保留用户已有的功能改动和自定义数据；发现既有失败、未提交改动或生成物差异时，先判断来源，不要用覆盖方式“修复”。

## 3. UI、主题与响应式

- 开发或修改任何 UI 前，必须先审查 `mindcanvas.html` 的现有 DOM、CSS 变量与组件、`:root` / `[data-theme=dark]` 主题、浮层 `z-index` 与层叠上下文、`@media` 响应式规则，确定复用对象和层级位置后再写样式。不要直接叠加覆盖样式，也不要任意提高 `z-index` 抢占现有菜单、面板、对话框或 Toast。
- 使用现有 CSS 变量（如 `--font`、`--bg`、`--dot`、`--panel`、`--border`、`--text`、`--text-2`、`--card`、`--accent`、`--accent-2`、`--hover`、`--shadow`、`--rel`），同时适配 `:root` 浅色主题和 `[data-theme=dark]` 深色主题；不要把颜色硬编码成只适合单一主题的值。
- 复用现有 `.glass` / `.bar` 及 `#toolbar`、`#zoombar`、`#reader`、`#outline`、`#inspector`、`#menu`、`#layoutPop`、`#multibar`、`#modal`、`#moveModal`、`#toast` 等组件模式；新增面板和对话框时沿用现有的层级、圆角、玻璃背景、阴影与交互方式，并保留必要的 `role` / `aria` / 键盘关闭能力。
- 不得引入独立设计系统、UI 框架或远程资源，也不得用通用 AI 聊天模板（如整页聊天布局、独立侧栏或第三方聊天组件的默认皮肤）覆盖 MindCanvas 现有界面风格；新界面必须与现有页面保持同一套视觉和交互语言。
- 新功能必须同时验证桌面和移动端。修改工具栏、面板或浮层时回归现有响应式规则（当前断点为 `1180px`、`1024px`、`980px`、`820px`、`600px`：例如桌面专属按钮在窄屏收进「更多」，阅读面板在窄屏切换为底部面板）。不要臆造新断点或破坏既有收纳规则，确保控件留在视口内且不遮挡必要操作。

## 4. Knowledge Copilot（第一阶段 + 第二阶段 + M3.1 已实现，后续阶段必须遵守）

现状：`mindcanvas.html` 已实现第一阶段原生 UI 与基础文本对话（固定左上角 Liquid AI 玻璃光球，区分 idle/thinking/generating/error 且独立于画布变换；可折叠原生面板、空状态/加载状态/停止生成/错误提示；面板内 API 设置与 DeepSeek 网站地址/别名模型规范化迁移；浏览器直连的 OpenAI 兼容文本 Chat Completions + SSE 流式请求，含 HTTP 状态分类、`reasoning_content` 处理与错误脱敏），第二阶段只读知识上下文引擎（单节点/多节点/章节·分支/全知识库四类上下文、发送前来源条与预览、28,000 字符预算与截断/省略标记、三节结构化回答、可核验 `[[nodeId]]` 引用与点击定位），以及 M3.1 人工审核的新增节点提案流程：AI 仅生成新增子节点/同级节点的结构化提案，经用户逐项编辑/接受/拒绝、核查最终变更清单并再次确认后才复用现有节点创建逻辑写入，每项独立进入撤销/重做历史。**尚未实现**编辑、移动、重排、合并、删除节点/备注/标签/关联线的写操作，也不支持批量写操作或任何绕过人工审核的写入。以下约束适用于已有实现和后续阶段，不得在文档或交付中把尚未实现的能力写成已完成。

- **入口 Orb**：固定在页面视口左上角，位置独立于 SVG 画布的平移、缩放、布局切换和聚焦模式，不随画布内容移动；同时适配桌面和移动端。实现上位于 `#stage` / `#svg` 之外，使用固定定位的 `#copilotDock`（`z-index: 30`）。
- **界面融合**：对话、设置、引用等界面同样遵守第 3 节规则，复用现有组件和层级，不得强制依赖后端。
- **接口与直连**：用户在界面中提供 OpenAI 兼容 Base URL、API Key 和 Model，由浏览器直接调用 Chat Completions 接口；只以文本 Chat Completions 为兼容目标，不假定目标服务支持其他 OpenAI 接口、厂商扩展、工具调用或多模态。不得硬编码密钥或强制要求自建代理/后端；未配置模型或请求失败时，原有离线编辑、阅读和导出能力必须不受影响。当前 Base URL 与 Model 保存在 `localStorage` 的 `mindcanvas.copilot.config`。
- **SSE 流式输出**：必须支持 Chat Completions 的 SSE 流式响应，按 `text/event-stream` 增量解析，正确处理跨 chunk 事件、`data:` 行、`[DONE]` 结束标记、服务端错误、超时、断流和用户取消；不得把 SSE 当普通 JSON 一次性读取，也不得将错误、中断或不支持 SSE 的响应当作成功结果。
- **CORS 与浏览器直连边界**：浏览器直连要求目标服务允许跨域请求及必要的预检（例如携带 `Authorization`、`Content-Type`）。`file://` 等来源、HTTPS/混合内容、证书、代理与网络可达性均由浏览器和目标服务约束，页面不能绕过。因 CORS、来源限制或混合内容被拦截时，应明确提示不兼容或失败，不得声称兼容，也不得自动改为强制后端或代理转发；应提示用户更换支持浏览器直连的服务。
- **密钥安全**：API Key 仅保存在当前标签页的 `sessionStorage`（`mindcanvas.copilot.key`），仅用于向用户配置的目标 API 鉴权；不得写入 `localStorage`、导图数据（包括 `MindCanvas.getData()`、保存文件和导图草稿）、任何导出内容（SVG、HTML、Markdown、OPML 等）或日志（控制台、错误提示、调试输出）；也不得发送给非目标端点。服务端错误回显中的密钥必须脱敏。
- **上下文与引用（第二阶段已实现，后续改动必须保持）**：必须支持单节点、多选节点、章节/分支和整个知识库四类上下文，内容只取自当前真实文档树与 `relations`（不读取画布坐标、布局模式、折叠状态或聚焦视图）；单节点/多节点按当前选择自动决定，章节/分支仅在用户于预览中显式选择时启用。构建与预览不得修改文档内容、关联线或 dirty 状态，也不得把上下文写入历史消息；上下文受字符预算约束，截断/省略必须有明确标记和预览警告，被省略节点不可作为有效引用。发送前必须通过来源条与预览明确展示将提供的节点、角色、正文状态与关联线。引用必须使用真实 `nodeId`，且仅当同时位于当轮上下文有效 ID 快照并仍存在于当前文档时才可点击；虚构、失效或不在上下文中的引用必须保持不可点击并计入忽略提示；点击有效引用应展开祖先、选中并居中目标节点，窄屏下可关闭面板；文档变化后历史引用必须重新校验。
- **新增节点提案与人工审核（M3.1 已实现，后续改动必须保持）**：仅支持新增子节点（`child`）与同级节点（`sibling`）；不得实现或宣称编辑、移动、重排、合并、删除节点/备注/标签/关联线的写操作或批量写操作。AI 只能生成结构化新增提案，任何写入都必须先由用户在审核视图逐项编辑/接受/拒绝、在最终确认视图核对变更清单并再次明确确认后才允许执行；接受不等于执行，确认前绝不修改知识库（`doc`、`getData()`、撤销栈、dirty 状态均不变），被拒绝、待审核、被拦截或未通过校验的提案不得执行。提案协议顶层仅允许 `proposals`，单条仅允许 `op`/`targetId`/`position`/`title`/`note`/`tags`；目标必须存在于当轮上下文 `ctx.validIds` 且仍在当前文档中，`child` 不支持 `before`，根节点不能新增同级节点；未知字段、非法 `op`/`position`、空标题、非法类型、缺失/越界目标和超限提案必须拦截并说明原因且不可审核或执行。提案请求使用独立的提案 system 提示与当轮只读上下文，提案轮次不进入后续普通只读聊天历史；默认只读聊天与上下文路径的提示/文案保持兼容。批次必须保存目标快照与 `docEpoch`，审核/确认期间目标或文档变化须实时校验并锁存失效（仅被拒绝项失效不得锁存整批），确认页与执行前均需再次校验，任一已接受项失效/空标题/目标非法则整批不写入。执行须复用现有节点创建、历史与撤销/重做机制，每项提案独立形成历史条目并可独立撤销/重做，不得改写现有节点文本、备注、标签、自定义字段或关联线；同目标多项按提案顺序处理（子节点追加末尾；同级 `before`/`after` 分组包围目标）。写入成功后通过 `.cp-notice` 追加系统提示，不写入聊天历史或伪造消息行。保留默认只读文案（`只读上下文 · 不修改导图`、`#cpContextBar` 的「只读」、`#cpEmptyText` 的「不会修改导图内容」）与 `tests/copilot.py` / `tests/copilot_context.py` 的既有断言。
- **范围边界**：不扩展为多 Agent 编排、自主联网研究或其他超出当前单文件离线工作台定位的系统；不扩展未约定的配置字段和功能。

## 5. 测试与交付

- 每次改动后运行与变更相关的现有检查；改变数据、构建内容或核心运行时后至少运行对应构建校验与相关测试。保留并扩展现有测试，不删除、弱化断言或跳过失败来制造通过。
- 每项新功能必须新增自动化测试，覆盖其主要行为、失败路径及兼容性。新增 Copilot 功能或修改提案流程时至少验证：Orb 不随画布变换、浅色/深色与桌面/移动端、四类上下文、引用均指向真实节点、未确认时不写入知识库、提案编辑/接受/拒绝、最终确认与确认页校验、非法提案拦截、目标变化保护、被拒绝/待审核/被拦截项不执行、每项独立撤销/重做、SSE 分片/结束/异常处理、CORS 或直连失败时明确报错且不切换到强制后端、API Key 不出现在导图数据/导出/日志、未配置模型或请求失败时离线功能不受影响。
- 在项目根目录执行常用校验（PowerShell）：
  - `python -X utf8 tools/build.py --check`
  - `python -X utf8 tools/build_katex.py --check`
  - `python -X utf8 tests/validate_data.py`
  - `python -X utf8 tests/smoke.py`（可加 `--headed`）
  - `python -X utf8 tests/multiselect.py`（可加 `--headed`）
  - `python -X utf8 tests/layouts.py`（可加 `--headed`）
  - `python -X utf8 tests/copilot.py`（可加 `--headed`）
  - `python -X utf8 tests/copilot_context.py`（可加 `--headed`）
  - `python -X utf8 tests/copilot_write.py`（可加 `--headed`）
  - `python -X utf8 tests/copilot_real_api.py`（可选真实 DeepSeek API 验收，需在进程环境变量提供 `DEEPSEEK_API_KEY`；不得打印或写入密钥）
- 修改知识上下文、引用、预览或相关 UI 后必须运行 `tests/copilot_context.py`；修改提案协议、审核/确认/写入流程、目标失效校验、节点创建或相关 UI 后必须运行 `tests/copilot_write.py`；同时回归 `tests/copilot.py` 以及受影响的其他套件，保留全部原有断言。
- 浏览器测试使用 Playwright 与本机 Chrome/Edge，离线打开真实 `mindcanvas.html`；涉及本地 mock API 的流程由测试脚本自行启动 `127.0.0.1` mock 服务，不访问外部网络。浏览器不在默认路径时设置环境变量 `CHROME_PATH`。它们需要可用的 `playwright` 包和兼容浏览器，缺少环境时如实报告“未运行”，不要伪装通过。
- 交付说明必须区分“已执行且通过 / 未运行 / 失败”，写明实际执行的命令与结果；不得编造测试输出，也不得把 `README.md` 中的历史记录当作本轮结果。mock 的模型响应只能验证前端逻辑，不能算真实 API 端到端验收；真实 API 测试需要用户提供环境，且不得打印或提交真实密钥。

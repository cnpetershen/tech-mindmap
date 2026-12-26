# Copilot 服务商 Logo 来源

运行时只读取 `mindcanvas.html` 中 `CP_PROVIDERS` 内联的 SVG，不请求下列站点或任何远程图片。所有商标与 Logo 归各自权利人所有，仅用于标识对应的服务商。

## svgl.app

来源站点：<https://svgl.app/>

| Provider ID | 文件 |
| --- | --- |
| `openai` | `openai.svg` |
| `anthropic` | `claude-ai-icon.svg` |
| `qwen` | `qwen_light.svg` |

## @lobehub/icons-static-svg

来源包：<https://www.npmjs.com/package/@lobehub/icons-static-svg>（`icons/` 目录）

| Provider ID | 文件 |
| --- | --- |
| `gemini` | `gemini-color.svg` |
| `deepseek` | `deepseek-color.svg` |
| `xai` | `xai.svg` |
| `mistral` | `mistral-color.svg` |
| `moonshot` | `kimi-color.svg` |
| `zhipu` | `zhipu-color.svg` |
| `meta` | `meta-color.svg` |
| `huggingface` | `huggingface-color.svg` |
| `perplexity` | `perplexity-color.svg` |
| `ollama` | `ollama.svg` |
| `groq` | `groq.svg` |
| `together` | `together.svg` |
| `cohere` | `cohere-color.svg` |
| `minimax` | `minimax-color.svg` |
| `siliconcloud` | `siliconcloud-color.svg` |
| `cerebras` | `cerebras-color.svg` |
| `fireworks` | `fireworks-color.svg` |
| `lmstudio` | `lmstudio.svg` |

## 手工整理

| Provider ID | 说明 |
| --- | --- |
| `openrouter` | 按官方分叉箭头标识手工整理的路径，标准化为 `viewBox="0 0 512 512"` |
| `generic` | MindCanvas 通用 AI 星光图标（`CP_GENERIC_PROVIDER`） |

部分原文件使用 `currentColor` 或黑色填充，内联时按品牌识别色固定为 `#0d0d0f` 或各品牌主色（例如 Kimi `#0d0d0f` + `#1783FF`、Qwen `#615CED`、Groq `#F55036`）。带渐变 `id` 的图标在每次渲染时由 `cpUniqueSvgIds` 生成唯一 ID，避免多张卡牌/头像互相覆盖。

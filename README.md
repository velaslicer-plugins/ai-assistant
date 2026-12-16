# AI assistant

A plugin for [Vela Slicer.NET](https://github.com/blivenwei/VELA-SLICER). **Early preview, still in development.** Talk to it next to the 3D view:

- **Paint a model** from a sentence ("make the deck red") or like a photo you attach.
- **Assemble parts** that are spread over several plates into one model, after a picture of the finished model.
- **Choose the AI service** in its settings: ChatGPT (signed in with your ChatGPT account through OpenAI's Codex), an OpenAI-compatible service (OpenAI, Google Gemini, DeepSeek, Qwen, or a model running on your own computer with Ollama or LM Studio), or Claude and Anthropic-compatible services. You can also choose how hard the model thinks (reasoning effort).

Every change asks you first and can be undone; it cannot start a print. Your messages and pictures go only to the AI service you chose. Windows x64 and macOS (Apple silicon).

## Install

1. Download the zip for your computer from this repository's **Releases** (right-hand side of the page): `ai-assistant-<version>-win-x64.zip` (Windows) or `ai-assistant-<version>-macos-arm64.zip` (Mac).
2. In Vela Slicer.NET open the **plugin manager**, click the gear button (**More**), choose **Install plugin from disk…** and pick the zip.

Or by hand, from the source:

1. Download this repository (**Code → Download ZIP**) and unpack it.
2. In Vela Slicer.NET open the **plugin manager**, click the gear button (**More**) and choose **Open plugin folder**.
3. Create a folder named `ai-assistant` there and copy everything from this repository into it, so that you get `…\plugins\ai-assistant\plugin.json`. If a `ai-assistant` folder is already there, delete it first.
4. Restart Vela Slicer.NET. The plugin shows up in the plugin manager switched off; turn it on there.

The plugin folder is normally `%APPDATA%\Vela Slicer.NET\plugins`; with a `data_dir` folder next to the program (portable use) it is `data_dir\plugins`.

## Notes

`core/` holds the assistant's core, `slicer-ai.exe` (`slicer-ai` on the Mac): a closed-source program provided as built files, started by the plugin as its own process. The licences of the components inside it are in `core/licenses/`.

---

# AI 助手

[Vela Slicer.NET](https://github.com/blivenwei/VELA-SLICER) 的插件。**尝鲜版，还在开发中。** 在 3D 视图旁用说话的方式：

- **给模型上色**：一句话上色（"把甲板涂成红色"），或照你附上的照片上色。
- **拼装零件**：按成品图把分在几个盘上的零件拼成一个模型。
- **选 AI 服务**（在设置里）：ChatGPT（用你的 ChatGPT 账号，经 OpenAI 的 Codex）、兼容 OpenAI 接口的服务（OpenAI、Google Gemini、DeepSeek、通义千问，或用 Ollama、LM Studio 在你自己电脑上运行的模型）、Claude 以及兼容 Anthropic 接口的服务。还可以选模型想得多深（推理强度）。

每个改动都先问你、都能撤销；它不能开始打印。你的消息和图片只发给你选的 AI 服务。支持 Windows x64 和 macOS（Apple 芯片）。

## 安装

1. 在本仓库页面右侧的 **Releases** 里下载适合你电脑的 zip：`ai-assistant-<版本>-win-x64.zip`（Windows）或 `ai-assistant-<版本>-macos-arm64.zip`（Mac）。
2. 在 Vela Slicer.NET 里打开**插件管理器**，点齿轮按钮（**更多**），选**从磁盘安装插件…**，选中这个 zip。

也可以从源码手动安装：

1. 下载这个仓库（**Code → Download ZIP**）并解压。
2. 在 Vela Slicer.NET 里打开**插件管理器**，点齿轮按钮（**更多**），选**打开插件文件夹**。
3. 在里面新建一个叫 `ai-assistant` 的文件夹，把仓库里的全部内容复制进去，复制后应是 `…\plugins\ai-assistant\plugin.json`。如果已经有 `ai-assistant` 文件夹，先删掉它。
4. 重启 Vela Slicer.NET。插件管理器里会出现这个插件，默认是关的，在那里打开即可。

插件文件夹一般是 `%APPDATA%\Vela Slicer.NET\plugins`；程序旁边有 `data_dir` 文件夹（绿色用法）时是 `data_dir\plugins`。

## 说明

`core/` 是 AI 助手的核心 `slicer-ai.exe`（Mac 上是 `slicer-ai`）：闭源程序，以编译好的文件提供，由插件作为单独进程启动。里面用到的组件的许可证在 `core/licenses/`。

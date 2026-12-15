<!-- i18n: source=README.md blob=f7c2ea7b8d8a6cb2b377fff53917fe8a758e4660 model=claude-sonnet-5-5 -->
> 本页由机器从[英文原文](https://github.com/ClickHouse/loom/blob/main/README.md)翻译，内容以英文原文为准。
> Machine-translated from the [English page](https://github.com/ClickHouse/loom/blob/main/README.md), which is authoritative.

<h1 align="center">ClickHouse Loom</h1>

<p align="center">
  <a href="https://github.com/ClickHouse/loom/stargazers"><img alt="GitHub 星标" src="https://img.shields.io/github/stars/ClickHouse/loom"></a>
  <a href="https://pypi.org/project/clickhouse-loom/"><img alt="PyPI 上的 Python SDK" src="https://img.shields.io/pypi/v/clickhouse-loom?label=python%20sdk"></a>
  <a href="https://pypi.org/project/clickhouse-loom-lite/"><img alt="PyPI 上的 Loom Lite" src="https://img.shields.io/pypi/v/clickhouse-loom-lite?label=loom%20lite"></a>
  <a href="https://www.npmjs.com/package/@clickhouse/loom"><img alt="npm 上的 TypeScript SDK" src="https://img.shields.io/npm/v/%40clickhouse%2Floom?label=typescript%20sdk"></a>
  <a href="../../LICENSE"><img alt="许可证：Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
</p>

ClickHouse Loom 是编程代理的记忆，链到你的代码。代码索引和文档为这份记忆服务，在你运行的一台服务器上。

<p align="center">
  代理保持正确。会话花费更少。<br>
  ClickHouse Loom 把代理学到的内容保存在它所属的函数旁边，并在这个函数变化之后提醒代理。
</p>

<p align="center">
  在 ClickHouse 代码库上成对运行的 Claude Code 会话里，带 Loom 的会话得分更高，费用大约低 20%。
  <a href="#measured-results">实测结果</a>
</p>

问题。`CLAUDE.md` 里的规则和架构说明会随着代码变化而过时，直到代理按其中一条行动，才有人发现。代理每次会话都重新学习同一套代码库，并把上下文耗在这上面。

<p align="center">
  <img src="../../docs/assets/readme/before-edit.gif" width="100%" alt="编辑 billing.py 之前，Loom 打印这条教训，并标出它自某次提交以来已变化">
</p>

一个人在本机运行 Loom Lite，无需 Docker，也无需登录。团队用账号运行同一台服务器。

<a id="try-it"></a>

## 试一试 <a id="get-started"></a>

在笔记本上，无需 Docker。Python 3.12 或 3.13。一个人、一个进程：记忆、代码索引和文档。代码索引的编译器层是关闭的。[Loom 轻量版](../../docs/use-cases/loom-lite.md)

```bash
uvx --python 3.13 clickhouse-loom-lite
# or install once, then:
pipx install --python 3.13 clickhouse-loom-lite
clickhouse-loom-lite
```

用 Docker，给团队：

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

仪表板是 [http://localhost:7777/ 本机](http://localhost:7777/)。再运行一次 Docker 命令即可原地升级那次安装。在这台机器上接入一个代理。插件不需要令牌，Lite 和 Docker 都使用这个地址。

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Cursor：[插件](https://cursor.com/marketplace/clickhouse/clickhouse-loom)和 [MCP](https://cursor.com/marketplace/mcp/loom)。这个按钮加入本机服务器：

[![把 Loom 加到 Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=loom&config=eyJ1cmwiOiJodHRwOi8vbG9jYWxob3N0Ojc3NzcvbWNwP3Rvb2xzZXQ9Y29kaW5nIn0%3D)

[![把 Loom 加到 VS Code](https://img.shields.io/badge/VS_Code-Add_Loom-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)
[![把 Loom 加到 VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Add_Loom-24bfa5?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

无需安装：[![在 GitHub Codespaces 中打开](https://github.com/codespaces/badge.svg)](https://codespaces.new/ClickHouse/loom?quickstart=1)

团队从[多用户模式](../../docs/getting-started/quickstart.md#start-in-multi-user-mode)开始，并把服务器放在 TLS 上。[部署](../../docs/operations/deployment.md#identity-modes)

镜像启动时带一个小型本地嵌入模型，以及一个不写摘要的占位模型。在 **设置 → 模型与密钥** 里把两者指向一个提供方。[模型与密钥](../../docs/getting-started/models-and-keys.md)

<a id="use-cases"></a>

## 用途 <a id="what-loom-is-for"></a>

- **代理在会话之间会忘记。** 个人或团队。一个会话里保存的教训，下一个会话还在。Claude Code 和 Codex 在会话开始时加载它。[接入代理](../../docs/getting-started/connect-a-coding-agent.md#how-do-i-give-claude-code-shared-memory)

- **`CLAUDE.md` 和 `AGENTS.md` 里的说明会过时。** 函数变了，文件仍是当初写的那样。Loom 标出这条教训并写出提交，也可以提出几行供人审阅。[说明文件](../../docs/features/memory/repo-instructions.md)

- **每个会话都要重新讲解代码库。** 个人或团队。搜索从已索引的提交里找到函数、文件和调用方。[为仓库建索引](../../docs/getting-started/quickstart.md#optional-index-a-repository-on-the-released-stack)

- **几个代理不共享它们学到的东西。** 个人：本机，无需登录，这台机器上的代理共享它。团队：账号，每人一个令牌。[多用户模式](../../docs/getting-started/quickstart.md#start-in-multi-user-mode)

- **代理把整个仓库 grep 一遍。** 改为搜索索引，而不是读每个文件。数字在[实测结果](#measured-results)。[代码索引](../../docs/use-cases/code-intelligence.md)

- **答案在一份内部文档里。** 搜索返回段落和它来自的文档。[文档搜索](../../docs/use-cases/document-search.md)

<a id="limits"></a>

## 限制

- Cursor 读同样的教训，但会话开始时不会加载它们。
- 未提交的编辑不会标出一条教训，也不会从未提交的检出中读取。
- 放在仓库旁边的文档不是标出教训的那种关联。
- Loom 不改写 `CLAUDE.md` 或 `AGENTS.md`。人审阅提出的几行。Claude Code 和 Codex 可以应用它们，[GitHub Actions 工作流](../../docs/features/memory/repo-instructions.md#from-github-actions)会打开一个拉取请求。
- 纠正一条错误教训的循环仍在推出。[路线图](https://github.com/ClickHouse/loom/issues/1232)
- Loom 不是代理框架，提供一个工具并不等于模型会调用它。[不适用的情况](../../docs/getting-started/overview.md#when-it-does-not-fit)

<a id="why-loom"></a>

## 为什么用 Loom

| | 一份 Markdown 文件 | Grep | Loom |
| --- | --- | --- | --- |
| 当函数变化时 | 文件保持当初所写 | 找到文件。不保存教训 | 标出教训并写出提交 |
| 几个代理 | 谁有这份文件 | 谁有这份检出 | 你运行的一台服务器 |

有名字的工具，每条事实来自该工具自己的文档：[比较编程代理的记忆工具](../../docs/guides/compare-coding-agent-memory.md)。

<a id="how-it-works"></a>

## 如何工作 <a id="what-happens-when-code-moves"></a>

1. **为仓库建索引。** 定义、调用方，以及它们来自的提交。
2. **把教训存在函数上。** 该提交被索引之后，教训会跟着移动，并在函数变化时被标出。空白和注释不会标出它。[关联如何工作](../../docs/concepts/memory.md#memories-linked-to-code)
3. **在代码旁边搜索文档。** 一条命中写出来自哪份文档。

<p align="center">
  <img src="../../docs/assets/readme/dashboard.gif" width="100%" alt="仪表板：一条已保存的教训因其函数变化而被标出，然后是对该函数的搜索，再是一份带引用的文档">
</p>

```mermaid
flowchart LR
  agents["Claude Code, Codex, Cursor, Gemini CLI, SDKs"] --> loom["Loom"]
  loom --> memory["Memory"]
  loom --> code["Code index"]
  loom --> docs["Docs"]
  memory --> ch["ClickHouse"]
  code --> ch
  docs --> ch
```

<a id="measured-results"></a>

## 实测结果 <a id="benchmark-details"></a>

| 评测 | 有 Loom | 无 Loom | 效率 | 范围 |
| --- | --- | --- | --- | --- |
| 编程代理的回答质量 | **0.84** | 0.78 | **模型费用低 20%** | 24 个问题 × 3 组成对运行 |
| 编程代理的文件定位 | **96.4%** | 91.4% | **模型费用低 21%** | 36 个问题 × 10 组成对运行 |
| 记忆与完整历史的回答 | **94%** | 90% | **阅读器提示令牌少 91%** | 100 道成对的 LongMemEval-S 问题 |

两套编程设置都使用 Claude Code（`claude-sonnet-5`），跑在 ClickHouse 代码库上；费用是整个会话的模型账单，不含 Loom 服务端的模型调用、托管和索引。回答质量衡量对已核实答案要点的覆盖，并扣矛盾。文件定位统计的是，代理被要求说出的至多三个文件里有没有正确的那个。

记忆这一行用同一个 `gpt-5` 阅读器，比较检索到的记忆和完整对话历史。令牌节省不含记忆的构建；94% 对 90% 的准确率差异是描述性的，没有在统计上确立。

**另外，Loom 的 `memory.ask` 配置在全部 500 道 LongMemEval-S 问题上的回答准确率是 96.6%。** 这是使用它自己配置的回答模型做的产品评估，不是上面那个固定阅读器的比较。

在 SWE-bench Verified 的 200 个问题上，这是文件定位，不是问题求解。前 10 个结果里带有变更文件的问题：代码搜索 **82%**，对每个已索引文件的 BM25 **57%**，前 5 个是 **76.5%**。只对 `.py` 文件的 BM25 是 79%，这一配对差距无法区分。[SWE-bench Verified 文件定位](../../docs/benchmarks/results.md#swe-bench-verified-file-localization)

[方法与产物](../../docs/benchmarks/results.md)

<a id="integrations"></a>

## 集成

[Claude Code](../../docs/features/integrations/claude-code.md) · [Codex](../../docs/features/integrations/codex.md) · [Cursor](../../docs/features/integrations/cursor.md) · [Gemini CLI](../../docs/features/integrations/gemini-cli.md) · [VS Code](../../docs/features/integrations/vscode.md) · [其他 MCP 客户端](../../docs/features/integrations/mcp-clients.md) · [Python](../../docs/reference/python-sdk.md) · [TypeScript](../../docs/reference/typescript-sdk.md) · [Rust](../../docs/reference/rust-sdk.md) · [Go](../../sdk/go/README.md) · [.NET 客户端](../../sdk/dotnet/README.md)

<a id="faq"></a>

## 常见问题

- **为什么不只用一份 `CLAUDE.md` 或规则文件？** 函数变了，文件仍是当初写的那样。Loom 标出这条教训并写出提交。Loom 提出的行要由人来审阅。
- **为什么自己托管？** 服务器跑在你选择的机器上。笔记本跑 Loom Lite。团队跑 Docker 安装，使用账号，并把服务器放在 TLS 上。
- **代码移动时会怎样？** 仓库完成索引之后，教训会跟着函数移动，并在函数变化时被标出。空白和注释不会标出它。
- **一个人在笔记本上能用吗？** 能。`clickhouse-loom-lite` 是本机上的一个进程，无需 Docker：为这台机器上的代理保存记忆、代码索引和文档。代码索引的编译器层是关闭的。

[文档](https://loom.clickhouse.com/docs) · [贡献](../../CONTRIBUTING.md) · [议题](https://github.com/ClickHouse/loom/issues) · [安全](../../SECURITY.md) · [许可证 Apache-2.0](../../LICENSE)

如果 Loom 在你的机器上有用，一颗[星标](https://github.com/ClickHouse/loom/stargazers)能帮助别人找到它。

<p align="center">
<!-- languages -->
  <a href="../../README.md">English</a> · 简体中文 · <a href="../ja/README.md">日本語</a> · <a href="../ko/README.md">한국어</a> · <a href="../pt-BR/README.md">Português (Brasil)</a> · <a href="../es/README.md">Español</a>
  <br>
  <a href="https://loom.clickhouse.com/docs/zh-CN/">文档</a>
  <!-- /languages -->
</p>

这些录制是 [`before-edit.tape`](../../docs/assets/readme/tapes/before-edit.tape) 和 [`record-dashboard.mjs`](../../docs/assets/readme/scripts/record-dashboard.mjs)，对着从本仓库构建的服务器录的。

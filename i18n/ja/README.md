<!-- i18n: source=README.md blob=f7c2ea7b8d8a6cb2b377fff53917fe8a758e4660 model=claude-sonnet-5-5 -->
> このページは[英語の原文](https://github.com/ClickHouse/loom/blob/main/README.md)の機械翻訳です。内容は英語の原文が優先されます。
> Machine-translated from the [English page](https://github.com/ClickHouse/loom/blob/main/README.md), which is authoritative.

<h1 align="center">ClickHouse Loom</h1>

<p align="center">
  <a href="https://github.com/ClickHouse/loom/stargazers"><img alt="GitHub のスター" src="https://img.shields.io/github/stars/ClickHouse/loom"></a>
  <a href="https://pypi.org/project/clickhouse-loom/"><img alt="PyPI の Python SDK" src="https://img.shields.io/pypi/v/clickhouse-loom?label=python%20sdk"></a>
  <a href="https://pypi.org/project/clickhouse-loom-lite/"><img alt="PyPI の Loom Lite" src="https://img.shields.io/pypi/v/clickhouse-loom-lite?label=loom%20lite"></a>
  <a href="https://www.npmjs.com/package/@clickhouse/loom"><img alt="npm の TypeScript SDK" src="https://img.shields.io/npm/v/%40clickhouse%2Floom?label=typescript%20sdk"></a>
  <a href="../../LICENSE"><img alt="ライセンス：Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
</p>

ClickHouse Loom はコーディングエージェントのための記憶であり、あなたのコードに結びついている。コード索引と文書はその記憶を支え、動かすサーバーは一台。

<p align="center">
  エージェントは正しいまま。セッションの費用は下がる。<br>
  ClickHouse Loom は、エージェントが学んだことを、その対象の関数のそばに保存し、その関数が変わったときにエージェントへ知らせる。
</p>

<p align="center">
  ClickHouse のコードベースで対にして走らせた Claude Code のセッションでは、Loom ありの方が得点が高く、費用は約 20% 低い。
  <a href="#measured-results">測定結果</a>
</p>

問題。`CLAUDE.md` の規則とアーキテクチャのメモは、コードが変わるにつれて古くなり、エージェントがその一つに従って動くまで誰も気づかない。エージェントはセッションのたびに同じコードベースを学び直し、そのためにコンテキストを使う。

<p align="center">
  <img src="../../docs/assets/readme/before-edit.gif" width="100%" alt="billing.py を編集する前に、Loom がその教訓を出し、あるコミット以降に変わったと印を付ける">
</p>

一人は Loom Lite を localhost で動かし、Docker もログインも要らない。チームはアカウント付きで同じサーバーを動かす。

<a id="try-it"></a>

## 試す <a id="get-started"></a>

ノート PC では Docker なし。Python 3.12 または 3.13。一人、一つのプロセス：記憶、コード索引、文書。コード索引のコンパイラ層はオフ。[Loom 軽量版](../../docs/use-cases/loom-lite.md)

```bash
uvx --python 3.13 clickhouse-loom-lite
# or install once, then:
pipx install --python 3.13 clickhouse-loom-lite
clickhouse-loom-lite
```

Docker で、チームのとき：

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

ダッシュボードは [http://localhost:7777/ ローカル](http://localhost:7777/)。Docker のコマンドをもう一度実行すると、その導入をその場で更新する。そのマシンでエージェントを接続する。プラグインにトークンは要らず、Lite も Docker もこの URL を使う。

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Cursor：[プラグイン](https://cursor.com/marketplace/clickhouse/clickhouse-loom)と [MCP](https://cursor.com/marketplace/mcp/loom)。ボタンはローカルのサーバーを加える：

[![Cursor に Loom を加える](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=loom&config=eyJ1cmwiOiJodHRwOi8vbG9jYWxob3N0Ojc3NzcvbWNwP3Rvb2xzZXQ9Y29kaW5nIn0%3D)

[![VS Code に Loom を加える](https://img.shields.io/badge/VS_Code-Add_Loom-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)
[![VS Code Insiders に Loom を加える](https://img.shields.io/badge/VS_Code_Insiders-Add_Loom-24bfa5?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

インストール不要：[![GitHub Codespaces で開く](https://github.com/codespaces/badge.svg)](https://codespaces.new/ClickHouse/loom?quickstart=1)

チームは[複数ユーザーモード](../../docs/getting-started/quickstart.md#start-in-multi-user-mode)で始め、サーバーを TLS にする。[配備](../../docs/operations/deployment.md#identity-modes)

イメージは小さなローカル埋め込みモデルと、要約を書かない代用モデルで起動する。**設定 → モデルとキー**で両方をプロバイダに向ける。[モデルとキー](../../docs/getting-started/models-and-keys.md)

<a id="use-cases"></a>

## 用途 <a id="what-loom-is-for"></a>

- **エージェントはセッションの間で忘れる。** 個人でもチームでも。あるセッションで保存した教訓は、次のセッションにある。Claude Code と Codex はセッション開始時にそれを読む。[エージェントを接続](../../docs/getting-started/connect-a-coding-agent.md#how-do-i-give-claude-code-shared-memory)

- **`CLAUDE.md` と `AGENTS.md` のメモは古くなる。** 関数が変わっても、ファイルは書かれたときのまま残る。Loom は教訓に印を付け、コミットを名指しし、人が見直す行を提案できる。[指示ファイル](../../docs/features/memory/repo-instructions.md)

- **セッションのたびにコードベースを説明し直す。** 個人でもチームでも。検索は、索引したコミットから関数とファイルと呼び出し元を見つける。[リポジトリを索引](../../docs/getting-started/quickstart.md#optional-index-a-repository-on-the-released-stack)

- **複数のエージェントが学んだことを共有しない。** 個人：localhost、ログインなし、そのマシン上のエージェントが共有する。チーム：アカウントと、人ごとのトークン。[複数ユーザーモード](../../docs/getting-started/quickstart.md#start-in-multi-user-mode)

- **エージェントがリポジトリ全体を grep する。** ファイルを全部読む代わりに索引を検索する。数字は[測定結果](#measured-results)。[コード索引](../../docs/use-cases/code-intelligence.md)

- **答えは社内文書にある。** 検索は、箇所と、それがどの文書から来たかを返す。[文書検索](../../docs/use-cases/document-search.md)

<a id="limits"></a>

## 制限

- Cursor は同じ教訓を読むが、セッション開始時には読み込まない。
- コミットしていない編集は教訓に印を付けず、コミットしていないチェックアウトからは何も読まない。
- リポジトリの脇に置いた文書は、教訓に印を付ける結び付きではない。
- Loom は `CLAUDE.md` も `AGENTS.md` も書き換えない。提案された行は人が見直す。Claude Code と Codex はそれを適用でき、[GitHub Actions のワークフロー](../../docs/features/memory/repo-instructions.md#from-github-actions)がプルリクエストを開く。
- 誤った教訓を直すループは、まだ展開中。[ロードマップ](https://github.com/ClickHouse/loom/issues/1232)
- Loom はエージェントのフレームワークではなく、ツールを出してもモデルが呼ぶとは限らない。[合わないとき](../../docs/getting-started/overview.md#when-it-does-not-fit)

<a id="why-loom"></a>

## なぜ Loom か

| | Markdown ファイル | Grep | Loom |
| --- | --- | --- | --- |
| 関数が変わったとき | ファイルは書かれたまま | ファイルは見つける。教訓は保存しない | 教訓に印を付け、コミットを名指しする |
| 複数のエージェント | ファイルを持っている人 | チェックアウトを持っている人 | あなたが動かす一台のサーバー |

名前のあるツールと、各ツール自身の文書から取った事実：[コーディングエージェントの記憶ツールを比べる](../../docs/guides/compare-coding-agent-memory.md)。

<a id="how-it-works"></a>

## 仕組み <a id="what-happens-when-code-moves"></a>

1. **リポジトリを索引する。** 定義、呼び出し元、それらが来たコミット。
2. **関数に教訓を保存する。** そのコミットが索引されたあと、教訓は移動に追随し、関数が変わると印が付く。空白とコメントでは印は付かない。[結び付きの仕組み](../../docs/concepts/memory.md#memories-linked-to-code)
3. **コードの脇の文書を検索する。** ヒットは、どの文書から来たかを名指しする。

<p align="center">
  <img src="../../docs/assets/readme/dashboard.gif" width="100%" alt="ダッシュボード：関数が変わったために印の付いた保存済みの教訓、その関数の検索、引用付きの文書">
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

## 測定結果 <a id="benchmark-details"></a>

| 評価 | Loom あり | Loom なし | 効率 | 範囲 |
| --- | --- | --- | --- | --- |
| コーディングエージェントの回答品質 | **0.84** | 0.78 | **モデル費用が 20% 低い** | 24 問 × 3 組の対実行 |
| コーディングエージェントのファイル特定 | **96.4%** | 91.4% | **モデル費用が 21% 低い** | 36 問 × 10 組の対実行 |
| 記憶と全履歴の回答 | **94%** | 90% | **読み手のプロンプトトークンが 91% 少ない** | 対にした LongMemEval-S の質問 100 件 |

両方のコーディング設定は、ClickHouse のコードベースで Claude Code（`claude-sonnet-5`）を使う。費用はセッション全体のモデル請求であり、Loom のサーバー側のモデル呼び出し、ホスティング、索引作成は含まない。回答品質は、検証済み回答の要点をどれだけ覆うかで、矛盾があると減点する。ファイル特定は、エージェントが名指しする最大三つのファイルの中に正しいファイルがあるかを数える。

記憶の行は、同じ `gpt-5` の読み手で、検索した記憶と会話履歴全体を比べる。トークンの節約に記憶の構築は含まない。94% と 90% の精度の差は記述であり、統計的には確立していない。

**別に、Loom の `memory.ask` 設定は、LongMemEval-S の全 500 問で回答精度 96.6% だった。** これは、設定した回答モデルによる製品評価であり、上の固定した読み手との比較ではない。

SWE-bench Verified の 200 件では、これはファイル特定であり、課題の解決ではない。最初の 10 件に変更されたファイルがある課題：コード検索 **82%**、索引した全ファイルに対する BM25 **57%**、最初の 5 件は **76.5%**。`.py` ファイルだけに対する BM25 は 79% で、その対の差は区別できない。[SWE-bench Verified のファイル特定](../../docs/benchmarks/results.md#swe-bench-verified-file-localization)

[手順と成果物](../../docs/benchmarks/results.md)

<a id="integrations"></a>

## 連携

[Claude Code](../../docs/features/integrations/claude-code.md) · [Codex](../../docs/features/integrations/codex.md) · [Cursor](../../docs/features/integrations/cursor.md) · [Gemini CLI](../../docs/features/integrations/gemini-cli.md) · [VS Code](../../docs/features/integrations/vscode.md) · [その他の MCP クライアント](../../docs/features/integrations/mcp-clients.md) · [Python](../../docs/reference/python-sdk.md) · [TypeScript](../../docs/reference/typescript-sdk.md) · [Rust](../../docs/reference/rust-sdk.md) · [Go](../../sdk/go/README.md) · [.NET クライアント](../../sdk/dotnet/README.md)

<a id="faq"></a>

## よくある質問

- **なぜ `CLAUDE.md` や規則ファイルだけでは足りないのか？** 関数が変わっても、ファイルは書かれたまま残る。Loom はその教訓に印を付け、コミットを名指しする。Loom が提案する行は人が確認する。
- **なぜ自分でホストするのか？** サーバーは選んだマシンで動く。ノート PC は Loom Lite を動かす。チームは Docker の導入をアカウント付きで動かし、TLS の上に置く。
- **コードが移動するとどうなるか？** リポジトリの索引が済むと、教訓は関数の移動に追従し、関数が変わると印が付く。空白とコメントでは印は付かない。
- **一人の開発者がノート PC で使えるか？** 使える。`clickhouse-loom-lite` は localhost の一つのプロセスで、Docker は要らない。そのマシンのエージェント向けに、記憶、コード索引、文書を持つ。コード索引のコンパイラ層はオフ。

[ドキュメント](https://loom.clickhouse.com/docs) · [貢献](../../CONTRIBUTING.md) · [課題](https://github.com/ClickHouse/loom/issues) · [セキュリティ](../../SECURITY.md) · [ライセンス Apache-2.0](../../LICENSE)

Loom がそのマシンで役に立つなら、[スター](https://github.com/ClickHouse/loom/stargazers)が他の人の見つけやすさになる。

<p align="center">
<!-- languages -->
  <a href="../../README.md">English</a> · <a href="../zh-CN/README.md">简体中文</a> · 日本語 · <a href="../ko/README.md">한국어</a> · <a href="../pt-BR/README.md">Português (Brasil)</a> · <a href="../es/README.md">Español</a>
  <br>
  <a href="https://loom.clickhouse.com/docs/ja/">ドキュメント</a>
  <!-- /languages -->
</p>

収録は [`before-edit.tape`](../../docs/assets/readme/tapes/before-edit.tape) と [`record-dashboard.mjs`](../../docs/assets/readme/scripts/record-dashboard.mjs) で、このリポジトリから構築したサーバーに対して録った。

<!-- i18n: source=README.md blob=f7c2ea7b8d8a6cb2b377fff53917fe8a758e4660 model=claude-sonnet-5-5 -->
> 이 페이지는 [영어 원문](https://github.com/ClickHouse/loom/blob/main/README.md)을 기계 번역한 것이며, 영어 원문이 기준입니다.
> Machine-translated from the [English page](https://github.com/ClickHouse/loom/blob/main/README.md), which is authoritative.

<h1 align="center">ClickHouse Loom</h1>

<p align="center">
  <a href="https://github.com/ClickHouse/loom/stargazers"><img alt="GitHub 스타" src="https://img.shields.io/github/stars/ClickHouse/loom"></a>
  <a href="https://pypi.org/project/clickhouse-loom/"><img alt="PyPI 의 Python SDK" src="https://img.shields.io/pypi/v/clickhouse-loom?label=python%20sdk"></a>
  <a href="https://pypi.org/project/clickhouse-loom-lite/"><img alt="PyPI 의 Loom Lite" src="https://img.shields.io/pypi/v/clickhouse-loom-lite?label=loom%20lite"></a>
  <a href="https://www.npmjs.com/package/@clickhouse/loom"><img alt="npm 의 TypeScript SDK" src="https://img.shields.io/npm/v/%40clickhouse%2Floom?label=typescript%20sdk"></a>
  <a href="../../LICENSE"><img alt="라이선스: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
</p>

ClickHouse Loom 은 코딩 에이전트를 위한 기억이며, 당신의 코드에 연결되어 있다. 코드 색인과 문서는 그 기억을 뒷받침하고, 서버는 직접 돌리는 하나다.

<p align="center">
  에이전트는 맞게 유지된다. 세션 비용은 줄어든다.<br>
  ClickHouse Loom 은 에이전트가 배운 내용을 그 대상 함수 옆에 저장하고, 그 함수가 바뀌면 에이전트에게 알린다.
</p>

<p align="center">
  ClickHouse 코드베이스에서 짝지어 실행한 Claude Code 세션에서, Loom 이 있는 세션의 점수가 더 높고 비용은 약 20% 낮다.
  <a href="#measured-results">측정 결과</a>
</p>

문제. `CLAUDE.md` 의 규칙과 아키텍처 메모는 코드가 바뀌면서 오래되고, 에이전트가 그중 하나를 따를 때까지 아무도 눈치채지 못한다. 에이전트는 세션마다 같은 코드베이스를 다시 배우고, 그 과정에서 컨텍스트를 쓴다.

<p align="center">
  <img src="../../docs/assets/readme/before-edit.gif" width="100%" alt="billing.py 를 고치기 전에 Loom 이 교훈을 출력하고, 어떤 커밋 이후 바뀌었다고 표시한다">
</p>

한 사람은 Loom Lite 를 로컬호스트에서 돌리며 Docker 도 로그인도 없다. 팀은 계정으로 같은 서버를 돌린다.

<a id="try-it"></a>

## 써 보기 <a id="get-started"></a>

노트북에서는 Docker 없이. Python 3.12 또는 3.13. 한 사람, 프로세스 하나: 기억, 코드 색인, 문서. 코드 색인의 컴파일러 계층은 꺼져 있다. [Loom 경량판](../../docs/use-cases/loom-lite.md)

```bash
uvx --python 3.13 clickhouse-loom-lite
# or install once, then:
pipx install --python 3.13 clickhouse-loom-lite
clickhouse-loom-lite
```

Docker 로, 팀이면:

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

대시보드는 [http://localhost:7777/ 로컬](http://localhost:7777/) 이다. Docker 명령을 다시 실행하면 그 설치를 그 자리에서 업그레이드한다. 그 머신에서 에이전트를 연결한다. 플러그인에는 토큰이 필요 없고, Lite 와 Docker 가 이 주소를 쓴다.

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Cursor: [플러그인](https://cursor.com/marketplace/clickhouse/clickhouse-loom)과 [MCP](https://cursor.com/marketplace/mcp/loom). 버튼은 로컬 서버를 더한다:

[![Cursor 에 Loom 추가](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=loom&config=eyJ1cmwiOiJodHRwOi8vbG9jYWxob3N0Ojc3NzcvbWNwP3Rvb2xzZXQ9Y29kaW5nIn0%3D)

[![VS Code 에 Loom 추가](https://img.shields.io/badge/VS_Code-Add_Loom-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)
[![VS Code Insiders 에 Loom 추가](https://img.shields.io/badge/VS_Code_Insiders-Add_Loom-24bfa5?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

설치할 것 없음: [![GitHub Codespaces 에서 열기](https://github.com/codespaces/badge.svg)](https://codespaces.new/ClickHouse/loom?quickstart=1)

팀은 [다중 사용자 모드](../../docs/getting-started/quickstart.md#start-in-multi-user-mode)로 시작하고 서버를 TLS 에 둔다. [배포](../../docs/operations/deployment.md#identity-modes)

이미지는 작은 로컬 임베딩 모델과, 요약을 쓰지 않는 자리 표시 모델로 부팅한다. **설정 → 모델과 키**에서 둘 다 제공자에 맞춘다. [모델과 키](../../docs/getting-started/models-and-keys.md)

<a id="use-cases"></a>

## 용도 <a id="what-loom-is-for"></a>

- **에이전트는 세션 사이에 잊는다.** 개인이든 팀이든. 한 세션에 저장한 교훈은 다음 세션에 있다. Claude Code 와 Codex 는 세션이 시작될 때 그것을 읽는다. [에이전트 연결](../../docs/getting-started/connect-a-coding-agent.md#how-do-i-give-claude-code-shared-memory)

- **`CLAUDE.md` 와 `AGENTS.md` 의 메모는 오래된다.** 함수가 바뀌어도 파일은 쓰인 그대로 남는다. Loom 은 교훈을 표시하고 커밋을 적으며, 사람이 검토할 줄을 제안할 수 있다. [지시 파일](../../docs/features/memory/repo-instructions.md)

- **세션마다 코드베이스를 다시 설명한다.** 개인이든 팀이든. 검색은 색인된 커밋에서 함수, 파일, 호출자를 찾는다. [저장소 색인](../../docs/getting-started/quickstart.md#optional-index-a-repository-on-the-released-stack)

- **여러 에이전트가 배운 것을 공유하지 않는다.** 개인: 로컬호스트, 로그인 없음, 그 머신의 에이전트가 공유한다. 팀: 계정과 사람마다 토큰. [다중 사용자 모드](../../docs/getting-started/quickstart.md#start-in-multi-user-mode)

- **에이전트가 저장소 전체를 grep 한다.** 모든 파일을 읽는 대신 색인을 검색한다. 숫자는 [측정 결과](#measured-results)에 있다. [코드 색인](../../docs/use-cases/code-intelligence.md)

- **답이 내부 문서에 있다.** 검색은 구절과 그것이 나온 문서를 돌려준다. [문서 검색](../../docs/use-cases/document-search.md)

<a id="limits"></a>

## 한계

- Cursor 는 같은 교훈을 읽지만 세션이 시작될 때 불러오지는 않는다.
- 커밋되지 않은 편집은 교훈을 표시하지 않고, 커밋되지 않은 체크아웃에서는 아무것도 읽지 않는다.
- 저장소 옆에 둔 문서는 교훈을 표시하는 연결이 아니다.
- Loom 은 `CLAUDE.md` 나 `AGENTS.md` 를 다시 쓰지 않는다. 제안된 줄은 사람이 검토한다. Claude Code 와 Codex 는 그것을 적용할 수 있고, [GitHub Actions 워크플로](../../docs/features/memory/repo-instructions.md#from-github-actions)가 풀 리퀘스트를 연다.
- 잘못된 교훈을 고치는 고리는 아직 나오는 중이다. [로드맵](https://github.com/ClickHouse/loom/issues/1232)
- Loom 은 에이전트 프레임워크가 아니고, 도구를 내놓는다고 모델이 호출하는 것은 아니다. [맞지 않을 때](../../docs/getting-started/overview.md#when-it-does-not-fit)

<a id="why-loom"></a>

## Loom 을 쓰는 이유

| | Markdown 파일 | Grep | Loom |
| --- | --- | --- | --- |
| 함수가 바뀔 때 | 파일은 쓰인 그대로 | 파일은 찾는다. 교훈은 저장하지 않는다 | 교훈을 표시하고 커밋을 적는다 |
| 여러 에이전트 | 파일을 가진 사람 | 체크아웃을 가진 사람 | 직접 돌리는 서버 하나 |

이름이 있는 도구, 각 사실은 그 도구 자신의 문서에서: [코딩 에이전트의 기억 도구 비교](../../docs/guides/compare-coding-agent-memory.md).

<a id="how-it-works"></a>

## 동작 <a id="what-happens-when-code-moves"></a>

1. **저장소를 색인한다.** 정의, 호출자, 그것들이 나온 커밋.
2. **함수에 교훈을 저장한다.** 그 커밋이 색인된 뒤, 교훈은 이동을 따라가고 함수가 바뀌면 표시된다. 공백과 주석은 표시하지 않는다. [연결이 동작하는 방식](../../docs/concepts/memory.md#memories-linked-to-code)
3. **코드 옆의 문서를 검색한다.** 적중은 어느 문서에서 왔는지 적는다.

<p align="center">
  <img src="../../docs/assets/readme/dashboard.gif" width="100%" alt="대시보드: 함수가 바뀌어 표시된 저장된 교훈, 그 함수 검색, 인용된 문서">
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

## 측정 결과 <a id="benchmark-details"></a>

| 평가 | Loom 있음 | Loom 없음 | 효율 | 범위 |
| --- | --- | --- | --- | --- |
| 코딩 에이전트 답변 품질 | **0.84** | 0.78 | **모델 비용 20% 낮음** | 24개 질문 × 3쌍 실행 |
| 코딩 에이전트 파일 위치 | **96.4%** | 91.4% | **모델 비용 21% 낮음** | 36개 질문 × 10쌍 실행 |
| 기억 대 전체 기록 답변 | **94%** | 90% | **읽기 프롬프트 토큰 91% 적음** | 짝지은 LongMemEval-S 질문 100개 |

두 코딩 설정 모두 ClickHouse 코드베이스에서 Claude Code(`claude-sonnet-5`)를 쓴다. 비용은 세션 전체의 모델 청구이며, Loom 서버 쪽 모델 호출, 호스팅, 색인은 빠진다. 답변 품질은 검증된 답의 요점을 얼마나 덮는지이고, 모순이 있으면 깎인다. 파일 위치는 에이전트가 지목하라는 최대 세 파일 안에 맞는 파일이 있는지를 센다.

기억 행은 같은 `gpt-5` 읽기로, 검색된 기억과 전체 대화 기록을 비교한다. 토큰 절감에는 기억 구성이 들어가지 않는다. 94% 와 90% 의 정확도 차이는 서술일 뿐, 통계적으로 확립되지 않았다.

**따로, Loom 의 `memory.ask` 구성은 LongMemEval-S 500문항 전부에서 답변 정확도 96.6% 였다.** 이것은 자체 답변 모델로 한 제품 평가이며, 위의 고정 읽기 비교가 아니다.

SWE-bench Verified 200건에서 이것은 파일 위치이며, 이슈 해결이 아니다. 처음 10개에 바뀐 파일이 있는 이슈: 코드 검색 **82%**, 색인된 모든 파일에 대한 BM25 **57%**, 처음 5개는 **76.5%**. `.py` 파일만의 BM25 는 79% 이고, 그 짝의 차이는 구분되지 않는다. [SWE-bench Verified 파일 위치](../../docs/benchmarks/results.md#swe-bench-verified-file-localization)

[절차와 산출물](../../docs/benchmarks/results.md)

<a id="integrations"></a>

## 연동

[Claude Code](../../docs/features/integrations/claude-code.md) · [Codex](../../docs/features/integrations/codex.md) · [Cursor](../../docs/features/integrations/cursor.md) · [Gemini CLI](../../docs/features/integrations/gemini-cli.md) · [VS Code](../../docs/features/integrations/vscode.md) · [다른 MCP 클라이언트](../../docs/features/integrations/mcp-clients.md) · [Python](../../docs/reference/python-sdk.md) · [TypeScript](../../docs/reference/typescript-sdk.md) · [Rust](../../docs/reference/rust-sdk.md) · [Go](../../sdk/go/README.md) · [.NET 클라이언트](../../sdk/dotnet/README.md)

<a id="faq"></a>

## 자주 묻는 질문

- **왜 `CLAUDE.md` 나 규칙 파일만으로는 부족한가?** 함수가 바뀌어도 파일은 쓰인 그대로 남는다. Loom 은 그 교훈에 표시를 하고 커밋을 적는다. Loom 이 제안한 줄은 사람이 검토한다.
- **왜 직접 호스트하는가?** 서버는 고른 머신에서 돈다. 노트북은 Loom Lite 를 돌린다. 팀은 Docker 설치를 계정과 함께 돌리고, TLS 위에 둔다.
- **코드가 옮겨지면 어떻게 되는가?** 저장소 색인이 끝나면, 교훈은 함수가 옮겨질 때 따라가고, 함수가 바뀌면 표시된다. 공백과 주석은 표시하지 않는다.
- **혼자 노트북에서 쓸 수 있는가?** 쓸 수 있다. `clickhouse-loom-lite` 는 로컬호스트의 프로세스 하나이고 Docker 가 없다. 그 머신의 에이전트를 위해 기억, 코드 색인, 문서를 둔다. 코드 색인의 컴파일러 계층은 꺼져 있다.

[문서](https://loom.clickhouse.com/docs) · [기여](../../CONTRIBUTING.md) · [이슈](https://github.com/ClickHouse/loom/issues) · [보안](../../SECURITY.md) · [라이선스 Apache-2.0](../../LICENSE)

Loom 이 그 머신에서 쓸모 있다면, [스타](https://github.com/ClickHouse/loom/stargazers)가 다른 사람이 찾는 데 도움이 된다.

<p align="center">
<!-- languages -->
  <a href="../../README.md">English</a> · <a href="../zh-CN/README.md">简体中文</a> · <a href="../ja/README.md">日本語</a> · 한국어 · <a href="../pt-BR/README.md">Português (Brasil)</a> · <a href="../es/README.md">Español</a>
  <br>
  <a href="https://loom.clickhouse.com/docs/ko/">문서</a>
  <!-- /languages -->
</p>

녹화는 [`before-edit.tape`](../../docs/assets/readme/tapes/before-edit.tape) 와 [`record-dashboard.mjs`](../../docs/assets/readme/scripts/record-dashboard.mjs) 이며, 이 저장소로 빌드한 서버에서 찍었다.

<!-- i18n: source=README.md blob=8d6fb28126442d5502def161535e0b6b1c055b9f model=claude-sonnet-5-5 -->
> Esta página é uma tradução automática da [página em inglês](https://github.com/ClickHouse/loom/blob/main/README.md), que prevalece.
> Machine-translated from the [English page](https://github.com/ClickHouse/loom/blob/main/README.md), which is authoritative.

<h1 align="center">ClickHouse Loom</h1>

<p align="center">
  Os agentes continuam certos. As sessões custam menos.<br>
  O ClickHouse Loom liga uma lição à sua função e a marca depois do commit indexado.
</p>

<p align="center">
  Em sessões pareadas do Claude Code no código do ClickHouse, as sessões com Loom pontuaram mais alto e custaram cerca de 20% menos.
  <a href="#measured-results">Resultados medidos</a>
</p>

> When I notice a rule in CLAUDE.md has gone stale, I just tell Claude Code to delete it.
>
> — piro0919, [comentário no Hacker News](https://news.ycombinator.com/item?id=50220870). Um comentário sobre o próprio uso, não um endosso.

> Feeding CLAUDE.md / architecture docs manually — helps, but gets stale fast.
>
> — donhardman, [comentário no Hacker News](https://news.ycombinator.com/item?id=47260742). Um comentário sobre o próprio uso, não um endosso.

<p align="center">
  <img src="../../docs/assets/readme/before-edit.gif" width="100%" alt="Antes de editar billing.py, o Loom imprime a lição e a marca como alterada desde um commit">
</p>

<p align="center">
  <a href="https://github.com/ClickHouse/loom/stargazers"><img alt="Estrelas no GitHub" src="https://img.shields.io/github/stars/ClickHouse/loom"></a>
  <a href="https://pypi.org/project/clickhouse-loom/"><img alt="SDK Python no PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom?label=python%20sdk"></a>
  <a href="https://www.npmjs.com/package/@clickhouse/loom"><img alt="SDK TypeScript no npm" src="https://img.shields.io/npm/v/%40clickhouse%2Floom?label=typescript%20sdk"></a>
  <a href="../../LICENSE"><img alt="Licença: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
</p>

Memória, um índice de código e documentos, num servidor que você executa. A instalação pessoal é localhost, sem login. Uma equipe executa o mesmo servidor com contas.

<a id="try-it"></a>

## Experimente <a id="get-started"></a>

Com o Docker instalado:

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

O painel é [http://localhost:7777/ local](http://localhost:7777/). Execute o comando de novo para atualizar no lugar. Nessa máquina, conecte um agente. Os plugins não precisam de token.

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Cursor: [complemento](https://cursor.com/marketplace/clickhouse/clickhouse-loom) e [MCP](https://cursor.com/marketplace/mcp/loom). O botão adiciona o servidor local:

[![Adicionar o Loom ao Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=loom&config=eyJ1cmwiOiJodHRwOi8vbG9jYWxob3N0Ojc3NzcvbWNwP3Rvb2xzZXQ9Y29kaW5nIn0%3D)

[![Adicionar o Loom ao VS Code](https://img.shields.io/badge/VS_Code-Add_Loom-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)
[![Adicionar o Loom ao VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Add_Loom-24bfa5?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

Nada para instalar: [![Abrir no GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/ClickHouse/loom?quickstart=1)

Uma equipe começa no [modo multiusuário](../../docs/getting-started/quickstart.md#start-in-multi-user-mode) e mantém o servidor em TLS. [Implantação](../../docs/operations/deployment.md#identity-modes)

A imagem sobe com um modelo pequeno de embedding local e um modelo substituto que não escreve resumos. Aponte os dois para um provedor em **Configurações → Modelos e chaves**. [Modelos e chaves](../../docs/getting-started/models-and-keys.md)

Um pacote sem Docker ainda não está no PyPI. [Loom enxuto](../../docs/use-cases/loom-lite.md)

<a id="use-cases"></a>

## Casos de uso <a id="what-loom-is-for"></a>

**O agente esquece entre sessões.** Sozinho ou em equipe. Uma lição salva numa sessão está na seguinte. Claude Code e Codex a carregam quando a sessão começa. [Conectar um agente](../../docs/getting-started/connect-a-coding-agent.md#how-do-i-give-claude-code-shared-memory)

**As notas em `CLAUDE.md` e `AGENTS.md` ficam velhas.** O arquivo permanece como foi escrito quando a função muda. O Loom marca a lição e nomeia o commit, e pode propor linhas para uma pessoa revisar. [Arquivos de instrução](../../docs/features/memory/repo-instructions.md)

**Toda sessão explica o código de novo.** Sozinho ou em equipe. A busca acha a função, o arquivo e quem chama, a partir do commit indexado. [Indexar um repositório](../../docs/getting-started/quickstart.md#optional-index-a-repository-on-the-released-stack)

**Vários agentes não compartilham o que aprenderam.** Sozinho: localhost, sem login, e os agentes dessa máquina compartilham. Equipe: contas e um token por pessoa. [Modo multiusuário](../../docs/getting-started/quickstart.md#start-in-multi-user-mode)

**O agente faz grep no repositório inteiro.** Busque o índice em vez de ler cada arquivo. Os números estão em [Resultados medidos](#measured-results). [Índice de código](../../docs/use-cases/code-intelligence.md)

**A resposta está num documento interno.** A busca devolve a passagem e o documento de onde ela veio. [Busca em documentos](../../docs/use-cases/document-search.md)

<a id="limits"></a>

## Limites

- O Cursor lê as mesmas lições e não as carrega quando uma sessão começa.
- Uma edição que não foi commitada não marca uma lição, e nada é lido de um checkout sem commit.
- Um documento guardado ao lado de um repositório não é o vínculo que marca uma lição.
- O Loom não reescreve `CLAUDE.md` nem `AGENTS.md`. Uma pessoa revisa as linhas propostas. Claude Code e Codex podem aplicá-las, e um [fluxo do GitHub Actions](../../docs/features/memory/repo-instructions.md#from-github-actions) abre um pull request.
- Um ciclo que corrige uma lição errada ainda está sendo lançado. [Roteiro](https://github.com/ClickHouse/loom/issues/1232)
- O Loom não é um framework de agentes, e oferecer uma ferramenta não faz o modelo chamá-la. [Quando não serve](../../docs/getting-started/overview.md#when-it-does-not-fit)

<a id="why-loom"></a>

## Por que o Loom

| | Um arquivo Markdown | Grep | Loom |
| --- | --- | --- | --- |
| Quando a função muda | O arquivo fica como foi escrito | Acha o arquivo. Não guarda lição | Marca a lição e nomeia o commit |
| Vários agentes | Quem tem o arquivo | Quem tem o checkout | Um servidor que você executa |

Ferramentas nomeadas, cada fato vindo da própria documentação da ferramenta: [comparar ferramentas de memória para agentes de código](../../docs/guides/compare-coding-agent-memory.md).

<a id="how-it-works"></a>

## Como funciona <a id="what-happens-when-code-moves"></a>

1. **Indexe o repositório.** Definições, quem chama e o commit de onde vieram.
2. **Salve uma lição na função.** Depois que esse commit é indexado, a lição segue uma mudança de lugar e é marcada quando a função muda. Espaço em branco e comentários não a marcam. [Como o vínculo funciona](../../docs/concepts/memory.md#memories-linked-to-code)
3. **Busque documentos ao lado do código.** Um acerto nomeia o documento de onde veio.

<p align="center">
  <img src="../../docs/assets/readme/dashboard.gif" width="100%" alt="Painel: uma lição salva marcada porque sua função mudou, uma busca por essa função e um documento citado">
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

## Resultados medidos <a id="benchmark-details"></a>

| Avaliação | Com Loom | Sem Loom | Ganho de eficiência | Escopo |
| --- | --- | --- | --- | --- |
| Qualidade da resposta do agente de código | **0.84** | 0.78 | **custo do modelo 20% menor** | 24 perguntas × 3 execuções pareadas |
| Localização de arquivo do agente de código | **96.4%** | 91.4% | **custo do modelo 21% menor** | 36 perguntas × 10 execuções pareadas |
| Memória contra respostas do histórico completo | **94%** | 90% | **91% menos tokens de prompt do leitor** | 100 perguntas pareadas do LongMemEval-S |

As duas configurações de código usam Claude Code (`claude-sonnet-5`) no código do ClickHouse; o custo é a conta de modelo da sessão inteira, sem as chamadas de modelo do servidor do Loom, a hospedagem e a indexação. A qualidade da resposta mede a cobertura dos pontos de uma resposta verificada, com penalidade por contradição. A localização de arquivo conta se o arquivo certo está entre os até três arquivos que o agente deve nomear.

A linha de memória compara memórias recuperadas com o histórico completo da conversa, usando o mesmo leitor `gpt-5`. A economia de tokens exclui a construção da memória; a diferença de precisão de 94% contra 90% é descritiva, não estabelecida estatisticamente.

**À parte, a configuração `memory.ask` do Loom marcou 96.6% de precisão de resposta nas 500 perguntas do LongMemEval-S.** Esta é uma avaliação do produto com os próprios modelos de resposta configurados, não a comparação de leitor fixo acima.

No SWE-bench Verified, 200 questões, isto é localização de arquivo, não resolução da questão. Questões com um arquivo alterado nos primeiros 10: busca de código **82%**, BM25 sobre cada arquivo indexado **57%**, e **76.5%** nos primeiros 5. BM25 só sobre arquivos `.py` é 79%, e essa diferença pareada não se distingue. [Localização de arquivo no SWE-bench Verified](../../docs/benchmarks/results.md#swe-bench-verified-file-localization)

[Protocolos e artefatos](../../docs/benchmarks/results.md)

<a id="integrations"></a>

## Integrações

[Claude Code](../../docs/features/integrations/claude-code.md) · [Codex](../../docs/features/integrations/codex.md) · [Cursor](../../docs/features/integrations/cursor.md) · [Gemini CLI](../../docs/features/integrations/gemini-cli.md) · [VS Code](../../docs/features/integrations/vscode.md) · [outros clientes MCP](../../docs/features/integrations/mcp-clients.md) · [Python](../../docs/reference/python-sdk.md) · [TypeScript](../../docs/reference/typescript-sdk.md) · [Rust](../../docs/reference/rust-sdk.md) · [Go](../../sdk/go/README.md) · [cliente .NET](../../sdk/dotnet/README.md)

[Documentação](https://loom.clickhouse.com/docs) · [contribuir](../../CONTRIBUTING.md) · [problemas](https://github.com/ClickHouse/loom/issues) · [segurança](../../SECURITY.md) · [licença Apache-2.0](../../LICENSE)

Se o Loom for útil na sua máquina, uma [estrela](https://github.com/ClickHouse/loom/stargazers) ajuda outras pessoas a encontrá-lo.

<p align="center">
  <!-- languages -->
  <a href="../../README.md">English</a> · <a href="../zh-CN/README.md">简体中文</a> · <a href="../ja/README.md">日本語</a> · <a href="../ko/README.md">한국어</a> · Português (Brasil) · <a href="../es/README.md">Español</a>
  <br>
  <a href="https://loom.clickhouse.com/docs/pt-BR/">Documentação</a>
  <!-- /languages -->
</p>

As capturas são [`before-edit.tape`](../../docs/assets/readme/tapes/before-edit.tape) e [`record-dashboard.mjs`](../../docs/assets/readme/scripts/record-dashboard.mjs), gravadas contra um servidor construído deste repositório.

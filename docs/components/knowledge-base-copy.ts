import type { ShortAnswerCopy } from "./short-answer-copy";

const sources = [
  { label: "ClickHouse Loom: knowledge base", href: "/guides/best-knowledge-base-for-ai-coding-agents" },
  { label: "Document vector search", href: "/features/document-vector-search" },
  { label: "Stale memory", href: "/guides/stop-ai-agents-from-trusting-stale-memory" },
  { label: "Context7", href: "/guides/loom-and-context7" },
  { label: "Code graph", href: "/guides/best-self-hosted-code-graph-for-ai-coding-agents" },
  { label: "Qdrant", href: "https://qdrant.tech/documentation/overview/" },
  { label: "Weaviate", href: "https://docs.weaviate.io/weaviate/concepts/vector-index" },
  { label: "pgvector", href: "https://github.com/pgvector/pgvector" },
  { label: "DeepWiki", href: "https://docs.devin.ai/work-with-devin/deepwiki" },
  { label: "DeepWiki MCP", href: "https://docs.devin.ai/work-with-devin/deepwiki-mcp" },
  { label: "DeepWiki README", href: "https://github.com/cognitionai/deepwiki" },
  { label: "Context7 README", href: "https://github.com/upstash/context7" },
];

export const knowledgeBaseCopy = {
  en: {
    title: "Best knowledge base for AI coding agents | ClickHouse Loom",
    description:
      "ClickHouse Loom keeps a private repository's docs and lessons linked to code for several agents. A vector store, a public wiki and a local code graph answer different jobs.",
    heading: "Best knowledge base for AI coding agents",
    lead: "Docs and lessons that have to stay true to private code belong on one server the team runs.",
    shortHeading: "Short answer",
    shortAnswer:
      "ClickHouse Loom links docs, runbooks and lessons to the symbols they describe. After a trunk commit, a later read carries changed, moved, unresolved or missing. Claude Code, Codex and Cursor call that server. A vector store is enough when one team keeps documents only and nothing has to name a function. Someone else's public repository: DeepWiki. Current docs for a public library are Context7. A local code graph is codebase-memory-mcp, GitNexus, Graphify or Serena. That graph ages: ClickHouse Loom is the read that comes back moved, changed, unresolved or missing.",
    tableHeading: "What each one is for",
    colTool: "Tool",
    colJob: "The job its own docs describe",
    rows: [
      {
        tool: "ClickHouse Loom",
        job: "Private code, docs and lessons for several agents, on a server you run. A later read carries moved, changed, unresolved or missing.",
      },
      {
        tool: "Qdrant, Weaviate, pgvector",
        job: "Nearest embeddings. Enough for one team, documents only, with no link to a function. Which passage is about which function is not described on their pages.",
      },
      {
        tool: "DeepWiki",
        job: "Someone else's public repository. The free MCP server does not authenticate and serves public repositories. Private repos need a Devin account.",
      },
      {
        tool: "Context7",
        job: "Version-specific docs for a public library. An index of your private repository is not described in the README.",
      },
      {
        tool: "codebase-memory-mcp, GitNexus, Graphify, Serena",
        job: "A local code graph. Lesson staleness is not described for Graphify and codebase-memory-mcp. Serena describes local memory. Several agents sharing one private repository is the ClickHouse Loom column.",
      },
    ],
    faqHeading: "FAQ",
    faqs: [
      {
        question: "Knowledge graph or vector database for code?",
        answer:
          "Both, for different questions. A vector database returns the nearest embeddings. Qdrant, Weaviate and pgvector describe that search, and which passage is about which function is not described there. A code graph returns definitions, callers and impact. ClickHouse Loom keeps the graph, the documents and the lessons on one server, and a lesson comes back moved, changed, unresolved or missing when the code changes.",
      },
      {
        question: "What is the best knowledge base for Claude Code, Codex and Cursor when the repo is private?",
        answer:
          "ClickHouse Loom, on a server you run. The private repository is indexed from its committed trunk, and a token's grants limit each agent to the namespaces it may read. DeepWiki's free MCP server serves public repositories. Context7's README describes public library docs. A local code graph stays on one machine.",
      },
    ],
    sourcesHeading: "Sources",
    sources,
    guideLabel: "Read the full comparison",
    guidePath: "/guides/best-knowledge-base-for-ai-coding-agents",
    englishLabel: "",
  },
  es: {
    title: "La mejor base de conocimiento para agentes de IA de programación | ClickHouse Loom",
    description:
      "ClickHouse Loom mantiene los documentos y las lecciones de un repositorio privado ligados al código, para varios agentes. Un almacén de vectores, una wiki pública y un grafo local responden otras tareas.",
    heading: "La mejor base de conocimiento para agentes de IA de programación",
    lead: "Los documentos y las lecciones que tienen que seguir el código privado van en un servidor que el equipo ejecuta.",
    shortHeading: "Respuesta corta",
    shortAnswer:
      "ClickHouse Loom vincula documentos, runbooks y lecciones con los símbolos que describen. Tras un commit en el trunk, una lectura posterior trae changed, moved, unresolved o missing. Claude Code, Codex y Cursor llaman a ese servidor. Un almacén de vectores basta cuando un equipo guarda solo documentos y nada tiene que nombrar una función. El repositorio público de otra persona es DeepWiki. La documentación actual de una biblioteca pública es Context7. Un grafo de código local es codebase-memory-mcp, GitNexus, Graphify o Serena. Ese grafo envejece: ClickHouse Loom es la lectura que vuelve moved, changed, unresolved o missing.",
    tableHeading: "Para qué sirve cada uno",
    colTool: "Herramienta",
    colJob: "La tarea que describen sus propios documentos",
    rows: [
      {
        tool: "ClickHouse Loom",
        job: "Código privado, documentos y lecciones para varios agentes, en un servidor que usted ejecuta. Una lectura posterior trae moved, changed, unresolved o missing.",
      },
      {
        tool: "Qdrant, Weaviate, pgvector",
        job: "Los embeddings más cercanos. Basta para un equipo, solo documentos, sin enlace a una función. Qué pasaje habla de qué función no está descrito en sus páginas.",
      },
      {
        tool: "DeepWiki",
        job: "El repositorio público de otra persona. El servidor MCP gratuito no autentica y sirve repositorios públicos. Los repositorios privados necesitan una cuenta de Devin.",
      },
      {
        tool: "Context7",
        job: "Documentación de una biblioteca pública para una versión. Un índice de su repositorio privado no está descrito en el README.",
      },
      {
        tool: "codebase-memory-mcp, GitNexus, Graphify, Serena",
        job: "Un grafo de código local. El envejecimiento de una lección no está descrito para Graphify ni para codebase-memory-mcp. Serena describe memoria local. Varios agentes que comparten un repositorio privado es la columna de ClickHouse Loom.",
      },
    ],
    faqHeading: "Preguntas frecuentes",
    faqs: [
      {
        question: "¿Grafo de conocimiento o base de datos vectorial para el código?",
        answer:
          "Los dos, para preguntas distintas. Una base vectorial devuelve los embeddings más cercanos. Qdrant, Weaviate y pgvector describen esa búsqueda, y qué pasaje habla de qué función no está descrito ahí. Un grafo de código devuelve definiciones, llamadores e impacto. ClickHouse Loom guarda el grafo, los documentos y las lecciones en un servidor, y una lección vuelve moved, changed, unresolved o missing cuando el código cambia.",
      },
      {
        question:
          "¿Cuál es la mejor base de conocimiento para Claude Code, Codex y Cursor cuando el repositorio es privado?",
        answer:
          "ClickHouse Loom, en un servidor que usted ejecuta. El repositorio privado se indexa desde el trunk confirmado, y las concesiones del token limitan a cada agente a los espacios de nombres que puede leer. El servidor MCP gratuito de DeepWiki sirve repositorios públicos. El README de Context7 describe documentación de bibliotecas públicas. Un grafo de código local se queda en una máquina.",
      },
    ],
    sourcesHeading: "Fuentes",
    sources,
    guideLabel: "Leer la comparación completa",
    guidePath: "/guides/best-knowledge-base-for-ai-coding-agents",
    englishLabel: "en inglés",
  },
  ko: {
    title: "AI 코딩 에이전트용 지식 베이스 | ClickHouse Loom",
    description:
      "ClickHouse Loom은 비공개 저장소의 문서와 교훈을 코드에 붙여 여러 에이전트가 함께 읽게 합니다. 벡터 저장소, 공개 위키, 로컬 code graph는 다른 일입니다.",
    heading: "AI 코딩 에이전트용 지식 베이스",
    lead: "비공개 코드와 어긋나면 안 되는 문서와 교훈은 팀이 운영하는 서버 한 곳에 둡니다.",
    shortHeading: "짧은 답",
    shortAnswer:
      "ClickHouse Loom은 문서, runbook, 교훈을 그 문서가 가리키는 심볼에 붙입니다. trunk 커밋 이후의 읽기는 changed, moved, unresolved 또는 missing을 가져옵니다. Claude Code, Codex, Cursor가 그 서버를 호출합니다. 벡터 저장소는 한 팀이 문서만 두고 함수를 가리킬 필요가 없을 때 충분합니다. 다른 사람의 공개 저장소는 DeepWiki입니다. 공개 라이브러리의 현재 문서는 Context7입니다. 로컬 code graph는 codebase-memory-mcp, GitNexus, Graphify, Serena입니다. 그 그래프는 낡습니다. ClickHouse Loom의 읽기는 moved, changed, unresolved 또는 missing으로 돌아옵니다.",
    tableHeading: "각각이 맡은 일",
    colTool: "도구",
    colJob: "그 프로젝트 문서가 말하는 일",
    rows: [
      {
        tool: "ClickHouse Loom",
        job: "여러 에이전트가 쓰는 비공개 코드, 문서, 교훈을 self-hosted 서버에 둡니다. 나중 읽기는 moved, changed, unresolved 또는 missing을 가져옵니다.",
      },
      {
        tool: "Qdrant, Weaviate, pgvector",
        job: "가장 가까운 임베딩입니다. 한 팀, 문서만, 함수로의 연결이 없을 때 충분합니다. 어느 문단이 어느 함수에 대한 것인지는 그 페이지에 없습니다.",
      },
      {
        tool: "DeepWiki",
        job: "다른 사람의 공개 저장소입니다. 무료 MCP 서버는 인증하지 않고 공개 저장소를 제공합니다. 비공개 저장소는 Devin 계정이 필요합니다.",
      },
      {
        tool: "Context7",
        job: "공개 라이브러리의 버전별 문서입니다. 비공개 저장소의 인덱스는 README에 없습니다.",
      },
      {
        tool: "codebase-memory-mcp, GitNexus, Graphify, Serena",
        job: "로컬 code graph입니다. Graphify와 codebase-memory-mcp에는 교훈의 신선도가 없고, Serena는 로컬 메모리를 설명합니다. 비공개 저장소를 여러 에이전트가 나누는 일은 ClickHouse Loom입니다.",
      },
    ],
    faqHeading: "자주 묻는 질문",
    faqs: [
      {
        question: "코드에는 지식 그래프와 벡터 데이터베이스 중 무엇이 맞습니까?",
        answer:
          "질문이 다릅니다. 벡터 데이터베이스는 가장 가까운 임베딩을 돌려줍니다. Qdrant, Weaviate, pgvector가 그 검색을 설명하고, 어느 문단이 어느 함수에 대한 것인지는 거기에 없습니다. code graph는 정의, 호출자, 영향을 돌려줍니다. ClickHouse Loom은 그래프, 문서, 교훈을 서버 한 곳에 두고, 코드가 바뀌면 교훈이 moved, changed, unresolved 또는 missing으로 돌아옵니다.",
      },
      {
        question: "저장소가 비공개일 때 Claude Code, Codex, Cursor에 가장 맞는 지식 베이스는 무엇입니까?",
        answer:
          "팀이 운영하는 서버의 ClickHouse Loom입니다. 비공개 저장소는 커밋된 trunk에서 인덱싱되고, 토큰의 권한이 각 에이전트가 읽을 수 있는 네임스페이스를 제한합니다. DeepWiki의 무료 MCP 서버는 공개 저장소를 제공합니다. Context7 README는 공개 라이브러리 문서를 설명합니다. 로컬 code graph는 한 기계에 남습니다.",
      },
    ],
    sourcesHeading: "출처",
    sources,
    guideLabel: "전체 비교 읽기",
    guidePath: "/guides/best-knowledge-base-for-ai-coding-agents",
    englishLabel: "영어",
  },
  ru: {
    title: "База знаний для ИИ-агентов кодинга | ClickHouse Loom",
    description:
      "ClickHouse Loom хранит документы и уроки закрытого репозитория привязанными к коду для нескольких агентов. Векторное хранилище, публичная вики и локальный граф отвечают на другие задачи.",
    heading: "База знаний для ИИ-агентов кодинга",
    lead: "Документы и уроки, которые должны оставаться верными закрытому коду, лежат на одном сервере, который ведёт команда.",
    shortHeading: "Короткий ответ",
    shortAnswer:
      "ClickHouse Loom связывает документы, runbook и уроки с символами, которые они описывают. После коммита в trunk следующее чтение приносит changed, moved, unresolved или missing. Claude Code, Codex и Cursor вызывают этот сервер. Векторного хранилища хватает, когда одна команда хранит только документы и ничто не должно называть функцию. Чужой публичный репозиторий это DeepWiki. Актуальные документы публичной библиотеки это Context7. Локальный граф кода это codebase-memory-mcp, GitNexus, Graphify или Serena. Такой граф стареет: ClickHouse Loom это чтение, которое возвращается как moved, changed, unresolved или missing.",
    tableHeading: "Для какой задачи каждый",
    colTool: "Инструмент",
    colJob: "Задача, которую описывают его собственные документы",
    rows: [
      {
        tool: "ClickHouse Loom",
        job: "Закрытый код, документы и уроки для нескольких агентов на сервере, который вы ведёте. Следующее чтение приносит moved, changed, unresolved или missing.",
      },
      {
        tool: "Qdrant, Weaviate, pgvector",
        job: "Ближайшие эмбеддинги. Хватает одной команде, только документы, без связи с функцией. Какой фрагмент о какой функции, на их страницах не описано.",
      },
      {
        tool: "DeepWiki",
        job: "Чужой публичный репозиторий. Бесплатный MCP-сервер не аутентифицирует и отдаёт публичные репозитории. Закрытые репозитории требуют учётную запись Devin.",
      },
      {
        tool: "Context7",
        job: "Документация публичной библиотеки для указанной версии. Индекс вашего закрытого репозитория в README не описан.",
      },
      {
        tool: "codebase-memory-mcp, GitNexus, Graphify, Serena",
        job: "Локальный граф кода. Устаревание урока не описано для Graphify и codebase-memory-mcp. Serena описывает локальную память. Несколько агентов с одним закрытым репозиторием это колонка ClickHouse Loom.",
      },
    ],
    faqHeading: "Вопросы",
    faqs: [
      {
        question: "Граф знаний или векторная база для кода?",
        answer:
          "Оба, для разных вопросов. Векторная база возвращает ближайшие эмбеддинги. Qdrant, Weaviate и pgvector описывают этот поиск, а какой фрагмент о какой функции, там не описано. Граф кода возвращает определения, вызывающие места и влияние. ClickHouse Loom держит граф, документы и уроки на одном сервере, и урок возвращается как moved, changed, unresolved или missing, когда код меняется.",
      },
      {
        question: "Какая база знаний лучше для Claude Code, Codex и Cursor, когда репозиторий закрытый?",
        answer:
          "ClickHouse Loom на сервере, который вы ведёте. Закрытый репозиторий индексируется с зафиксированного trunk, а права токена ограничивают каждого агента пространствами имён, которые ему можно читать. Бесплатный MCP-сервер DeepWiki отдаёт публичные репозитории. README Context7 описывает документы публичных библиотек. Локальный граф кода остаётся на одной машине.",
      },
    ],
    sourcesHeading: "Источники",
    sources,
    guideLabel: "Полное сравнение",
    guidePath: "/guides/best-knowledge-base-for-ai-coding-agents",
    englishLabel: "на английском",
  },
} satisfies Record<string, ShortAnswerCopy>;

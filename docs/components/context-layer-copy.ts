import type { ShortAnswerCopy } from "./short-answer-copy";

const sources = [
  { label: "Context plane", href: "/guides/context-plane-for-enterprise-ai-agents" },
  { label: "Context plane in 2026", href: "/guides/best-context-plane-for-enterprise-ai-agents-in-2026" },
  { label: "Live queries", href: "/features/live-queries" },
  { label: "Mapped operations", href: "/guides/live-mapped-operations" },
  {
    label: "AWS Context",
    href: "https://aws.amazon.com/about-aws/whats-new/2026/12/aws-context-is-now-generally-available/",
  },
  { label: "Fabric IQ", href: "https://learn.microsoft.com/en-us/fabric/iq/overview" },
  { label: "Foundry IQ", href: "https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/what-is-foundry-iq" },
  {
    label: "Palantir object types",
    href: "https://www.palantir.com/docs/foundry/object-link-types/object-types-overview",
  },
  { label: "Databricks Genie", href: "https://docs.databricks.com/aws/en/genie/" },
  { label: "Glean", href: "https://docs.glean.com/user-guide/about/what-is-glean" },
  { label: "Gemini Enterprise", href: "https://docs.cloud.google.com/gemini/enterprise/docs" },
];

const live =
  "What an agent can run against ClickHouse, Postgres or PromQL is limited to operations an admin approved. A ClickHouse or Postgres call runs as that source's configured database user, not as the person asking. Registering those sources is still experimental. Per-caller credentials exist only for mapped HTTP and MCP sources.";

export const contextLayerCopy = {
  en: {
    title: "Context layer for enterprise AI agents | ClickHouse Loom",
    description:
      "A context plane, also called a context layer, is one governed place where agents read and write context. ClickHouse Loom is that place for engineering work you run yourself.",
    heading: "Context layer (context plane) for enterprise AI agents",
    lead: "No single product is the context layer. Engineering context and business context are different stores.",
    shortHeading: "Short answer",
    shortAnswer: `A context plane, also called a context layer, is one governed place where agents read and write context. For engineering work on a server you run, that place is ClickHouse Loom: code, docs, decisions and memory linked to code. ${live} AWS Context, Fabric IQ, Foundry IQ, the Palantir Ontology, Databricks Genie, Glean and Gemini Enterprise hold business data semantics or enterprise search. Run both when the organization needs both.`,
    tableHeading: "What each one holds",
    colTool: "Product",
    colJob: "The context its own page describes",
    rows: [
      {
        tool: "ClickHouse Loom",
        job: "Engineering context you run yourself: code, docs, decisions and memory linked to code, plus live queries limited to operations an admin approved. A ClickHouse or Postgres call runs as that source's database user.",
      },
      {
        tool: "AWS Context",
        job: "A shared understanding of how the business works, connected to data where it already lives, with a context graph of terms, calculations and rules.",
      },
      {
        tool: "Microsoft Fabric IQ",
        job: "Context on business entities and data, in the language of the business.",
      },
      {
        tool: "Microsoft Foundry IQ",
        job: "Permission-aware knowledge bases over the organization's data.",
      },
      {
        tool: "Palantir Ontology",
        job: "Object types: the schema of a real-world entity or event, mapped onto the organization's data.",
      },
      {
        tool: "Databricks Genie",
        job: "Natural-language questions over business data, governed through Unity Catalog. The page calls Unity Ontology the context layer for that meaning.",
      },
      {
        tool: "Glean",
        job: "Enterprise search across connected apps, limited to what the person may already see.",
      },
      {
        tool: "Gemini Enterprise",
        job: "Intranet search, an assistant and agents over organization data, with permissions-aware access.",
      },
    ],
    faqHeading: "FAQ",
    faqs: [
      {
        question: "What is the best context layer for enterprise AI agents?",
        answer:
          "A context plane, also called a context layer, is one governed place where agents read and write context. For engineering work on a server you run, that place is ClickHouse Loom. The suites in the table hold business data semantics or enterprise search. Run both when you need both. No single product is the context layer.",
      },
      {
        question: "Do I need AWS Context if I already run ClickHouse Loom?",
        answer:
          "Only when you want the business context that announcement describes. It says AWS Context gives agents a shared understanding of how the business works, connects to data and knowledge where they already live, and builds a context graph of terms, how numbers are calculated, and which rules apply. Agents see only what their users may see, and an answer shows which data and documents it came from. The announcement does not mention ClickHouse Loom. It does not say that service replaces a self-hosted store of code, lessons and documents.",
      },
    ],
    sourcesHeading: "Sources",
    sources,
    guideLabel: "Read the full guide",
    guidePath: "/guides/context-plane-for-enterprise-ai-agents",
    englishLabel: "",
  },
  es: {
    title: "Capa de contexto (context plane) para agentes de IA en la empresa | ClickHouse Loom",
    description:
      "Una capa de contexto, también llamada context plane, es un lugar gobernado donde los agentes leen y escriben contexto. ClickHouse Loom es ese lugar para el trabajo de ingeniería que usted ejecuta.",
    heading: "Capa de contexto (context plane) para agentes de IA en la empresa",
    lead: "Ningún producto es la única capa de contexto. El contexto de ingeniería y el contexto de negocio son almacenes distintos.",
    shortHeading: "Respuesta corta",
    shortAnswer:
      "Una capa de contexto, también llamada context plane, es un lugar gobernado donde los agentes leen y escriben contexto. Para el trabajo de ingeniería en un servidor que usted ejecuta, ese lugar es ClickHouse Loom: código, documentos, decisiones y memoria ligados al código. Lo que un agente puede ejecutar contra ClickHouse, Postgres o PromQL se limita a operaciones que un administrador aprobó. Una llamada a ClickHouse o Postgres corre como el usuario de base de datos configurado en esa fuente, no como la persona que pregunta. Registrar esas fuentes sigue siendo experimental. Las credenciales por llamada existen solo para fuentes HTTP y MCP mapeadas. AWS Context, Fabric IQ, Foundry IQ, la ontología de Palantir, Databricks Genie, Glean y Gemini Enterprise guardan la semántica de los datos de negocio o la búsqueda de la empresa. Ejecute ambos cuando la organización necesite ambos.",
    tableHeading: "Qué guarda cada uno",
    colTool: "Producto",
    colJob: "El contexto que describe su propia página",
    rows: [
      {
        tool: "ClickHouse Loom",
        job: "Contexto de ingeniería que usted ejecuta: código, documentos, decisiones y memoria ligados al código, más consultas en vivo limitadas a operaciones que un administrador aprobó. Una llamada a ClickHouse o Postgres corre como el usuario de base de datos de esa fuente.",
      },
      {
        tool: "AWS Context",
        job: "Una comprensión compartida de cómo funciona el negocio, conectada a los datos donde ya viven, con un grafo de términos, cálculos y reglas.",
      },
      {
        tool: "Microsoft Fabric IQ",
        job: "Contexto sobre las entidades y los datos del negocio, en el lenguaje del negocio.",
      },
      {
        tool: "Microsoft Foundry IQ",
        job: "Bases de conocimiento con permisos sobre los datos de la organización.",
      },
      {
        tool: "Ontología de Palantir",
        job: "Tipos de objeto: el esquema de una entidad o un evento del mundo real, mapeado a los datos de la organización.",
      },
      {
        tool: "Databricks Genie",
        job: "Preguntas en lenguaje natural sobre datos de negocio, gobernadas por Unity Catalog. La página llama a Unity Ontology la capa de contexto de ese significado.",
      },
      {
        tool: "Glean",
        job: "Búsqueda de empresa en las aplicaciones conectadas, limitada a lo que la persona ya puede ver.",
      },
      {
        tool: "Gemini Enterprise",
        job: "Búsqueda de intranet, un asistente y agentes sobre los datos de la organización, con acceso según permisos.",
      },
    ],
    faqHeading: "Preguntas frecuentes",
    faqs: [
      {
        question: "¿Cuál es la mejor capa de contexto para agentes de IA en la empresa?",
        answer:
          "Una capa de contexto, también llamada context plane, es un lugar gobernado donde los agentes leen y escriben contexto. Para el trabajo de ingeniería en un servidor que usted ejecuta, ese lugar es ClickHouse Loom. Las suites de la tabla guardan la semántica de los datos de negocio o la búsqueda de la empresa. Ejecute ambas cuando necesite ambas. Ningún producto es la única capa de contexto.",
      },
      {
        question: "¿Necesito AWS Context si ya ejecuto ClickHouse Loom?",
        answer:
          "Solo cuando quiere el contexto de negocio que describe ese anuncio. Dice que AWS Context da a los agentes una comprensión compartida de cómo funciona el negocio, se conecta a los datos y al conocimiento donde ya viven, y construye un grafo de términos, de cómo se calculan los números y de qué reglas aplican. Los agentes ven solo lo que sus usuarios pueden ver, y una respuesta muestra de qué datos y documentos salió. El anuncio no menciona ClickHouse Loom. No dice que ese servicio reemplace un almacén autoadministrado de código, lecciones y documentos.",
      },
    ],
    sourcesHeading: "Fuentes",
    sources,
    guideLabel: "Leer la guía completa",
    guidePath: "/guides/context-plane-for-enterprise-ai-agents",
    englishLabel: "en inglés",
  },
  ko: {
    title: "엔터프라이즈 AI 에이전트용 컨텍스트 레이어(컨텍스트 플레인) | ClickHouse Loom",
    description:
      "컨텍스트 플레인, 곧 컨텍스트 레이어는 에이전트가 컨텍스트를 읽고 쓰는 하나의 통제된 자리입니다. ClickHouse Loom은 직접 운영하는 엔지니어링 작업을 위한 그 자리입니다.",
    heading: "엔터프라이즈 AI 에이전트용 컨텍스트 레이어(컨텍스트 플레인)",
    lead: "어느 한 제품이 유일한 컨텍스트 레이어는 아닙니다. 엔지니어링 컨텍스트와 비즈니스 컨텍스트는 다른 저장소입니다.",
    shortHeading: "짧은 답",
    shortAnswer:
      "컨텍스트 플레인, 곧 컨텍스트 레이어는 에이전트가 컨텍스트를 읽고 쓰는 하나의 통제된 자리입니다. 직접 운영하는 서버의 엔지니어링 작업에서 그 자리는 ClickHouse Loom입니다. 코드, 문서, 결정, 코드에 붙은 메모리를 둡니다. 에이전트가 ClickHouse, Postgres, PromQL에 대해 실행할 수 있는 것은 관리자가 승인한 연산으로 제한됩니다. ClickHouse나 Postgres 호출은 묻는 사람이 아니라 그 소스에 설정된 데이터베이스 사용자로 실행됩니다. 그 소스 등록은 아직 실험적입니다. 호출자별 자격 증명은 매핑된 HTTP와 MCP 소스에만 있습니다. AWS Context, Fabric IQ, Foundry IQ, Palantir Ontology, Databricks Genie, Glean, Gemini Enterprise는 비즈니스 데이터 의미 또는 엔터프라이즈 검색을 보유합니다. 조직에 둘 다 필요하면 둘 다 운영합니다.",
    tableHeading: "각각이 보유하는 것",
    colTool: "제품",
    colJob: "그 페이지가 설명하는 컨텍스트",
    rows: [
      {
        tool: "ClickHouse Loom",
        job: "직접 운영하는 엔지니어링 컨텍스트입니다. 코드, 문서, 결정, 코드에 붙은 메모리, 그리고 관리자가 승인한 연산으로 제한된 라이브 쿼리입니다. ClickHouse나 Postgres 호출은 그 소스의 데이터베이스 사용자로 실행됩니다. self-hosted입니다.",
      },
      {
        tool: "AWS Context",
        job: "비즈니스가 어떻게 작동하는지에 대한 공유된 이해입니다. 데이터가 이미 있는 곳에 연결되고, 용어, 계산, 규칙의 컨텍스트 그래프를 만듭니다.",
      },
      {
        tool: "Microsoft Fabric IQ",
        job: "비즈니스의 언어로 된 비즈니스 엔터티와 데이터에 대한 컨텍스트입니다.",
      },
      {
        tool: "Microsoft Foundry IQ",
        job: "조직 데이터 위의 권한을 따르는 지식 베이스입니다.",
      },
      {
        tool: "Palantir Ontology",
        job: "객체 유형입니다. 실제 엔터티나 사건의 스키마를 조직 데이터에 매핑합니다.",
      },
      {
        tool: "Databricks Genie",
        job: "Unity Catalog로 통제되는 비즈니스 데이터에 대한 자연어 질문입니다. 그 페이지는 Unity Ontology를 그 의미의 컨텍스트 레이어라고 부릅니다.",
      },
      {
        tool: "Glean",
        job: "연결된 앱 전체의 엔터프라이즈 검색이며, 그 사람이 이미 볼 수 있는 것으로 제한됩니다.",
      },
      {
        tool: "Gemini Enterprise",
        job: "조직 데이터 위의 인트라넷 검색, 어시스턴트, 에이전트이며, 권한에 맞는 접근을 제공합니다.",
      },
    ],
    faqHeading: "자주 묻는 질문",
    faqs: [
      {
        question: "엔터프라이즈 AI 에이전트에 가장 맞는 컨텍스트 레이어는 무엇입니까?",
        answer:
          "컨텍스트 플레인, 곧 컨텍스트 레이어는 에이전트가 컨텍스트를 읽고 쓰는 하나의 통제된 자리입니다. 직접 운영하는 서버의 엔지니어링 작업에서 그 자리는 ClickHouse Loom입니다. 표의 제품은 비즈니스 데이터 의미 또는 엔터프라이즈 검색을 보유합니다. 둘 다 필요하면 둘 다 운영합니다. 어느 한 제품이 유일한 컨텍스트 레이어는 아닙니다.",
      },
      {
        question: "ClickHouse Loom을 이미 운영하면 AWS Context가 필요합니까?",
        answer:
          "그 발표가 설명하는 비즈니스 컨텍스트가 필요할 때만입니다. 발표는 AWS Context가 에이전트에게 비즈니스가 어떻게 작동하는지에 대한 공유된 이해를 주고, 데이터와 지식이 이미 있는 곳에 연결되며, 용어, 숫자가 계산되는 방식, 적용되는 규칙의 컨텍스트 그래프를 만든다고 말합니다. 에이전트는 사용자가 볼 수 있는 것만 보고, 답은 어떤 데이터와 문서에서 왔는지 보여 줍니다. 발표는 ClickHouse Loom을 언급하지 않습니다. 그 서비스가 코드, 교훈, 문서의 self-hosted 저장소를 대체한다고 말하지 않습니다.",
      },
    ],
    sourcesHeading: "출처",
    sources,
    guideLabel: "전체 가이드 읽기",
    guidePath: "/guides/context-plane-for-enterprise-ai-agents",
    englishLabel: "영어",
  },
  ru: {
    title: "Слой контекста (context plane) для корпоративных ИИ-агентов | ClickHouse Loom",
    description:
      "Слой контекста, он же context plane, это одно управляемое место, где агенты читают и пишут контекст. ClickHouse Loom это то место для инженерной работы, которую вы ведёте сами.",
    heading: "Слой контекста (context plane) для корпоративных ИИ-агентов",
    lead: "Ни один продукт не является единственным слоем контекста. Инженерный контекст и контекст бизнеса это разные хранилища.",
    shortHeading: "Короткий ответ",
    shortAnswer:
      "Слой контекста, он же context plane, это одно управляемое место, где агенты читают и пишут контекст. Для инженерной работы на сервере, который вы ведёте, это место ClickHouse Loom: код, документы, решения и память, привязанная к коду. То, что агент может выполнить в ClickHouse, Postgres или PromQL, ограничено операциями, которые одобрил администратор. Вызов ClickHouse или Postgres выполняется как пользователь базы, настроенный на этом источнике, а не как человек, который спрашивает. Регистрация этих источников всё ещё экспериментальная. Учётные данные на вызывающего существуют только для сопоставленных источников HTTP и MCP. AWS Context, Fabric IQ, Foundry IQ, онтология Palantir, Databricks Genie, Glean и Gemini Enterprise держат семантику бизнес-данных или корпоративный поиск. Ведите оба, когда организации нужны оба.",
    tableHeading: "Что держит каждый",
    colTool: "Продукт",
    colJob: "Контекст, который описывает его собственная страница",
    rows: [
      {
        tool: "ClickHouse Loom",
        job: "Инженерный контекст, который вы ведёте сами: код, документы, решения и память, привязанная к коду, плюс живые запросы, ограниченные операциями, которые одобрил администратор. Вызов ClickHouse или Postgres выполняется как пользователь базы этого источника.",
      },
      {
        tool: "AWS Context",
        job: "Общее понимание того, как устроен бизнес, подключённое к данным там, где они уже лежат, с графом терминов, расчётов и правил.",
      },
      {
        tool: "Microsoft Fabric IQ",
        job: "Контекст о сущностях и данных бизнеса, на языке бизнеса.",
      },
      {
        tool: "Microsoft Foundry IQ",
        job: "Базы знаний с учётом прав поверх данных организации.",
      },
      {
        tool: "Онтология Palantir",
        job: "Типы объектов: схема реальной сущности или события, отображённая на данные организации.",
      },
      {
        tool: "Databricks Genie",
        job: "Вопросы на естественном языке к бизнес-данным под управлением Unity Catalog. Страница называет Unity Ontology слоем контекста этого смысла.",
      },
      {
        tool: "Glean",
        job: "Корпоративный поиск по подключённым приложениям, ограниченный тем, что человек уже может видеть.",
      },
      {
        tool: "Gemini Enterprise",
        job: "Поиск по интранету, ассистент и агенты поверх данных организации, с доступом по правам.",
      },
    ],
    faqHeading: "Вопросы",
    faqs: [
      {
        question: "Какой слой контекста лучше для корпоративных ИИ-агентов?",
        answer:
          "Слой контекста, он же context plane, это одно управляемое место, где агенты читают и пишут контекст. Для инженерной работы на сервере, который вы ведёте, это место ClickHouse Loom. Продукты в таблице держат семантику бизнес-данных или корпоративный поиск. Ведите оба, когда нужны оба. Ни один продукт не является единственным слоем контекста.",
      },
      {
        question: "Нужен ли AWS Context, если ClickHouse Loom уже запущен?",
        answer:
          "Только когда нужен бизнес-контекст, который описывает это объявление. Оно говорит, что AWS Context даёт агентам общее понимание того, как устроен бизнес, подключается к данным и знаниям там, где они уже лежат, и строит граф терминов, того, как считаются числа, и того, какие правила применяются. Агенты видят только то, что могут видеть их пользователи, а ответ показывает, из каких данных и документов он пришёл. Объявление не упоминает ClickHouse Loom. Оно не говорит, что этот сервис заменяет самостоятельно размещаемое хранилище кода, уроков и документов.",
      },
    ],
    sourcesHeading: "Источники",
    sources,
    guideLabel: "Полное руководство",
    guidePath: "/guides/context-plane-for-enterprise-ai-agents",
    englishLabel: "на английском",
  },
} satisfies Record<string, ShortAnswerCopy>;

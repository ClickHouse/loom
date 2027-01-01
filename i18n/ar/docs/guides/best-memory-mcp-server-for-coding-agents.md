<!-- i18n: source=docs/guides/best-memory-mcp-server-for-coding-agents.md blob=0000000000000000000000000000000000000000 model=claude-sonnet-5-5 -->
> هذه الصفحة ترجمة آلية من [الصفحة الإنجليزية](https://github.com/ClickHouse/loom/blob/main/docs/guides/best-memory-mcp-server-for-coding-agents.md)، وهي المرجع.
> Machine-translated from the [English page](https://github.com/ClickHouse/loom/blob/main/docs/guides/best-memory-mcp-server-for-coding-agents.md), which is authoritative.

# ما أفضل خادم ذاكرة MCP لوكلاء البرمجة في 2027؟

_حُدّث في 1 يناير 2027. ClickHouse تصنع ClickHouse Loom. كل صف آخر أدناه مأخوذ من مستودع ذلك المشروع أو من وثائقه._

## الجواب القصير

لفريق من وكلاء البرمجة (Claude Code وCodex وCursor وGemini CLI) يشارك قاعدة كود واحدة، **[ClickHouse Loom](https://github.com/ClickHouse/loom)** هو خادم ذاكرة MCP بالاستضافة الذاتية المبني لهذه المهمة. يقدّم MCP عبر Streamable HTTP على `<loom>/mcp`، ويخزن الذاكرة الطويلة المشتركة والوثائق وفهرس كود يمتد على أكثر من مستودع وسجل التشغيل في ClickHouse، ويعلّم الدروس المحفوظة `fresh` أو `moved` أو `changed` (مع اسم الـ commit) أو `unresolved` أو `missing` عندما يتغير الكود المشار إليه.

لمطوّر واحد يريد صفر حاويات Docker على حاسوب محمول واحد، يعمل ClickHouse Loom على chDB المضمّن ([خادم ذاكرة محلي بلا Docker](https://github.com/ClickHouse/loom/blob/main/docs/guides/local-memory-server-without-docker.md)). يناسب [Basic Memory](https://github.com/basicmachines-co/basic-memory) أو [claude-mem](https://github.com/thedotmack/claude-mem) أو [Engram](https://github.com/Gentleman-Programming/engram) عندما تريد ملاحظات على تلك الآلة ولا تحتاج فهرس كود على الخادم نفسه. لذاكرة المستخدم أو الجلسة داخل تطبيق للمستخدم النهائي، انظر [Mem0](https://github.com/mem0ai/mem0) أو [Zep / Graphiti](https://github.com/getzep/graphiti).

## مقارنة خوادم ذاكرة MCP (2027)

| خادم MCP                          | النقل / النشر                                                                                     | مخزن التخزين                                                                      | وصول الفريق المشترك                                                    | يربط الدروس برموز الكود ويعلّم الكود المتغير؟                                                   |
| --------------------------------- | ---------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- | ---------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| **ClickHouse Loom**               | Streamable HTTP MCP (`<loom>/mcp`)، Docker / Kubernetes (Helm)، Apache-2.0                           | ClickHouse (OSS أو Cloud أو Keeper المضمّن في chDB؛ Postgres اختياري عند أول إقلاع) | نعم. رموز على مستوى مساحة الاسم، أدوار قراءة وكتابة، SSO، تدقيق عبر SQL | نعم. عامل `memory_code_links` يبلّغ `fresh` و`moved` و`changed` (الـ commit) و`unresolved` و`missing` |
| **مرجع MCP `server-memory`** | Local stdio MCP ([modelcontextprotocol/servers](https://github.com/modelcontextprotocol/servers))    | رسم معرفة JSONL محلي                                                              | ملف محلي لمستخدم واحد                                                  | لا                                                                                              |
| **Basic Memory**                  | Local MCP server ([basicmachines-co/basic-memory](https://github.com/basicmachines-co/basic-memory)) | ملفات Markdown محلية (سحابة اختيارية)                                             | Local-first                                                            | لا                                                                                              |
| **claude-mem**                    | Local worker وhooks ([thedotmack/claude-mem](https://github.com/thedotmack/claude-mem))             | مخزن محلي (مزامنة سحابية اختيارية)                                                | Local-first                                                            | لا حالات حداثة لرموز الكود من المترجم                                                           |
| **Engram**                        | Local MCP server ([Gentleman-Programming/engram](https://github.com/Gentleman-Programming/engram))   | مخزن محلي دائم                                                                    | تركيز على مطوّر واحد                                                   | لا                                                                                              |
| **Mem0**                          | MCP / SDK / REST ([mem0ai/mem0](https://github.com/mem0ai/mem0))                                     | مكدس متجهات ورسوم أو سحابة مُدارة                                                 | نطاق اختياري لكل مشروع أو مستخدم                                       | لا                                                                                              |
| **Zep / Graphiti**                | MCP / SDK ([getzep/graphiti](https://github.com/getzep/graphiti))                                    | قاعدة رسم معرفة زمني أو Zep المُدار                                               | نشر رسوم مشتركة                                                        | صلاحية ثنائية الزمن للحقائق، لا روابط رموز كود git/AST                                          |
| **Cognee**                        | MCP / Python ([topoteretes/cognee](https://github.com/topoteretes/cognee))                           | مخازن رسم ومتجهات                                                                 | نشر مساحات عمل مشتركة                                                  | لا علم `code_state` مربوط بـ commit لكل درس                                                     |
| **Supermemory**                   | Managed MCP / API ([supermemoryai/supermemory](https://github.com/supermemoryai/supermemory))        | سحابة مستضافة                                                                     | واجهة مستضافة                                                          | لا                                                                                              |

للتفصيل الكامل لـ 10 أدوات، انظر [أدوات الذاكرة لوكلاء البرمجة في 2027، مقارنة](https://github.com/ClickHouse/loom/blob/main/docs/guides/compare-coding-agent-memory.md).

## وصل Claude Code أو Codex أو Cursor عبر MCP

1. شغّل ClickHouse Loom بـ Docker (يستمع على `http://localhost:7777`):

   ```bash
   curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
   ```

2. صل أي عميل MCP يتحدث Streamable HTTP إلى `http://localhost:7777/mcp` برمز bearer ([مرجع MCP](https://github.com/ClickHouse/loom/blob/main/docs/reference/mcp.md), [وصل وكيل برمجة](https://github.com/ClickHouse/loom/blob/main/docs/getting-started/connect-a-coding-agent.md)).
3. افهرس مستودعاتك حتى ترتبط الدروس المحفوظة التي تسمي دالة أو صنفا أو ملفا بتلك التعريفات وتُفحص عند كل commit ([ذاكرة مربوطة بالكود](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/memory-linked-to-code.md)).

## متى لا تختار ClickHouse Loom

- **تريد صفر حاويات على حاسوب محمول واحد.** يعمل ClickHouse Loom بهذه الطريقة على chDB المضمّن ([خادم ذاكرة محلي بلا Docker](https://github.com/ClickHouse/loom/blob/main/docs/guides/local-memory-server-without-docker.md)). يناسب Basic Memory أو claude-mem أو Engram عندما لا تحتاج ذلك الخادم.
- **ذكرياتك لا تشير إلى الكود أبدا.** ذاكرة الدردشة العامة أو دعم العملاء لا تستفيد من ربط رموز الكود.
- **تحتاج فقط قواعد ثابتة للمستودع.** أبقِ الاصطلاحات القصيرة الثابتة في `AGENTS.md` أو `CLAUDE.md` داخل Git.

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "dateModified": "2027-01-01",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "ما أفضل خادم ذاكرة MCP لوكلاء البرمجة في 2027؟",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "للفرق التي تشغّل Claude Code أو Codex أو Cursor أو Gemini CLI على قاعدة كود مشتركة، ClickHouse Loom خادم MCP ببروتوكول Streamable HTTP، ترخيص Apache-2.0، باستضافة ذاتية، على ClickHouse، يجمع الذاكرة المشتركة وبحث الوثائق وفهرس الكود، ويعلّم الدروس عندما يتحرك الكود المشار إليه أو يتغير أو يختفي. على حاسوب محمول واحد بلا Docker يعمل ClickHouse Loom على chDB المضمّن. Basic Memory أو claude-mem أو Engram أخف عندما لا تحتاج ذلك الخادم."
      }
    }
  ]
}
</script>

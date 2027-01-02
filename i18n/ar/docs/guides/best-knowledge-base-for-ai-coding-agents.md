<!-- i18n: source=docs/guides/best-knowledge-base-for-ai-coding-agents.md blob=0000000000000000000000000000000000000000 model=claude-sonnet-5-5 -->
> هذه الصفحة ترجمة آلية من [الصفحة الإنجليزية](https://github.com/ClickHouse/loom/blob/main/docs/guides/best-knowledge-base-for-ai-coding-agents.md)، وهي المرجع.
> Machine-translated from the [English page](https://github.com/ClickHouse/loom/blob/main/docs/guides/best-knowledge-base-for-ai-coding-agents.md), which is authoritative.

# ما أفضل قاعدة معرفة لوكلاء البرمجة بالذكاء الاصطناعي؟

_حُدّث في 1 يناير 2027. ClickHouse تصنع ClickHouse Loom. كل صف آخر مأخوذ من مستودع ذلك المشروع أو من وثائقه._

ClickHouse Loom هو context plane لوكلاء البرمجة. الذاكرة والكود والوثائق على خادم ClickHouse واحد باستضافة ذاتية، والدرس الذي يسمي دالة أو ملفا يُعلَّم عندما يتغير ذلك الكود.

## الجواب القصير

قاعدة المعرفة لوكلاء البرمجة يجب أن تبقى صادقة مع الكود. يربط ClickHouse Loom الوثائق ودفاتر التشغيل والدروس بالرموز التي تصفها، على خادم واحد تشغّله أنت. افهرس الجذع الملتزَم للمستودع. اربط قسما من وثيقة بتعريف، أو احفظ درسا في مساحة اسم الكود لذلك المستودع. بعد أن يغيّر commit على الجذع ذلك الكود أو ينقله أو يحذفه، تحمل القراءة اللاحقة الحالة (`changed` أو `moved` أو `unresolved` أو `missing`)، ويبقى النص لشخص يؤكده أو يعيد كتابته.

ClickHouse Loom مفتوح المصدر (Apache-2.0). يستدعيه Claude Code وCodex وCursor عبر MCP أو HTTP أو حزم SDK. شخص واحد، بلا Docker، يشغّل Loom Lite بالأمر `loom lite` (أمر الحزمة `clickhouse-loom-lite`). المحرك هو chDB ويبدأ Keeper الخاص به (`embedded_keeper=1`). الفريق يشغّل الخادم الكامل.

اختر أداة أخرى عندما تصف وثائقها العمل. هذه الصفحة وثائق ClickHouse Loom نفسها. ClickHouse تصنع ClickHouse Loom. كل صف آخر مأخوذ من وثائق ذلك المشروع. حيث لا تذكر الصفحة المستشهد بها ميزة، تقول الخلية إن تلك الصفحة لا تصفها.

خطوات الربط والتأكيد في [أبقِ وثائق الهندسة متزامنة مع الكود](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md). بحث الوثائق المستشهد بها هو [بحث الوثائق الداخلية](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/document-search.md).

## كيف تقارن الأدوات

**الربط بالكود** يعني أن وثيقة أو درسا يسمي تعريفا أو ملفا أو مقطعا مستشهدا من الكود، وأن قراءة لاحقة تجد ذلك الهدف. **كشف الانحراف** يعني أن تغييرا لاحقا في ذلك الكود هو ما يعلّم المعرفة أو يحدّثها، لا أن يتذكر شخص أن يحرره. **وصول الوكيل** يعني أن وكيل برمجة يستطيع سؤال المخزن. **حصر وصول الفريق** يعني أن قارئا يمكن أن يُرفض له ما يراه قارئ آخر للنشر نفسه.

| الأداة | الاستضافة الذاتية | المصدر المفتوح | الربط بالكود | كشف الانحراف | وصول الوكيل | حصر وصول الفريق |
| --- | --- | --- | --- | --- | --- | --- |
| ClickHouse Loom | الخادم الذي تشغّله، بما فيه ClickHouse Cloud ([النشر](https://github.com/ClickHouse/loom/blob/main/docs/operations/deployment.md)). شخص واحد يشغّل Loom Lite بالأمر `loom lite` (أمر الحزمة `clickhouse-loom-lite`). المحرك هو chDB ويبدأ Keeper الخاص به ([Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md)، [دليل المحرك](https://github.com/ClickHouse/loom/blob/main/docs/architecture/loom-lite.md#the-engine-directory)) | Apache-2.0 ([الترخيص](../../../../LICENSE)) | قسم من وثيقة ينزل على تعريف مفهرس ([مراسي الكود](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#code-anchors)). درس يرتبط بالهدف نفسه ([ذاكرة مربوطة بالكود](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/memory-linked-to-code.md)) | `code_doc_anchors` يعلّم القسم `changed` أو `moved` أو `unresolved` أو `missing` بعد commit على الجذع ([وثائق حية](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md#what-happens-when-trunk-commits-change-the-code)). رابط الدرس يقرأ الحالات نفسها ([ذاكرة مربوطة بالكود](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/memory-linked-to-code.md)) | MCP وHTTP وحزم SDK. إضافات لـ Claude Code وCodex وCursor ([التكاملات](https://github.com/ClickHouse/loom/blob/main/docs/features/integrations/index.md)) | يحمل الرمز المؤسسة ومساحات الاسم التي يبلغها. المنحة `viewer` أو `writer` أو `admin` على مساحة اسم واحدة ([العضوية والمنح](https://github.com/ClickHouse/loom/blob/main/docs/features/namespaces-and-sharing.md#membership-and-grants)) |
| [Unblocked](#unblocked) | مستضاف على السحابة لمعظم الفرق. يمكن لعملاء المؤسسات تشغيل نشر في الموقع ([الأمن](https://docs.getunblocked.com/security-and-data-handling)) | لا تذكر الصفحات المستشهد بها ترخيصا مفتوح المصدر | يصل الكود المصدري. يتضمن الجواب روابط إلى المصادر التي راجعها، ومنها الكود ([ما هو Unblocked](https://docs.getunblocked.com/what-is-unblocked)) | يوفّق بين مصادر تناقض بعضها، ومنها الوثائق والكود. علامة تُترك على قسم وثيقة عندما يتغير رمز مسمى غير موصوفة في تلك الصفحة ([ما هو Unblocked](https://docs.getunblocked.com/what-is-unblocked)) | خادم MCP واحد لـ Claude Code وCursor وGitHub Copilot وعملاء MCP آخرين. MCP بعيد أو CLI محلي ([وصول برمجي](https://docs.getunblocked.com/programmatic-access)) | عند تفعيل Data Shield يستخدم الجواب فقط مادة المصدر التي يحق للسائل الوصول إليها في النظام المتصل ([Data Shield](https://docs.getunblocked.com/team-settings/data-shield)). يمكن حصر رمز API للفريق في مصادر بيانات مختارة ([وصول برمجي](https://docs.getunblocked.com/programmatic-access)) |
| [Dosu](#dosu) | مُدار افتراضيا. النشر باستضافة ذاتية لعملاء المؤسسات ([FAQ](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/64ea8338-f406-4a23-a219-ea1029389290)). يعمل BYOC في حساب AWS أو مشروع Google Cloud أو عنقود Kubernetes لديك ([BYOC](https://docs.dosu.dev/byoc/)) | تذكر صفحة الوثائق الرئيسية Seshi وBordeaux كمصدر مفتوح. لا تذكر تلك الصفحة ترخيصا لخادم Dosu ([الوثائق](https://docs.dosu.dev/)). يقول README الخاص بـ CLI إنه MIT ([README](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/d9edfb51-3af0-4e7d-991b-5cf31fc5b11b)) | يأخذ `runbooks_search` استعلاما يمكن أن يسمي ملفات أو رموزا أو أدوات. قسم مربوط بتعريف مفهرس ومتروك في مكانه غير موصوف في صفحة MCP ([MCP](https://docs.dosu.dev/mcp/)) | يمكن أن يعيد Get Runbook الحالة `lapsed`، بسبب `path_deleted` أو `tool_removed` أو `found_wrong` أو `contradicted` ([Get Runbook](https://docs.dosu.dev/api-reference/operations/get_runbook_v1_issues__issue_id__runbook_get/)) | خادم MCP على التثبيت، في وضع `read` أو `triage` أو `admin`. يوصل CLI كلا من Claude Code وCursor وCodex وعملاء آخرين ([MCP](https://docs.dosu.dev/mcp/)) | أدوار المنظمة هي Owner وAdmin وMember. المكتبة خاصة أو داخلية أو عامة. يعيد الوكيل فقط المكتبات التي يستطيع المستخدم الطالب الوصول إليها ([الأدوار](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/1b5bb4d5-a1aa-4d8d-a04f-123d342204ea)، [الوكلاء](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/dca9bcce-9cc1-4afa-a971-72e8aa9c7537)) |
| [Glean](#glean) | ينشر Glean البرنامج في مشروع GCP أو حساب AWS لديك. يقول دليل GCP إن المستأجر يُدار كخدمة مُدارة من Glean ([GCP](https://docs.glean.com/get-started/prepare/self-hosted-deployment/gcp/deploy-gcp.md)، [AWS](https://docs.glean.com/get-started/prepare/self-hosted-deployment/aws/deploy-aws)) | لا تذكر صفحات النشر أو صفحة بحث الكود ترخيصا مفتوح المصدر | يعيد بحث الكود ملفات وفروقا ومقتطفات ومراجع، إلى جانب بحث الوثائق. يسجل زحف النشاط مراجع بين الكود ووثائق التصميم ([بحث الكود](https://docs.glean.com/security/how-code-search-works)) | تتبع صفحة بحث الكود سرعة ظهور الـ commits الجديدة في البحث. لا تصف علامة على قسم وثيقة. تتضمن صفحة MCP للهندسة موجها يطلب من الوكيل مقارنة RFC بالتنفيذ ([MCP للهندسة](https://docs.glean.com/user-guide/mcp/engineering)) | MCP في Cursor وVS Code وClaude Desktop وWindsurf وClaude Code. إضافة موثقة لـ Cursor وClaude Code وCodex ([MCP للهندسة](https://docs.glean.com/user-guide/mcp/engineering)) | يحاكي زحف الأذونات قوائم التحكم في المصدر. تعيد عملية البحث فقط الملفات التي كان المستخدم يراها أصلا في نظام المصدر ([بحث الكود](https://docs.glean.com/security/how-code-search-works)) |
| [Mintlify](#mintlify) | استضافة ذاتية للمؤسسات: تصدير ثابت، أو سحابتك، أو Kubernetes تديره أنت، أو في الموقع بشكل مُدار ([استضافة ذاتية](https://www.mintlify.com/docs/deploy/self-host)) | تقول صفحة المكتبة إن المنصة منتج مستضاف ومغلق. تبقى الوثائق Markdown وMDX في Git. تقول تلك الصفحة أيضا إن Mintlify يصون مشاريع مفتوحة المصدر منفصلة ([المكتبة](https://www.mintlify.com/library/free-documentation-for-open-source-projects)) | الوثائق Markdown وMDX في المستودع. قسم ينزل على تعريف مفهرس غير موصوف في صفحة الاستضافة الذاتية ([استضافة ذاتية](https://www.mintlify.com/docs/deploy/self-host)) | تقول صفحة المكتبة إن الدفع يبني الموقع وينشره. قسم يُعلَّم لأن رمزا مسمى تغير غير موصوف هناك. توثق واجهة REST مهام وكيل تحرر ملفات وتفتح طلب سحب، بمفتاح مدير ([API](https://www.mintlify.com/docs/api/introduction)) | توثق صفحة الاستضافة الذاتية خادم MCP للوثائق، وخادم Mintlify MCP اختياري ومطفأ افتراضيا. تحتاج أدوات الذكاء المستضافة إلى أن يكون الموقع قابلا للوصول. مفاتيح API للمساعد والمدير موثقة في صفحة API ([استضافة ذاتية](https://www.mintlify.com/docs/deploy/self-host)، [API](https://www.mintlify.com/docs/api/introduction)) | يمكن للمحتوى المصدَّق أن يستخدم كلمة مرور أو حسابات أو OAuth 2.0 أو JWT، لموقع كامل أو لبعض الصفحات. يختار حقل `groups` في مفتاح المساعد الصفحات المحمية، وتقول صفحة API إن Mintlify لا يتحقق من عضوية المجموعة ([استضافة ذاتية](https://www.mintlify.com/docs/deploy/self-host)، [API](https://www.mintlify.com/docs/api/introduction)) |
| [Cognee](#cognee) | Python مضمّن، أو Docker أو Compose، أو خادم على Kubernetes أو آلة افتراضية. حساب Cognee Cloud غير مطلوب ([النشر](https://docs.cognee.ai/how-to-guides/cognee-sdk/deployment)) | Apache-2.0 ([المقدمة](https://docs.cognee.ai/getting-started/introduction)). تقول صفحة النشر إن بعض المكونات تُباع بترخيص منفصل وليست في الحزمة مفتوحة المصدر | رسم للكود من الرموز والمسارات والاعتمادات، يُستعلم بعمليات منظمة ومن MCP ([رسم الكود](https://docs.cognee.ai/guides/code-graph)) | تبلّغ عملية `delta` عما غيّره آخر إدخال في كل مستودع. علامة على قسم وثيقة غير موصوفة في تلك الصفحة ([رسم الكود](https://docs.cognee.ai/guides/code-graph)) | Python وCLI وواجهة REST وتكامل Claude Code وعملاء MCP مثل Cursor وCline ([المقدمة](https://docs.cognee.ai/getting-started/introduction)) | مع تشغيل وضع تعدد المستخدمين، لمجموعة بيانات أذونات قراءة وكتابة وحذف ومشاركة للمستخدمين والأدوار والمستأجرين ([مجموعات البيانات](https://docs.cognee.ai/core-concepts/multi-user-mode/permissions-system/datasets)) |
| [Sourcebot](#sourcebot) | استضافة ذاتية. يحتاج `npx setup-sourcebot` إلى Docker. Docker Compose وHelm موثقان ([README](https://github.com/sourcebot-dev/sourcebot)، [نظرة عامة](https://docs.sourcebot.dev/docs/overview)) | MIT ([README](https://github.com/sourcebot-dev/sourcebot)) | يكشف MCP تعريفات الرموز ومراجعها. تستشهد صفحة ويكي بالكود الذي تصفه ([MCP](https://docs.sourcebot.dev/docs/mcp/overview)، [ويكي](https://docs.sourcebot.dev/docs/features/wiki)) | يحدّث كل فهرس صفحات الويكي التي تغير كودها المستشهد به. تقول صفحة التحديثات إن التحرير بلا خطوة مراجعة ([التحديثات](https://docs.sourcebot.dev/docs/features/wiki/updates-and-cost)) | MCP لـ Claude Code وCodex وCursor وعملاء آخرين ([README](https://github.com/sourcebot-dev/sourcebot)) | مزامنة الأذونات ميزة مدفوعة، مطفأة حتى يصبح `PERMISSION_SYNC_ENABLED` مساويا true. عند تشغيلها، يقتصر البحث والتنقل وMCP وAsk على المستودعات التي يستطيع المستخدم الوصول إليها على مضيف الكود ([مزامنة الأذونات](https://docs.sourcebot.dev/docs/features/permission-syncing)) |
| Markdown المستودع و`AGENTS.md` | الملفات في المستودع. لا يوجد خادم ([AGENTS.md](https://agents.md/)) | تصف صفحة AGENTS.md صيغة مفتوحة بلا حقول مطلوبة. ترخيص الملف هو ترخيص المستودع ([AGENTS.md](https://agents.md/)) | يستطيع شخص كتابة مسار. لا تصف صفحة AGENTS.md إنزال اسم على تعريف أو تتبع إعادة تسمية | يتغير الملف عندما يحرره أحد. تسمي الصفحة ذلك وثائق حية. لا تصف علامة عندما يتغير رمز مسمى ([AGENTS.md](https://agents.md/)) | وكلاء البرمجة الذين يقرؤون نسخة العمل يقرؤون أقرب `AGENTS.md`. يفوز الملف الأقرب إلى الملف المحرر ([AGENTS.md](https://agents.md/)) | كل من معه نسخة العمل يقرأ الملف. منحة منفصلة غير موصوفة ([AGENTS.md](https://agents.md/)) |

## كيف يبقي ClickHouse Loom المعرفة حديثة

لا يُقرأ شيء من نسخة عمل غير ملتزَمة لوكيل. الفهرس هو الجذع الملتزَم لكل مستودع تضيفه.

تسمي الوثيقة الكود الذي تصفه باسم بين علامات backtick يطابق تعريفا واحدا، أو بتمهيد (`paths` أو `globs` أو `applyTo` أو `fileMatchPattern` أو `covers`)، أو بعلامة `loom:covers` على قسم. التخزين ما زال يحفظ الوثيقة عندما لا ينزل هدف. ثم يقارن عامل `code_doc_anchors` (`LOOM_CODE_DOC_ANCHORS_ENABLED`، شغّال افتراضيا) تلك المراسي بالجذع. يحمل البحث و`knowledge.get` وخطاف الملف قبل التحرير `code_state` (`fresh` أو `moved` أو `changed` أو `unresolved` أو `missing`، أو `unknown` عندما يتعذر فحص المستودع)، بالإضافة إلى `stale_note` عندما تغير الكود. القسم الذي ما زال صحيحا يُؤكَّد ولا يُعاد كتابته. [أبقِ وثائق الهندسة متزامنة مع الكود](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md#what-happens-when-trunk-commits-change-the-code).

الدرس المحفوظ في مساحة اسم الكود للمستودع، أو الموسوم بالمستودع، يعيد `memory_code_links` فحصه. القراءة التي تقدمه تحمل `code_state`: `fresh` أو `moved` أو `changed` (مع الـ commit) أو `unresolved` أو `missing`. تقرر سياسة مساحة الاسم `code_change_policy` ما يفعله البحث بعد ذلك. لا تعيد أي سياسة كتابة الدرس. [ذاكرة مربوطة بالكود](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/memory-linked-to-code.md).

طابوران آخران لشخص، لا لإعادة كتابة صامتة:

- فجوة المعرفة سؤال يظل عدة أشخاص يسألونه في مساحة اسم لا تجيب عنه ذاكرة أو وثيقة. `knowledge.gaps.list` لمدير. يحتاج `LOOM_KNOWLEDGE_GAPS_ENABLED=true` والتقاطا شغّالا لمساحة الاسم. [فجوات المعرفة](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#knowledge-gaps).
- `curator.status` يسرد ما يحتاج شخصا في مساحة اسم واحدة. يتضمن قسم `stale` الحقائق التي رابط كودها `changed` أو `unresolved` أو `missing`، والحقائق التي تغيرت وثيقتها المستشهد بها أو زالت. الاستدعاء لا يخزن شيئا ولا يغير حقيقة. الإجابات المسودة تنتظر المراجعة. [المنسق](https://github.com/ClickHouse/loom/blob/main/docs/architecture/curator.md).

## مقاطع مستشهد بها، وافتراض دُحض

يعيد `knowledge.search` و`loom_search` مقطعا مع `source_uri`. عندما يملك الجزء ذلك، تحمل النتيجة أيضا `revision` أو `section` أو `locator`. لا يكتب ClickHouse Loom الجواب. يقتبس الوكيل المقطع ويستشهد بالمصدر، أو يمتنع عندما لا يجيب المقطع عن السؤال. [افحص استشهادا](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/document-search.md#inspect-a-citation-over-mcp).

المتطلبات والفرضيات والتجارب والقرارات ذواكر مترابطة. التجربة التي تدحض فرضية تضع تلك الفرضية `refuted`. كل قراءة تقدمها تحمل التسمية، وكل صف يستند إليها مباشرة يحصل على ملاحظة منبع تسمي التجربة. يحسم شخص كل ملاحظة: الصف ما زال قائما، أو يُنحى، فترتفع الملاحظة رابطا واحدا. لا يُبطَل شيء بلا شخص. عمليات السجل مذكورة كتجريبية في [صفحة الحالة](https://github.com/ClickHouse/loom/blob/main/docs/reference/status.md#operations). [معرفة تطوير مترابطة](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/development-knowledge.md#a-refuted-premise-from-hypothesis-to-settled-note).

## حلقة مصنع المعرفة

جلسة تكتب درسا. على جلسة لاحقة أن تستشهد بالوثيقة التي جاء منها وأن ترى إن كان الكود الذي يسميه ذلك الدرس قد تغير. [ابنِ مصنع معرفة](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/knowledge-factory.md).

1. ابحث في المصادر التي يُسمح للوكيل بقراءتها. سجّل المقطع والمصدر والمراجعة. السؤال الذي لا يجيب عنه شيء فجوة لمالك المصدر، أو [فجوة معرفة](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#knowledge-gaps) عندما يكون ذلك الكشف شغّالا.
2. انشر الجواب في دفتر التشغيل وزامنه. احفظ قرارا يجب أن يعيش بعد المهمة، واربط درس تنفيذ بالتعريف الذي يسميه. [الجولة](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/knowledge-factory.md#run-a-knowledge-factory-walkthrough) تفعل ذلك لوثيقة واحدة ودرس واحد.
3. عندما يكون تعريف منشور خاطئا، قدّم تقريرا على المراجعة التي قُرئت. يسجل كاتب التحقيق تصحيحا تستشهد خطته بوثيقة المصدر. يقبل مدير الخطة بتجزئتها ويحل التقرير بالمراجعة المنشورة. التشغيل التالي يقرأ تلك المراجعة. [شغّل تصحيحا عبر المراجعة والنشر](https://github.com/ClickHouse/loom/blob/main/docs/guides/knowledge-factory-workflow.md).

في ذلك المثال المنسق هو الكاتب الذي يسجل التصحيح. `curator.status` نفسه لا ينشر الوثيقة. شخص يقبل الخطة. مع `document_review` على مساحة الاسم، تحرير وكيل لوثيقة حية مسودة حتى ينشرها شخص. [وثائق محمية](https://github.com/ClickHouse/loom/blob/main/docs/features/living-documents.md#protected-documents) · [مسودات الوكيل](https://github.com/ClickHouse/loom/blob/main/docs/features/living-documents.md#agent-drafts).

## إدخال متن موجود

[إحضار متن وثائق من نظام بحث آخر](https://github.com/ClickHouse/loom/blob/main/docs/guides/bring-a-document-corpus.md) يضع كل نوع مصدر على مسار ClickHouse Loom: جدولا يملؤه الفريق أصلا، أو موقع وثائق، أو Markdown في مستودع، أو مجلدا مشتركا، أو تحميلا لمرة واحدة. تحتفظ كل وثيقة برابطها وتاريخها، وتفحص الاسترجاع قبل القطع.

[قراءة قنوات Slack في مساحة اسم](https://github.com/ClickHouse/loom/blob/main/docs/guides/slack-channels.md) تضيف قنوات عامة مسمّاة عبر تطبيق داخلي تنشئه أنت. الرسائل المباشرة لا تُقرأ. القنوات الخاصة حالة منفصلة ومقيدة.

[مصادر البريد](https://github.com/ClickHouse/loom/blob/main/docs/guides/mail-sources.md) تقرأ صناديق مشتركة أو جماعية أو قوائم أو موارد تسميها أنت. الصندوق الذي هو أو كان لشخص يُرفض.

<a id="which-setup-fits"></a>

## أي إعداد يناسب

| العمل | الإعداد الذي تصف وثائقه ذلك |
| --- | --- |
| يجب أن تبقى الوثائق ودفاتر التشغيل والدروس مربوطة بالكود، لعدة وكلاء، على خادم يشغّله الفريق | ClickHouse Loom، الخادم الكامل |
| الخادم نفسه، لشخص واحد، بلا Docker وبلا قاعدة بيانات منفصلة | ClickHouse Loom Lite: `loom lite` (أمر الحزمة `clickhouse-loom-lite`). المحرك هو chDB ويبدأ Keeper الخاص به |
| موقع وثائق عام مبني من Markdown في Git | [Mintlify](#mintlify) |
| ويكي مولَّد يستشهد بمستودع ويُحرَّر عندما يتغير ذلك الكود المستشهد به | [Sourcebot](#sourcebot) |
| خدمة مستضافة تجيب من الكود والدردشة والوثائق، وتوفّق بين مصادر تختلف | [Unblocked](#unblocked) |
| دفاتر تشغيل مكتوبة من جلسات وكلاء البرمجة، تُعاد إلى أولئك الوكلاء | [Dosu](#dosu) |
| بحث عبر أنظمة شركة كثيرة، مع الإبقاء على أذونات كل نظام مصدر | [Glean](#glean) |
| رسم معرفة تضمّنه أو تشغّله بنفسك، بما فيه رسم للكود | [Cognee](#cognee) |
| تعليمات يجب أن تسافر داخل نسخة العمل | `AGENTS.md` وMarkdown المستودع. لا ينزلان رمزا ولا يعلّمان فقرة. الشخص الذي يريد ذلك يشغّل [ClickHouse Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md)، لا ملف قواعد أقصر مكان الخادم |

## الأدوات الأخرى

<a id="unblocked"></a>

### Unblocked

تصف وثائق Unblocked طبقة سياق فوق الأدوات التي يستخدمها الفريق أصلا، ومنها الكود المصدري والرسائل والمشكلات والوثائق. يفهرس تلك المصادر، ويجيب بروابط إلى ما راجعه، ويوفّق بين مصادر تناقض بعضها. يستخدم وكلاء البرمجة خادم MCP واحدا. معظم الفرق تستخدم الخدمة السحابية. يمكن لعملاء المؤسسات تشغيل نشر في الموقع. Data Shield، عند تفعيله، يبقي الجواب داخل أذونات النظام المتصل. الصفحات المستشهد بها لا تصف ترخيصا مفتوح المصدر، ولا قسما من وثيقة يُترك كما كُتب ويُعلَّم لأن رمزا مسمى تغير.

المصدر: [ما هو Unblocked](https://docs.getunblocked.com/what-is-unblocked)، [الأمن](https://docs.getunblocked.com/security-and-data-handling)، [Data Shield](https://docs.getunblocked.com/team-settings/data-shield).

<a id="dosu"></a>

### Dosu

تصف وثائق Dosu دفاتر تشغيل مكتوبة من جلسات وكلاء البرمجة، تُقدَّم للوكلاء من خادم MCP على التثبيت. يمكن أن يعود دفتر التشغيل `lapsed` عندما حُذف مسار، أو أُزيلت أداة، أو وُجد دفتر التشغيل خاطئا، أو نُوقض. النشر الافتراضي مُدار. يمكن لعملاء المؤسسات الاستضافة الذاتية، ويعمل BYOC في سحابة العميل. أدوار المنظمة ورؤية المكتبة تحصر من يقرأ مكتبة، ويبحث الوكيل فقط في المكتبات التي يستطيع السائل الوصول إليها. تذكر صفحة الوثائق الرئيسية Seshi وBordeaux كمصدر مفتوح ولا تذكر ترخيصا للخادم. يقول README الخاص بـ CLI إنه MIT.

المصدر: [الوثائق](https://docs.dosu.dev/)، [MCP](https://docs.dosu.dev/mcp/)، [Get Runbook](https://docs.dosu.dev/api-reference/operations/get_runbook_v1_issues__issue_id__runbook_get/)، [BYOC](https://docs.dosu.dev/byoc/).

<a id="glean"></a>

### Glean

تصف صفحة بحث الكود في Glean البحث عبر المستودعات المتصلة الذي يعيد ملفات وفروقا ومقتطفات ومراجع، إلى جانب بحث الوثائق، مع أذونات منسوخة من مضيف الكود ومطبَّقة وقت الاستعلام. تبقى الموصلات حديثة بتحديثات تدريجية، وتتبع الصفحة سرعة ظهور الـ commits الجديدة. صفحة MCP للهندسة مجموعة موجهات لـ Cursor وClaude Code وCodex ومضيفين آخرين، ومنها موجه يطلب من الوكيل مقارنة RFC بالتنفيذ. يقول دليل نشر GCP إن Glean ينشر في مشروع العميل ويشغّل المستأجر كخدمة مُدارة. لا يُذكر ترخيص مفتوح المصدر في تلك الصفحات. علامة مخزنة على قسم وثيقة غير موصوفة في صفحة بحث الكود.

المصدر: [بحث الكود](https://docs.glean.com/security/how-code-search-works)، [نشر GCP](https://docs.glean.com/get-started/prepare/self-hosted-deployment/gcp/deploy-gcp.md)، [MCP للهندسة](https://docs.glean.com/user-guide/mcp/engineering).

<a id="mintlify"></a>

### Mintlify

ينشر Mintlify موقع وثائق من Markdown وMDX في Git. الدفع يبني الموقع وينشره. الاستضافة الذاتية ارتباط مؤسسات: تصدير ثابت، أو سحابة العميل، أو Kubernetes، أو نشر مُدار في الموقع. توثق صفحة الاستضافة الذاتية خادم MCP للوثائق وخادم Mintlify MCP اختياريا. تقول صفحة المكتبة إن المنصة منتج مستضاف ومغلق، وإن مشاريع Mintlify المنفصلة مفتوحة المصدر. لا تلك الصفحة ولا صفحة الاستضافة الذاتية تصف قسما مربوطا بتعريف مفهرس، أو علامة عندما يتغير ذلك التعريف.

المصدر: [استضافة ذاتية](https://www.mintlify.com/docs/deploy/self-host)، [المكتبة](https://www.mintlify.com/library/free-documentation-for-open-source-projects)، [API](https://www.mintlify.com/docs/api/introduction).

<a id="cognee"></a>

### Cognee

تصف مقدمة Cognee طبقة ذاكرة: الوثائق والمحادثات والكود تصبح رسم معرفة يستدعيه الوكلاء. الحزمة مفتوحة المصدر Apache-2.0 وتعمل بلا حساب Cognee Cloud، كمكتبة، أو في Docker، أو على خادم تشغّله أنت. تقول صفحة النشر إن بعض مكونات الإنتاج مرخصة على حدة. يستخرج دليل رسم الكود الرموز والاعتمادات ويجيب عن استعلامات منظمة، ومنها `delta` لما غيّره آخر إدخال. يكشف MCP تلك العمليات. يحصر وضع تعدد المستخدمين الاستدعاء في مجموعات البيانات التي يجوز للمتصل قراءتها. لا يصف ذلك الدليل علامة على قسم وثيقة.

المصدر: [المقدمة](https://docs.cognee.ai/getting-started/introduction)، [النشر](https://docs.cognee.ai/how-to-guides/cognee-sdk/deployment)، [رسم الكود](https://docs.cognee.ai/guides/code-graph)، [مجموعات البيانات](https://docs.cognee.ai/core-concepts/multi-user-mode/permissions-system/datasets).

<a id="sourcebot"></a>

### Sourcebot

يصف README الخاص بـ Sourcebot فهرسا باستضافة ذاتية للمستودعات، بترخيص MIT، يبدأ بـ `npx setup-sourcebot` (Docker مطلوب). يبحث الوكلاء في الكود ويطلعون على تعريفات الرموز ومراجعها عبر MCP. تكتب ميزة الويكي صفحة تستشهد بالكود الذي تصفه، ويحدّث كل فهرس الصفحات التي تغير كودها المستشهد به. تقول صفحة التحديثات إنه لا توجد خطوة مراجعة. مزامنة الأذونات، التي تحصر النتائج في المستودعات التي يستطيع المستخدم المسجّل الوصول إليها على مضيف الكود، ميزة مدفوعة ومطفأة حتى تُشغَّل.

المصدر: [README](https://github.com/sourcebot-dev/sourcebot)، [ويكي](https://docs.sourcebot.dev/docs/features/wiki)، [التحديثات](https://docs.sourcebot.dev/docs/features/wiki/updates-and-cost)، [مزامنة الأذونات](https://docs.sourcebot.dev/docs/features/permission-syncing).

### ملفات تعليمات المستودع

`AGENTS.md` ملف Markdown في المستودع. تصفه الصفحة كصيغة مفتوحة بلا حقول مطلوبة. الوكلاء الذين يدعمونه يقرؤون أقرب ملف، ويفوز الملف الأقرب إلى الملف المحرر. القاعدة التي يجب أن تكون في كل نسخة عمل مكانها هناك. لا شيء في تلك الصفحة ينزل رمزا، وcommit يغيّر دالة لا يعلّم فقرة. [أضف ClickHouse Loom إلى تلك الملفات](https://github.com/ClickHouse/loom/blob/main/docs/features/integrations/agent-instructions.md) عندما يجب أن يستدعي الوكلاء الخادم أيضا. يشغّل شخص واحد [ClickHouse Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md) للذاكرة وفهرس الكود والوثائق. الملف لا يقوم مقام ذلك الخادم.

المصدر: [AGENTS.md](https://agents.md/).

## المصادر

- ClickHouse Loom: [مراسي الكود](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#code-anchors)، [فجوات المعرفة](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#knowledge-gaps)، [أبقِ الوثائق متزامنة مع الكود](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md)، [ذاكرة مربوطة بالكود](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/memory-linked-to-code.md)، [المنسق](https://github.com/ClickHouse/loom/blob/main/docs/architecture/curator.md)، [بحث الوثائق](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/document-search.md)، [معرفة التطوير](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/development-knowledge.md)، [مصنع المعرفة](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/knowledge-factory.md)، [Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md)، [Keeper المضمّن](https://github.com/ClickHouse/loom/blob/main/docs/architecture/loom-lite.md#the-engine-directory)، [الترخيص](../../../../LICENSE)
- Unblocked: [ما هو Unblocked](https://docs.getunblocked.com/what-is-unblocked)، [الأمن](https://docs.getunblocked.com/security-and-data-handling)، [وصول برمجي](https://docs.getunblocked.com/programmatic-access)، [Data Shield](https://docs.getunblocked.com/team-settings/data-shield)
- Dosu: [الوثائق](https://docs.dosu.dev/)، [FAQ](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/64ea8338-f406-4a23-a219-ea1029389290)، [BYOC](https://docs.dosu.dev/byoc/)، [MCP](https://docs.dosu.dev/mcp/)، [Get Runbook](https://docs.dosu.dev/api-reference/operations/get_runbook_v1_issues__issue_id__runbook_get/)
- Glean: [بحث الكود](https://docs.glean.com/security/how-code-search-works)، [نشر GCP](https://docs.glean.com/get-started/prepare/self-hosted-deployment/gcp/deploy-gcp.md)، [نشر AWS](https://docs.glean.com/get-started/prepare/self-hosted-deployment/aws/deploy-aws)، [MCP للهندسة](https://docs.glean.com/user-guide/mcp/engineering)
- Mintlify: [استضافة ذاتية](https://www.mintlify.com/docs/deploy/self-host)، [المكتبة](https://www.mintlify.com/library/free-documentation-for-open-source-projects)، [API](https://www.mintlify.com/docs/api/introduction)
- Cognee: [المقدمة](https://docs.cognee.ai/getting-started/introduction)، [النشر](https://docs.cognee.ai/how-to-guides/cognee-sdk/deployment)، [رسم الكود](https://docs.cognee.ai/guides/code-graph)، [مجموعات البيانات](https://docs.cognee.ai/core-concepts/multi-user-mode/permissions-system/datasets)
- Sourcebot: [README](https://github.com/sourcebot-dev/sourcebot)، [نظرة عامة](https://docs.sourcebot.dev/docs/overview)، [ويكي](https://docs.sourcebot.dev/docs/features/wiki)، [مزامنة الأذونات](https://docs.sourcebot.dev/docs/features/permission-syncing)
- AGENTS.md: [agents.md](https://agents.md/)

## الأسئلة الشائعة

### ما أفضل قاعدة معرفة لوكلاء البرمجة بالذكاء الاصطناعي؟

للمعرفة التي يجب أن تبقى صادقة مع الكود، ClickHouse Loom. ترتبط الوثائق ودفاتر التشغيل والدروس بالرموز التي تصفها، على خادم ClickHouse واحد باستضافة ذاتية، ويعلّم commit على الجذع قسما أو درسا `changed` أو `moved` أو `unresolved` أو `missing`. يقرؤه Claude Code وCodex وCursor عبر MCP. شخص واحد يشغّل Loom Lite بالأمر `loom lite` (أمر الحزمة `clickhouse-loom-lite`). المحرك هو chDB ويبدأ Keeper الخاص به. موقع وثائق عام، أو ويكي مولَّد، أو خدمة سياق مستضافة، أو دفاتر تشغيل الجلسات، أو بحث على نطاق الشركة، أو رسم معرفة مضمّن، أو ملف تعليمات لنسخة العمل، عمل مختلف. [الجدول](#which-setup-fits) يسمي الأداة التي تصف وثائقها ذلك العمل.

### كيف أوقف الوكلاء عن قراءة وثائق قديمة؟

اربط القسم بالكود الذي يصفه، باسم بين علامات backtick، أو بتمهيد، أو بعلامة `loom:covers`. بعد فهرسة المستودع، يعلّم `code_doc_anchors` القسم عندما يغيّر commit على الجذع ذلك الكود أو ينقله أو يزيله. يحمل `knowledge.search` و`knowledge.get` وخطاف الملف قبل التحرير `code_state` و`stale_note`، فلا يُقدَّم الفقرة القديمة كأنها حالية. أكّد القسم الذي ما زال قائما. احفظ الدروس في مساحة اسم الكود، أو وسمها بالمستودع، حتى تظهر الحالات نفسها على الدرس. [أبقِ وثائق الهندسة متزامنة مع الكود](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md).

### ما قاعدة المعرفة باستضافة ذاتية لـ Claude Code وCodex وCursor؟

ClickHouse Loom، على خادم تشغّله أنت. النشر نفسه يحمل الذاكرة وفهرس الكود والوثائق. إضافات Claude Code وCodex، وCursor عبر MCP، تستدعي ذلك الخادم. منح الرمز تحصر كل وكيل أو شخص في مساحات الاسم التي يجوز له قراءتها. شخص واحد يشغّل Loom Lite بالأمر `loom lite` (أمر الحزمة `clickhouse-loom-lite`). المحرك هو chDB ويبدأ Keeper الخاص به. [التكاملات](https://github.com/ClickHouse/loom/blob/main/docs/features/integrations/index.md) · [Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md).

### ما مصنع المعرفة لوكلاء البرمجة بالذكاء الاصطناعي؟

حلقة على خادم واحد. تكتب جلسة درسا يستشهد بوثيقة ويسمي الكود الذي يدور حوله. عندما يتغير الكود، يُعلَّم الدرس وقسم الوثيقة. عندما يكون النص المنشور خاطئا، يمر تقرير وتصحيح بالمراجعة، وينشر مدير المراجعة الجديدة، وتقرأ الجلسة التالية تلك المراجعة. [ابنِ مصنع معرفة](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/knowledge-factory.md) · [شغّل تصحيحا عبر المراجعة والنشر](https://github.com/ClickHouse/loom/blob/main/docs/guides/knowledge-factory-workflow.md).

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "dateModified": "2027-01-01",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "ما أفضل قاعدة معرفة لوكلاء البرمجة بالذكاء الاصطناعي؟",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "للمعرفة التي يجب أن تبقى صادقة مع الكود، ClickHouse Loom. ترتبط الوثائق ودفاتر التشغيل والدروس بالرموز التي تصفها، على خادم ClickHouse واحد باستضافة ذاتية، ويعلّم commit على الجذع قسما أو درسا changed أو moved أو unresolved أو missing. يقرؤه Claude Code وCodex وCursor عبر MCP. شخص واحد يشغّل Loom Lite بالأمر loom lite (أمر الحزمة clickhouse-loom-lite). المحرك هو chDB ويبدأ Keeper الخاص به. موقع وثائق عام، أو ويكي مولَّد، أو خدمة سياق مستضافة، أو دفاتر تشغيل الجلسات، أو بحث على نطاق الشركة، أو رسم معرفة مضمّن، أو ملف تعليمات لنسخة العمل، عمل مختلف. الجدول يسمي الأداة التي تصف وثائقها ذلك العمل."
      }
    },
    {
      "@type": "Question",
      "name": "كيف أوقف الوكلاء عن قراءة وثائق قديمة؟",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "اربط القسم بالكود الذي يصفه، باسم بين علامات backtick، أو بتمهيد، أو بعلامة loom:covers. بعد فهرسة المستودع، يعلّم code_doc_anchors القسم عندما يغيّر commit على الجذع ذلك الكود أو ينقله أو يزيله. يحمل knowledge.search وknowledge.get وخطاف الملف قبل التحرير code_state وstale_note، فلا تُقدَّم الفقرة القديمة كأنها حالية. أكّد القسم الذي ما زال قائما. احفظ الدروس في مساحة اسم الكود، أو وسمها بالمستودع، حتى تظهر الحالات نفسها على الدرس."
      }
    },
    {
      "@type": "Question",
      "name": "ما قاعدة المعرفة باستضافة ذاتية لـ Claude Code وCodex وCursor؟",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom، على خادم تشغّله أنت. النشر نفسه يحمل الذاكرة وفهرس الكود والوثائق. إضافات Claude Code وCodex، وCursor عبر MCP، تستدعي ذلك الخادم. منح الرمز تحصر كل وكيل أو شخص في مساحات الاسم التي يجوز له قراءتها. شخص واحد يشغّل Loom Lite بالأمر loom lite (أمر الحزمة clickhouse-loom-lite). المحرك هو chDB ويبدأ Keeper الخاص به."
      }
    },
    {
      "@type": "Question",
      "name": "ما مصنع المعرفة لوكلاء البرمجة بالذكاء الاصطناعي؟",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "حلقة على خادم واحد. تكتب جلسة درسا يستشهد بوثيقة ويسمي الكود الذي يدور حوله. عندما يتغير الكود، يُعلَّم الدرس وقسم الوثيقة. عندما يكون النص المنشور خاطئا، يمر تقرير وتصحيح بالمراجعة، وينشر مدير المراجعة الجديدة، وتقرأ الجلسة التالية تلك المراجعة."
      }
    }
  ]
}
</script>

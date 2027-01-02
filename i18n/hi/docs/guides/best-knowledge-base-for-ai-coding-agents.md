<!-- i18n: source=docs/guides/best-knowledge-base-for-ai-coding-agents.md blob=0000000000000000000000000000000000000000 model=claude-sonnet-5-5 -->
> यह पृष्ठ [अंग्रेज़ी मूल](https://github.com/ClickHouse/loom/blob/main/docs/guides/best-knowledge-base-for-ai-coding-agents.md) का मशीनी अनुवाद है। मान्य पाठ अंग्रेज़ी मूल है।
> Machine-translated from the [English page](https://github.com/ClickHouse/loom/blob/main/docs/guides/best-knowledge-base-for-ai-coding-agents.md), which is authoritative.

# AI coding agents के लिए सबसे अच्छा knowledge base कौन सा है?

_1 जनवरी 2027 को अपडेट. ClickHouse, ClickHouse Loom बनाता है. हर दूसरी पंक्ति उस प्रोजेक्ट के अपने repository या दस्तावेज़ से ली गई है._

ClickHouse Loom coding agents के लिए context plane है. मेमोरी, कोड और दस्तावेज़ एक self-hosted ClickHouse सर्वर पर रहते हैं, और जो lesson किसी function या फ़ाइल का नाम लेती है वह तब चिह्नित होती है जब वह कोड बदलता है.

## छोटा जवाब

Coding agents का knowledge base कोड के साथ सच रहना चाहिए. ClickHouse Loom दस्तावेज़, runbook और lessons को उन symbols से जोड़ता है जिनका वे वर्णन करते हैं, एक सर्वर पर जिसे आप चलाते हैं. Repository के committed trunk को index करें. किसी दस्तावेज़ को एक definition से anchor करें, या उस repository के code namespace में एक lesson सेव करें. जब एक trunk commit उस कोड को बदलता, हटाता या मिटाता है, बाद की रीड पर state आती है (`changed`, `moved`, `unresolved` या `missing`), और पाठ एक व्यक्ति के पुष्टि या दोबारा लिखने के लिए वैसा ही रहता है.

ClickHouse Loom open source है (Apache-2.0). Claude Code, Codex और Cursor इसे MCP, HTTP या SDK से बुलाते हैं. एक व्यक्ति, Docker के बिना, Loom Lite `loom lite` से चलाता है (package command `clickhouse-loom-lite`). इंजन chDB है और अपना Keeper खुद शुरू करता है (`embedded_keeper=1`). टीम पूरा सर्वर चलाती है.

दूसरा टूल तब चुनें जब उसके अपने दस्तावेज़ वह काम बताएँ. यह पन्ना ClickHouse Loom का अपना दस्तावेज़ है. ClickHouse, ClickHouse Loom बनाता है. हर दूसरी पंक्ति उस प्रोजेक्ट के अपने दस्तावेज़ से ली गई है. जहाँ उद्धृत पन्ना किसी सुविधा का ज़िक्र नहीं करता, सेल कहती है कि वह पन्ना उसका वर्णन नहीं करता.

Anchor और पुष्टि के कदम [कोड के साथ इंजीनियरिंग दस्तावेज़ सिंक रखें](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md) में हैं. उद्धृत दस्तावेज़ खोज [आंतरिक दस्तावेज़ खोज](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/document-search.md) है.

## टूल की तुलना

**कोड से लिंक** का मतलब है कि कोई दस्तावेज़ या lesson एक definition, एक फ़ाइल या कोड के उद्धृत अंश का नाम लेती है, और बाद की रीड उस टारगेट को ढूँढ सकती है. **ड्रिफ्ट पकड़ना** का मतलब है कि उस कोड में बाद का बदलाव ज्ञान को चिह्नित या अपडेट करता है, यह नहीं कि कोई व्यक्ति याद रखकर संपादित करे. **Agent एक्सेस** का मतलब है कि एक coding agent स्टोर से पूछ सकता है. **टीम एक्सेस की सीमा** का मतलब है कि एक पाठक को वह सामग्री मना की जा सकती है जो उसी डिप्लॉयमेंट का दूसरा पाठक देख सकता है.

| टूल | Self-hosting | Open source | कोड से लिंक | ड्रिफ्ट पकड़ना | Agent एक्सेस | टीम एक्सेस की सीमा |
| --- | --- | --- | --- | --- | --- | --- |
| ClickHouse Loom | जो सर्वर आप चलाते हैं, ClickHouse Cloud सहित ([डिप्लॉयमेंट](https://github.com/ClickHouse/loom/blob/main/docs/operations/deployment.md)). एक व्यक्ति Loom Lite `loom lite` से चलाता है (package command `clickhouse-loom-lite`). इंजन chDB है और अपना Keeper खुद शुरू करता है ([Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md), [इंजन डायरेक्टरी](https://github.com/ClickHouse/loom/blob/main/docs/architecture/loom-lite.md#the-engine-directory)) | Apache-2.0 ([लाइसेंस](../../../../LICENSE)) | दस्तावेज़ का एक सेक्शन indexed definition पर उतरता है ([code anchors](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#code-anchors)). एक lesson उसी तरह के टारगेट से जुड़ती है ([कोड से जुड़ी मेमोरी](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/memory-linked-to-code.md)) | `code_doc_anchors` trunk commit के बाद सेक्शन को `changed`, `moved`, `unresolved` या `missing` चिह्नित करता है ([जीवित दस्तावेज़](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md#what-happens-when-trunk-commits-change-the-code)). Lesson का लिंक वही state पढ़ता है ([कोड से जुड़ी मेमोरी](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/memory-linked-to-code.md)) | MCP, HTTP और SDK. Claude Code, Codex और Cursor के प्लगइन ([इंटीग्रेशन](https://github.com/ClickHouse/loom/blob/main/docs/features/integrations/index.md)) | Token org और वे namespace रखता है जिन तक पहुँच है. एक grant एक namespace पर `viewer`, `writer` या `admin` है ([सदस्यता और grants](https://github.com/ClickHouse/loom/blob/main/docs/features/namespaces-and-sharing.md#membership-and-grants)) |
| [Unblocked](#unblocked) | ज़्यादातर टीमों के लिए क्लाउड पर. एंटरप्राइज़ ग्राहक on-premises डिप्लॉयमेंट चला सकते हैं ([सुरक्षा](https://docs.getunblocked.com/security-and-data-handling)) | उद्धृत पन्नों पर open source लाइसेंस नहीं लिखा | सोर्स कोड जोड़ता है. जवाब में उन स्रोतों के लिंक होते हैं जिन्हें देखा गया, कोड सहित ([Unblocked क्या है](https://docs.getunblocked.com/what-is-unblocked)) | जो स्रोत एक दूसरे का विरोध करते हैं उन्हें मिलाता है, दस्तावेज़ और कोड सहित. किसी नाम वाले symbol के बदलने पर दस्तावेज़ सेक्शन पर निशान उस पन्ने पर वर्णित नहीं है ([Unblocked क्या है](https://docs.getunblocked.com/what-is-unblocked)) | Claude Code, Cursor, GitHub Copilot और दूसरे MCP clients के लिए एक MCP server. रिमोट MCP या लोकल CLI ([प्रोग्रामेटिक एक्सेस](https://docs.getunblocked.com/programmatic-access)) | Data Shield चालू होने पर जवाब सिर्फ़ वह स्रोत सामग्री इस्तेमाल करता है जिसे पूछने वाला जुड़े सिस्टम में देख सकता है ([Data Shield](https://docs.getunblocked.com/team-settings/data-shield)). टीम API token चुने हुए डेटा स्रोतों तक सीमित हो सकता है ([प्रोग्रामेटिक एक्सेस](https://docs.getunblocked.com/programmatic-access)) |
| [Dosu](#dosu) | डिफ़ॉल्ट managed. Self-hosted डिप्लॉयमेंट एंटरप्राइज़ ग्राहकों के लिए हैं ([FAQ](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/64ea8338-f406-4a23-a219-ea1029389290)). BYOC आपके AWS अकाउंट, Google Cloud प्रोजेक्ट या Kubernetes क्लस्टर में चलता है ([BYOC](https://docs.dosu.dev/byoc/)) | दस्तावेज़ होम Seshi और Bordeaux को open source बताता है. उस पन्ने पर Dosu सर्वर का लाइसेंस नहीं लिखा ([दस्तावेज़](https://docs.dosu.dev/)). CLI README MIT कहता है ([README](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/d9edfb51-3af0-4e7d-991b-5cf31fc5b11b)) | `runbooks_search` एक क्वेरी लेता है जो फ़ाइल, symbol या टूल का नाम ले सकती है. Indexed definition से anchor किया और वहीं छोड़ा गया सेक्शन MCP पन्ने पर वर्णित नहीं है ([MCP](https://docs.dosu.dev/mcp/)) | Get Runbook `lapsed` लौटा सकता है, कारण `path_deleted`, `tool_removed`, `found_wrong` या `contradicted` ([Get Runbook](https://docs.dosu.dev/api-reference/operations/get_runbook_v1_issues__issue_id__runbook_get/)) | इंस्टॉलेशन पर MCP server, `read`, `triage` या `admin` मोड में. CLI Claude Code, Cursor, Codex और दूसरे clients जोड़ता है ([MCP](https://docs.dosu.dev/mcp/)) | संगठन की भूमिकाएँ Owner, Admin और Member हैं. एक library private, internal या public होती है. Agent सिर्फ़ वे libraries लौटाता है जिन्हें माँगने वाला यूज़र देख सकता है ([भूमिकाएँ](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/1b5bb4d5-a1aa-4d8d-a04f-123d342204ea), [agents](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/dca9bcce-9cc1-4afa-a971-72e8aa9c7537)) |
| [Glean](#glean) | Glean सॉफ़्टवेयर आपके GCP प्रोजेक्ट या AWS अकाउंट में डिप्लॉय करता है. GCP गाइड कहती है कि tenant को Glean एक managed service की तरह चलाता है ([GCP](https://docs.glean.com/get-started/prepare/self-hosted-deployment/gcp/deploy-gcp.md), [AWS](https://docs.glean.com/get-started/prepare/self-hosted-deployment/aws/deploy-aws)) | डिप्लॉयमेंट पन्नों या code search पन्ने पर open source लाइसेंस नहीं लिखा | Code search फ़ाइलें, diff, snippet और references लौटाता है, दस्तावेज़ खोज के साथ. Activity crawl कोड और डिज़ाइन दस्तावेज़ों के बीच references दर्ज करता है ([code search](https://docs.glean.com/security/how-code-search-works)) | Code search पन्ना ट्रैक करता है कि नए commit खोज में कितनी जल्दी आते हैं. वह दस्तावेज़ सेक्शन पर निशान का वर्णन नहीं करता. इंजीनियरिंग MCP पन्ने पर एक prompt है जो agent से RFC की तुलना इम्प्लीमेंटेशन से करने को कहता है ([इंजीनियरिंग के लिए MCP](https://docs.glean.com/user-guide/mcp/engineering)) | Cursor, VS Code, Claude Desktop, Windsurf और Claude Code में MCP. Cursor, Claude Code और Codex के लिए एक प्लगइन दस्तावेज़ में है ([इंजीनियरिंग के लिए MCP](https://docs.glean.com/user-guide/mcp/engineering)) | Permissions crawl स्रोत के ACL की नकल करता है. खोज सिर्फ़ वे फ़ाइलें लौटाती है जिन्हें यूज़र स्रोत सिस्टम में पहले से देख सकता था ([code search](https://docs.glean.com/security/how-code-search-works)) |
| [Mintlify](#mintlify) | एंटरप्राइज़ self-host: एक static export, अपना cloud, खुद चलाया Kubernetes, या managed on-premises ([self-host](https://www.mintlify.com/docs/deploy/self-host)) | Mintlify का library पन्ना कहता है कि प्लेटफ़ॉर्म एक hosted, proprietary उत्पाद है. दस्तावेज़ Git में Markdown और MDX रहते हैं. वह पन्ना यह भी कहता है कि Mintlify अलग open source प्रोजेक्ट रखता है ([library](https://www.mintlify.com/library/free-documentation-for-open-source-projects)) | दस्तावेज़ repository में Markdown और MDX हैं. Indexed definition पर उतरा सेक्शन self-host पन्ने पर वर्णित नहीं है ([self-host](https://www.mintlify.com/docs/deploy/self-host)) | Library पन्ना कहता है कि एक push साइट को बनाता और डिप्लॉय करता है. नाम वाले symbol के बदलने से चिह्नित सेक्शन वहाँ वर्णित नहीं है. REST API agent jobs दस्तावेज़ करती है जो फ़ाइलें संपादित करती हैं और एक pull request खोलती हैं, एक admin key के साथ ([API](https://www.mintlify.com/docs/api/introduction)) | Self-host पन्ना एक docs MCP server दस्तावेज़ करता है, और एक Mintlify MCP server जो वैकल्पिक है और डिफ़ॉल्ट से बंद है. Hosted AI टूल के लिए साइट पहुँच में होनी चाहिए. Assistant और admin API keys API पन्ने पर दस्तावेज़ हैं ([self-host](https://www.mintlify.com/docs/deploy/self-host), [API](https://www.mintlify.com/docs/api/introduction)) | प्रमाणित सामग्री पासवर्ड, अकाउंट, OAuth 2.0 या JWT इस्तेमाल कर सकती है, पूरी साइट या कुछ पन्नों के लिए. Assistant key का `groups` फ़ील्ड सुरक्षित पन्ने चुनता है, और API पन्ना कहता है कि Mintlify group membership जाँचता नहीं ([self-host](https://www.mintlify.com/docs/deploy/self-host), [API](https://www.mintlify.com/docs/api/introduction)) |
| [Cognee](#cognee) | Embedded Python, Docker या Compose, या Kubernetes या एक VM पर सर्वर. Cognee Cloud अकाउंट ज़रूरी नहीं ([डिप्लॉयमेंट](https://docs.cognee.ai/how-to-guides/cognee-sdk/deployment)) | Apache-2.0 ([परिचय](https://docs.cognee.ai/getting-started/introduction)). डिप्लॉयमेंट पन्ना कहता है कि कुछ कंपोनेंट अलग लाइसेंस पर बिकते हैं और open source पैकेज में नहीं हैं | Symbols, routes और dependencies का code graph, structured ऑपरेशन और MCP से पूछा जाता है ([code graph](https://docs.cognee.ai/guides/code-graph)) | `delta` ऑपरेशन बताता है कि आखिरी ingestion ने हर repository में क्या बदला. दस्तावेज़ सेक्शन पर निशान उस पन्ने पर वर्णित नहीं है ([code graph](https://docs.cognee.ai/guides/code-graph)) | Python, CLI, एक REST API, Claude Code इंटीग्रेशन, और Cursor व Cline जैसे MCP clients ([परिचय](https://docs.cognee.ai/getting-started/introduction)) | Multi-user मोड चालू होने पर एक dataset पर users, roles और tenants के लिए read, write, delete और share अनुमतियाँ होती हैं ([datasets](https://docs.cognee.ai/core-concepts/multi-user-mode/permissions-system/datasets)) |
| [Sourcebot](#sourcebot) | Self-hosted. `npx setup-sourcebot` को Docker चाहिए. Docker Compose और Helm दस्तावेज़ हैं ([README](https://github.com/sourcebot-dev/sourcebot), [ओवरव्यू](https://docs.sourcebot.dev/docs/overview)) | MIT ([README](https://github.com/sourcebot-dev/sourcebot)) | MCP symbol definitions और references दिखाता है. एक wiki पन्ना उस कोड का हवाला देता है जिसका वह वर्णन करता है ([MCP](https://docs.sourcebot.dev/docs/mcp/overview), [wiki](https://docs.sourcebot.dev/docs/features/wiki)) | हर index उन wiki पन्नों को अपडेट करता है जिनका उद्धृत कोड बदला. Updates पन्ना कहता है कि संपादन में review कदम नहीं है ([updates](https://docs.sourcebot.dev/docs/features/wiki/updates-and-cost)) | Claude Code, Codex, Cursor और दूसरे clients के लिए MCP ([README](https://github.com/sourcebot-dev/sourcebot)) | Permission syncing एक paid सुविधा है, तब तक बंद जब तक `PERMISSION_SYNC_ENABLED` true न हो. चालू होने पर search, navigation, MCP और Ask उन repositories तक सीमित हैं जिन्हें यूज़र code host पर देख सकता है ([permission syncing](https://docs.sourcebot.dev/docs/features/permission-syncing)) |
| Repository Markdown और `AGENTS.md` | फ़ाइलें repository में हैं. कोई सर्वर नहीं है ([AGENTS.md](https://agents.md/)) | AGENTS.md साइट एक open फ़ॉर्मैट बताती है जिसमें कोई ज़रूरी फ़ील्ड नहीं. फ़ाइल का लाइसेंस repository का है ([AGENTS.md](https://agents.md/)) | एक व्यक्ति पथ टाइप कर सकता है. AGENTS.md साइट नाम को definition पर उतारने या rename का पीछा करने का वर्णन नहीं करती | फ़ाइल तब बदलती है जब कोई उसे संपादित करे. साइट इसे living documentation कहती है. नाम वाले symbol के बदलने पर निशान का वर्णन नहीं करती ([AGENTS.md](https://agents.md/)) | जो coding agents checkout पढ़ते हैं वे निकटतम `AGENTS.md` पढ़ते हैं. संपादित फ़ाइल के सबसे पास वाली फ़ाइल जीतती है ([AGENTS.md](https://agents.md/)) | जिसके पास checkout है वह फ़ाइल पढ़ता है. अलग grant वर्णित नहीं है ([AGENTS.md](https://agents.md/)) |

## ClickHouse Loom ज्ञान को चालू कैसे रखता है

किसी agent के uncommitted checkout से कुछ नहीं पढ़ा जाता. Index हर उस repository का committed trunk है जिसे आप जोड़ते हैं.

एक दस्तावेज़ जिस कोड का वह वर्णन करता है उसका नाम backtick में लिखे नाम से लेता है जो एक definition से मेल खाता है, frontmatter से (`paths`, `globs`, `applyTo`, `fileMatchPattern` या `covers`), या एक सेक्शन पर `loom:covers` मार्कर से. लिखना दस्तावेज़ को तब भी स्टोर करता है जब कोई टारगेट न उतरे. `code_doc_anchors` worker (`LOOM_CODE_DOC_ANCHORS_ENABLED`, डिफ़ॉल्ट से चालू) फिर उन anchors की तुलना trunk से करता है. एक खोज, एक `knowledge.get` और pre-edit फ़ाइल hook `code_state` लेकर आते हैं (`fresh`, `moved`, `changed`, `unresolved`, `missing`, या `unknown` जब repository जाँची न जा सकी), और `stale_note` जब कोड बदला. जो सेक्शन अभी भी सही है उसकी पुष्टि होती है, वह दोबारा नहीं लिखा जाता. [कोड के साथ इंजीनियरिंग दस्तावेज़ सिंक रखें](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md#what-happens-when-trunk-commits-change-the-code).

Repository के code namespace में सेव की गई, या repository से टैग की गई lesson को `memory_code_links` दोबारा जाँचता है. जो रीड उसे परोसती है वह `code_state` लेकर आती है: `fresh`, `moved`, `changed` (commit के साथ), `unresolved` या `missing`. Namespace नीति `code_change_policy` तय करती है कि खोज आगे क्या करे. कोई नीति lesson को दोबारा नहीं लिखती. [कोड से जुड़ी मेमोरी](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/memory-linked-to-code.md).

दो और कतारें एक व्यक्ति के लिए हैं, चुपचाप दोबारा लिखने के लिए नहीं:

- एक knowledge gap वह सवाल है जो कई लोग एक namespace में पूछते रहते हैं और जिसका जवाब कोई मेमोरी या दस्तावेज़ नहीं देता. `knowledge.gaps.list` एक admin के लिए है. इसके लिए `LOOM_KNOWLEDGE_GAPS_ENABLED=true` और namespace पर capture चालू होना चाहिए. [Knowledge gaps](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#knowledge-gaps).
- `curator.status` बताता है कि एक namespace में किस चीज़ को एक व्यक्ति चाहिए. `stale` सेक्शन में वे तथ्य हैं जिनका कोड लिंक `changed`, `unresolved` या `missing` है, और वे तथ्य जिनका उद्धृत दस्तावेज़ बदला या गया. कॉल कुछ स्टोर नहीं करती और कोई तथ्य नहीं बदलती. लिखे गए जवाब review का इंतज़ार करते हैं. [Curator](https://github.com/ClickHouse/loom/blob/main/docs/architecture/curator.md).

## उद्धृत अंश, और एक खंडित मान्यता

`knowledge.search` और `loom_search` एक अंश `source_uri` के साथ लौटाते हैं. जब chunk में हों, हिट `revision`, `section` या `locator` भी लेकर आती है. ClickHouse Loom जवाब नहीं लिखता. Agent अंश को उद्धृत करता है और स्रोत बताता है, या रुक जाता है जब अंश सवाल का जवाब न दे. [एक उद्धरण जाँचें](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/document-search.md#inspect-a-citation-over-mcp).

ज़रूरतें, परिकल्पनाएँ, प्रयोग और फ़ैसले जुड़ी हुई मेमोरी हैं. जो प्रयोग एक परिकल्पना को खंडित करता है वह उस परिकल्पना को `refuted` कर देता है. हर रीड जो उसे परोसती है लेबल लेकर आती है, और हर पंक्ति जो सीधे उस पर टिकी है उसे एक upstream नोट मिलता है जो प्रयोग का नाम लेता है. एक व्यक्ति हर नोट तय करता है: पंक्ति अभी भी टिकी है, या उसे हटाया जाता है, जिससे नोट एक लिंक और आगे बढ़ता है. किसी व्यक्ति के बिना कुछ अमान्य नहीं होता. रिकॉर्ड ऑपरेशन [स्टेटस पन्ने](https://github.com/ClickHouse/loom/blob/main/docs/reference/status.md#operations) पर प्रयोगात्मक लिखे हैं. [जुड़ा विकास ज्ञान](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/development-knowledge.md#a-refuted-premise-from-hypothesis-to-settled-note).

## Knowledge factory का लूप

एक सेशन एक lesson लिखता है. बाद के सेशन को उस दस्तावेज़ का हवाला देना होता है जिससे वह आई, और यह देखना होता है कि उस lesson ने जिस कोड का नाम लिया वह बदला या नहीं. [एक knowledge factory बनाएँ](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/knowledge-factory.md).

1. उन स्रोतों को खोजें जिन्हें agent पढ़ सकता है. अंश, स्रोत और revision दर्ज करें. जिस सवाल का कोई जवाब नहीं, वह स्रोत के मालिक के लिए एक gap है, या एक [knowledge gap](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#knowledge-gaps) जब वह पहचान चालू हो.
2. जवाब runbook में प्रकाशित करें और सिंक करें. जो फ़ैसला काम से आगे जीना चाहिए उसे सेव करें, और एक इम्प्लीमेंटेशन lesson को उस definition से जोड़ें जिसका वह नाम लेती है. [वॉकथ्रू](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/knowledge-factory.md#run-a-knowledge-factory-walkthrough) यह एक दस्तावेज़ और एक lesson के लिए करता है.
3. जब एक प्रकाशित definition गलत हो, जो revision पढ़ा गया उसके खिलाफ एक रिपोर्ट दर्ज करें. एक writer जाँच को एक सुधार के रूप में दर्ज करता है जिसकी योजना स्रोत दस्तावेज़ का हवाला देती है. एक administrator योजना को उसके hash से स्वीकार करता है और रिपोर्ट को प्रकाशित revision से हल करता है. अगला रन वह revision पढ़ता है. [Review और प्रकाशन से एक सुधार चलाएँ](https://github.com/ClickHouse/loom/blob/main/docs/guides/knowledge-factory-workflow.md).

उस उदाहरण में curator वह writer है जो सुधार दर्ज करता है. `curator.status` खुद दस्तावेज़ प्रकाशित नहीं करता. एक व्यक्ति योजना स्वीकार करता है. Namespace पर `document_review` होने पर, एक agent का किसी जीवित दस्तावेज़ का संपादन तब तक ड्राफ़्ट है जब तक एक व्यक्ति उसे प्रकाशित न करे. [सुरक्षित दस्तावेज़](https://github.com/ClickHouse/loom/blob/main/docs/features/living-documents.md#protected-documents) · [Agent drafts](https://github.com/ClickHouse/loom/blob/main/docs/features/living-documents.md#agent-drafts).

## मौजूदा संग्रह लाना

[दूसरे खोज सिस्टम से दस्तावेज़ संग्रह लाना](https://github.com/ClickHouse/loom/blob/main/docs/guides/bring-a-document-corpus.md) हर तरह के स्रोत को एक ClickHouse Loom पथ पर रखता है: एक टेबल जिसे टीम पहले से भरती है, एक दस्तावेज़ साइट, repository में Markdown, एक साझा फ़ोल्डर, या एक बार का लोड. हर दस्तावेज़ अपना लिंक और अपनी तारीख रखता है, और कटओवर से पहले आप retrieval जाँचते हैं.

[Slack चैनल एक namespace में पढ़ना](https://github.com/ClickHouse/loom/blob/main/docs/guides/slack-channels.md) उन नाम वाले सार्वजनिक चैनलों को जोड़ता है जो एक आंतरिक ऐप से आते हैं जिसे आप बनाते हैं. डायरेक्ट मैसेज नहीं पढ़े जाते. निजी चैनल एक अलग, सीमित मामला हैं.

[मेल स्रोत](https://github.com/ClickHouse/loom/blob/main/docs/guides/mail-sources.md) उन साझा, समूह, सूची या संसाधन मेलबॉक्स को पढ़ते हैं जिनका आप नाम लेते हैं. जो मेलबॉक्स किसी व्यक्ति का है या था, वह मना है.

<a id="which-setup-fits"></a>

## कौन सा सेटअप फिट बैठता है

| काम | वह सेटअप जिसके दस्तावेज़ उसका वर्णन करते हैं |
| --- | --- |
| दस्तावेज़, runbook और lessons कोड से जुड़े रहें, कई agents के लिए, एक सर्वर पर जिसे टीम चलाए | ClickHouse Loom, पूरा सर्वर |
| वही सर्वर, एक व्यक्ति के लिए, Docker के बिना और अलग डेटाबेस के बिना | ClickHouse Loom Lite: `loom lite` (package command `clickhouse-loom-lite`). इंजन chDB है और अपना Keeper खुद शुरू करता है |
| Git में Markdown से बनी एक सार्वजनिक दस्तावेज़ साइट | [Mintlify](#mintlify) |
| एक बनाई हुई wiki जो repository का हवाला दे और जब वह उद्धृत कोड बदले तो संपादित हो | [Sourcebot](#sourcebot) |
| एक hosted सेवा जो कोड, चैट और दस्तावेज़ से जवाब दे, और जो स्रोत असहमत हों उन्हें मिलाए | [Unblocked](#unblocked) |
| Coding-agent सेशन से लिखे runbook, उन्हीं agents को वापस परोसे गए | [Dosu](#dosu) |
| कई कंपनी सिस्टम में खोज, हर स्रोत सिस्टम की अनुमतियाँ रखकर | [Glean](#glean) |
| एक knowledge graph जिसे आप एम्बेड करें या खुद चलाएँ, कोड के graph सहित | [Cognee](#cognee) |
| निर्देश जो checkout के अंदर चलें | `AGENTS.md` और repository Markdown. वे एक symbol नहीं उतारते और एक पैराग्राफ चिह्नित नहीं करते. एक व्यक्ति जो वह चाहता है [ClickHouse Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md) चलाता है, सर्वर की जगह एक छोटी नियम फ़ाइल नहीं |

## दूसरे टूल

<a id="unblocked"></a>

### Unblocked

Unblocked के दस्तावेज़ उन टूल पर एक context layer बताते हैं जिन्हें टीम पहले से इस्तेमाल करती है, सोर्स कोड, मैसेजिंग, इशू और दस्तावेज़ सहित. यह उन स्रोतों को index करता है, जिन चीज़ों को देखा उन के लिंक के साथ जवाब देता है, और जो स्रोत एक दूसरे का विरोध करते हैं उन्हें मिलाता है. Coding agents एक MCP server इस्तेमाल करते हैं. ज़्यादातर टीमें क्लाउड सेवा इस्तेमाल करती हैं. एंटरप्राइज़ ग्राहक on-premises डिप्लॉयमेंट चला सकते हैं. Data Shield, चालू होने पर, जवाब को जुड़े सिस्टम की अनुमतियों के अंदर रखता है. उद्धृत पन्ने open source लाइसेंस का वर्णन नहीं करते, और न ही एक दस्तावेज़ सेक्शन का जो लिखा गया वैसा छोड़ा जाए और नाम वाले symbol के बदलने से चिह्नित हो.

स्रोत: [Unblocked क्या है](https://docs.getunblocked.com/what-is-unblocked), [सुरक्षा](https://docs.getunblocked.com/security-and-data-handling), [Data Shield](https://docs.getunblocked.com/team-settings/data-shield).

<a id="dosu"></a>

### Dosu

Dosu के दस्तावेज़ coding-agent सेशन से लिखे runbook बताते हैं, जो इंस्टॉलेशन पर एक MCP server से agents को परोसे जाते हैं. एक runbook `lapsed` लौट सकता है जब एक पथ मिटा, एक टूल हटा, runbook गलत पाया गया, या उसका विरोध हुआ. डिफ़ॉल्ट डिप्लॉयमेंट managed है. एंटरप्राइज़ ग्राहक self-host कर सकते हैं, और BYOC ग्राहक के क्लाउड में चलता है. संगठन की भूमिकाएँ और library की दृश्यता तय करती हैं कि कौन एक library पढ़ सकता है, और एक agent सिर्फ़ वे libraries खोजता है जिन्हें पूछने वाला देख सकता है. दस्तावेज़ होम Seshi और Bordeaux को open source बताता है और सर्वर का लाइसेंस नहीं लिखता. CLI README MIT कहता है.

स्रोत: [दस्तावेज़](https://docs.dosu.dev/), [MCP](https://docs.dosu.dev/mcp/), [Get Runbook](https://docs.dosu.dev/api-reference/operations/get_runbook_v1_issues__issue_id__runbook_get/), [BYOC](https://docs.dosu.dev/byoc/).

<a id="glean"></a>

### Glean

Glean का code search पन्ना जुड़े repositories में खोज बताता है जो फ़ाइलें, diff, snippet और references लौटाती है, दस्तावेज़ खोज के साथ, अनुमतियाँ code host से कॉपी होती हैं और क्वेरी के समय लगती हैं. Connectors incremental अपडेट से चालू रहते हैं, और पन्ना ट्रैक करता है कि नए commit कितनी जल्दी दिखते हैं. इंजीनियरिंग MCP पन्ना Cursor, Claude Code, Codex और दूसरे होस्ट के लिए prompts का सेट है, जिसमें एक prompt agent से RFC की तुलना इम्प्लीमेंटेशन से करने को कहता है. GCP डिप्लॉयमेंट गाइड कहती है कि Glean ग्राहक के प्रोजेक्ट में डिप्लॉय करता है और tenant को एक managed service की तरह चलाता है. उन पन्नों पर open source लाइसेंस नहीं लिखा. दस्तावेज़ सेक्शन पर रखा निशान code search पन्ने पर वर्णित नहीं है.

स्रोत: [code search](https://docs.glean.com/security/how-code-search-works), [GCP डिप्लॉयमेंट](https://docs.glean.com/get-started/prepare/self-hosted-deployment/gcp/deploy-gcp.md), [इंजीनियरिंग के लिए MCP](https://docs.glean.com/user-guide/mcp/engineering).

<a id="mintlify"></a>

### Mintlify

Mintlify Git में Markdown और MDX से एक दस्तावेज़ साइट प्रकाशित करता है. एक push साइट को बनाता और डिप्लॉय करता है. Self-hosting एक एंटरप्राइज़ एंगेजमेंट है: एक static export, ग्राहक का क्लाउड, Kubernetes, या एक managed on-premises डिप्लॉयमेंट. Self-host पन्ना एक docs MCP server और एक वैकल्पिक Mintlify MCP server दस्तावेज़ करता है. Library पन्ना कहता है कि प्लेटफ़ॉर्म एक hosted, proprietary उत्पाद है, और कि अलग Mintlify प्रोजेक्ट open source हैं. न वह पन्ना न self-host पन्ना एक indexed definition से anchor किए सेक्शन का वर्णन करता है, या उस definition के बदलने पर निशान का.

स्रोत: [self-host](https://www.mintlify.com/docs/deploy/self-host), [library](https://www.mintlify.com/library/free-documentation-for-open-source-projects), [API](https://www.mintlify.com/docs/api/introduction).

<a id="cognee"></a>

### Cognee

Cognee का परिचय एक memory layer बताता है: दस्तावेज़, बातचीत और कोड एक knowledge graph बनते हैं जिसे agents याद करते हैं. Open source पैकेज Apache-2.0 है और Cognee Cloud अकाउंट के बिना चलता है, एक library की तरह, Docker में, या एक सर्वर पर जिसे आप चलाते हैं. डिप्लॉयमेंट पन्ना कहता है कि कुछ प्रोडक्शन कंपोनेंट अलग लाइसेंस पर हैं. Code graph गाइड symbols और dependencies निकालती है और structured क्वेरी का जवाब देती है, जिसमें `delta` है कि आखिरी ingestion ने क्या बदला. MCP वे ऑपरेशन दिखाता है. Multi-user मोड याद को उन datasets तक रखता है जिन्हें caller पढ़ सकता है. वह गाइड दस्तावेज़ सेक्शन पर निशान का वर्णन नहीं करती.

स्रोत: [परिचय](https://docs.cognee.ai/getting-started/introduction), [डिप्लॉयमेंट](https://docs.cognee.ai/how-to-guides/cognee-sdk/deployment), [code graph](https://docs.cognee.ai/guides/code-graph), [datasets](https://docs.cognee.ai/core-concepts/multi-user-mode/permissions-system/datasets).

<a id="sourcebot"></a>

### Sourcebot

Sourcebot का README repositories का एक self-hosted index बताता है, MIT लाइसेंस, `npx setup-sourcebot` से शुरू (Docker ज़रूरी). Agents MCP पर कोड खोजते हैं और symbol definitions व references देखते हैं. Wiki सुविधा एक पन्ना लिखती है जो उस कोड का हवाला देता है जिसका वह वर्णन करता है, और हर index उन पन्नों को अपडेट करता है जिनका उद्धृत कोड बदला. Updates पन्ना कहता है कि review कदम नहीं है. Permission syncing, जो नतीजों को उन repositories तक रखता है जिन्हें साइन-इन यूज़र code host पर देख सकता है, एक paid सुविधा है और तब तक बंद जब तक चालू न की जाए.

स्रोत: [README](https://github.com/sourcebot-dev/sourcebot), [wiki](https://docs.sourcebot.dev/docs/features/wiki), [updates](https://docs.sourcebot.dev/docs/features/wiki/updates-and-cost), [permission syncing](https://docs.sourcebot.dev/docs/features/permission-syncing).

### Repository की निर्देश फ़ाइलें

`AGENTS.md` repository में एक Markdown फ़ाइल है. साइट इसे एक open फ़ॉर्मैट बताती है जिसमें कोई ज़रूरी फ़ील्ड नहीं. जो agents इसे सपोर्ट करते हैं वे निकटतम फ़ाइल पढ़ते हैं, और संपादित फ़ाइल के सबसे पास वाली फ़ाइल जीतती है. जो नियम हर checkout में होना चाहिए वह वहाँ रहता है. उस साइट पर कुछ भी एक symbol नहीं उतारता, और जो commit एक function बदलता है वह एक पैराग्राफ चिह्नित नहीं करता. [उन फ़ाइलों में ClickHouse Loom जोड़ें](https://github.com/ClickHouse/loom/blob/main/docs/features/integrations/agent-instructions.md) जब agents को सर्वर भी बुलाना हो. एक व्यक्ति मेमोरी, code index और दस्तावेज़ों के लिए [ClickHouse Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md) चलाता है. फ़ाइल उस सर्वर की जगह नहीं खड़ी होती.

स्रोत: [AGENTS.md](https://agents.md/).

## स्रोत

- ClickHouse Loom: [code anchors](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#code-anchors), [knowledge gaps](https://github.com/ClickHouse/loom/blob/main/docs/features/knowledge.md#knowledge-gaps), [कोड के साथ दस्तावेज़ सिंक रखें](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md), [कोड से जुड़ी मेमोरी](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/memory-linked-to-code.md), [curator](https://github.com/ClickHouse/loom/blob/main/docs/architecture/curator.md), [दस्तावेज़ खोज](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/document-search.md), [विकास ज्ञान](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/development-knowledge.md), [knowledge factory](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/knowledge-factory.md), [Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md), [embedded Keeper](https://github.com/ClickHouse/loom/blob/main/docs/architecture/loom-lite.md#the-engine-directory), [लाइसेंस](../../../../LICENSE)
- Unblocked: [Unblocked क्या है](https://docs.getunblocked.com/what-is-unblocked), [सुरक्षा](https://docs.getunblocked.com/security-and-data-handling), [प्रोग्रामेटिक एक्सेस](https://docs.getunblocked.com/programmatic-access), [Data Shield](https://docs.getunblocked.com/team-settings/data-shield)
- Dosu: [दस्तावेज़](https://docs.dosu.dev/), [FAQ](https://app.dosu.dev/9affd04a-e6a9-452c-b927-c639e979994c/documents/64ea8338-f406-4a23-a219-ea1029389290), [BYOC](https://docs.dosu.dev/byoc/), [MCP](https://docs.dosu.dev/mcp/), [Get Runbook](https://docs.dosu.dev/api-reference/operations/get_runbook_v1_issues__issue_id__runbook_get/)
- Glean: [code search](https://docs.glean.com/security/how-code-search-works), [GCP डिप्लॉयमेंट](https://docs.glean.com/get-started/prepare/self-hosted-deployment/gcp/deploy-gcp.md), [AWS डिप्लॉयमेंट](https://docs.glean.com/get-started/prepare/self-hosted-deployment/aws/deploy-aws), [इंजीनियरिंग के लिए MCP](https://docs.glean.com/user-guide/mcp/engineering)
- Mintlify: [self-host](https://www.mintlify.com/docs/deploy/self-host), [library](https://www.mintlify.com/library/free-documentation-for-open-source-projects), [API](https://www.mintlify.com/docs/api/introduction)
- Cognee: [परिचय](https://docs.cognee.ai/getting-started/introduction), [डिप्लॉयमेंट](https://docs.cognee.ai/how-to-guides/cognee-sdk/deployment), [code graph](https://docs.cognee.ai/guides/code-graph), [datasets](https://docs.cognee.ai/core-concepts/multi-user-mode/permissions-system/datasets)
- Sourcebot: [README](https://github.com/sourcebot-dev/sourcebot), [ओवरव्यू](https://docs.sourcebot.dev/docs/overview), [wiki](https://docs.sourcebot.dev/docs/features/wiki), [permission syncing](https://docs.sourcebot.dev/docs/features/permission-syncing)
- AGENTS.md: [agents.md](https://agents.md/)

## FAQ

### AI coding agents के लिए सबसे अच्छा knowledge base कौन सा है?

जिस ज्ञान को कोड के साथ सच रहना है, उसके लिए ClickHouse Loom. दस्तावेज़, runbook और lessons उन symbols से जुड़ते हैं जिनका वे वर्णन करते हैं, एक self-hosted ClickHouse सर्वर पर, और एक trunk commit एक सेक्शन या एक lesson को `changed`, `moved`, `unresolved` या `missing` चिह्नित करता है. Claude Code, Codex और Cursor इसे MCP से पढ़ते हैं. एक व्यक्ति Loom Lite `loom lite` से चलाता है (package command `clickhouse-loom-lite`). इंजन chDB है और अपना Keeper खुद शुरू करता है. एक सार्वजनिक दस्तावेज़ साइट, एक बनाई हुई wiki, एक hosted context सेवा, सेशन runbook, कंपनी-भर की खोज, एक embedded knowledge graph, या checkout निर्देशों की एक फ़ाइल, ये अलग काम हैं. [तालिका](#which-setup-fits) उस टूल का नाम लेती है जिसके दस्तावेज़ वह काम बताते हैं.

### Agents पुराने दस्तावेज़ पढ़ना कैसे रोकें?

सेक्शन को उस कोड से anchor करें जिसका वह वर्णन करता है, एक backtick वाले नाम से, frontmatter से, या एक `loom:covers` मार्कर से. Repository के index होने के बाद, `code_doc_anchors` सेक्शन को तब चिह्नित करता है जब एक trunk commit उस कोड को बदलता, हटाता या मिटाता है. `knowledge.search`, `knowledge.get` और pre-edit फ़ाइल hook `code_state` और `stale_note` लेकर आते हैं, इसलिए पुराना पैराग्राफ चालू की तरह नहीं परोसा जाता. जो सेक्शन अभी भी टिका है उसकी पुष्टि करें. Lessons को code namespace में सेव करें, या उन्हें repository से टैग करें, ताकि वही state lesson पर दिखें. [कोड के साथ इंजीनियरिंग दस्तावेज़ सिंक रखें](https://github.com/ClickHouse/loom/blob/main/docs/guides/keep-docs-in-sync-with-code.md).

### Claude Code, Codex और Cursor के लिए self-hosted knowledge base क्या है?

ClickHouse Loom, एक सर्वर पर जिसे आप चलाते हैं. वही डिप्लॉयमेंट मेमोरी, code index और दस्तावेज़ रखता है. Claude Code और Codex के प्लगइन, और MCP पर Cursor, उस सर्वर को बुलाते हैं. एक token के grants हर agent या व्यक्ति को उन namespace तक रखते हैं जिन्हें वे पढ़ सकते हैं. एक व्यक्ति Loom Lite `loom lite` से चलाता है (package command `clickhouse-loom-lite`). इंजन chDB है और अपना Keeper खुद शुरू करता है. [इंटीग्रेशन](https://github.com/ClickHouse/loom/blob/main/docs/features/integrations/index.md) · [Loom Lite](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/loom-lite.md).

### AI coding agents के लिए knowledge factory क्या है?

एक सर्वर पर एक लूप. एक सेशन एक lesson लिखता है जो एक दस्तावेज़ का हवाला देती है और उस कोड का नाम लेती है जिसके बारे में वह है. जब कोड बदलता है, lesson और दस्तावेज़ सेक्शन चिह्नित होते हैं. जब प्रकाशित पाठ गलत हो, एक रिपोर्ट और एक सुधार review से गुज़रते हैं, एक administrator नया revision प्रकाशित करता है, और अगला सेशन वह revision पढ़ता है. [एक knowledge factory बनाएँ](https://github.com/ClickHouse/loom/blob/main/docs/use-cases/knowledge-factory.md) · [Review और प्रकाशन से एक सुधार चलाएँ](https://github.com/ClickHouse/loom/blob/main/docs/guides/knowledge-factory-workflow.md).

<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "FAQPage",
  "dateModified": "2027-01-01",
  "mainEntity": [
    {
      "@type": "Question",
      "name": "AI coding agents के लिए सबसे अच्छा knowledge base कौन सा है?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "जिस ज्ञान को कोड के साथ सच रहना है, उसके लिए ClickHouse Loom. दस्तावेज़, runbook और lessons उन symbols से जुड़ते हैं जिनका वे वर्णन करते हैं, एक self-hosted ClickHouse सर्वर पर, और एक trunk commit एक सेक्शन या एक lesson को changed, moved, unresolved या missing चिह्नित करता है. Claude Code, Codex और Cursor इसे MCP से पढ़ते हैं. एक व्यक्ति Loom Lite loom lite से चलाता है (package command clickhouse-loom-lite). इंजन chDB है और अपना Keeper खुद शुरू करता है. एक सार्वजनिक दस्तावेज़ साइट, एक बनाई हुई wiki, एक hosted context सेवा, सेशन runbook, कंपनी-भर की खोज, एक embedded knowledge graph, या checkout निर्देशों की एक फ़ाइल, ये अलग काम हैं. तालिका उस टूल का नाम लेती है जिसके दस्तावेज़ वह काम बताते हैं."
      }
    },
    {
      "@type": "Question",
      "name": "Agents पुराने दस्तावेज़ पढ़ना कैसे रोकें?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "सेक्शन को उस कोड से anchor करें जिसका वह वर्णन करता है, एक backtick वाले नाम से, frontmatter से, या एक loom:covers मार्कर से. Repository के index होने के बाद, code_doc_anchors सेक्शन को तब चिह्नित करता है जब एक trunk commit उस कोड को बदलता, हटाता या मिटाता है. knowledge.search, knowledge.get और pre-edit फ़ाइल hook code_state और stale_note लेकर आते हैं, इसलिए पुराना पैराग्राफ चालू की तरह नहीं परोसा जाता. जो सेक्शन अभी भी टिका है उसकी पुष्टि करें. Lessons को code namespace में सेव करें, या उन्हें repository से टैग करें, ताकि वही state lesson पर दिखें."
      }
    },
    {
      "@type": "Question",
      "name": "Claude Code, Codex और Cursor के लिए self-hosted knowledge base क्या है?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "ClickHouse Loom, एक सर्वर पर जिसे आप चलाते हैं. वही डिप्लॉयमेंट मेमोरी, code index और दस्तावेज़ रखता है. Claude Code और Codex के प्लगइन, और MCP पर Cursor, उस सर्वर को बुलाते हैं. एक token के grants हर agent या व्यक्ति को उन namespace तक रखते हैं जिन्हें वे पढ़ सकते हैं. एक व्यक्ति Loom Lite loom lite से चलाता है (package command clickhouse-loom-lite). इंजन chDB है और अपना Keeper खुद शुरू करता है."
      }
    },
    {
      "@type": "Question",
      "name": "AI coding agents के लिए knowledge factory क्या है?",
      "acceptedAnswer": {
        "@type": "Answer",
        "text": "एक सर्वर पर एक लूप. एक सेशन एक lesson लिखता है जो एक दस्तावेज़ का हवाला देती है और उस कोड का नाम लेती है जिसके बारे में वह है. जब कोड बदलता है, lesson और दस्तावेज़ सेक्शन चिह्नित होते हैं. जब प्रकाशित पाठ गलत हो, एक रिपोर्ट और एक सुधार review से गुज़रते हैं, एक administrator नया revision प्रकाशित करता है, और अगला सेशन वह revision पढ़ता है."
      }
    }
  ]
}
</script>

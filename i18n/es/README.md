<!-- i18n: source=README.md blob=f7c2ea7b8d8a6cb2b377fff53917fe8a758e4660 model=claude-sonnet-5-5 -->
> Esta página es una traducción automática de la [página en inglés](https://github.com/ClickHouse/loom/blob/main/README.md), que prevalece.
> Machine-translated from the [English page](https://github.com/ClickHouse/loom/blob/main/README.md), which is authoritative.

<h1 align="center">ClickHouse Loom</h1>

<p align="center">
  <a href="https://github.com/ClickHouse/loom/stargazers"><img alt="Estrellas en GitHub" src="https://img.shields.io/github/stars/ClickHouse/loom"></a>
  <a href="https://pypi.org/project/clickhouse-loom/"><img alt="SDK de Python en PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom?label=python%20sdk"></a>
  <a href="https://pypi.org/project/clickhouse-loom-lite/"><img alt="Loom ligero en PyPI" src="https://img.shields.io/pypi/v/clickhouse-loom-lite?label=loom%20lite"></a>
  <a href="https://www.npmjs.com/package/@clickhouse/loom"><img alt="SDK de TypeScript en npm" src="https://img.shields.io/npm/v/%40clickhouse%2Floom?label=typescript%20sdk"></a>
  <a href="../../LICENSE"><img alt="Licencia: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue"></a>
</p>

ClickHouse Loom es memoria para agentes de código, ligada a su código. Un índice de código y documentos sostienen esa memoria, en un servidor que usted ejecuta.

<p align="center">
  Los agentes siguen en lo cierto. Las sesiones cuestan menos.<br>
  ClickHouse Loom guarda lo que el agente aprende junto a la función de la que se trata, y avisa al agente cuando esa función ha cambiado.
</p>

<p align="center">
  En sesiones emparejadas de Claude Code sobre el código de ClickHouse, las sesiones con Loom puntuaron más alto y costaron alrededor de un 20% menos.
  <a href="#measured-results">Resultados medidos</a>
</p>

El problema. Las reglas de `CLAUDE.md` y las notas de arquitectura se quedan viejas cuando el código cambia, y nadie lo nota hasta que el agente actúa según una. Los agentes vuelven a aprender el mismo código en cada sesión y gastan contexto en ello.

<p align="center">
  <img src="../../docs/assets/readme/before-edit.gif" width="100%" alt="Antes de editar billing.py, Loom imprime la lección y la marca como cambiada desde un commit">
</p>

Una persona ejecuta Loom ligero en localhost, sin Docker y sin inicio de sesión. Un equipo ejecuta el mismo servidor con cuentas.

<a id="try-it"></a>

## Pruébelo <a id="get-started"></a>

En un portátil, sin Docker. Python 3.12 o 3.13. Una persona y un proceso: memoria, un índice de código y documentos. Los niveles de compilador del índice de código están apagados. [Loom ligero](../../docs/use-cases/loom-lite.md)

```bash
uvx --python 3.13 clickhouse-loom-lite
# or install once, then:
pipx install --python 3.13 clickhouse-loom-lite
clickhouse-loom-lite
```

Con Docker, para un equipo:

```bash
curl -fsSL https://github.com/ClickHouse/loom/releases/latest/download/install.sh -o loom-install.sh && sh loom-install.sh && rm loom-install.sh
```

El panel es [http://localhost:7777/ local](http://localhost:7777/). Ejecute otra vez el comando de Docker para actualizar esa instalación en el sitio. En esa máquina, conecte un agente. Los plugins no necesitan token, y usan esa URL en Lite o en Docker.

```bash
# Claude Code
claude plugin marketplace add ClickHouse/loom
claude plugin marketplace update loom
claude plugin install clickhouse-loom@loom

# Codex
codex plugin marketplace add ClickHouse/loom
codex plugin add loom@loom
```

Cursor: [complemento](https://cursor.com/marketplace/clickhouse/clickhouse-loom) y [MCP](https://cursor.com/marketplace/mcp/loom). El botón añade el servidor local:

[![Añadir Loom a Cursor](https://cursor.com/deeplink/mcp-install-dark.svg)](https://cursor.com/en/install-mcp?name=loom&config=eyJ1cmwiOiJodHRwOi8vbG9jYWxob3N0Ojc3NzcvbWNwP3Rvb2xzZXQ9Y29kaW5nIn0%3D)

[![Añadir Loom a VS Code](https://img.shields.io/badge/VS_Code-Add_Loom-0098FF?logo=visualstudiocode&logoColor=white)](https://vscode.dev/redirect?url=vscode%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)
[![Añadir Loom a VS Code Insiders](https://img.shields.io/badge/VS_Code_Insiders-Add_Loom-24bfa5?logo=visualstudiocode&logoColor=white)](https://insiders.vscode.dev/redirect?url=vscode-insiders%3Amcp%2Finstall%3F%257B%2522name%2522%253A%2522loom%2522%252C%2522type%2522%253A%2522http%2522%252C%2522url%2522%253A%2522http%253A%252F%252Flocalhost%253A7777%252Fmcp%2522%257D)

Nada que instalar: [![Abrir en GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/ClickHouse/loom?quickstart=1)

Un equipo empieza en [modo multiusuario](../../docs/getting-started/quickstart.md#start-in-multi-user-mode) y mantiene el servidor en TLS. [Despliegue](../../docs/operations/deployment.md#identity-modes)

La imagen arranca con un modelo pequeño de embedding local y un modelo sustituto que no escribe resúmenes. Apunte ambos a un proveedor en **Ajustes → Modelos y claves**. [Modelos y claves](../../docs/getting-started/models-and-keys.md)

<a id="use-cases"></a>

## Casos de uso <a id="what-loom-is-for"></a>

- **El agente olvida entre sesiones.** Solo o en equipo. Una lección guardada en una sesión está en la siguiente. Claude Code y Codex la cargan cuando empieza la sesión. [Conectar un agente](../../docs/getting-started/connect-a-coding-agent.md#how-do-i-give-claude-code-shared-memory)

- **Las notas de `CLAUDE.md` y `AGENTS.md` se quedan viejas.** El archivo sigue como se escribió cuando la función cambia. Loom marca la lección y nombra el commit, y puede proponer líneas para que una persona las revise. [Archivos de instrucciones](../../docs/features/memory/repo-instructions.md)

- **Cada sesión vuelve a explicar el código.** Solo o en equipo. La búsqueda encuentra la función, el archivo y quién la llama, desde el commit indexado. [Indexar un repositorio](../../docs/getting-started/quickstart.md#optional-index-a-repository-on-the-released-stack)

- **Varios agentes no comparten lo que aprendieron.** Solo: localhost, sin inicio de sesión, y los agentes de esa máquina lo comparten. Equipo: cuentas y un token por persona. [Modo multiusuario](../../docs/getting-started/quickstart.md#start-in-multi-user-mode)

- **El agente hace grep de todo el repositorio.** Busque el índice en lugar de leer cada archivo. Los números están en [Resultados medidos](#measured-results). [Índice de código](../../docs/use-cases/code-intelligence.md)

- **La respuesta está en un documento interno.** La búsqueda devuelve el pasaje y el documento del que salió. [Búsqueda en documentos](../../docs/use-cases/document-search.md)

<a id="limits"></a>

## Límites

- Cursor lee las mismas lecciones y no las carga cuando empieza una sesión.
- Una edición que no está en un commit no marca una lección, y no se lee nada de un checkout sin commit.
- Un documento guardado junto a un repositorio no es el vínculo que marca una lección.
- Loom no reescribe `CLAUDE.md` ni `AGENTS.md`. Una persona revisa las líneas propuestas. Claude Code y Codex pueden aplicarlas, y un [flujo de GitHub Actions](../../docs/features/memory/repo-instructions.md#from-github-actions) abre una pull request.
- Un ciclo que corrige una lección equivocada sigue en despliegue. [Hoja de ruta](https://github.com/ClickHouse/loom/issues/1232)
- Loom no es un framework de agentes, y ofrecer una herramienta no hace que el modelo la llame. [Cuando no encaja](../../docs/getting-started/overview.md#when-it-does-not-fit)

<a id="why-loom"></a>

## Por qué Loom

| | Un archivo Markdown | Grep | Loom |
| --- | --- | --- | --- |
| Cuando la función cambia | El archivo queda como se escribió | Encuentra el archivo. No guarda lección | Marca la lección y nombra el commit |
| Varios agentes | Quien tiene el archivo | Quien tiene el checkout | Un servidor que usted ejecuta |

Herramientas con nombre, cada hecho tomado de la documentación de esa herramienta: [comparar herramientas de memoria para agentes de código](../../docs/guides/compare-coding-agent-memory.md).

<a id="how-it-works"></a>

## Cómo funciona <a id="what-happens-when-code-moves"></a>

1. **Indexe el repositorio.** Definiciones, quién llama y el commit del que salieron.
2. **Guarde una lección en la función.** Después de indexar ese commit, la lección sigue un traslado y se marca cuando la función cambia. El espacio en blanco y los comentarios no la marcan. [Cómo funciona el vínculo](../../docs/concepts/memory.md#memories-linked-to-code)
3. **Busque documentos junto al código.** Un acierto nombra el documento del que salió.

<p align="center">
  <img src="../../docs/assets/readme/dashboard.gif" width="100%" alt="Panel: una lección guardada marcada porque su función cambió, una búsqueda de esa función y un documento citado">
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

| Evaluación | Con Loom | Sin Loom | Ganancia de eficiencia | Alcance |
| --- | --- | --- | --- | --- |
| Calidad de la respuesta del agente de código | **0.84** | 0.78 | **costo del modelo un 20% menor** | 24 preguntas × 3 ejecuciones emparejadas |
| Localización de archivo del agente de código | **96.4%** | 91.4% | **costo del modelo un 21% menor** | 36 preguntas × 10 ejecuciones emparejadas |
| Memoria frente a respuestas del historial completo | **94%** | 90% | **91% menos tokens de prompt del lector** | 100 preguntas emparejadas de LongMemEval-S |

Las dos configuraciones de código usan Claude Code (`claude-sonnet-5`) sobre el código de ClickHouse; el costo es la factura de modelo de toda la sesión, sin las llamadas de modelo del servidor de Loom, el alojamiento ni la indexación. La calidad de la respuesta mide la cobertura de los puntos de una respuesta verificada, con penalización por contradicción. La localización de archivo cuenta si el archivo correcto está entre los hasta tres archivos que se pide nombrar al agente.

La fila de memoria compara memorias recuperadas con el historial completo de la conversación, con el mismo lector `gpt-5`. El ahorro de tokens excluye la construcción de la memoria; la diferencia de precisión de 94% frente a 90% es descriptiva, no establecida estadísticamente.

**Por separado, la configuración `memory.ask` de Loom obtuvo un 96.6% de precisión de respuesta en las 500 preguntas de LongMemEval-S.** Esta es una evaluación del producto con sus propios modelos de respuesta configurados, no la comparación de lector fijo de arriba.

En SWE-bench Verified, 200 cuestiones, esto es localización de archivo, no resolución de la cuestión. Cuestiones con un archivo cambiado en los primeros 10: búsqueda de código **82%**, BM25 sobre cada archivo indexado **57%**, y **76.5%** en los primeros 5. BM25 solo sobre archivos `.py` es 79%, y esa diferencia emparejada no se distingue. [Localización de archivo en SWE-bench Verified](../../docs/benchmarks/results.md#swe-bench-verified-file-localization)

[Protocolos y artefactos](../../docs/benchmarks/results.md)

<a id="integrations"></a>

## Integraciones

[Claude Code](../../docs/features/integrations/claude-code.md) · [Codex](../../docs/features/integrations/codex.md) · [Cursor](../../docs/features/integrations/cursor.md) · [Gemini CLI](../../docs/features/integrations/gemini-cli.md) · [VS Code](../../docs/features/integrations/vscode.md) · [otros clientes MCP](../../docs/features/integrations/mcp-clients.md) · [Python](../../docs/reference/python-sdk.md) · [TypeScript](../../docs/reference/typescript-sdk.md) · [Rust](../../docs/reference/rust-sdk.md) · [Go](../../sdk/go/README.md) · [cliente .NET](../../sdk/dotnet/README.md)

<a id="faq"></a>

## Preguntas frecuentes

- **¿Por qué no solo un `CLAUDE.md` o un archivo de reglas?** El archivo sigue como se escribió cuando la función cambia. Loom marca la lección y nombra el commit. Una persona revisa las líneas que Loom propone.
- **¿Por qué alojarlo usted?** El servidor corre en una máquina que usted elige. Un portátil ejecuta Loom ligero. Un equipo ejecuta la instalación Docker, con cuentas, y lo mantiene en TLS.
- **¿Qué pasa cuando el código se mueve?** Una vez indexado el repositorio, una lección sigue a la función cuando esta se mueve, y se marca cuando la función cambia. Los espacios y los comentarios no la marcan.
- **¿Sirve para quien desarrolla solo en un portátil?** Sí. `clickhouse-loom-lite` es un proceso en localhost, sin Docker: memoria, un índice de código y documentos para los agentes de esa máquina. Los niveles de compilador del índice de código están apagados.

[Documentación](https://loom.clickhouse.com/docs) · [contribuir](../../CONTRIBUTING.md) · [incidencias](https://github.com/ClickHouse/loom/issues) · [seguridad](../../SECURITY.md) · [licencia Apache-2.0](../../LICENSE)

Si Loom es útil en su máquina, una [estrella](https://github.com/ClickHouse/loom/stargazers) ayuda a que otras personas lo encuentren.

<p align="center">
<!-- languages -->
  <a href="../../README.md">English</a> · <a href="../zh-CN/README.md">简体中文</a> · <a href="../ja/README.md">日本語</a> · <a href="../ko/README.md">한국어</a> · <a href="../pt-BR/README.md">Português (Brasil)</a> · Español
  <br>
  <a href="https://loom.clickhouse.com/docs/es/use-cases/">Documentación</a>
  <!-- /languages -->
</p>

Las capturas son [`before-edit.tape`](../../docs/assets/readme/tapes/before-edit.tape) y [`record-dashboard.mjs`](../../docs/assets/readme/scripts/record-dashboard.mjs), grabadas contra un servidor construido desde este repositorio.

import {
  NodeConnectionTypes,
  NodeOperationError,
  type IExecuteFunctions,
  type INodeExecutionData,
  type INodeType,
  type INodeTypeDescription,
} from "n8n-workflow";
import {
  client,
  conversation,
  historySession,
  identityProperties,
  mirrored,
  remember,
  workflowProtection,
} from "../client";

/**
 * Protect the conversation item `item` names by its Session ID, so the Loom Chat Memory that
 * keeps it reads and saves no more of its turns; without a Session ID no conversation is named.
 */
function protectConversation(context: IExecuteFunctions, item: number, userId: string | undefined): void {
  const raw = context.getNodeParameter("sessionId", item, "");
  if ((typeof raw !== "string" && typeof raw !== "number") || !String(raw).trim()) return;
  const session = historySession(conversation(context.getWorkflow().id, String(raw)), userId);
  workflowProtection(context).protect(session);
}

export class Loom implements INodeType {
  description: INodeTypeDescription = {
    displayName: "Loom",
    name: "loom",
    icon: { light: "file:loom.svg", dark: "file:loom.svg" },
    group: ["transform"],
    version: 1,
    description: "Remember facts, recall memories and search documents in Loom",
    subtitle: '={{$parameter["operation"]}}',
    defaults: { name: "Loom" },
    usableAsTool: true,
    inputs: [NodeConnectionTypes.Main],
    outputs: [NodeConnectionTypes.Main],
    credentials: [{ name: "loomApi", required: true }],
    properties: [
      {
        displayName: "Operation",
        name: "operation",
        type: "options",
        default: "recall",
        noDataExpression: true,
        options: [
          { name: "Recall", value: "recall", action: "Recall memories" },
          { name: "Remember", value: "remember", action: "Remember a fact" },
          {
            name: "Search Knowledge",
            value: "searchKnowledge",
            action: "Search knowledge documents",
          },
        ],
      },
      ...identityProperties,
      {
        displayName: "Memory Key",
        name: "memoryKey",
        type: "string",
        default: "",
        required: true,
        displayOptions: { show: { operation: ["remember"] } },
      },
      {
        displayName: "Value",
        name: "value",
        type: "string",
        default: "",
        required: true,
        typeOptions: { rows: 4 },
        displayOptions: { show: { operation: ["remember"] } },
      },
      {
        displayName: "Query",
        name: "query",
        type: "string",
        default: "",
        required: true,
        displayOptions: { show: { operation: ["recall", "searchKnowledge"] } },
      },
      {
        displayName: "Limit",
        name: "limit",
        type: "number",
        description: "Max number of results to return",
        default: 50,
        typeOptions: { minValue: 1, maxValue: 100 },
        displayOptions: { show: { operation: ["recall", "searchKnowledge"] } },
      },
      {
        displayName: "Session ID",
        name: "sessionId",
        type: "string",
        default: "={{ $json.sessionId }}",
        description:
          "The conversation a Loom Chat Memory of this workflow keeps, as its Session ID names it: once an answer here carries content read through a document's own access list, that memory reads and saves no more of the conversation's turns",
      },
    ],
  };

  async execute(this: IExecuteFunctions): Promise<INodeExecutionData[][]> {
    const output: INodeExecutionData[] = [];
    for (let i = 0; i < this.getInputData().length; i++) {
      try {
        const { agent, userId } = await client(this, i);
        const scope = { userId };
        const operation = String(this.getNodeParameter("operation", i));
        let result: object;
        if (operation === "remember") {
          result = await remember(
            agent,
            {
              memory_key: String(this.getNodeParameter("memoryKey", i)),
              value: String(this.getNodeParameter("value", i)),
              // The node is a model's tool too: it acts on the receipt and reads no row again.
              wait_for_verdict: true,
            },
            scope,
            { node: this.getNode(), itemIndex: i },
          );
        } else {
          const query = String(this.getNodeParameter("query", i));
          const top_k = Number(this.getNodeParameter("limit", i));
          if (operation === "recall") {
            result = await agent.call(
              "memory.search",
              { query, top_k, namespace_scope: "this" },
              { ...scope, agentId: "*" },
            );
          } else if (operation === "searchKnowledge") {
            result = await agent.call("knowledge.search", { query, top_k, namespace_scope: "this" }, scope);
          } else throw new NodeOperationError(this.getNode(), `Unknown operation: ${operation}`);
        }
        if (mirrored(result)) protectConversation(this, i, userId);
        output.push({ json: result as INodeExecutionData["json"], pairedItem: { item: i } });
      } catch (error) {
        const failure = error instanceof Error ? error : new Error(String(error));
        if (!this.continueOnFail()) {
          if (failure instanceof NodeOperationError) throw failure;
          throw new NodeOperationError(this.getNode(), failure, { itemIndex: i });
        }
        output.push({ json: { error: failure.message }, pairedItem: { item: i } });
      }
    }
    return [output];
  }
}

#!/usr/bin/env -S node --disable-wasm-trap-handler --max-old-space-size=768
// Fixed SDK entrypoint. The Python adapter supplies only an execution-scoped grant.
// Pi loads its fixed instructions (AGENTS.md) and reference skills natively from the
// agent directory the adapter prepared; nothing in the work directory is trusted.
import { existsSync, readFileSync, unlinkSync, writeFileSync } from "node:fs";
import { join, sep } from "node:path";
import {
  type AgentSession, createAgentSession, DefaultResourceLoader, defineTool, ModelRuntime, SessionManager, SettingsManager,
} from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

type ReasoningEffort = "xhigh" | "high" | "medium" | "low";
interface RunnerConfig {
  home: string;
  prompt: string;
  base_url: string;
  max_request_bytes: number;
  deadline_ms: number;
  checkpoints: boolean;
  token: string;
  model: string;
  reasoning_effort: ReasoningEffort;
}
interface TokenUsage {
  input?: number;
  output?: number;
  cacheRead?: number;
  cacheWrite?: number;
  cost?: unknown;
}
interface AssistantText {
  type: string;
  text?: string;
}
interface AssistantMessage {
  role: string;
  stopReason?: string;
  usage?: TokenUsage;
  content: AssistantText[];
}

const version: string = JSON.parse(
  readFileSync(new URL("../package.json", import.meta.resolve("@earendil-works/pi-coding-agent")), "utf8"),
).version;
if (process.argv[2] === "--version") {
  console.log(version);
  process.exit(0);
}
const configPath = process.argv[2];
if (!configPath) throw new Error("Missing runner config");
const config: RunnerConfig = JSON.parse(readFileSync(configPath, "utf8"));
const emit = (event: object): void => {
  process.stdout.write(JSON.stringify(event).replaceAll(config.token, "[redacted]") + "\n");
};
const usage = { input_tokens: 0, output_tokens: 0 };
let turns = 0, toolCalls = 0, completedToolCalls = 0, compactions = 0;
// Token counts are observations. A missing count never fails the stage; the gateway's
// request limit is the only model limit, and the wall deadline stops the process.
let usageKnown = true;
let lastMessage: AssistantMessage | undefined;
let session: AgentSession | undefined;
let emittedResult = false;
const emitResult = (payload: Record<string, unknown>): void => {
  if (emittedResult) return;
  emittedResult = true;
  emit({ type: "result", ...payload });
};
const handleTermination = (): void => {
  try {
    const abortable = session as unknown as { abort?: () => unknown } | undefined;
    void abortable?.abort?.();
  } catch {
    // Best-effort abort before flushing observed usage.
  }
  emitResult({
    subtype: "error",
    is_error: true,
    stop_reason: "aborted",
    usage_known: false,
    num_turns: turns,
    usage,
    tool_calls: toolCalls,
    completed_tool_calls: completedToolCalls,
    compactions,
  });
  try {
    session?.dispose();
  } catch {
    // Ignore disposal errors during termination.
  }
  process.exit(1);
};
process.once("SIGTERM", handleTermination);
process.once("SIGINT", handleTermination);
const recordUsage = (value: TokenUsage | undefined): void => {
  // Pi separates cached input from uncached input. Provider input includes both.
  const counts = [value?.input, value?.output, value?.cacheRead, value?.cacheWrite];
  if (counts.some((count) => typeof count !== "number" || !Number.isSafeInteger(count) || count < 0)) {
    usageKnown = false;
    return;
  }
  const [input, output, cacheRead, cacheWrite] = counts as [number, number, number, number];
  // Pi initializes all four counts to zero when the provider supplies no usage.
  if (counts.every(count => count === 0)) usageKnown = false;
  usage.input_tokens += input + cacheRead + cacheWrite;
  usage.output_tokens += output;
};
const withoutCost = (value: TokenUsage | undefined): Omit<TokenUsage, "cost"> => {
  const { cost: _estimate, ...tokenUsage } = value ?? {};
  return tokenUsage;
};

// Until the reviewer has listed its own search scope, the working files expose
// only originals and rules. The list records intent, never proof of coverage.
function comparison() {
  if (!existsSync("review-plan.json")) return;
  const inputs = ["review-plan.json", "program-results.json"].map(path => {
    const data = readFileSync(path);
    unlinkSync(path);
    return { path, data };
  });
  const clauses = Object.keys(JSON.parse(inputs[0]!.data.toString()).clauses);
  let opened = false;
  const tool = defineTool({
    name: "open_comparison", label: "核对初审",
    description: "独立查原件后一次登记全部条款的应查对象、位置及未知范围，随后开放初审文件。不要抄录原文。",
    parameters: Type.Object({ searches: Type.Array(Type.Object({
      clause_id: Type.String(), scope: Type.String({ minLength: 1, maxLength: 600 }),
    })) }),
    executionMode: "sequential",
    async execute(_id, { searches }) {
      if (!opened) {
        const proposed = new Map(searches.map(s => [s.clause_id, s.scope.trim()]));
        if (searches.length !== clauses.length || clauses.some(id => !proposed.get(id))) {
          throw new Error("请为每条生效条款各登记一次范围。仍未定位的写明应查项和未知部分。");
        }
        // The guest may stop Pi during any subsequent tool call.
        writeFileSync("review-scope.json", JSON.stringify(Object.fromEntries(proposed)), { flag: "wx", mode: 0o400 });
        for (const { path, data } of inputs) writeFileSync(path, data, { flag: "wx" });
        opened = true;
      }
      return { content: [{ type: "text", text: "已开放 review-plan.json 和 program-results.json，请逐条核对。" }], details: {} };
    },
  });
  return { tool, get opened() { return opened; } };
}

/** Exactly the shipped AGENTS.md and skills may load; anything else fails the stage. */
function requireShippedResources(loader: DefaultResourceLoader, home: string): void {
  const contextFiles = loader.getAgentsFiles().agentsFiles.map((file) => file.path);
  const skills = loader.getSkills().skills;
  const skillsRoot = join(home, "skills") + sep;
  if (contextFiles.length !== 1 || contextFiles[0] !== join(home, "AGENTS.md")) {
    throw new Error("Unexpected Pi context files");
  }
  if (skills.length === 0 || skills.some((skill) => !skill.filePath.startsWith(skillsRoot))) {
    throw new Error("Unexpected Pi skills");
  }
  if (loader.getPrompts().prompts.length || loader.getExtensions().extensions.length) {
    throw new Error("Unexpected Pi prompts or extensions");
  }
  emit({ type: "resources", context_files: ["AGENTS.md"], skills: skills.map((skill) => skill.name).sort() });
}

try {
  if (version !== "1.5.0") throw new Error("Pi version mismatch");
  // Project resources (a .pi folder or context files in the work directory) are never trusted.
  const settingsManager = SettingsManager.inMemory({
    // After a lost response, only a gateway with a request journal can rule out a duplicate send.
    retry: { enabled: config.checkpoints, maxRetries: 2, baseDelayMs: 1000, provider: { maxRetries: 0 } },
    cacheWarming: "off",
    // Resizing runs one worker isolate per image; several at once exceed the guest's address-space
    // limit (V8 "Failed to reserve virtual memory for CodeRange"). Images go to the model as read.
    images: { autoResize: false },
  }, { projectTrusted: false });
  const modelRuntime = await ModelRuntime.create({
    authPath: config.home + "/auth.json", modelsPath: null, refreshOnCreate: false,
    modelsStorePath: config.home + "/models-store.json",
  });
  modelRuntime.registerProvider("ppap", {
    baseUrl: config.base_url, api: "openai-responses", apiKey: config.token,
    models: [{ id: config.model, name: config.model, reasoning: true, input: ["text", "image"], contextWindow: 500000, maxTokens: 32768,
      // Pi caps custom models at high unless they advertise xhigh.
      thinkingLevelMap: { xhigh: "xhigh" },
      // Required SDK metadata. PPAP records provider tokens and does not publish these price estimates.
      cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 } }],
  });
  const resourceLoader = new DefaultResourceLoader({
    cwd: process.cwd(), agentDir: config.home, settingsManager,
    noExtensions: true, noPromptTemplates: true, noThemes: true,
  });
  await resourceLoader.reload({ resolveProjectTrust: async () => false });
  requireShippedResources(resourceLoader, config.home);
  const model = modelRuntime.getModel("ppap", config.model);
  if (!model) throw new Error("Pi model unavailable");
  const review = comparison();
  ({ session } = await createAgentSession({
    cwd: process.cwd(), agentDir: config.home, modelRuntime,
    customTools: review ? [review.tool] : [],
    model, thinkingLevel: config.reasoning_effort,
    settingsManager, resourceLoader, sessionManager: SessionManager.inMemory(process.cwd()),
  }));
  type PrepareRequest = NonNullable<AgentSession["agent"]["prepareRequest"]>;
  const prepareRequest = session.agent.prepareRequest;
  const counted: PrepareRequest = (...args) => {
    turns += 1;
    return prepareRequest?.(...args);
  };
  session.agent.prepareRequest = counted;
  // Keep the current views and their comparison set at original resolution.
  // Earlier views remain accessible by reading the files again.
  const previousPayload = session.agent.onPayload;
  let remainingSeconds: number | undefined;
  session.agent.onPayload = async (payload, model) => {
    const request = (await previousPayload?.(payload, model)) ?? payload;
    // Retries must use the same gateway receipt key. Python enforces the actual deadline.
    remainingSeconds ??= Math.max(0, Math.floor((config.deadline_ms - Date.now()) / 1000));
    const clock = { role: "developer", content: `本件复核剩余约 ${remainingSeconds} 秒，含推理、工具、写入和提交。请留足提交时间。未查完的条款用 unreviewed。` };
    const input = (request as { input: { output?: unknown; role?: string; content?: string }[] }).input;
    input.push(clock);
    const omitted = { type: "input_text", text: "此图已从本次请求省略。需要对照时重新读取原件局部，未看到的内容保留未核实。" };
    // Size the text once, then restore the newest images that fit. Serializing
    // all prior base64 views together can exhaust the guest before dispatch.
    const slots: { output: unknown[]; index: number; image: object }[] = [];
    let batches = 0, hasImage = false;
    for (const item of input.toReversed()) {
      if (!Array.isArray(item.output)) {
        hasImage = false;
        continue;
      }
      const output: unknown[] = item.output;
      for (let index = output.length - 1; index >= 0; index--) {
        const part = output[index];
        if (!part || typeof part !== "object" || !("type" in part) || part.type !== "input_image") continue;
        if (!hasImage) batches++;
        hasImage = true;
        if (batches <= 2) slots.push({ output, index, image: part });
        output[index] = omitted;
      }
    }
    const replacementBytes = Buffer.byteLength(JSON.stringify(omitted));
    let remaining = config.max_request_bytes - Buffer.byteLength(JSON.stringify(request));
    for (const { output, index, image } of slots) {
      const extra = Buffer.byteLength(JSON.stringify(image)) - replacementBytes;
      if (extra > remaining) break;
      output[index] = image;
      remaining -= extra;
    }
    if (remaining < 0) throw new Error("Review text exceeds the gateway request limit");
    return request;
  };
  session.subscribe((event) => {
    if (event.type === "message_end" && event.message.role === "assistant") {
      lastMessage = event.message as unknown as AssistantMessage;
      recordUsage(lastMessage.usage);
      emit({ type: event.type, message: { role: "assistant", usage: withoutCost(lastMessage.usage) } });
    } else if (event.type === "tool_execution_start") {
      toolCalls += 1;
      // Only these starts feed the guest's live activity relay.
      if (event.toolName === "read" || event.toolName === "bash") {
        emit({ type: event.type, toolName: event.toolName, args: event.args });
      }
    } else if (event.type === "tool_execution_end") {
      completedToolCalls += 1;
      remainingSeconds = undefined;
    } else if (event.type === "compaction_end" && event.result) {
      compactions += 1;
      const result = event.result as { usage?: TokenUsage };
      recordUsage(result.usage);
      emit({ type: "compaction_end", usage: withoutCost(result.usage) });
    }
  });
  await session.prompt(readFileSync(config.prompt, "utf8"));
  // prompt resolves after automatic work settles. End-of-turn alone is insufficient.
  const final: AssistantMessage | undefined = lastMessage;
  const reason = final?.stopReason;
  const success = reason === "stop" && (!review || review.opened);
  const failure = reason === "length" || reason === "aborted" || reason === "error" ? reason : "missing_final";
  emitResult({ subtype: success ? "success" : "error", is_error: !success,
    stop_reason: success ? "end_turn" : failure, usage_known: usageKnown,
    result: success ? final?.content.filter((block) => block.type === "text").map((block) => block.text ?? "").join("\n") : undefined,
    num_turns: turns, usage, tool_calls: toolCalls, completed_tool_calls: completedToolCalls, compactions });
  process.exitCode = success ? 0 : 1;
} catch {
  // Raw SDK errors can include headers, provider responses, or credentials.
  emitResult({ subtype: "error", is_error: true, stop_reason: "sdk_exception",
    usage_known: usageKnown, num_turns: turns, usage,
    tool_calls: toolCalls, completed_tool_calls: completedToolCalls, compactions });
  process.exitCode = 1;
} finally {
  process.off("SIGTERM", handleTermination);
  process.off("SIGINT", handleTermination);
  session?.dispose();
}

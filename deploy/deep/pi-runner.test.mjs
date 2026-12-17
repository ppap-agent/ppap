import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { mkdtemp, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const runner = fileURLToPath(new URL("./dist/pi-runner.mjs", import.meta.url));
function respond(response, item, number, status = "completed", reportUsage = true) {
  response.writeHead(200, { "Content-Type": "text/event-stream" });
  const send = (event) => response.write(`data: ${JSON.stringify(event)}\n\n`);
  const metadata = { id: `resp_${number}`, model: "test-model", output: [], status: "in_progress" };
  send({ type: "response.created", response: metadata });
  send({ type: "response.output_item.added", output_index: 0,
    item: item.type === "function_call" ? { ...item, arguments: "" } : { ...item, content: [] } });
  if (item.type === "function_call") {
    send({ type: "response.function_call_arguments.delta", output_index: 0, delta: item.arguments });
  } else {
    send({ type: "response.content_part.added", output_index: 0, content_index: 0,
      part: { type: "output_text", text: "", annotations: [] } });
    send({ type: "response.output_text.delta", output_index: 0, content_index: 0, delta: item.content[0].text });
  }
  send({ type: "response.output_item.done", output_index: 0, item });
  send({ type: status === "completed" ? "response.completed" : "response.incomplete",
    response: { ...metadata, status, output: [item],
      ...(status === "incomplete" ? { incomplete_details: { reason: "max_output_tokens" } } : {}),
      ...(reportUsage ? { usage: { input_tokens: 13, output_tokens: 5, total_tokens: 18, input_tokens_details: { cached_tokens: 10 } } } : {}) } });
  response.end();
}
const textItem = { type: "message", id: "msg_1", role: "assistant", status: "completed",
  content: [{ type: "output_text", text: '{"completed":true,"artifact":"checker.py"}', annotations: [] }] };
const writeItem = { type: "function_call", id: "fc_1", call_id: "call_1", name: "write",
  arguments: JSON.stringify({ path: "checker.py", content: '@clause("C1")\ndef check_clause(doc, batch): return None\n' }) };

function remainingSeconds(body) {
  const clocks = body.input.filter(item => item.role === "developer" && typeof item.content === "string" && item.content.includes("剩余"));
  assert.equal(clocks.length, 1);
  return Number(clocks[0].content.match(/剩余约 (\d+) 秒/)[1]);
}

async function runFixture(t, handler, { workAgents = false, homeAgents = true, effort = "low", images = [], checkpoints = true, limit = 8 * 1024 * 1024, review = false } = {}) {
  const work = await mkdtemp(join(tmpdir(), "ppap-pi-test-"));
  t.after(() => rm(work, { recursive: true, force: true }));
  let calls = 0;
  const bodies = [];
  const server = createServer(async (request, response) => {
    let raw = "";
    for await (const chunk of request) raw += chunk;
    bodies.push(JSON.parse(raw));
    calls += 1;
    handler(response, calls, child);
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => new Promise((resolve) => server.close(resolve)));
  // The adapter installs the shipped AGENTS.md and skills into Pi's agent directory.
  await mkdir(join(work, "home", "skills", "ppap-test-skill"), { recursive: true });
  if (homeAgents) await writeFile(join(work, "home", "AGENTS.md"), "PPAP-FIXED-RULES: unknown never becomes PASS.\n");
  await writeFile(join(work, "home", "skills", "ppap-test-skill", "SKILL.md"),
    "---\nname: ppap-test-skill\ndescription: PPAP-SKILL-MARKER reading guide.\n---\n\n# Guide\n");
  if (workAgents) await writeFile(join(work, "AGENTS.md"), "Injected by a file in the work directory.\n");
  await writeFile(join(work, "prompt.txt"), "Write checker.py, then return its completion receipt.");
  if (review) {
    await writeFile(join(work, "review-plan.json"), JSON.stringify({ clauses: { a: {}, b: {} } }));
    await writeFile(join(work, "program-results.json"), '"INITIAL_FINDINGS"');
  }
  for (const [i, image] of images.entries()) await writeFile(join(work, `page-${i}.png`), image);
  await writeFile(join(work, "request.json"), JSON.stringify({
    home: join(work, "home"), prompt: join(work, "prompt.txt"), token: "test-grant-secret",
    base_url: `http://127.0.0.1:${server.address().port}/v1`, model: "test-model",
    reasoning_effort: effort, max_request_bytes: limit, checkpoints, deadline_ms: Date.now() + 300000,
  }));
  // Exercise the shipped launcher under the same per-process limit as the Linux guest.
  const addressSpaceLimit = process.platform === "linux";
  const command = addressSpaceLimit ? "prlimit" : runner;
  const args = [...(addressSpaceLimit ? ["--as=1610612736", "--core=0", "--nofile=128", "--", runner] : []), join(work, "request.json")];
  const child = spawn(command, args, {
    cwd: work, env: { PATH: process.env.PATH, HOME: join(work, "home"), MALLOC_ARENA_MAX: "2", PI_OFFLINE: "1", PI_TELEMETRY: "0" },
  });
  let stdout = "", stderr = "";
  child.stdout.on("data", (chunk) => { stdout += chunk; });
  child.stderr.on("data", (chunk) => { stderr += chunk; });
  const timer = setTimeout(() => child.kill("SIGKILL"), 30000);
  const code = await new Promise((resolve) => child.on("close", resolve));
  clearTimeout(timer);
  assert.equal(stderr, "");
  assert.ok(!stdout.includes("test-grant-secret"));
  const events = stdout.trim().split("\n").map((line) => JSON.parse(line));
  return { work, calls, bodies, code, events, result: events.at(-1) };
}

test("Pi SDK writes the actual file, settles, and counts cached input once", async (t) => {
  const run = await runFixture(t, (response, calls) => respond(response, calls === 1 ? writeItem : textItem, calls), { effort: "xhigh" });
  assert.equal(run.code, 0);
  assert.equal(run.calls, 2);
  assert.equal(run.result.is_error, false);
  assert.equal(run.result.num_turns, 2);
  assert.equal(run.result.usage_known, true);
  assert.deepEqual(run.result.usage, { input_tokens: 26, output_tokens: 10 });
  assert.equal(run.result.tool_calls, 1);
  assert.equal(run.result.completed_tool_calls, 1);
  assert.match(await readFile(join(run.work, "checker.py"), "utf8"), /def check_clause/);
  assert.equal(run.bodies[0].model, "test-model");
  assert.deepEqual(run.bodies.map((body) => body.reasoning.effort), ["xhigh", "xhigh"]);
  assert.ok(run.bodies.map(remainingSeconds).every(seconds => seconds > 0 && seconds <= 300));
  assert.ok(run.events.filter((event) => event.type === "message_end").every((event) => !("cost" in event.message.usage)));
});

test("Pi can read the initial findings only after declaring the independent scope of every clause", async (t) => {
  const searches = [{ clause_id: "a", scope: "pages 1–3" }, { clause_id: "b", scope: "drawing missing" }];
  const run = await runFixture(t, (response, n) => {
    if (n === 5) return respond(response, textItem, n);
    const opening = n === 1 || n === 3;
    const args = opening ? { searches: n === 1 ? [searches[0], searches[0]] : searches } : { path: "program-results.json" };
    respond(response, { type: "function_call", id: `fc_${n}`, call_id: `call_${n}`,
      name: opening ? "open_comparison" : "read", arguments: JSON.stringify(args) }, n);
  }, { review: true });
  assert.equal(run.code, 0);
  assert.doesNotMatch(JSON.stringify(run.bodies.slice(0, 4)), /INITIAL_FINDINGS/);
  assert.match(JSON.stringify(run.bodies[4]), /INITIAL_FINDINGS/);
  assert.deepEqual(JSON.parse(await readFile(join(run.work, "review-scope.json"), "utf8")), { a: "pages 1–3", b: "drawing missing" });
});

test("A terminal receipt alone cannot certify a review that never opened the comparison", async (t) => {
  const run = await runFixture(t, (response, n) => respond(response, textItem, n), { review: true });
  assert.equal(run.result.is_error, true);
});

test("Stopping Pi after comparison opens preserves the plan without a completion receipt", async (t) => {
  const searches = [{ clause_id: "a", scope: "page 2" }, { clause_id: "b", scope: "unlocated" }];
  const run = await runFixture(t, (response, n, child) => {
    if (n === 1) return respond(response, { type: "function_call", id: "fc_1", call_id: "call_1",
      name: "open_comparison", arguments: JSON.stringify({ searches }) }, n);
    child.kill("SIGTERM");
  }, { review: true });
  assert.equal(run.result.stop_reason, "aborted");
  assert.deepEqual(JSON.parse(await readFile(join(run.work, "review-scope.json"), "utf8")), { a: "page 2", b: "unlocated" });
});

test("A long visual review keeps the latest original image and explicitly flags omitted views", async (t) => {
  const png = Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIW2P4//8/AwAI/AL+KDvL3AAAAABJRU5ErkJggg==", "base64");
  const images = [1, 1, 2, 4, 8].map((n, i) => Buffer.concat([png, Buffer.alloc(n * 75000, i)]));
  const limit = 550000;
  const run = await runFixture(t, (response, calls) => {
    const read = { type: "function_call", id: `fc_${calls}`, call_id: `call_${calls}`, name: "read",
      arguments: JSON.stringify({ path: `page-${calls - 1}.png` }) };
    respond(response, calls <= images.length ? read : textItem, calls);
  }, { images, limit });
  assert.equal(run.code, 0);
  assert.equal(run.bodies.length, images.length + 1);
  assert.ok(run.bodies.every(body => Buffer.byteLength(JSON.stringify(body)) <= limit));
  const parts = i => run.bodies[i].input.flatMap(item => Array.isArray(item.output) ? item.output : []);
  const pictures = i => parts(i).filter(c => c.type === "input_image").map(c => c.image_url);
  const urls = images.map(image => `data:image/png;base64,${image.toString("base64")}`);
  assert.deepEqual(pictures(1), urls.slice(0, 1));
  assert.deepEqual(pictures(2), urls.slice(0, 2));
  assert.deepEqual(pictures(3), urls.slice(1, 3));
  assert.ok(parts(3).some(c => c.text?.includes("未核实")));
  assert.deepEqual(pictures(4), urls.slice(3, 4));
  assert.deepEqual(pictures(5), []);
  assert.ok(parts(5).some(c => c.text?.includes("未核实")));
});

test("A completed stage without provider token usage is still a success", async (t) => {
  const run = await runFixture(t, (response, calls) => respond(response, calls === 1 ? writeItem : textItem, calls, "completed", false));
  assert.equal(run.code, 0);
  assert.equal(run.bodies[0].reasoning.effort, "low");
  assert.equal(run.result.is_error, false);
  assert.equal(run.result.usage_known, false);
  assert.match(await readFile(join(run.work, "checker.py"), "utf8"), /def check_clause/);
});

test("A transient provider failure is retried a bounded number of times, then fails", async (t) => {
  const run = await runFixture(t, (response) => {
    response.writeHead(503, { "Content-Type": "application/json" });
    response.end(JSON.stringify({ error: { message: "unavailable: private provider detail" } }));
  });
  assert.equal(run.calls, 3);
  assert.equal(run.code, 1);
  assert.equal(run.result.is_error, true);
  assert.equal(run.result.stop_reason, "error");
  assert.ok(!JSON.stringify(run.events).includes("private provider detail"));
});

test("A retry preserves the request until a tool result advances the review clock", async (t) => {
  const run = await runFixture(t, (response, calls) => {
    if (calls === 1) {
      response.writeHead(503, { "Content-Type": "application/json" });
      response.end(JSON.stringify({ error: { message: "unavailable" } }));
      return;
    }
    respond(response, calls === 2 ? writeItem : textItem, calls);
  });
  assert.equal(run.code, 0);
  assert.equal(run.result.is_error, false);
  assert.equal(run.result.usage_known, false);
  assert.deepEqual(run.result.usage, { input_tokens: 26, output_tokens: 10 });
  assert.deepEqual(run.bodies[1], run.bodies[0]);
  assert.ok(remainingSeconds(run.bodies[2]) < remainingSeconds(run.bodies[1]));
  assert.match(await readFile(join(run.work, "checker.py"), "utf8"), /def check_clause/);
});

test("A lost receipt after a tool call is retried under the same request and respects a gateway refusal", async (t) => {
  const run = await runFixture(t, (response, calls) => {
    if (calls === 1) return respond(response, writeItem, calls);
    if (calls === 2) response.writeHead(502, { "X-PPAP-Receipt": "unknown" });
    else response.writeHead(409);
    response.end();
  });
  assert.equal(run.calls, 3);
  assert.equal(run.code, 1);
  assert.equal(run.result.usage_known, false);
  assert.deepEqual(run.result.usage, { input_tokens: 13, output_tokens: 5 });
  assert.deepEqual(run.bodies[2], run.bodies[1]);
});

test("Without a gateway journal a lost response cannot trigger a second send", async (t) => {
  const run = await runFixture(t, response => {
    response.writeHead(502, { "X-PPAP-Receipt": "unknown" });
    response.end();
  }, { checkpoints: false });
  assert.equal(run.calls, 1);
  assert.equal(run.code, 1);
});

test("Pi cannot report success for truncated output", async (t) => {
  const truncated = { ...textItem, content: [{ ...textItem.content[0], text: "partial review text" }] };
  const run = await runFixture(t, (response, calls) => respond(response, truncated, calls, "incomplete"));
  assert.equal(run.calls, 1);
  assert.equal(run.code, 1);
  assert.equal(run.result.is_error, true);
  assert.equal(run.result.stop_reason, "length");
  assert.ok(!JSON.stringify(run.events).includes("partial review text"));
});

test("Pi loads the shipped AGENTS.md and skills natively and names them", async (t) => {
  const run = await runFixture(t, (response, calls) => respond(response, calls === 1 ? writeItem : textItem, calls));
  assert.equal(run.code, 0);
  assert.deepEqual(run.events.find((event) => event.type === "resources"), { type: "resources", context_files: ["AGENTS.md"], skills: ["ppap-test-skill"] });
  const sent = JSON.stringify(run.bodies[0]);
  assert.ok(sent.includes("PPAP-FIXED-RULES"));
  assert.ok(sent.includes("PPAP-SKILL-MARKER"));
});

test("A context file in the work directory is never loaded: the stage fails before any model call", async (t) => {
  const run = await runFixture(t, (response, calls) => respond(response, textItem, calls), { workAgents: true });
  assert.equal(run.calls, 0);
  assert.equal(run.code, 1);
  assert.equal(run.result.is_error, true);
  assert.equal(run.result.stop_reason, "sdk_exception");
  assert.ok(!JSON.stringify(run.events).includes("Unexpected Pi context files"));
});

test("Without the shipped AGENTS.md the stage fails before any model call", async (t) => {
  const run = await runFixture(t, (response, calls) => respond(response, textItem, calls), { homeAgents: false });
  assert.equal(run.calls, 0);
  assert.equal(run.code, 1);
});

test("SIGTERM during an in-flight second turn flushes accumulated usage from completed turns", async (t) => {
  const { calls, code, result } = await runFixture(t, (response, n, child) => {
    if (n === 1) return respond(response, writeItem, n);
    response.writeHead(200, { "Content-Type": "text/event-stream" });
    response.write(`data: ${JSON.stringify({ type: "response.created", response: { id: "resp_2", model: "test-model", output: [], status: "in_progress" } })}\n\n`);
    child.kill("SIGTERM");
  }, { checkpoints: false });
  assert.equal(calls, 2);
  assert.equal(code, 1);
  assert.equal(result.type, "result");
  assert.equal(result.stop_reason, "aborted");
  assert.equal(result.usage_known, false);
  assert.deepEqual(result.usage, { input_tokens: 13, output_tokens: 5 });
});

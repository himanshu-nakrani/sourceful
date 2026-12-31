import test, { type TestContext } from "node:test";
import assert from "node:assert/strict";

import {
  ingestDocument,
  listDocuments,
  sendChat,
  sendChatStream,
  type SendChatStreamCallbacks,
} from "./api";

const SECRET = "sk-test-provider-secret-009";
const AUTH = { clientSessionId: "client-session", providerApiKey: SECRET };
const encoder = new TextEncoder();

interface FetchCall {
  url: string;
  init?: RequestInit;
}

function stubFetch(
  t: TestContext,
  implementation: (url: string, init?: RequestInit) => Response | Promise<Response>
): FetchCall[] {
  const calls: FetchCall[] = [];
  t.mock.method(
    globalThis,
    "fetch",
    async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
      const requestUrl =
        typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
      calls.push({ url: requestUrl, init });
      return implementation(requestUrl, init);
    }
  );
  return calls;
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function streamResponse(chunks: Array<string | Uint8Array>): Response {
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(typeof chunk === "string" ? encoder.encode(chunk) : chunk);
      }
      controller.close();
    },
  });
  return new Response(stream, { status: 200 });
}

function streamRequest(
  t: TestContext,
  response: Response,
  callbacks: SendChatStreamCallbacks = {},
  signal?: AbortSignal
): { promise: Promise<void>; calls: FetchCall[] } {
  const calls = stubFetch(t, () => response);
  const promise = sendChatStream(
    AUTH,
    "openai",
    " chat-model ",
    "document-1",
    " question ",
    null,
    callbacks,
    signal
  );
  return { promise, calls };
}

function assertSecretConfinedToHeader(url: string, init?: RequestInit): void {
  assert.ok(!url.includes(SECRET), "provider key leaked into the request URL");
  const secretHeaders: Array<[string, string]> = [];
  new Headers(init?.headers).forEach((value, key) => {
    if (value.includes(SECRET)) secretHeaders.push([key, value]);
  });
  assert.deepEqual(secretHeaders, [["x-provider-api-key", SECRET]]);
}

test("[contract][p0] sendChat confines the provider key to its header", async (t) => {
  const calls = stubFetch(t, () =>
    jsonResponse({
      conversation_id: "conversation-1",
      message_id: "message-1",
      sources: [],
      content: "answer",
    })
  );

  await sendChat(AUTH, "openai", "model", "document-1", "question", null);

  assert.equal(calls.length, 1);
  const [{ url, init }] = calls;
  assertSecretConfinedToHeader(url, init);
  assert.equal(typeof init?.body, "string");
  assert.ok(!(init?.body as string).includes(SECRET));
  assert.equal(JSON.parse(init?.body as string).providerApiKey, undefined);
});

test("[contract][p0] sendChatStream confines the provider key to its header", async (t) => {
  let doneCalls = 0;
  const { promise, calls } = streamRequest(
    t,
    streamResponse(['event: done\ndata: {"content":"answer"}\n\n']),
    { onDone: () => { doneCalls += 1; } }
  );

  await promise;

  assert.equal(doneCalls, 1);
  assert.equal(calls.length, 1);
  const [{ url, init }] = calls;
  assertSecretConfinedToHeader(url, init);
  assert.equal(typeof init?.body, "string");
  assert.ok(!(init?.body as string).includes(SECRET));
  assert.equal(JSON.parse(init?.body as string).providerApiKey, undefined);
});

test("[contract][p0] ingestDocument keeps the provider key out of its URL and multipart body", async (t) => {
  const calls = stubFetch(t, () => jsonResponse({ job_id: "job-1" }));
  const file = new File(["document contents"], "notes.txt", { type: "text/plain" });

  await ingestDocument(AUTH, "openai", file, "embedding-model", "workspace-1");

  assert.equal(calls.length, 1);
  const [{ url, init }] = calls;
  assertSecretConfinedToHeader(url, init);
  assert.ok(init?.body instanceof FormData);
  for (const [key, value] of (init.body as FormData).entries()) {
    assert.ok(!key.includes(SECRET));
    const content = typeof value === "string" ? value : await value.text();
    assert.ok(!content.includes(SECRET), `provider key leaked into multipart field ${key}`);
  }
});

test("[contract][p0] non-provider requests omit an available provider key", async (t) => {
  const calls = stubFetch(t, () => jsonResponse({ documents: [] }));

  await listDocuments(AUTH);

  assert.equal(calls.length, 1);
  const [{ url, init }] = calls;
  const headers = new Headers(init?.headers);
  assert.equal(headers.has("x-provider-api-key"), false);
  assert.ok(!url.includes(SECRET));
  headers.forEach((value) => assert.ok(!value.includes(SECRET)));
});

test("[unit][p1] byte-split UTF-8 tokens are decoded without loss or duplication", async (t) => {
  const wire =
    'event: token\ndata: {"delta":"A😀é"}\n\n' +
    'event: done\ndata: {"content":"A😀é"}\n\n';
  const chunks = Array.from(encoder.encode(wire), (byte) => Uint8Array.of(byte));
  const tokens: string[] = [];
  const done: Array<{ content: string }> = [];
  const { promise } = streamRequest(t, streamResponse(chunks), {
    onToken: (delta) => tokens.push(delta),
    onDone: (payload) => done.push(payload),
  });

  await promise;

  assert.deepEqual(tokens, ["A😀é"]);
  assert.deepEqual(done, [{ content: "A😀é" }]);
});

test("[unit][p1] LF and CRLF frame delimiters both dispatch exactly once", async (t) => {
  const wire =
    'event: token\ndata: {"delta":"lf"}\n\n' +
    'event: token\r\ndata: {"delta":"crlf"}\r\n\r\n' +
    'event: done\ndata: {"content":"lfcrlf"}\n\n';
  const tokens: string[] = [];
  let doneCalls = 0;
  const { promise } = streamRequest(t, streamResponse([wire]), {
    onToken: (delta) => tokens.push(delta),
    onDone: () => { doneCalls += 1; },
  });

  await promise;

  assert.deepEqual(tokens, ["lf", "crlf"]);
  assert.equal(doneCalls, 1);
});

test("[unit][p1] comments and unknown events are ignored without duplicate callbacks", async (t) => {
  const wire =
    ": heartbeat\n\n" +
    'event: future_event\ndata: {"delta":"ignored"}\n\n' +
    ': comment inside a frame\nevent: token\ndata: {"delta":"kept"}\n\n' +
    'event: done\ndata: {"content":"kept"}\n\n';
  const tokens: string[] = [];
  let doneCalls = 0;
  let errorCalls = 0;
  const { promise } = streamRequest(t, streamResponse([wire]), {
    onToken: (delta) => tokens.push(delta),
    onDone: () => { doneCalls += 1; },
    onError: () => { errorCalls += 1; },
  });

  await promise;

  assert.deepEqual(tokens, ["kept"]);
  assert.equal(doneCalls, 1);
  assert.equal(errorCalls, 0);
});

test("[unit][p1] multi-line data fields are joined before payload parsing", async (t) => {
  const wire =
    "event: done\n" +
    "data: {\n" +
    'data: "content": "multi-line"\n' +
    "data: }\n\n";
  const done: Array<{ content: string }> = [];
  const { promise } = streamRequest(t, streamResponse([wire]), {
    onDone: (payload) => done.push(payload),
  });

  await promise;

  assert.deepEqual(done, [{ content: "multi-line" }]);
});

test("[contract][p1] fragmented event sequences invoke each callback exactly once", async (t) => {
  const wire =
    'event: sources\ndata: {"conversation_id":"c","sources":[]}\n\n' +
    'event: token\ndata: {"delta":"hel"}\n\n' +
    'event: token\ndata: {"delta":"lo"}\n\n' +
    'event: grounding\ndata: {"enabled":true,"verified":true,"score":1}\n\n' +
    'event: message_saved\ndata: {"conversation_id":"c","message_id":"m"}\n\n' +
    'event: done\ndata: {"content":"hello"}\n\n';
  const chunks = Array.from(
    { length: Math.ceil(wire.length / 5) },
    (_, index) => wire.slice(index * 5, index * 5 + 5)
  );
  const events: string[] = [];
  const { promise } = streamRequest(t, streamResponse(chunks), {
    onSources: () => events.push("sources"),
    onToken: () => events.push("token"),
    onGrounding: () => events.push("grounding"),
    onMessageSaved: () => events.push("message_saved"),
    onDone: () => events.push("done"),
    onError: () => events.push("error"),
  });

  await promise;

  assert.deepEqual(events, [
    "sources",
    "token",
    "token",
    "grounding",
    "message_saved",
    "done",
  ]);
});



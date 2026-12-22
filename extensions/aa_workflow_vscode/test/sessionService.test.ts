import assert from "node:assert/strict";

import {
  clipboardWrites,
  dbusErrors,
  dbusResponses,
  resetMocks,
  setClipboardError,
} from "./sessionServiceMocks.ts";

export interface SessionServiceInstance {
  loadState(): Promise<unknown>;
  searchSessions(query: string, limit?: number): Promise<unknown[]>;
  copySessionId(sessionId: string): Promise<boolean>;
  viewMeetingNotes(sessionId: string): Promise<unknown[]>;
}

export interface SessionServiceDeps {
  state: Record<string, unknown>;
  messages: {
    publish(topic: string, payload: unknown): void;
  };
  notifications: {
    info(message: string): Promise<string | undefined>;
    error(message: string): Promise<string | undefined>;
  };
}

export type SessionServiceConstructor = new (
  deps: SessionServiceDeps,
) => SessionServiceInstance;

async function check(
  name: string,
  fn: () => Promise<void> | void,
): Promise<void> {
  resetMocks();
  try {
    await fn();
    process.stdout.write(`ok - ${name}\n`);
  } catch (error) {
    process.stderr.write(`not ok - ${name}\n${String(error)}\n`);
    process.exitCode = 1;
  }
}

export async function runSessionServiceTests(
  SessionService: SessionServiceConstructor,
): Promise<void> {
  await check(
    "viewMeetingNotes awaits notifications.info and catches rejections (S4822)",
    async () => {
      const infoCalls: string[] = [];
      const errorCalls: string[] = [];
      let rejectInfo = false;

      const service = new SessionService({
        state: {},
        messages: { publish: () => {} },
        notifications: {
          info: (msg: string) => {
            infoCalls.push(msg);
            if (rejectInfo) {
              return Promise.reject(new Error("toast failed"));
            }
            return Promise.resolve(undefined);
          },
          error: (msg: string) => {
            errorCalls.push(msg);
            return Promise.resolve(undefined);
          },
        },
      });

      const okResult = await service.viewMeetingNotes("sess-1");
      assert.deepEqual(okResult, []);
      assert.equal(infoCalls.length, 1);
      assert.equal(errorCalls.length, 0);

      rejectInfo = true;
      const errResult = await service.viewMeetingNotes("sess-2");
      assert.deepEqual(errResult, []);
      assert.equal(errorCalls.length, 1);
      assert.match(errorCalls[0], /toast failed/);
    },
  );

  await check(
    "loadState narrows direct, wrapped, and invalid payloads",
    async () => {
      const service = new SessionService({
        state: {},
        messages: { publish: () => {} },
        notifications: {
          info: () => Promise.resolve(undefined),
          error: () => Promise.resolve(undefined),
        },
      });

      dbusResponses.set("session_getState", {
        success: true,
        data: { workspaces: {}, workspace_count: 2 },
      });
      assert.deepEqual(await service.loadState(), {
        workspaces: {},
        workspace_count: 2,
      });

      dbusResponses.set("session_getState", {
        success: true,
        data: { state: { workspaces: {}, workspace_count: 1 } },
      });
      assert.deepEqual(await service.loadState(), {
        workspaces: {},
        workspace_count: 1,
      });

      dbusResponses.set("session_getState", {
        success: true,
        data: { unexpected: true },
      });
      assert.equal(await service.loadState(), null);

      dbusErrors.set("session_getState", new Error("dbus offline"));
      assert.equal(await service.loadState(), null);
    },
  );

  await check(
    "searchSessions handles JSON string, object payloads, and errors",
    async () => {
      const published: { topic: string; payload: unknown }[] = [];
      const service = new SessionService({
        state: {},
        messages: {
          publish: (topic: string, payload: unknown) => {
            published.push({ topic, payload });
          },
        },
        notifications: {
          info: () => Promise.resolve(undefined),
          error: () => Promise.resolve(undefined),
        },
      });

      dbusResponses.set("session_searchChats", {
        success: true,
        data: JSON.stringify({
          results: [{ session_id: "s1", name: "Alpha" }],
          total_found: 1,
        }),
      });
      const results = await service.searchSessions("alpha");
      assert.equal(results.length, 1);
      assert.equal(published[0].topic, "searchResults");

      dbusErrors.set("session_searchChats", new Error("search down"));
      const fallback = await service.searchSessions("alpha");
      assert.deepEqual(fallback, []);
    },
  );

  await check("copySessionId writes clipboard and handles errors", async () => {
    const errors: string[] = [];
    const service = new SessionService({
      state: {},
      messages: { publish: () => {} },
      notifications: {
        info: () => Promise.resolve(undefined),
        error: (msg: string) => {
          errors.push(msg);
          return Promise.resolve(undefined);
        },
      },
    });

    assert.equal(await service.copySessionId("abc-123"), true);
    assert.deepEqual(clipboardWrites, ["abc-123"]);

    setClipboardError(new Error("clipboard denied"));
    assert.equal(await service.copySessionId("abc-123"), false);
    assert.match(errors[0], /clipboard denied/);
  });
}

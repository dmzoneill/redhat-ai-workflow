import assert from "node:assert/strict";

import {
  dbusCalls,
  dbusResponses,
  infoMessages,
  openedUrls,
  resetMocks,
  warningMessages,
} from "./performanceTabMocks.ts";

export interface PerformanceTabInstance {
  handleMessage(message: unknown): Promise<boolean>;
  getContent(): string;
}

export type PerformanceTabConstructor = new () => PerformanceTabInstance;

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

function makeScoringConfig(): Record<string, unknown> {
  return {
    min_signals: 2,
    daily_cap: 10,
    target_per_competency: 100,
    competencies: {
      tech: {
        base_points: 3,
        phrases: ["code review"],
        keywords: ["refactor"],
        event_types: ["pr_merged"],
        name: "Technical",
        category: "Engineering",
      },
    },
  };
}

export async function runPerformanceTabTests(
  PerformanceTab: PerformanceTabConstructor,
): Promise<void> {
  await check("ignores non-object and unknown messages safely", async () => {
    const tab = new PerformanceTab();
    assert.equal(await tab.handleMessage(null), false);
    assert.equal(await tab.handleMessage(undefined), false);
    assert.equal(await tab.handleMessage("performanceAction"), false);
    assert.equal(await tab.handleMessage(42), false);
    assert.equal(await tab.handleMessage(["performanceAction"]), false);
    assert.equal(await tab.handleMessage({ command: "unrelated" }), false);
  });

  await check(
    "handles performanceDataUpdate and switchTab via command or type",
    async () => {
      const tab = new PerformanceTab();
      const updated = await tab.handleMessage({
        command: "performanceDataUpdate",
        data: {
          overall_percentage: 82,
          active_tab: "progress",
          scoring_config: makeScoringConfig(),
        },
      });
      assert.equal(updated, true);

      const switched = await tab.handleMessage({
        type: "performanceAction",
        action: "switchTab",
        key: "settings",
      });
      assert.equal(switched, true);
      assert.match(tab.getContent(), /Global Scoring Parameters/);

      await tab.handleMessage({
        command: "performanceAction",
        action: "switchTab",
      });
      assert.match(tab.getContent(), /82%/);
    },
  );

  await check(
    "opens Jira URLs for ANSTRAT and standard issue keys",
    async () => {
      const tab = new PerformanceTab();
      assert.equal(
        await tab.handleMessage({
          command: "performanceAction",
          action: "openIssue",
          key: "ANSTRAT-123",
        }),
        true,
      );
      assert.equal(
        await tab.handleMessage({
          command: "performanceAction",
          action: "openIssue",
          key: "AAP-456",
        }),
        true,
      );
      assert.equal(
        await tab.handleMessage({
          command: "performanceAction",
          action: "openIssue",
          key: "",
        }),
        true,
      );
      assert.deepEqual(openedUrls, [
        "https://issues.redhat.com/browse/ANSTRAT-123",
        "https://issues.redhat.com/browse/AAP-456",
      ]);
    },
  );

  await check(
    "handles string and numeric scoring config message values",
    async () => {
      const tab = new PerformanceTab();
      await tab.handleMessage({
        command: "performanceDataUpdate",
        data: {
          active_tab: "settings",
          scoring_config: makeScoringConfig(),
        },
      });

      await tab.handleMessage({
        command: "performanceAction",
        action: "toggleEventType",
        comp: "tech",
        value: "commit",
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "addPhrase",
        comp: "tech",
        value: "design doc",
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "removePhrase",
        comp: "tech",
        value: "code review",
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "addKeyword",
        comp: "tech",
        value: "lint",
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "removeKeyword",
        comp: "tech",
        value: "refactor",
      });

      await tab.handleMessage({
        command: "performanceAction",
        action: "updateScoringGlobal",
        field: "min_signals",
        value: 4,
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "updateScoringGlobal",
        field: "daily_cap",
        value: 20,
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "updateScoringGlobal",
        field: "target_per_competency",
        value: 150,
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "updateScoringGlobal",
        field: "constructor",
        value: 99,
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "updateScoringGlobal",
        field: "daily_cap",
        value: "not-a-number",
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "updateCompBasePoints",
        comp: "tech",
        value: 7,
      });

      dbusResponses.set("stats_setScoringConfig", {
        success: true,
        data: { re_evaluated: 5 },
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "saveScoringConfig",
      });

      const saveCall = dbusCalls.find(
        (c) => c.method === "stats_setScoringConfig",
      );
      assert.ok(saveCall, "expected stats_setScoringConfig to be called");
      assert.deepEqual(saveCall.args[0], {
        min_signals: 4,
        daily_cap: 20,
        target_per_competency: 150,
        competencies: {
          tech: {
            base_points: 7,
            phrases: ["design doc"],
            keywords: ["lint"],
            event_types: ["pr_merged", "commit"],
          },
        },
      });
      assert.ok(
        infoMessages.some((m) => m.includes("5 days re-evaluated")),
        "expected re-evaluated count message",
      );
    },
  );

  await check(
    "handles logActivity, viewSummary, collectDaily, and exportReport",
    async () => {
      const tab = new PerformanceTab();

      await tab.handleMessage({
        command: "performanceAction",
        action: "logActivity",
        category: "leadership",
        description: "",
      });
      assert.equal(warningMessages.length, 1);
      assert.equal(
        dbusCalls.filter((c) => c.method === "stats_logActivity").length,
        0,
      );

      await tab.handleMessage({
        command: "performanceAction",
        action: "logActivity",
        category: "leadership",
        description: "Mentored teammate",
      });
      const logCall = dbusCalls.find((c) => c.method === "stats_logActivity");
      assert.deepEqual(logCall?.args, ["leadership", "Mentored teammate"]);

      dbusResponses.set("stats_getQuestionSummary", {
        success: true,
        data: { summary: "Strong technical impact" },
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "viewSummary",
        questionId: "q1",
      });
      assert.ok(infoMessages.includes("Strong technical impact"));

      dbusResponses.set("stats_collectDaily", {
        success: true,
        data: { event_count: 3, daily_total: 12 },
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "collectDaily",
      });
      assert.ok(infoMessages.some((m) => m.includes("3 events, 12 points")));

      dbusResponses.set("stats_exportReport", {
        success: true,
        data: { path: "/tmp/perf.pdf" },
      });
      await tab.handleMessage({
        command: "performanceAction",
        action: "exportReport",
      });
      assert.ok(openedUrls.includes("file:///tmp/perf.pdf"));
    },
  );
}

import assert from "node:assert/strict";
import { test } from "node:test";

import {
  MAX_STEPS,
  messageStepIndex,
  updateStepAt,
  type MutableStep,
} from "../src/skillStepUpdate.ts";

interface SampleStep extends MutableStep {
  index: number;
  name: string;
}

function sampleSteps(): SampleStep[] {
  return [
    { index: 0, name: "first", status: "pending" },
    { index: 1, name: "second", status: "pending" },
  ];
}

test("messageStepIndex accepts ordinary indexes and rejects polluting keys", () => {
  assert.equal(messageStepIndex(0), 0);
  assert.equal(messageStepIndex(1), 1);
  assert.equal(messageStepIndex(MAX_STEPS - 1), MAX_STEPS - 1);

  assert.equal(messageStepIndex("__proto__"), undefined);
  assert.equal(messageStepIndex("constructor"), undefined);
  assert.equal(messageStepIndex("prototype"), undefined);
  assert.equal(messageStepIndex("1"), undefined);
  assert.equal(messageStepIndex(1.5), undefined);
  assert.equal(messageStepIndex(-1), undefined);
  assert.equal(messageStepIndex(MAX_STEPS), undefined);
});

test("updateStepAt keeps normal step updates on the original object", () => {
  const steps = sampleSteps();
  const updated = updateStepAt(steps, 1, (current) => {
    current.status = "completed";
    current.durationMs = 42;
    return current;
  });

  assert.equal(updated, steps[1]);
  assert.equal(steps[1].status, "completed");
  assert.equal(steps[1].durationMs, 42);
  assert.equal(steps[0].status, "pending");
});

test("polluting message keys do not resolve a step or change prototypes", () => {
  const steps = sampleSteps();
  const prototypeBefore = Object.prototype;
  const arrayPrototypeBefore = Array.prototype;

  for (const key of ["__proto__", "constructor", "prototype"]) {
    assert.equal(messageStepIndex(key), undefined);
    const index = messageStepIndex(key);
    if (index !== undefined) {
      updateStepAt(steps, index, (current) => {
        current.status = "failed";
        current.error = "should-not-apply";
        return current;
      });
    }
  }

  assert.equal(steps[0].status, "pending");
  assert.equal(steps[1].status, "pending");
  assert.equal(Object.prototype, prototypeBefore);
  assert.equal(Array.prototype, arrayPrototypeBefore);
  assert.equal(Object.getOwnPropertyDescriptor(Object.prototype, "status"), undefined);
  assert.equal(Object.getOwnPropertyDescriptor(Array.prototype, "status"), undefined);
  assert.equal(Object.getOwnPropertyDescriptor(Object.prototype, "error"), undefined);
});

test("updateStepAt replaces a step without using the message key as a property", () => {
  const steps = sampleSteps();
  const index = messageStepIndex(0);
  assert.equal(index, 0);
  const replacement: SampleStep = {
    index: 0,
    name: "started",
    status: "running",
  };
  const stored = updateStepAt(steps, index ?? -1, () => replacement);
  assert.equal(stored, replacement);
  assert.equal(steps[0].name, "started");
  assert.equal(steps[0].status, "running");
});

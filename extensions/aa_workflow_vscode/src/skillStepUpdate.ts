/**
 * Safe updates of skill steps whose indices arrive in WebSocket messages.
 *
 * Message keys are rejected when they are `__proto__`, `constructor`, or
 * `prototype`. A numeric index is then matched against a loop counter, and
 * only that counter is used as a property name. The message key itself is
 * never used to read or write a property.
 */

export const MAX_STEPS = 1000;

export type StepStatus =
  | "pending"
  | "running"
  | "completed"
  | "failed"
  | "skipped";

export interface MutableStep {
  status: StepStatus;
  durationMs?: number;
  error?: string;
}

/**
 * Accept a small non-negative integer step index from a message.
 * Prototype-polluting keys are rejected before any property access.
 */
export function messageStepIndex(key: unknown): number | undefined {
  if (key === "__proto__") {
    return undefined;
  }
  if (key === "constructor") {
    return undefined;
  }
  if (key === "prototype") {
    return undefined;
  }
  if (
    typeof key !== "number" ||
    !Number.isInteger(key) ||
    key < 0 ||
    key >= MAX_STEPS
  ) {
    return undefined;
  }
  return key;
}

/**
 * Read or replace the step at a validated index.
 *
 * `index` is only compared to the loop counter `i`. Property access uses `i`,
 * which is not taken from the message.
 */
export function updateStepAt<T>(
  steps: T[],
  index: number,
  update?: (current: T) => T,
): T | undefined {
  for (let i = 0; i < steps.length && i < MAX_STEPS; i++) {
    if (i === index) {
      if (update) {
        steps[i] = update(steps[i]);
      }
      return steps[i];
    }
  }
  return undefined;
}

import assert from "node:assert/strict";

import { getNonce } from "../src/utils/nonce.ts";

function check(name: string, fn: () => void): void {
  try {
    fn();
    process.stdout.write(`ok - ${name}\n`);
  } catch (error) {
    process.stderr.write(`not ok - ${name}\n${String(error)}\n`);
    process.exitCode = 1;
  }
}

check("returns a 32-character alphanumeric string", () => {
  const nonce = getNonce();
  assert.equal(nonce.length, 32);
  assert.match(nonce, /^[A-Za-z0-9]{32}$/);
});

check("generates distinct values across repeated calls", () => {
  const samples = new Set<string>();
  for (let i = 0; i < 64; i++) {
    samples.add(getNonce());
  }
  assert.equal(samples.size, 64);
});

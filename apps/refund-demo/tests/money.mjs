import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";

const source = readFileSync(new URL("../static/money.js", import.meta.url), "utf8");
const format = runInNewContext(source + "\nformatBrowserCents", {});
for (const [cents, expected] of [
  [0, "$0.00"], [1, "$0.01"], [730, "$7.30"], [123456, "$1,234.56"],
  [9007199254740990, "$90,071,992,547,409.90"],
  [9007199254740991, "$90,071,992,547,409.91"],
]) assert.equal(format(cents), expected);
for (const invalid of [-1, NaN, Infinity, 1.25, 9007199254740992, "100"]) {
  assert.throws(() => format(invalid), /Expected exact nonnegative cents/);
}
console.log("Exact browser cent formatting: 6 valid and 6 invalid controls passed.");

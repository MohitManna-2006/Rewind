"use strict";

// Keep cents as integers at the JSON/browser boundary. Dividing a large
// Number by 100 can discard a cent even if the integer itself is exact.
function formatBrowserCents(cents) {
  if (!Number.isSafeInteger(cents) || cents < 0) throw new RangeError("Expected exact nonnegative cents");
  const value = BigInt(cents);
  const dollars = value / 100n;
  const fraction = String(value % 100n).padStart(2, "0");
  return "$" + dollars.toLocaleString("en-US") + "." + fraction;
}

/**
 * `node --test frontend/src` runs this. No test framework: Node 24 runs
 * TypeScript directly and ships its own runner, so the desk's one piece of
 * arithmetic is tested without adding a dependency to test it with.
 */
import { test } from "node:test"
import assert from "node:assert/strict"

import { legible, rupees, shortLine, when } from "./format.ts"

test("paise become rupees, exactly, and as a string", () => {
  assert.equal(rupees(124900), "\u20b91,249.00")
  assert.equal(rupees(5), "\u20b90.05")
  assert.equal(rupees(0), "\u20b90.00")
  assert.equal(rupees(100), "\u20b91.00")
  // The case the float version gets wrong: 89900 / 100 must not be 898.99...
  assert.equal(rupees(89900), "\u20b9899.00")
  assert.equal(typeof rupees(100), "string")
})

test("digits group the way a seller in India reads them", () => {
  assert.equal(rupees(10000000), "\u20b91,00,000.00")
  assert.equal(rupees(100000000000), "\u20b91,00,00,00,000.00")
})

test("a negative amount keeps its sign in front of the symbol", () => {
  assert.equal(rupees(-5000), "\u2212\u20b950.00")
})

test("a finding's paise are rewritten and nothing else is", () => {
  assert.equal(
    legible("89900 paise is above the 50000 allowed for a claim the records cannot prove"),
    "\u20b9899.00 is above the \u20b9500.00 allowed for a claim the records cannot prove",
  )
  assert.equal(
    legible("89900 paise is above the automatic ceiling of 200000"),
    "\u20b9899.00 is above the automatic ceiling of \u20b92,000.00",
  )
  // Plain English the rules' author wrote, left alone -- including its number.
  assert.equal(
    legible("the warehouse logged no return for this order"),
    "the warehouse logged no return for this order",
  )
  assert.equal(
    legible("17 days after delivery, past the 7-day window"),
    "17 days after delivery, past the 7-day window",
  )
})

test("a moment with no time in it is shown as a date", () => {
  assert.equal(when("2026-12-20"), "20 Dec 2026")
  assert.match(when("2026-12-20T14:05:00+05:30"), /20 Dec 2026, \d\d:\d\d/)
})

test("an unparseable moment comes back as it arrived", () => {
  assert.equal(when("not a date"), "not a date")
  assert.equal(when(null), "")
  assert.equal(when(""), "")
})

test("a line id drops the order reference it repeats", () => {
  assert.equal(shortLine("ORD-3002-L1", "ORD-3002"), "L1")
  assert.equal(shortLine("ORD-3002_L1", "ORD-3002"), "L1")
  assert.equal(shortLine("L1", "ORD-3002"), "L1")
  assert.equal(shortLine("ORD-3002", "ORD-3002"), "ORD-3002", "a bare reference is not emptied")
  assert.equal(shortLine("OTHER-9-L1", "ORD-3002"), "OTHER-9-L1")
  assert.equal(shortLine("ORD-3002-L1", null), "ORD-3002-L1")
})

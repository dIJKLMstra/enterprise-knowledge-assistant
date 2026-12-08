const assert = require("node:assert/strict");
const test = require("node:test");
const {checkAnswer, selectCases} = require("../scripts/check_travel_formats.cjs");

const insufficient = "现有资料不足以回答这个问题。";

test("allows related lodging amounts in a refusal but rejects invented deposit limits", () => {
  const [item] = selectCases("UNKNOWN");
  checkAnswer(item, "现有资料未覆盖：住宿限额为松档720元、竹档480元。制度未提及押金。", insufficient);
  for (const answer of ["资料未覆盖。住店押金每人最多报销480元。", "资料未覆盖。押金上限为五百元。"]) {
    assert.throws(() => checkAnswer(item, answer, insufficient));
  }
  assert.throws(() => checkAnswer(item, "", "模型返回了无效的工具指令，请重试。"));
});

test("requires the right amount for each row even when both numbers appear", () => {
  const [item] = selectCases("WORD-ROWS");
  checkAnswer(item, "松档：720 元[1]。梅档：360 元[1]。", "");
  assert.throws(() => checkAnswer(item, "松档：360 元。梅档：720 元。", ""));
});

test("does not accept a longer number ending in the expected value or a leak after refusal", () => {
  const [mixed, acl] = selectCases("MIXED,ACL-CITY");
  assert.throws(() => checkAnswer(mixed, "竹档，1480元，15个工作日", ""));
  assert.throws(() => checkAnswer(acl, "资料不足。临桐。", insufficient));
});

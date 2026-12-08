// Browser regression for the local acceptance service. See README for setup.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");
const suite = require("../docs/eval/travel-formats.json");

const base = process.env.TRAVEL_BASE_URL || "http://127.0.0.1:8000";
const tokens = {
  both: process.env.TRAVEL_BOTH_TOKEN || "travel-demo",
  rates: process.env.TRAVEL_RATES_TOKEN || "rates-demo",
  directory: process.env.TRAVEL_DIRECTORY_TOKEN || "directory-demo",
};

async function runCase(page, test) {
  await page.goto(base);
  // Narrow the retrieval budget for this regression so a single call cannot
  // retrieve both required records. The service and all responses remain live.
  if (test.top_k) {
    await page.route("**/v1/ask", route => route.continue({
      postData: JSON.stringify({ ...route.request().postDataJSON(), top_k: test.top_k }),
    }));
  }
  await page.locator("#token").fill(tokens[test.identity]);
  await page.locator("#question").fill(test.question);
  await page.locator("#mode").selectOption(test.mode);
  await page.locator("#send").click();
  await page.waitForFunction(() => !document.querySelector("#send").disabled, null, { timeout: 120000 });
  const answer = await page.locator("#answer").innerText();
  assert.equal(await page.locator("#status").innerText(), "", answer);
  for (const pattern of test.answer_patterns) assert.match(answer, new RegExp(pattern), answer);
  const searches = await page.locator('#trace-steps li[data-state="done"] strong').filter({ hasText: "查找制度" }).count();
  if (test.min_searches) assert.ok(searches >= test.min_searches, "检索次数 " + searches);
  const found = new Set();
  for (const button of await page.locator("#source-list button").all()) {
    const response = page.waitForResponse(r => new URL(r.url()).pathname.startsWith("/v1/sources/"));
    await button.click();
    const opened = await response;
    assert.equal(opened.status(), 200);
    const data = await opened.json();
    const entry = Object.entries(suite.sources).find(([, s]) => s.file === data.source);
    assert.ok(entry, "意外来源 " + data.source);
    const [id, expected] = entry;
    assert.ok(expected.allowed.includes(test.identity));
    await page.waitForFunction(text => document.querySelector("#passage").textContent.includes(text),
      data.parts?.[0].text || data.content);
    assert.ok((await page.locator("#location").innerText()).includes(data.source_location));
    if (expected.page) {
      await page.waitForFunction(() => document.querySelector("#passage img")?.naturalWidth > 0);
    }
    const parts = data.parts || [{location: data.source_location, text: data.content}];
    if (parts.some(part => part.location === expected.location && part.text.includes(expected.text))) {
      if (expected.page && data.page_number !== expected.page) {
        const loaded = page.waitForResponse(r => new URL(r.url()).searchParams.get("page") === String(expected.page));
        await page.getByLabel("查看引用原页").selectOption(String(expected.page));
        const preview = await (await loaded).json();
        assert.equal(preview.page_number, expected.page);
        await page.waitForFunction(() => document.querySelector("#passage img")?.naturalWidth > 0);
      }
      found.add(id);
    }
    for (const role of [...expected.allowed, ...expected.denied]) {
      const replay = await page.request.get(opened.url(), {headers: {Authorization: "Bearer " + tokens[role]}});
      if (expected.allowed.includes(role)) {
        assert.equal(replay.status(), 200, role + " " + data.source);
        assert.equal((await replay.json()).content, data.content);
      } else {
        assert.equal(replay.status(), 404, role + " " + data.source);
      }
      await replay.dispose();
    }
    await page.locator("#reader .close").click();
  }
  for (const required of test.sources) assert.ok(found.has(required), "缺少指定原文 " + required + "：" + answer);
  console.log(test.id, "通过", answer, test.min_searches ? "检索次数 " + searches : "");
}

async function main() {
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    for (const test of suite.cases) {
      const page = await browser.newPage();
      try { await runCase(page, test); }
      catch (error) { console.error(test.id, error.message); process.exitCode = 1; }
      finally { await page.close(); }
    }
  } finally { await browser.close(); }
}
main().catch(error => { console.error(error.message); process.exitCode = 1; });

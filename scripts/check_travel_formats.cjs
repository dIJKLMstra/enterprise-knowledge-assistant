// Live browser evaluation. See README for service setup and subsets.
const assert = require("node:assert/strict");
const suite = require("../docs/eval/travel-formats.json");

const base = process.env.TRAVEL_BASE_URL || "http://127.0.0.1:8000";
const tokens = {
  both: process.env.TRAVEL_BOTH_TOKEN || "travel-demo",
  rates: process.env.TRAVEL_RATES_TOKEN || "rates-demo",
  directory: process.env.TRAVEL_DIRECTORY_TOKEN || "directory-demo",
  mixed: process.env.TRAVEL_MIXED_TOKEN || "mixed-demo",
};

function selectCases(selection) {
  const all = suite.cases;
  if (!selection || selection === "all") return all;
  const ids = selection === "smoke" ? suite.smoke : selection.split(",");
  return ids.map(id => {
    const test = all.find(item => item.id === id);
    assert.ok(test, "未知题号 " + id);
    return test;
  });
}

function checkAnswer(test, answer, status) {
  assert.equal(status, test.refused ? "现有资料不足以回答这个问题。" : "", answer);
  const flat = answer.normalize("NFKC").replace(/\[\d+\]|[\s*]/gu, "");
  for (const pattern of test.answer_patterns || []) assert.match(flat, new RegExp(pattern), answer);
  for (const pattern of test.forbidden_patterns || []) assert.doesNotMatch(flat, new RegExp(pattern), answer);
}

async function checkAccess(page, url, doc, content, checked) {
  if (checked.has(url)) return;
  for (const [role, token] of Object.entries(tokens)) {
    const replay = await page.request.get(url, {headers: {Authorization: "Bearer " + token}});
    try {
      const allowed = doc.allowed.includes(role);
      assert.equal(replay.status(), allowed ? 200 : 404, role + " " + doc.file);
      if (allowed) assert.equal((await replay.json()).content, content);
    } finally {
      await replay.dispose();
    }
  }
  checked.add(url);
}

async function checkCitation(page, button, test, found, checked) {
  const response = page.waitForResponse(r => new URL(r.url()).pathname.startsWith("/v1/sources/"));
  await button.click();
  const opened = await response;
  assert.equal(opened.status(), 200);
  const data = await opened.json();
  const doc = Object.values(suite.documents).find(item => item.file === data.source);
  assert.ok(doc && doc.allowed.includes(test.identity), "意外引用 " + data.source);
  const expected = test.evidence.filter(id => suite.documents[suite.evidence[id].doc] === doc);
  if (!test.refused) assert.ok(expected.length, "引用与题目无关 " + data.source);
  await page.waitForFunction(loc => document.querySelector("#location").textContent.includes(loc), data.source_location);
  await checkAccess(page, opened.url(), doc, data.content, checked);
  let currentPage = data.page_number;
  for (const id of expected) {
    const item = suite.evidence[id];
    if (!data.parts.some(p => p.location === item.location && p.text.includes(item.text))) continue;
    // Check the label and excerpt as a pair in the actual reader, including after a page switch.
    const label = page.locator("#passage strong").filter({hasText: item.location});
    await label.first().waitFor();
    const displayed = await label.evaluateAll((nodes, expectedLocation) =>
      nodes.filter(n => n.textContent === expectedLocation).map(n => n.nextElementSibling?.textContent),
      item.location);
    assert.ok(displayed.some(text => text?.includes(item.text)), "原文位置不匹配 " + id);
    if (item.page) {
      if (currentPage !== item.page) {
        const loaded = page.waitForResponse(r => {
          const url = new URL(r.url());
          return url.pathname === new URL(opened.url()).pathname && url.searchParams.get("page") === String(item.page);
        });
        await page.getByLabel("查看引用原页").selectOption(String(item.page));
        const preview = await loaded;
        assert.equal(preview.status(), 200);
        assert.equal((await preview.json()).page_number, item.page);
        await checkAccess(page, preview.url(), doc, data.content, checked);
        currentPage = item.page;
      }
      await page.waitForFunction(alt => {
        const image = document.querySelector("#passage img");
        return image?.alt === alt && image.naturalWidth > 0;
      }, data.source + " 第 " + item.page + " 页原页");
    }
    found.add(id);
  }
  await page.locator("#reader .close").click();
}

async function runCase(page, test, checked) {
  await page.goto(base);
  if (test.top_k) {
    await page.route("**/v1/ask", route => route.continue({
      postData: JSON.stringify({ ...route.request().postDataJSON(), top_k: test.top_k }),
    }));
  }
  await page.locator("#token").fill(tokens[test.identity]);
  await page.locator("#question").fill(test.question);
  await page.locator("#mode").selectOption(test.mode);
  await page.locator("#send").click();
  await page.waitForFunction(() => !document.querySelector("#send").disabled, null, {timeout: 120000});
  const answer = await page.locator("#answer").innerText();
  checkAnswer(test, answer, await page.locator("#status").innerText());
  const debug = ["both", "mixed"].includes(test.identity);
  assert.equal(await page.locator("#debug-trace").isVisible(), debug, "执行过程可见性");
  const searches = await page.locator('#trace-steps li[data-state="done"] strong').filter({hasText: "查找制度"}).count();
  if (test.min_searches) assert.ok(searches >= test.min_searches, "检索次数 " + searches);
  const found = new Set();
  for (const button of await page.locator("#source-list button").all()) {
    await checkCitation(page, button, test, found, checked);
  }
  for (const id of test.evidence) assert.ok(found.has(id), "缺少指定原文 " + id + "：" + answer);
  return debug ? "（检索 " + searches + " 次）" : "";
}

async function main() {
  const cases = selectCases(process.argv[2]);
  const { chromium } = require("playwright");
  const browser = await chromium.launch({channel: "chrome", headless: true});
  const checked = new Set();
  let passed = 0;
  try {
    for (const test of cases) {
      const page = await browser.newPage();
      try {
        const detail = await runCase(page, test, checked);
        passed++;
        console.log(test.id, "通过", detail);
      } catch (error) {
        console.error(test.id, "失败", error.message);
        process.exitCode = 1;
      } finally {
        await page.close();
      }
    }
  } finally {
    await browser.close();
  }
  console.log("通过 " + passed + "/" + cases.length + "，已核对 " + checked.size + " 个原文链接的访问权限。");
}

module.exports = {checkAnswer, selectCases};

if (require.main === module) main().catch(error => { console.error(error.message); process.exitCode = 1; });

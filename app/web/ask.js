"use strict";

const byId = (id) => document.getElementById(id);
const form = byId("ask");
const token = byId("token");
const question = byId("question");
const send = byId("send");
const statusLine = byId("status");
const reader = byId("reader");
let pendingAsk;
let pendingSource;

const reasons = {
  model_unavailable: "多轮检索需要生成模型，请改用单次检索或检查模型配置。",
  loop_busy: "多轮检索正在处理其他问题，请稍后重试。",
  model_busy: "模型正忙，请稍后重试。",
  timeout: "本次检索超时，请缩小问题范围后重试。",
  token_limit: "本次检索已用完模型预算。",
  step_limit: "已达到检索步数上限。",
  repeated_call: "模型重复了同一次检索，流程已停止。",
  evidence_changed: "引用的资料或权限发生变化，请重新提问。",
  invalid_action: "模型返回了无效的工具指令，请重试。",
  invalid_model_usage: "模型返回的用量信息无效。",
  model_error: "生成模型调用失败，请稍后重试。",
  execution_error: "检索或生成失败，请检查服务连接与模型配置。",
  tool_error: "检索或回答工具执行失败。",
};

async function requestJson(url, options) {
  let response;
  try {
    response = await fetch(url, {
      ...options,
      headers: { ...options.headers, Authorization: "Bearer " + token.value.trim() },
      mode: "same-origin",
      cache: "no-store",
    });
  } catch (error) {
    if (options.signal.aborted) throw error;
    throw new Error("无法连接服务，请检查网络和服务是否已启动。");
  }
  if (response.ok) {
    if (response.headers.get("content-type")?.includes("application/x-ndjson")) {
      return readTrace(response, options.signal);
    }
    return response.json();
  }
  const body = await response.json().catch(() => ({}));
  const detail = body.detail;
  if (response.status === 401) throw new Error("访问凭据无效，请检查后重新提交。");
  if (typeof detail === "string") throw new Error(detail);
  if (Array.isArray(detail)) throw new Error("请求内容无效，请检查输入后重试。");
  const message = reasons[detail?.stop_reason] || detail?.message || "服务请求失败（HTTP " + response.status + "）。";
  throw new Error(detail?.request_id ? message + " 请求编号 " + detail.request_id : message);
}

function showStatus(element, text, state = "") {
  element.textContent = text;
  element.dataset.state = state;
}

function clearAnswer() {
  byId("debug-trace").hidden = true;
  byId("trace-steps").replaceChildren();
  byId("trace-state").textContent = "";
  byId("answer").replaceChildren();
  byId("source-list").replaceChildren();
  byId("sources").hidden = true;
}

function traceStep(event) {
  const list = byId("trace-steps");
  let row = byId("trace-step-" + event.index);
  if (!row) {
    row = document.createElement("li");
    row.id = "trace-step-" + event.index;
    row.append(document.createElement("strong"), document.createElement("small"), document.createElement("small"));
    list.append(row);
  }
  const [title, query, result] = row.children;
  const search = event.tool === "search_documents";
  const toolName = { search_documents: "查找制度", answer_with_citations: "整理证据并回答" };
  title.textContent = (event.index + 1) + ". " + (toolName[event.tool] || "工具调用");
  row.dataset.state = event.state;
  if (event.state === "running") {
    if (event.query) query.textContent = "搜索词　" + event.query;
    result.textContent = "执行中…";
    return;
  }
  const duration = " · " + (event.elapsed_ms / 1000).toFixed(2) + " 秒";
  if (event.state === "error") {
    const decisions = { denied: "访问或引用校验未通过", invalid_args: "工具参数无效", capped: "已达到调用上限" };
    result.textContent = (decisions[event.decision] || "工具执行失败") + duration;
    return;
  }
  if (search) {
    const hits = event.sources.map(item =>
      item.file + " · " + (item.source_location || ("第 " + item.segment + " 个片段")));
    result.textContent = ["找到 " + hits.length + " 个可见片段" + duration, ...hits].join("\n");
  } else {
    const outcome = event.refused ? "资料不足" : (event.generated ? "生成回答" : "摘录原文");
    result.textContent = outcome + " · 引用 " + event.citations + " 个片段" + duration;
  }
}

async function readTrace(response, signal) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  const state = byId("trace-state");
  let buffer = "";
  let loop = false;
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (signal.aborted) throw new DOMException("已取消", "AbortError");
      if (done) throw new Error("连接提前结束，未收到最终回答。");
      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop();
      for (const line of lines) {
        if (!line.trim()) continue;
        const event = JSON.parse(line);
        if (event.type === "start") {
          loop = event.mode === "loop";
          byId("debug-trace").hidden = false;
          byId("trace-mode").textContent = loop ? "多轮检索" : "单次检索";
          state.textContent = loop ? "等待模型选择第一步…" : "开始执行固定问答流程…";
        } else if (event.type === "step") {
          traceStep(event);
          state.textContent = event.state === "done" && loop && event.tool === "search_documents"
            ? "等待模型根据已找到的资料选择下一步…" : "问答进行中…";
        } else if (event.type === "answer") {
          const data = event.data;
          state.textContent = "已完成 · 总耗时 " + (data.latency_ms / 1000).toFixed(2)
            + " 秒 · 已确认 " + data.tokens.total + " token" + (data.tokens.complete ? "" : "（部分用量未知）");
          return data;
        } else if (event.type === "error") {
          const reason = reasons[event.stop_reason] || "问答未完成。";
          throw new Error(reason + (event.request_id ? " 请求编号 " + event.request_id : ""));
        }
      }
    }
  } catch (error) {
    if (!signal.aborted) {
      const active = byId("trace-steps").querySelector('[data-state="running"]');
      if (active) {
        active.dataset.state = "error";
        active.lastElementChild.textContent = "步骤未完成";
      }
      state.textContent = "已停止 · " + error.message;
    }
    throw error;
  } finally {
    reader.releaseLock();
  }
}

function sourceLocation(source) {
  const location = source.source_location || ("第 " + (source.chunk_index + 1) + " 个片段");
  return source.source + " · " + location;
}

async function openSource(citation, pageNumber) {
  pendingSource?.abort();
  const controller = new AbortController();
  pendingSource = controller;
  byId("reader-title").textContent = "引用 [" + citation.index + "]";
  byId("location").textContent = sourceLocation(citation);
  byId("passage").replaceChildren();
  showStatus(byId("reader-status"), "正在读取原文…");
  if (!reader.open) reader.showModal();
  try {
    const url = new URL(citation.source_url, window.location.origin);
    if (pageNumber) url.searchParams.set("page", pageNumber);
    const source = await requestJson(url, { signal: controller.signal });
    if (controller.signal.aborted) return;
    byId("reader-title").textContent = source.title || source.source;
    byId("location").textContent = sourceLocation(source) + " · 本次检索片段 " + Array.from(source.content).length + " 字符";
    const passage = byId("passage");
    if (source.parts?.length) {
      for (const part of source.parts) {
        const label = document.createElement("strong");
        label.textContent = part.location;
        const excerpt = document.createElement("p");
        excerpt.textContent = part.text;
        passage.append(label, excerpt);
      }
    } else {
      passage.textContent = source.content;
    }
    if (source.pages?.length > 1) {
      const select = document.createElement("select");
      select.setAttribute("aria-label", "查看引用原页");
      for (const number of source.pages) {
        select.add(new Option("查看第 " + number + " 页", number, false, number === source.page_number));
      }
      select.addEventListener("change", () => openSource(citation, Number(select.value)));
      passage.append(select);
    }
    if (source.page_png) {
      const image = document.createElement("img");
      image.alt = source.source + " 第 " + source.page_number + " 页原页";
      image.src = "data:image/png;base64," + source.page_png;
      passage.append(image);
    }
    showStatus(byId("reader-status"), "");
  } catch (error) {
    if (!controller.signal.aborted) showStatus(byId("reader-status"), error.message, "error");
  }
}

function citationButton(citation, inline) {
  const button = document.createElement("button");
  const marker = "[" + citation.index + "]";
  const label = "查看引用 " + marker + "　" + sourceLocation(citation);
  button.type = "button";
  button.className = inline ? "ref" : "source";
  button.textContent = inline ? marker : marker + "　" + sourceLocation(citation) + " ↗";
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-haspopup", "dialog");
  button.addEventListener("click", () => openSource(citation));
  return button;
}

function renderAnswer(data) {
  const lookup = new Map(data.citations.map((citation) => [citation.index, citation]));
  const answer = byId("answer");
  let start = 0;
  for (const match of data.answer.matchAll(/\[(\d{1,2})\]/g)) {
    const citation = lookup.get(Number(match[1]));
    if (!citation) continue;
    answer.append(data.answer.slice(start, match.index), citationButton(citation, true));
    start = match.index + match[0].length;
  }
  answer.append(data.answer.slice(start));
  for (const citation of data.citations) {
    const item = document.createElement("li");
    item.append(citationButton(citation, false));
    byId("source-list").append(item);
  }
  byId("sources").hidden = data.citations.length === 0;
  let note = "";
  if (data.refused) note = "现有资料不足以回答这个问题。";
  else if (data.unsupported || data.invalid_refs?.length) note = "回答含有未验证的引用或结论，请核对依据。";
  showStatus(statusLine, note);
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (pendingAsk) return;
  if (!/^[\x20-\x7e]+$/.test(token.value.trim())) {
    token.setCustomValidity("请输入有效的 Bearer token。");
    token.reportValidity();
    return;
  }
  if (!question.value.trim()) {
    question.setCustomValidity("请输入问题。");
    question.reportValidity();
    return;
  }
  const controller = new AbortController();
  pendingAsk = controller;
  clearAnswer();
  send.disabled = true;
  showStatus(statusLine, "正在检索制度并准备回答…", "busy");
  try {
    const data = await requestJson("/v1/ask", {
      method: "POST",
      signal: controller.signal,
      headers: { "Content-Type": "application/json", Accept: "application/x-ndjson, application/json" },
      body: JSON.stringify({ question: question.value.trim(), mode: byId("mode").value }),
    });
    if (!controller.signal.aborted) renderAnswer(data);
  } catch (error) {
    if (!controller.signal.aborted) showStatus(statusLine, error.message, "error");
  } finally {
    if (pendingAsk === controller) {
      pendingAsk = null;
      send.disabled = false;
    }
  }
});

reader.addEventListener("close", () => {
  pendingSource?.abort();
  byId("passage").replaceChildren();
});
question.addEventListener("input", () => question.setCustomValidity(""));
token.addEventListener("input", () => {
  token.setCustomValidity("");
  pendingAsk?.abort();
  pendingAsk = null;
  if (reader.open) reader.close();
  send.disabled = false;
  clearAnswer();
  showStatus(statusLine, "等待提问");
});

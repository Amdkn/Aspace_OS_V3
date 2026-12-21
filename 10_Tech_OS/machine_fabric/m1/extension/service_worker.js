const HOST = "com.aspace.machine_fabric.m1";
const SUPPORTED_TASK_ACTIONS = new Set([
  "browser.tabs.open",
  "browser.dom.observe",
  "browser.dom.action",
]);
let port = null;
const pendingRequests = new Map();
const activeTasks = new Set();

async function sha256(text) {
  const bytes = new TextEncoder().encode(String(text || ""));
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function settleNativeResponse(msg) {
  const requestId = msg && msg.request_id;
  if (!requestId || !pendingRequests.has(requestId)) return false;
  const pending = pendingRequests.get(requestId);
  pendingRequests.delete(requestId);
  clearTimeout(pending.timer);
  pending.resolve(msg);
  return true;
}

function nativeRequest(msg) {
  return new Promise((resolve, reject) => {
    if (!port) return reject(new Error("no port"));
    const requestId = crypto.randomUUID();
    const timer = setTimeout(() => {
      pendingRequests.delete(requestId);
      reject(new Error("native timeout"));
    }, 5000);
    pendingRequests.set(requestId, { resolve, reject, timer });
    try {
      port.postMessage({ ...msg, request_id: requestId });
    } catch (e) {
      clearTimeout(timer);
      pendingRequests.delete(requestId);
      reject(e);
    }
  });
}

function originOf(url) {
  try {
    const u = new URL(url);
    return `${u.protocol}//${u.host}`.toLowerCase();
  } catch {
    return "";
  }
}

function checkPrecondition(pre, tab) {
  if (!pre) return null;
  if (!tab) return "TARGET_TAB_NOT_FOUND";
  if (pre.expected_origin && originOf(tab.url) !== originOf(pre.expected_origin)) {
    return `ORIGIN_MISMATCH:expected=${originOf(pre.expected_origin)},actual=${originOf(tab.url)}`;
  }
  if (pre.expected_path_prefix) {
    try {
      const actualPath = new URL(tab.url).pathname;
      if (!actualPath.startsWith(pre.expected_path_prefix)) {
        return `PATH_MISMATCH:expected=${pre.expected_path_prefix},actual=${actualPath}`;
      }
    } catch {
      return "INVALID_TAB_URL";
    }
  }
  if (pre.expected_window_id !== undefined && pre.expected_window_id !== null) {
    if (Number(tab.windowId) !== Number(pre.expected_window_id)) {
      return `WINDOW_MISMATCH:expected=${pre.expected_window_id},actual=${tab.windowId}`;
    }
  }
  return null;
}

async function execTabsOpen(payload) {
  const url = String(payload.url || "");
  if (!/^https?:\/\//i.test(url)) {
    return { ok: false, error: "INVALID_URL", url };
  }
  const createOpts = {
    url,
    active: payload.active !== false,
  };
  if (payload.window_id !== undefined && payload.window_id !== null) {
    createOpts.windowId = Number(payload.window_id);
  }
  const tab = await chrome.tabs.create(createOpts);
  return {
    ok: true,
    tab_id: tab.id,
    window_id: tab.windowId,
    url: tab.url || tab.pendingUrl || url,
    origin: originOf(tab.url || tab.pendingUrl || url),
    title: tab.title || "",
    active: Boolean(tab.active),
  };
}

async function execDomObserve(tabId, payload) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func: async (opts) => {
      const host = location.hostname.replace(/^www\./, "").toLowerCase();
      const qAll = (sel) => Array.from(document.querySelectorAll(sel));
      const visible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        const st = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && st.visibility !== "hidden" && st.display !== "none";
      };

      let userNodes = [];
      let assistantNodes = [];
      let composer = null;
      let stopBtn = null;
      let sendBtn = null;
      let authHint = "unknown";
      let sidebarLoading = false;
      let primaryComposerPresent = false;
      let resolvedComposerSelector = null;

      if (host === "chatgpt.com") {
        userNodes = qAll('[data-message-author-role="user"], [data-turn-key] [data-user-message-bubble]');
        assistantNodes = qAll('[data-message-author-role="assistant"], [data-turn-key] [data-conversation-role="assistant"]');
        const chatgptCandidates = [
          'form [contenteditable="true"][role="textbox"]',
          'div.ProseMirror[contenteditable="true"]',
          '[contenteditable="true"][data-lexical-editor="true"]',
          '#prompt-textarea',
        ];
        const primaryEl = qAll('#prompt-textarea').find(visible) || null;
        primaryComposerPresent = Boolean(primaryEl);
        for (const sel of chatgptCandidates) {
          const el = qAll(sel).find(visible) || null;
          if (el) {
            composer = el;
            resolvedComposerSelector = sel;
            break;
          }
        }
        stopBtn = qAll('button[data-testid="stop-button"], button[aria-label*="Stop"], button[aria-label*="Arrêter"]').find(visible) || null;
        sendBtn = qAll('button[data-testid="send-button"], form button[type="submit"], button[aria-label*="Send"], button[aria-label*="Envoyer"]').find(visible) || null;
        sidebarLoading = Boolean(document.querySelector('nav [aria-busy="true"], nav [data-testid*="skeleton"], nav .animate-pulse'));
        const loginBtn = qAll('button, a').find((el) => /^(log in|sign up|se connecter)$/i.test((el.textContent || "").trim()) && visible(el));
        const navAuth = Boolean(document.querySelector('a[href^="/c/"], button[data-testid*="profile"], [data-testid*="accounts-profile"]'));
        authHint = loginBtn && !composer && !navAuth
          ? "login_required"
          : (composer || navAuth)
            ? "authenticated_or_composer_ready"
            : "unknown";
      } else if (host === "gemini.google.com") {
        userNodes = qAll('user-query, .user-query-container, [data-test-id="user-query"]');
        assistantNodes = qAll('model-response, .model-response-text, message-content');
        composer = document.querySelector('rich-textarea [contenteditable="true"], .ql-editor[contenteditable="true"], textarea');
        stopBtn = qAll('button[aria-label*="Stop"], button[aria-label*="Arrêter"], .stop-button').find(visible) || null;
        sendBtn = qAll('button[aria-label*="Send"], button[aria-label*="Envoyer"], button.send-button').find(visible) || null;
        authHint = composer ? "authenticated_or_composer_ready" : "unknown";
      } else if (host === "claude.ai") {
        userNodes = qAll('[data-testid="user-message"], .font-user-message');
        assistantNodes = qAll('[data-is-streaming], .font-claude-message, .font-claude-response');
        composer = document.querySelector('div[contenteditable="true"].ProseMirror, [data-testid="chat-input"], [contenteditable="true"]');
        stopBtn = qAll('button[aria-label*="Stop"], button[aria-label*="Arrêter"]').find(visible) || null;
        sendBtn = qAll('button[aria-label*="Send"], button[aria-label*="Envoyer"]').find(visible) || null;
        authHint = composer ? "authenticated_or_composer_ready" : "unknown";
      } else {
        composer = document.querySelector('textarea, [contenteditable="true"], input[type="text"]');
      }

      const lastUserText = userNodes.length ? String(userNodes[userNodes.length - 1].innerText || userNodes[userNodes.length - 1].textContent || "").trim() : "";
      const lastAssistantNode = assistantNodes.length ? assistantNodes[assistantNodes.length - 1] : null;
      const lastAssistantText = lastAssistantNode ? String(lastAssistantNode.innerText || lastAssistantNode.textContent || "").trim() : "";
      const streamingAttr = lastAssistantNode ? (lastAssistantNode.getAttribute("data-is-streaming") === "true") : false;
      const streamingActive = Boolean(stopBtn || streamingAttr);
      const customSelector = opts && opts.selector ? String(opts.selector) : null;
      const customEl = customSelector ? document.querySelector(customSelector) : null;
      const bodyText = String(document.body?.innerText || "");

      return {
        ok: true,
        url: location.href,
        origin: location.origin,
        pathname: location.pathname,
        title: document.title,
        ready_state: document.readyState,
        service: host,
        auth_indicator: authHint,
        composer_present: Boolean(composer && visible(composer)),
        primary_composer_present: primaryComposerPresent || (host !== "chatgpt.com" && Boolean(composer && visible(composer))),
        resolved_composer_selector: resolvedComposerSelector,
        sidebar_loading: sidebarLoading,
        send_present: Boolean(sendBtn),
        send_enabled: Boolean(sendBtn && !sendBtn.disabled && sendBtn.getAttribute("aria-disabled") !== "true"),
        stop_visible: Boolean(stopBtn),
        streaming_active: streamingActive,
        turn_counts: {
          user: userNodes.length,
          assistant: assistantNodes.length,
        },
        last_user_text: lastUserText.slice(0, 4000),
        last_assistant_text: lastAssistantText.slice(0, 16000),
        custom_present: Boolean(customEl && visible(customEl)),
        custom_text: customEl ? String(customEl.value ?? customEl.textContent ?? "") : null,
        captcha_detected: /verify you are human|just a moment|cf-turnstile|recaptcha/i.test(bodyText.slice(0, 2000)),
        dom_revision_material: `${location.href}|${userNodes.length}|${assistantNodes.length}|${streamingActive}|${lastAssistantText.length}`,
      };
    },
    args: [payload || {}],
  });
  const obs = results && results[0] && results[0].result ? results[0].result : { ok: false, error: "no_observe_result" };
  if (obs.ok) {
    obs.last_user_hash = await sha256(obs.last_user_text || "");
    obs.last_assistant_hash = await sha256(obs.last_assistant_text || "");
    obs.dom_revision_hash = await sha256(obs.dom_revision_material || "");
    delete obs.dom_revision_material;
  }
  return obs;
}

async function execDomAction(tabId, payload) {
  const results = await chrome.scripting.executeScript({
    target: { tabId },
    func: (p) => {
      const kind = p.kind || (p.value !== undefined ? "set_text" : "click");
      const selector = p.selector || null;
      const text = p.text !== undefined ? String(p.text) : (p.value !== undefined ? String(p.value) : undefined);

      const visible = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        const st = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && st.visibility !== "hidden" && st.display !== "none";
      };

      const findComposer = () => {
        const host = location.hostname.replace(/^www\./, "").toLowerCase();
        const candidates = host === "gemini.google.com"
          ? ['rich-textarea [contenteditable="true"]', '.ql-editor[contenteditable="true"]', 'textarea']
          : host === "claude.ai"
            ? ['div[contenteditable="true"].ProseMirror', '[data-testid="chat-input"]', '[contenteditable="true"]']
            : [
                'form [contenteditable="true"][role="textbox"]',
                'div.ProseMirror[contenteditable="true"]',
                '[contenteditable="true"][data-lexical-editor="true"]',
                '#prompt-textarea',
                '[contenteditable="true"].ProseMirror',
                'textarea',
              ];
        for (const c of candidates) {
          const el = document.querySelector(c);
          if (el && visible(el)) return el;
        }
        return null;
      };

      const findSendButton = () => {
        const selectors = [
          'button[data-testid="send-button"]',
          'button[aria-label*="Send"]',
          'button[aria-label*="Envoyer"]',
          'button.send-button',
          'button[type="submit"]',
        ];
        for (const s of selectors) {
          const el = Array.from(document.querySelectorAll(s)).find(visible);
          if (el && !el.disabled && el.getAttribute("aria-disabled") !== "true") return el;
        }
        return null;
      };

      const setComposerValue = (el, val) => {
        el.focus();
        if (el.tagName === "TEXTAREA" || el.tagName === "INPUT") {
          const proto = el.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
          const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
          if (setter) setter.call(el, val);
          else el.value = val;
          el.dispatchEvent(new Event("input", { bubbles: true }));
          el.dispatchEvent(new Event("change", { bubbles: true }));
          return;
        }
        if (el.isContentEditable) {
          try {
            const sel = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(el);
            sel.removeAllRanges();
            sel.addRange(range);
            document.execCommand("delete", false, null);
            const inserted = document.execCommand("insertText", false, val);
            if (!inserted) {
              el.textContent = val;
              el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: val }));
            }
          } catch {
            el.textContent = val;
            el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: val }));
          }
          return;
        }
        el.textContent = val;
      };

      if (kind === "submit_composer") {
        const composer = selector ? document.querySelector(selector) : findComposer();
        if (!composer) return { ok: false, error: "composer_not_found", url: location.href };
        if (text === undefined) return { ok: false, error: "missing_text", url: location.href };
        setComposerValue(composer, text);
        const sendBtn = p.send_selector ? document.querySelector(p.send_selector) : findSendButton();
        if (sendBtn && !sendBtn.disabled && sendBtn.getAttribute("aria-disabled") !== "true") {
          sendBtn.click();
          return { ok: true, kind, method: "button_click", url: location.href };
        }
        const ev = new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true });
        composer.dispatchEvent(ev);
        return { ok: true, kind, method: "enter_key", url: location.href };
      }

      const el = selector ? document.querySelector(selector) : null;
      if (!el) return { ok: false, error: "selector_not_found", selector, url: location.href };
      const before = el.value ?? el.textContent;

      if (kind === "click") {
        el.click();
        return { ok: true, kind, selector, before, url: location.href };
      }
      if (kind === "press_enter") {
        el.focus();
        el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", code: "Enter", keyCode: 13, which: 13, bubbles: true, cancelable: true }));
        return { ok: true, kind, selector, url: location.href };
      }
      if (kind === "insert_input") {
        setComposerValue(el, text ?? "");
        return { ok: true, kind, selector, before, after: el.value ?? el.textContent, url: location.href };
      }
      // Back-compat default ("set_text")
      if (text !== undefined) el.textContent = text;
      return { ok: true, kind, selector, before, after: el.textContent, url: location.href };
    },
    args: [payload || {}],
  });
  return results && results[0] && results[0].result ? results[0].result : { ok: false, error: "no_action_result" };
}

async function runTask(taskMsg) {
  const operationId = taskMsg && taskMsg.operation_id;
  const action = taskMsg && taskMsg.action;
  if (!operationId || !SUPPORTED_TASK_ACTIONS.has(action) || activeTasks.has(operationId)) return;
  activeTasks.add(operationId);

  let fingerprint = null;
  let claimed = false;
  try {
    fingerprint = taskMsg.fingerprint || await sha256(JSON.stringify(taskMsg));
    const payload = {
      ...(taskMsg.payload || {}),
      ...(taskMsg.selector !== undefined ? { selector: taskMsg.selector } : {}),
      ...(taskMsg.value !== undefined ? { value: taskMsg.value } : {}),
      ...(taskMsg.url !== undefined ? { url: taskMsg.url } : {}),
    };
    const precondition = taskMsg.precondition || payload.precondition || null;

    const claim = await nativeRequest({
      type: "claim",
      operation_id: operationId,
      fingerprint,
      action,
      selector: payload.selector,
      value: payload.value,
    });

    if (!claim || !claim.execute) return;
    claimed = true;

    let evidence = { ok: false, error: "no_result" };

    if (action === "browser.tabs.open") {
      evidence = await execTabsOpen(payload);
    } else {
      let tab = null;
      const requestedTabId = payload.tab_id ?? taskMsg.tab_id;
      if (requestedTabId !== undefined && requestedTabId !== null) {
        tab = await chrome.tabs.get(Number(requestedTabId));
      } else {
        const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
        tab = tabs && tabs.length > 0 ? tabs[0] : null;
      }

      const preErr = checkPrecondition(precondition, tab);
      if (preErr) {
        evidence = { ok: false, error: "PRECONDITION_FAILED", detail: preErr, tab_id: tab ? tab.id : null };
      } else if (!tab) {
        evidence = { ok: false, error: "no_active_tab" };
      } else if (action === "browser.dom.observe") {
        evidence = await execDomObserve(tab.id, payload);
        evidence.tab_id = tab.id;
        evidence.window_id = tab.windowId;
      } else {
        evidence = await execDomAction(tab.id, payload);
        evidence.tab_id = tab.id;
        evidence.window_id = tab.windowId;
      }
    }

    await nativeRequest({
      type: "complete",
      operation_id: operationId,
      fingerprint,
      evidence,
    });
  } catch (e) {
    console.error(e);
    if (claimed && fingerprint) {
      try {
        await nativeRequest({
          type: "complete",
          operation_id: operationId,
          fingerprint,
          evidence: {
            ok: false,
            error: "extension_exception",
            message: String(e && e.message ? e.message : e),
          },
        });
      } catch (completeError) {
        console.error(completeError);
      }
    }
  } finally {
    activeTasks.delete(operationId);
  }
}

function connect() {
  if (port) return;
  try {
    port = chrome.runtime.connectNative(HOST);
  } catch (e) {
    port = null;
    setTimeout(connect, 2000);
    return;
  }

  port.onMessage.addListener(async (msg) => {
    if (settleNativeResponse(msg)) return;
    if (msg && SUPPORTED_TASK_ACTIONS.has(msg.action)) {
      await runTask(msg);
    }
  });

  port.onDisconnect.addListener(() => {
    for (const [requestId, pending] of pendingRequests.entries()) {
      clearTimeout(pending.timer);
      pending.reject(new Error("native disconnected"));
      pendingRequests.delete(requestId);
    }
    port = null;
    setTimeout(connect, 2000);
  });
}

async function pingLoop() {
  if (port) {
    try {
      const helloResp = await nativeRequest({ type: "hello" });
      if (helloResp && helloResp.tasks && helloResp.tasks.length > 0) {
        for (const task of helloResp.tasks) {
          await runTask(task);
        }
      }
      const tabs = await chrome.tabs.query({});
      await nativeRequest({
        type: "tabs",
        tabs: tabs.map((t) => ({ id: t.id, windowId: t.windowId, url: t.url, title: t.title, active: t.active })),
      });
    } catch (e) {
      console.error(e);
    }
  }
  setTimeout(pingLoop, 2000);
}

chrome.runtime.onInstalled.addListener(() => { connect(); setTimeout(pingLoop, 500); });
chrome.runtime.onStartup.addListener(() => { connect(); setTimeout(pingLoop, 500); });
chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "kick") connect();
  if (msg && msg.type === "aspace_reload_extension") chrome.runtime.reload();
});

connect();
setTimeout(pingLoop, 500);

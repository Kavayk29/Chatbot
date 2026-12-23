// The chat page. It talks to the same API as Postman; the browser adds the session cookie by itself.

const $ = (id) => document.getElementById(id);

let chats = [];
let view = newView(null); // the chat on screen

function newView(id) {
  return {
    id,
    items: [], // one per question: { id, clientId, text, status, error, reply, node }
    posting: Promise.resolve(), // messages are sent to the server one after the other, to keep their order
    source: null, // the live connection
  };
}

// ---------- Calling the server ----------

class ApiError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

async function api(method, path, body) {
  let response;
  try {
    response = await fetch(path, {
      method,
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
  } catch {
    throw new ApiError(0, "Cannot reach the server. Check that it is running.");
  }
  if (response.ok) return response;
  const detail = (await response.json().catch(() => ({}))).detail;
  // FastAPI sends validation problems (422) as a list, and other errors as a text.
  throw new ApiError(response.status, Array.isArray(detail) ? detail[0].msg : detail || "The server had a problem. Please try again.");
}

// ---------- Showing messages ----------

// Elements are built with textContent, never innerHTML, so text from the model cannot become HTML.
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text) node.textContent = text;
  return node;
}

// **bold** and `code`
function inline(node, text) {
  for (const part of text.split(/(`[^`]+`|\*\*[^*]+\*\*)/)) {
    if (/^`.+`$/.test(part)) node.append(el("code", "", part.slice(1, -1)));
    else if (/^\*\*.+\*\*$/.test(part)) node.append(el("strong", "", part.slice(2, -2)));
    else node.append(part);
  }
  return node;
}

// The small part of Markdown that Gemini uses most: headings, lists, code blocks, bold and inline code.
function renderMarkdown(target, text) {
  const out = document.createDocumentFragment();
  let code = null, list = null, paragraph = null;
  for (const line of text.split("\n")) {
    if (/^\s*```/.test(line)) {
      if (code) code = null;
      else {
        code = el("code");
        const pre = el("pre");
        pre.append(code);
        out.append(pre);
      }
      list = paragraph = null;
      continue;
    }
    if (code) {
      code.append(line + "\n");
      continue;
    }
    const heading = line.match(/^#{1,6}\s+(.*)/);
    const item = line.match(/^\s*(?:[-*]|(\d+)\.)\s+(.*)/);
    if (heading) {
      out.append(inline(el("h3"), heading[1]));
      list = paragraph = null;
    } else if (item) {
      const tag = item[1] ? "ol" : "ul";
      if (!list || list.localName !== tag) {
        list = el(tag);
        if (item[1]) list.start = Number(item[1]);
        out.append(list);
      }
      list.append(inline(el("li"), item[2]));
      paragraph = null;
    } else if (!line.trim()) {
      paragraph = null; // a list may continue after an empty line
    } else {
      list = null;
      if (paragraph) paragraph.append(el("br"));
      else out.append((paragraph = el("p")));
      inline(paragraph, line);
    }
  }
  target.replaceChildren(out);
}

// Shows one question with its answer. Status: sending, waiting, processing, done or failed.
function drawItem(item) {
  if (!item.node) {
    item.node = el("div", "turn");
    item.node.append(el("div", "message user"), el("div", "note"), el("div", "message model"));
  }
  const [question, note, answer] = item.node.children;
  question.textContent = item.text;
  const label = { sending: "Sending…", waiting: "Waiting", failed: item.error }[item.status];
  if (note.dataset.label !== label) {
    note.dataset.label = label ?? "";
    note.replaceChildren(el("span", "", label));
    if (item.status === "failed") note.append(itemButton("Retry", "POST", item, "/retry"));
    if (item.status === "failed" || item.status === "waiting") note.append(itemButton("Remove", "DELETE", item, ""));
  }
  note.hidden = !label;
  note.classList.toggle("error", item.status === "failed");
  answer.hidden = item.status !== "processing" && item.status !== "done";
  answer.classList.toggle("thinking", item.status === "processing" && !item.reply);
  if (answer.dataset.text !== item.reply) {
    answer.dataset.text = item.reply;
    renderMarkdown(answer, item.reply);
  }
}

function itemButton(label, method, item, action) {
  const button = el("button", "quiet", label);
  button.onclick = async () => {
    button.disabled = true;
    try {
      await api(method, `/messages/${item.id}${action}`); // the page changes when the live event arrives
    } catch (error) {
      if (error.status !== 404) handleError(error); // 404: it is being answered already
    }
    button.disabled = false;
  };
  return button;
}

function drawItems(current) {
  current.items.forEach(drawItem);
  $("messages").replaceChildren(...current.items.map((item) => item.node));
}

function showError(text) {
  const node = el("div", "message error", text);
  node.setAttribute("role", "alert");
  $("messages").append(node);
  scrollDown(true);
}

function nearBottom() {
  const box = $("scroll");
  return box.scrollHeight - box.scrollTop - box.clientHeight < 80;
}

function scrollDown(force) {
  if (force || nearBottom()) $("scroll").scrollTop = $("scroll").scrollHeight;
}

// ---------- The list of chats ----------

async function loadChats() {
  chats = await (await api("GET", "/conversations")).json();
  drawChats();
}

function drawChats() {
  const nav = $("chats");
  if (!chats.length) return nav.replaceChildren(el("div", "empty", "Your chats will appear here."));
  nav.replaceChildren(
    ...chats.map((chat) => {
      const row = el("div", chat.id === view.id ? "item current" : "item");
      const open = el("button", "open", chat.title);
      open.title = chat.title;
      open.onclick = () => openChat(chat.id);
      const remove = el("button", "quiet delete", "Delete");
      remove.setAttribute("aria-label", `Delete ${chat.title}`);
      // The first click asks, the second click deletes.
      remove.onclick = () => {
        if (remove.classList.contains("sure")) return deleteChat(chat.id);
        remove.classList.add("sure");
        remove.textContent = "Sure?";
        remove.setAttribute("aria-label", `Click again to delete ${chat.title}`);
      };
      remove.onblur = () => {
        remove.classList.remove("sure");
        remove.textContent = "Delete";
      };
      row.append(open, remove);
      return row;
    })
  );
}

function setView(next, title) {
  disconnect(view);
  view = next;
  $("title").textContent = title;
  history.replaceState(null, "", next.id ? `#${next.id}` : "/"); // a refresh opens the same chat
  closeMenu();
  drawChats();
}

function newChat() {
  setView(newView(null), "New chat");
  const start = el("div", "start");
  start.append(el("h1", "", "What's on your mind?"), el("div", "", "Ask a question to start a new chat."));
  $("messages").replaceChildren(start);
  $("input").focus();
}

function openChat(id) {
  setView(newView(id), chats.find((chat) => chat.id === id)?.title ?? "Chat");
  $("messages").replaceChildren();
  connect(view); // the first event brings all messages
}

async function deleteChat(id) {
  try {
    await api("DELETE", `/conversations/${encodeURIComponent(id)}`);
    if (view.id === id) newChat();
    await loadChats();
  } catch (error) {
    handleError(error);
  }
}

// ---------- Live updates ----------

// The server first sends the whole chat, then every change. The browser reconnects by itself after a lost
// connection and gets the whole chat again, so a refresh, another device and bad wifi all work the same way.
function connect(current) {
  disconnect(current);
  if (!current.id || document.hidden) return;
  const source = new EventSource(`/conversations/${encodeURIComponent(current.id)}/events`);
  current.source = source;
  for (const name of ["snapshot", "queued", "started", "piece", "reset", "done", "failed", "removed", "deleted"]) {
    source.addEventListener(name, (event) => {
      if (view === current && current.source === source) handleEvent(current, name, JSON.parse(event.data));
    });
  }
  source.onerror = async () => {
    // CLOSED: the server refused (logged out, no such chat, server problem), so the browser does not try again.
    if (source.readyState !== EventSource.CLOSED || current.source !== source) return;
    current.source = null;
    try {
      await api("GET", `/conversations/${encodeURIComponent(current.id)}`);
    } catch (error) {
      if (view !== current) return;
      if (error.status === 401 || error.status === 404) return handleError(error);
    }
    setTimeout(() => view === current && !current.source && connect(current), 3000);
  };
}

function disconnect(current) {
  current.source?.close();
  current.source = null;
}

// A hidden tab does not need a connection. When it is shown again, it gets the current state.
document.onvisibilitychange = () => (document.hidden ? disconnect(view) : connect(view));

function handleEvent(current, name, data) {
  const follow = nearBottom();
  if (name === "snapshot") {
    const first = !current.items.some((item) => item.id);
    showSnapshot(current, data);
    if (first || follow) scrollDown(true);
    return;
  }
  if (name === "deleted") {
    newChat();
    return refreshChats();
  }
  let item = current.items.find(
    (one) => one.id === data.message_id || (data.client_message_id && one.clientId === data.client_message_id)
  );
  if (name === "removed") {
    if (!item) return;
    current.items.splice(current.items.indexOf(item), 1);
    item.node.remove();
    return;
  }
  if (item?.status === "done") return; // an old event, from before the snapshot
  if (!item) {
    item = { text: "", status: "waiting", reply: "" }; // sent from another tab or device
    current.items.push(item);
  }
  item.id = data.message_id;
  if (name === "queued") {
    item.text = data.text;
    if (item.status === "sending") item.status = "waiting";
  } else if (name === "started") Object.assign(item, { status: "processing", reply: "" });
  else if (name === "piece") Object.assign(item, { status: "processing", reply: item.reply + data.text });
  else if (name === "reset") Object.assign(item, { status: "waiting", reply: "" });
  else if (name === "done") Object.assign(item, { status: "done", reply: data.text });
  else if (name === "failed") Object.assign(item, { status: "failed", reply: "", error: data.error });
  drawItem(item);
  if (!item.node.isConnected) $("messages").append(item.node);
  if (follow) scrollDown(true);
  if (name === "done" || name === "queued") refreshChats();
}

function showSnapshot(current, chat) {
  $("title").textContent = chat.title;
  const old = current.items;
  const items = [];
  for (const message of chat.messages) {
    if (message.role === "model") {
      const question = items.find((item) => item.id === message.reply_to);
      if (question) question.reply = message.text;
      continue;
    }
    const known = old.find((item) => item.id === message.id || (item.clientId && item.clientId === message.client_message_id));
    items.push({
      id: message.id,
      clientId: message.client_message_id,
      text: message.text,
      status: message.status,
      error: message.error,
      reply: "",
      node: known?.node,
    });
  }
  // Messages still on their way to the server are not in the snapshot yet.
  items.push(...old.filter((item) => item.status === "sending" && !items.some((one) => one.clientId === item.clientId)));
  current.items = items;
  drawItems(current);
}

function refreshChats() {
  loadChats().catch(() => {}); // only the list on the left; the next change tries again
}

// ---------- Sending a message ----------

function send() {
  const text = $("input").value.trim();
  if (!text) return;
  const current = view;
  const item = { clientId: newId(), text, status: "sending", reply: "" };
  document.querySelector(".start")?.remove();
  current.items.push(item);
  drawItem(item);
  $("messages").append(item.node);
  $("input").value = "";
  resizeInput();
  scrollDown(true);
  current.posting = current.posting.then(() => post(current, item));
}

function newId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

// Hands the message to the server. From then on it is safe there, even if this page is closed.
async function post(current, item) {
  const body = { message: item.text, client_message_id: item.clientId };
  if (current.id) body.conversation_id = current.id;
  let saved;
  for (let attempt = 1; !saved; attempt++) {
    try {
      saved = await (await api("POST", "/messages", body)).json();
    } catch (error) {
      // Sending again is safe: the server knows the client_message_id and never saves a message twice.
      if ((error.status === 0 || error.status >= 500) && attempt < 3) {
        await new Promise((resolve) => setTimeout(resolve, 1000 * attempt));
        continue;
      }
      current.items = current.items.filter((one) => one.clientId !== item.clientId);
      item.node.remove();
      if (view !== current) return;
      if (!$("input").value) $("input").value = item.text; // not saved, so give the message back
      resizeInput();
      return handleError(error);
    }
  }
  // A snapshot may have replaced the item meanwhile.
  const shown = current.items.find((one) => one.clientId === item.clientId);
  if (shown) {
    shown.id = saved.message_id;
    if (shown.status === "sending") shown.status = "waiting";
    drawItem(shown);
  }
  if (!current.id) {
    current.id = saved.conversation_id;
    if (view === current) {
      history.replaceState(null, "", `#${current.id}`);
      connect(current);
    }
    refreshChats();
  }
}

function resizeInput() {
  const input = $("input");
  input.style.height = "auto";
  input.style.height = `${input.scrollHeight + 2}px`;
}

// ---------- Login ----------

function handleError(error) {
  if (error.status === 401) return showLogin("You were logged out. Please log in again.");
  showError(error.message);
}

let googleLogin = false;

function showLogin(message) {
  disconnect(view);
  $("app").hidden = true;
  $("login").hidden = false;
  $("google-button").hidden = !googleLogin;
  $("key-form").hidden = googleLogin;
  $("login-error").hidden = !message;
  $("login-error").textContent = message ?? "";
}

async function start() {
  let me;
  try {
    me = await (await api("GET", "/auth/me")).json();
  } catch (error) {
    return showLogin(error.message);
  }
  googleLogin = me.google_login;
  const failed = new URLSearchParams(location.search).get("login") === "failed";
  if (!me.user) {
    if (failed) history.replaceState(null, "", "/");
    return showLogin(failed ? "Google login did not work. Please try again." : null);
  }

  $("login").hidden = true;
  $("app").hidden = false;
  $("user-name").textContent = me.user.name;
  $("input").maxLength = me.max_input_chars;
  const id = location.hash.slice(1);
  newChat();
  try {
    await loadChats();
    if (id) openChat(id);
  } catch (error) {
    handleError(error);
  }
}

// ---------- Buttons and keys ----------

function closeMenu() {
  document.body.classList.remove("menu-open");
  $("menu").setAttribute("aria-expanded", "false");
}

$("menu").onclick = () => {
  const open = document.body.classList.toggle("menu-open");
  $("menu").setAttribute("aria-expanded", String(open));
};
$("shade").onclick = closeMenu;
$("new-chat").onclick = newChat;
$("input").oninput = resizeInput;
$("input").onkeydown = (event) => {
  if (event.key === "Escape") closeMenu();
  // Enter sends, Shift+Enter makes a new line.
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    send();
  }
};
$("composer").onsubmit = (event) => {
  event.preventDefault();
  send();
};
$("logout").onclick = async () => {
  try {
    await api("POST", "/auth/logout");
    location.assign("/");
  } catch (error) {
    showError(error.message);
  }
};
$("key-form").onsubmit = async (event) => {
  event.preventDefault();
  try {
    await api("POST", "/auth/key", { api_key: $("key").value.trim() });
    $("key").value = "";
    start();
  } catch (error) {
    showLogin(error.message);
  }
};

start();

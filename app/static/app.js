// The chat page. It talks to the same API as Postman; the browser adds the session cookie by itself.

const $ = (id) => document.getElementById(id);
const CHAT_CUT_OFF = "The reply was cut off and not saved. Please send your message again.";

let chats = [];
// The chat on screen. A reply that is still streaming keeps its own reference, so switching chats is safe.
let view = newView(null);

function newView(id) {
  return { id, busy: false };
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

// Server-Sent Events: events are separated by an empty line.
async function* readEvents(response) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) return;
    buffer = (buffer + value).replaceAll("\r\n", "\n");
    let end;
    while ((end = buffer.indexOf("\n\n")) >= 0) {
      const event = { name: "message", data: "" };
      for (const line of buffer.slice(0, end).split("\n")) {
        if (line.startsWith("event:")) event.name = line.slice(6).trim();
        if (line.startsWith("data:")) event.data += line.slice(5).trim();
      }
      buffer = buffer.slice(end + 2);
      if (event.data) yield event;
    }
  }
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

function addMessage(role, text) {
  const node = el("div", `message ${role}`);
  if (role === "model") renderMarkdown(node, text);
  else node.textContent = text;
  $("messages").append(node);
  return node;
}

function showError(text) {
  addMessage("error", text).setAttribute("role", "alert");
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
  view = next;
  $("title").textContent = title;
  $("send").disabled = false;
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

async function openChat(id) {
  const next = newView(id);
  setView(next, chats.find((chat) => chat.id === id)?.title ?? "Chat");
  $("messages").replaceChildren();
  try {
    const chat = await (await api("GET", `/conversations/${encodeURIComponent(id)}`)).json();
    if (view !== next) return; // another chat was opened meanwhile
    $("title").textContent = chat.title;
    $("messages").replaceChildren();
    chat.messages.forEach((message) => addMessage(message.role, message.text));
    scrollDown(true);
  } catch (error) {
    if (view !== next) return;
    handleError(error);
  }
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

// ---------- Sending a message ----------

async function send() {
  const text = $("input").value.trim();
  const current = view;
  if (!text || current.busy) return;

  current.busy = true;
  $("send").disabled = true;
  document.querySelector(".start")?.remove();
  const question = addMessage("user", text);
  const answer = addMessage("model waiting", "");
  $("input").value = "";
  resizeInput();
  scrollDown(true);

  let reply = "";
  let finished = false;
  try {
    const body = { message: text };
    if (current.id) body.conversation_id = current.id;
    const response = await api("POST", "/chat/stream", body);
    for await (const event of readEvents(response)) {
      if (event.name === "conversation") {
        current.newId = JSON.parse(event.data).conversation_id;
      } else if (event.name === "error") {
        throw new ApiError(0, `The reply was cut off and not saved. ${JSON.parse(event.data).detail}`);
      } else if (event.data === "[DONE]") {
        finished = true;
      } else {
        reply += JSON.parse(event.data);
        const follow = nearBottom();
        answer.className = "message model";
        renderMarkdown(answer, reply);
        if (view === current && follow) scrollDown(true);
      }
    }
    if (!finished) throw new ApiError(0, CHAT_CUT_OFF);
    current.id = current.newId; // the chat exists on the server only now
    await loadChats();
    if (view === current) {
      history.replaceState(null, "", `#${current.id}`);
      $("title").textContent = chats.find((chat) => chat.id === current.id)?.title ?? "Chat";
    } else if (view.id === current.id) {
      openChat(current.id); // the user left and came back while the reply was being written
    }
  } catch (error) {
    if (view === current) {
      question.remove();
      answer.remove();
      if (!$("input").value) $("input").value = text; // nothing was saved, so give the message back
      resizeInput();
      handleError(error instanceof ApiError ? error : new ApiError(0, CHAT_CUT_OFF));
    }
  } finally {
    current.busy = false;
    if (view === current) $("send").disabled = false;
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
    if (id) await openChat(id);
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

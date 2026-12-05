import RFB from "../novnc/core/rfb.js";
import KeyTable from "../novnc/core/input/keysym.js";
import keysyms from "../novnc/core/input/keysymdef.js";
import { attachRemoteKeyboard } from "./remote-keyboard.js";

const get = id => document.getElementById(id);
const form = get("account-form");
const selected = new Set();
let state = null;
let rfb = null;
let setupId = null;
let setupConnected = false;
let busy = false;
const keyboard = attachRemoteKeyboard({
  input: get("remote-input"),
  toggle: get("keyboard"),
  extraKeys: get("signin-keys").querySelectorAll("[data-remote-key]"),
  lookup: keysyms.lookup,
  specialKeys: { Backspace: KeyTable.XK_BackSpace, Enter: KeyTable.XK_Return, Tab: KeyTable.XK_Tab },
  getConnection: () => rfb,
});

function message(text = "") {
  get("notice").textContent = text;
  get("notice").hidden = !text;
}

async function request(action, body = {}) {
  if (busy) return;
  busy = true;
  render();
  message();
  try {
    const response = await fetch(action ? `api/${action}` : "api/state", action ? {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    } : {});
    if (!response.ok) throw new Error(await response.text());
    state = await response.json();
    if (action === "add") form.reset();
  } catch (error) {
    message(error.message || "Home Assistant could not be reached.");
  } finally {
    busy = false;
    render();
  }
}

function button(label, action, account) {
  const element = document.createElement("button");
  element.type = "button";
  element.className = "quiet";
  element.textContent = label;
  element.disabled = busy || !!state.room || !!state.setup;
  element.addEventListener("click", () => request(action, { id: account.id }));
  return element;
}

function renderAccounts() {
  const list = get("accounts");
  list.replaceChildren();
  if (!state.accounts.length) {
    const empty = document.createElement("p");
    empty.textContent = "No accounts connected.";
    list.append(empty);
  }
  for (const account of state.accounts) {
    const container = document.createElement("div");
    container.className = "account";
    const label = document.createElement("label");
    label.className = "account-name";
    const check = document.createElement("input");
    check.type = "checkbox";
    check.checked = selected.has(account.id);
    check.disabled = busy || !account.ready || !!state.room || !!state.setup;
    const meta = document.createElement("span");
    const title = document.createElement("strong");
    title.textContent = account.label;
    const source = document.createElement("small");
    source.textContent = state.providers[account.provider] + (account.ready ? "" : " · Sign-in needed");
    meta.append(title, source);
    label.append(check, meta);
    check.addEventListener("change", () => {
      if (check.checked) selected.add(account.id);
      else selected.delete(account.id);
      renderRoom();
    });
    const signIn = button(account.ready ? "Sign in again" : "Sign in", "setup", account);
    const remove = button("Remove", "remove", account);
    container.append(label, signIn, remove);
    list.append(container);
  }
}

function openSetup(id) {
  setupConnected = false;
  keyboard.setEnabled(false);
  get("done").disabled = true;
  get("reconnect").hidden = true;
  const url = new URL(`vnc/${id}`, window.location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const connection = new RFB(get("screen"), url.href);
  rfb = connection;
  connection.scaleViewport = true;
  connection.addEventListener("connect", () => {
    if (rfb !== connection) return;
    setupConnected = true;
    keyboard.setEnabled(!busy);
    get("done").disabled = busy;
    message();
  });
  connection.addEventListener("disconnect", () => {
    if (rfb !== connection) return;
    keyboard.setEnabled(false);
    rfb = null;
    setupConnected = false;
    get("done").disabled = true;
    get("reconnect").hidden = false;
    message("The sign-in browser disconnected.");
  });
}

function renderSetup() {
  get("setup").hidden = !state.setup;
  get("cancel").disabled = busy;
  get("done").disabled = busy || !setupConnected;
  get("reconnect").disabled = busy;
  keyboard.setEnabled(!busy && !!state.setup && setupConnected);
  if (state.setup === setupId) return;
  const old = rfb;
  rfb = null;
  old?.disconnect();
  setupConnected = false;
  setupId = state.setup;
  if (!setupId) return;
  openSetup(setupId);
  get("setup").scrollIntoView({ block: "nearest" });
}

function roomLink() {
  try {
    const value = get("address").value.trim();
    if (!value || /[\s\/:?#@]/.test(value)) return "";
    const url = new URL(`http://${value}:${state.roomPort}/`);
    url.hash = state.room;
    return url.href;
  } catch {
    return "";
  }
}

function renderRoom() {
  const active = !!state.room;
  get("room-status").textContent = active ? (state.mode === "hero" ? "Hero · Open" : "Together · Open") : "";
  get("mode-label").hidden = active;
  get("mode").disabled = busy || !!state.setup;
  get("start").hidden = active;
  get("start").disabled = busy || selected.size < 2 || !!state.setup;
  get("selection-help").hidden = active || selected.size >= 2;
  get("invite").hidden = !active;
  get("stop").disabled = busy;
  if (active) {
    const link = roomLink();
    get("room-link").value = link;
    get("open").toggleAttribute("hidden", !link);
    get("open").href = link;
    get("copy").disabled = !link;
  }
}

function render() {
  if (!state) return;
  for (const id of selected) {
    if (!state.accounts.some(account => account.id === id && account.ready)) selected.delete(id);
  }
  if (!form.provider.options.length) {
    for (const [id, label] of Object.entries(state.providers)) form.provider.add(new Option(label, id));
  }
  for (const element of form.elements) element.disabled = busy || !!state.room || !!state.setup;
  renderAccounts();
  renderSetup();
  renderRoom();
}

get("address").value = location.hostname;
get("address").addEventListener("input", renderRoom);
form.addEventListener("submit", event => {
  event.preventDefault();
  request("add", { label: form.label.value, provider: form.provider.value });
});
get("start").addEventListener("click", () => request("start", { ids: [...selected], mode: get("mode").value }));
get("stop").addEventListener("click", () => request("stop"));
get("cancel").addEventListener("click", () => request("cancel", { id: state.setup }));
get("done").addEventListener("click", () => request("done", { id: state.setup }));
get("reconnect").addEventListener("click", () => {
  if (setupId && !rfb) openSetup(setupId);
});
get("copy").addEventListener("click", async () => {
  const input = get("room-link");
  try {
    await navigator.clipboard.writeText(input.value);
    message("Room link copied.");
  } catch {
    input.focus();
    input.select();
    if (document.execCommand("copy")) message("Room link copied.");
  }
});
request();

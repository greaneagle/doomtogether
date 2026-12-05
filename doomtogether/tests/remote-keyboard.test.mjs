import assert from "node:assert/strict";
import { test } from "node:test";

import { attachRemoteKeyboard } from "../static/remote-keyboard.js";

class Element extends EventTarget {
  value = "";
  dataset = {};
  properties = {};
  setAttribute(name, value) { this.properties[name] = value; }
  setSelectionRange() {}
  focus() { this.dispatchEvent(new Event("focus")); }
  blur() { this.dispatchEvent(new Event("blur")); }

  emit(type, properties = {}) {
    const event = Object.assign(new Event(type, { cancelable: true }), properties);
    this.dispatchEvent(event);
    return event;
  }
}

function setup() {
  const input = new Element();
  const toggle = new Element();
  const tab = new Element();
  tab.dataset.remoteKey = "Tab";
  const sent = [];
  const connection = { sendKey: (...args) => sent.push(args), focusOnClick: true };
  const keyboard = attachRemoteKeyboard({
    input, toggle, extraKeys: [tab], lookup: code => code,
    specialKeys: { Backspace: 0xff08, Enter: 0xff0d, Tab: 0xff09 }, getConnection: () => connection,
  });
  keyboard.setEnabled(true);
  toggle.emit("click");
  return { input, toggle, tab, sent, connection, keyboard };
}

test("forwards mobile input, paste, and backspace without retaining text", () => {
  const { input, sent } = setup();
  input.value += "a@ß";
  input.emit("input");
  assert.deepEqual(sent.splice(0), [[97], [64], [223]]);
  assert.equal(input.value, "_");

  input.value = "";
  input.emit("input");
  assert.deepEqual(sent.splice(0), [[0xff08, "Backspace"]]);
  assert.equal(input.value, "_");
});

test("suppresses unfinished composition and forwards committed Unicode once", async () => {
  const { input, sent } = setup();
  input.value += "é";
  input.emit("input", { isComposing: true });
  assert.deepEqual(sent, []);

  input.emit("compositionend");
  input.emit("input", { isComposing: false });
  await new Promise(resolve => setTimeout(resolve, 5));
  assert.deepEqual(sent, [[233]]);
});

test("special keys and closing the keyboard preserve remote focus", () => {
  const { input, toggle, tab, sent, connection, keyboard } = setup();
  assert.equal(connection.focusOnClick, false);
  assert.equal(toggle.properties["aria-pressed"], "true");
  assert.equal(input.emit("keydown", { key: "Enter" }).defaultPrevented, true);
  assert.equal(tab.emit("pointerdown").defaultPrevented, true);
  tab.emit("click");
  assert.deepEqual(sent, [[0xff0d, "Enter"], [0xff09, "Tab"]]);

  toggle.emit("click");
  assert.equal(input.value, "");
  assert.equal(connection.focusOnClick, true);
  assert.equal(toggle.properties["aria-pressed"], "false");
  keyboard.setEnabled(false);
  assert.equal(toggle.disabled, true);
});

const sentinel = "_";

export function attachRemoteKeyboard({ input, toggle, extraKeys, lookup, specialKeys, getConnection }) {
  let focusedConnection = null;
  let compositionTimer;

  function reset() {
    input.value = sentinel;
    input.setSelectionRange(sentinel.length, sentinel.length);
  }

  function sendSpecial(key) {
    if (!input.disabled) getConnection()?.sendKey(specialKeys[key], key);
  }

  function flush() {
    if (input.disabled || !focusedConnection) return;
    const value = input.value;
    if (value === sentinel) return;
    if (!value) {
      sendSpecial("Backspace");
    } else {
      const typed = value.startsWith(sentinel) ? value.slice(sentinel.length) : value;
      for (const character of typed) {
        focusedConnection.sendKey(lookup(character.codePointAt(0)));
      }
    }
    reset();
  }

  toggle.addEventListener("pointerdown", event => {
    if (focusedConnection) event.preventDefault();
  });
  toggle.addEventListener("click", () => {
    if (focusedConnection) input.blur();
    else {
      reset();
      input.focus();
    }
  });
  input.addEventListener("focus", () => {
    focusedConnection = getConnection();
    if (focusedConnection) focusedConnection.focusOnClick = false;
    toggle.textContent = "Hide keyboard";
    toggle.setAttribute("aria-pressed", "true");
  });
  input.addEventListener("blur", () => {
    clearTimeout(compositionTimer);
    if (focusedConnection) focusedConnection.focusOnClick = true;
    focusedConnection = null;
    input.value = "";
    toggle.textContent = "Keyboard";
    toggle.setAttribute("aria-pressed", "false");
  });
  input.addEventListener("input", event => {
    if (!event.isComposing) flush();
  });
  input.addEventListener("compositionend", () => {
    clearTimeout(compositionTimer);
    compositionTimer = setTimeout(flush, 0);
  });
  input.addEventListener("keydown", event => {
    if (event.isComposing || !["Tab", "Enter", "Backspace"].includes(event.key)) return;
    event.preventDefault();
    sendSpecial(event.key);
  });
  for (const button of extraKeys) {
    button.addEventListener("pointerdown", event => {
      if (focusedConnection) event.preventDefault();
    });
    button.addEventListener("click", () => sendSpecial(button.dataset.remoteKey));
  }

  return {
    setEnabled(enabled) {
      if (!enabled && focusedConnection) input.blur();
      input.disabled = toggle.disabled = !enabled;
      for (const button of extraKeys) button.disabled = !enabled;
    },
  };
}

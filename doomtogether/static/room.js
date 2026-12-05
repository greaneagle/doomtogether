const get = id => document.getElementById(id);
const video = get("stream");
const key = location.hash.slice(1);
const memberKey = "doomtogether:" + key;
const random = new Uint8Array(16);
crypto.getRandomValues(random);
const member = sessionStorage.getItem(memberKey) ||
  Array.from(random, value => value.toString(16).padStart(2, "0")).join("");
sessionStorage.setItem(memberKey, member);

let socket;
let peer;
let retry;
let mediaTimer;
let state = null;
let live = false;
let startY = null;
let attempts = 0;
const selected = new Set();
let choiceSignature = '';

function show(text) {
  get("status").textContent = text;
  get("status").hidden = !text;
  get("overlay").hidden = !text && get("first").hidden && get("feed-picker").hidden;
}

function renderChoices(choices, maxChoices) {
  const available = new Set(choices.map(feed => feed.id));
  for (const id of selected) if (!available.has(id)) selected.delete(id);
  const control = get("feed-options");
  const signature = JSON.stringify([choices, maxChoices]);
  if (signature !== choiceSignature) {
    choiceSignature = signature;
    for (const label of control.querySelectorAll("label")) label.remove();
    for (const feed of choices) {
      const row = document.createElement("label");
      const check = document.createElement("input");
      check.type = "checkbox";
      check.value = feed.id;
      check.checked = selected.has(feed.id);
      const text = document.createElement("span");
      text.textContent = `${feed.label} · ${feed.provider}`;
      row.append(check, text);
      control.append(row);
    }
  }
  for (const input of control.querySelectorAll("input")) {
    input.disabled = !input.checked && selected.size >= maxChoices;
  }
  get("choose").disabled = !live || !selected.size || selected.size > maxChoices;
}

function render() {
  const hero = state?.mode === "hero";
  const ready = Boolean(state?.canMove && !state.busy && live);
  const choosing = hero && !state.selected;
  get("room-name").textContent = hero ? "Hero" : "DoomTogether";
  get("people").textContent = state ? `${state.viewers}/2` : "";
  get("feed-picker").hidden = !choosing;
  if (choosing) renderChoices(state.choices, state.maxChoices);
  get("first").hidden = !(ready && state.position === 0);
  get("back").disabled = !ready || state.position < 2;
  get("next").disabled = !ready || state.position === 0;
  get("share").hidden = !hero;
  get("share").disabled = !ready || !state.position;
  get("account").textContent = state?.shared ? "Shared with you" : state?.account || "";
  get("source").textContent = state?.provider || "";
  const pending = state?.pendingShares;
  const shareStatus = state?.notice || (pending ? `${pending} queued ${pending === 1 ? "share" : "shares"}` : "");
  get("share-status").textContent = shareStatus;
  get("share-status").hidden = !shareStatus;
  if (!live || !state) show("Connecting…");
  else if (choosing) show("");
  else if (!hero && state.viewers < 2) show("Waiting for the other phone…");
  else if (!state.canMove) show("Connecting the streams…");
  else if (state.busy) show("Loading…");
  else if (state.error) show(state.error);
  else if (!state.position && !hero) show("Both phones are connected.");
  else show("");
}

function send(data) {
  if (socket?.readyState === WebSocket.OPEN) socket.send(JSON.stringify(data));
}

function move(direction) {
  if (!live || !state?.canMove || state.busy ||
      (direction < 0 && state.position < 2)) return;
  send({ type: "move", direction, revision: state.revision });
}

async function offer(connection, channel) {
  connection.addTransceiver("video", { direction: "recvonly" });
  connection.addTransceiver("audio", { direction: "recvonly" });
  await connection.setLocalDescription(await connection.createOffer());
  if (connection.iceGatheringState !== "complete") {
    await new Promise(resolve => {
      const finish = () => {
        connection.removeEventListener("icegatheringstatechange", check);
        clearTimeout(timeout);
        resolve();
      };
      const check = () => {
        if (connection.iceGatheringState === "complete") finish();
      };
      const timeout = setTimeout(finish, 2500);
      connection.addEventListener("icegatheringstatechange", check);
      check();
    });
  }
  if (channel.readyState === WebSocket.OPEN) {
    channel.send(JSON.stringify({ type: "offer", sdp: connection.localDescription.sdp }));
  }
}

function connect() {
  if (!key || !window.RTCPeerConnection) {
    show(key ? "This browser cannot play the room stream." : "Open an invite link to join.");
    return;
  }
  live = false;
  state = null;
  render();
  const url = new URL("ws", location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  url.hash = "";
  const channel = new WebSocket(url);
  socket = channel;
  const connection = new RTCPeerConnection({ iceServers: [] });
  peer = connection;
  const stream = new MediaStream();
  video.srcObject = stream;
  connection.ontrack = event => {
    stream.addTrack(event.track);
    video.play().catch(() => {});
  };
  mediaTimer = setTimeout(() => channel.close(), 12000);
  connection.onconnectionstatechange = () => {
    if (peer !== connection) return;
    if (connection.connectionState === "connected") {
      clearTimeout(mediaTimer);
      live = true;
      attempts = 0;
      render();
    } else if (connection.connectionState === "disconnected") {
      live = false;
      clearTimeout(mediaTimer);
      mediaTimer = setTimeout(() => channel.close(), 5000);
      render();
    } else if (connection.connectionState === "failed") {
      channel.close();
    }
  };
  channel.onopen = async () => {
    channel.send(JSON.stringify({ key, member }));
    try {
      await offer(connection, channel);
    } catch {
      channel.close();
    }
  };
  channel.onmessage = async event => {
    const data = JSON.parse(event.data);
    if (data.type === "state") {
      state = data;
      render();
    } else if (data.type === "answer") {
      try {
        await connection.setRemoteDescription(data);
      } catch {
        channel.close();
      }
    }
  };
  channel.onclose = event => {
    if (socket !== channel) return;
    clearTimeout(mediaTimer);
    peer = null;
    connection.close();
    live = false;
    state = null;
    render();
    const errors = {
      4000: "Room closed.",
      4001: "Room unavailable. Ask for a new invite link.",
      4002: "Both spots in this room are taken.",
      4003: "This room was opened in another tab.",
      4004: "Playback unavailable.",
    };
    if (errors[event.code]) show(errors[event.code]);
    else {
      show("Reconnecting…");
      retry = setTimeout(connect, Math.min(8000, 500 * 2 ** attempts++));
    }
  };
}

get("feed-picker").addEventListener("change", event => {
  const input = event.target;
  if (input.checked) selected.add(input.value);
  else selected.delete(input.value);
  renderChoices(state.choices, state.maxChoices);
});
get("feed-picker").addEventListener("submit", event => {
  event.preventDefault();
  send({ type: "select", ids: [...selected] });
});
get("share").addEventListener("click", () => send({ type: "share", revision: state.revision }));
get("first").addEventListener("click", () => move(1));
get("next").addEventListener("click", () => move(1));
get("back").addEventListener("click", () => move(-1));
get("sound").addEventListener("click", () => {
  video.muted = !video.muted;
  get("sound").textContent = video.muted ? "Sound off" : "Sound on";
  get("sound").setAttribute("aria-pressed", String(!video.muted));
  video.play().catch(() => {});
});
get("swipe").addEventListener("pointerdown", event => {
  startY = event.clientY;
  event.currentTarget.setPointerCapture(event.pointerId);
});
get("swipe").addEventListener("pointercancel", () => { startY = null; });
get("swipe").addEventListener("pointerup", event => {
  if (startY === null) return;
  const delta = event.clientY - startY;
  startY = null;
  if (Math.abs(delta) >= 44) move(delta < 0 ? 1 : -1);
});
document.addEventListener("keydown", event => {
  if (event.repeat || !["ArrowUp", "ArrowDown"].includes(event.key)) return;
  event.preventDefault();
  move(event.key === "ArrowDown" ? 1 : -1);
});
window.addEventListener("pagehide", () => {
  clearTimeout(retry);
  clearTimeout(mediaTimer);
  const channel = socket;
  socket = null;
  channel?.close();
  peer?.close();
});
window.addEventListener("pageshow", event => { if (event.persisted) connect(); });
connect();

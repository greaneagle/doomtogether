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

function show(text) {
  get("status").textContent = text;
  get("status").hidden = !text;
  get("overlay").hidden = !text && get("first").hidden;
}

function render() {
  const ready = state && state.ready === 2 && !state.busy && live;
  get("people").textContent = state ? `${state.viewers}/2` : "";
  get("first").hidden = !(ready && state.position === 0);
  get("back").disabled = !ready || state.position < 2;
  get("next").disabled = !ready || state.position === 0;
  get("account").textContent = state?.account || "";
  get("source").textContent = state?.provider || "";
  if (!live || !state) show("Connecting…");
  else if (state.viewers < 2) show("Waiting for the other phone…");
  else if (state.ready < 2) show("Connecting the streams…");
  else if (state.busy) show("Loading…");
  else if (state.error) show(state.error);
  else if (!state.position) show("Both phones are connected.");
  else show("");
}

function move(direction) {
  if (socket?.readyState !== WebSocket.OPEN || !live || !state || state.busy ||
      state.ready !== 2 || (direction < 0 && state.position < 2)) return;
  socket.send(JSON.stringify({ type: "move", direction, revision: state.revision }));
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

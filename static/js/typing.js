"use strict";

// Only publish activity heartbeats, never the draft or secret-action input.
const typingState = {
    chat: new Map(), action: new Map(), lastSent: { chat: -Infinity, action: -Infinity },
    activePlayer: null,
};
const typingTimeout = 4000;

function reportTyping(channel) {
    const input = channel === "chat" ? elements.chatInput : elements.actionInput;
    if (!clientSession.authenticated || clientSession.ws?.readyState !== WebSocket.OPEN ||
        input.disabled || !input.value.trim()) return;
    if (channel === "action" && !Number.isInteger(clientSession.roundNumber)) return;
    const now = Date.now();
    if (now - typingState.lastSent[channel] < 1500) return;
    const data = { channel };
    if (channel === "action") data.round_number = clientSession.roundNumber;
    if (send("typing", data)) typingState.lastSent[channel] = now;
}

function renderTyping(channel) {
    const indicator = document.getElementById(`${channel}-typing`);
    const names = [...typingState[channel].keys()];
    const text = names.length === 0 ? "" : names.length === 1 ? `${names[0]} is typing…`
        : names.length === 2 ? `${names.join(" and ")} are typing…`
            : `${names.slice(0, 2).join(", ")} and ${names.length - 2} other${names.length === 3 ? "" : "s"} are typing…`;
    if (indicator.textContent !== text) indicator.textContent = text;
    indicator.hidden = !text;
}

function clearTyping(channel, name) {
    const entries = typingState[channel];
    if (name === undefined) {
        for (const timer of entries.values()) clearTimeout(timer);
        entries.clear();
    } else if (entries.has(name)) {
        clearTimeout(entries.get(name));
        entries.delete(name);
    }
    renderTyping(channel);
}

function setTypingTurn(name = null) {
    if (typingState.activePlayer !== name) clearTyping("action");
    typingState.activePlayer = name;
    typingState.lastSent.action = -Infinity;
}

function receiveTyping(payload) {
    const { channel, name } = payload;
    if (!["chat", "action"].includes(channel) || typeof name !== "string" || !name ||
        name === clientSession.savedAuth?.name) return;
    if (channel === "action" && (name !== typingState.activePlayer ||
        payload.round_number !== clientSession.roundNumber || !elements.actionInput.disabled)) return;
    const entries = typingState[channel];
    if (entries.has(name)) clearTimeout(entries.get(name));
    entries.set(name, setTimeout(() => clearTyping(channel, name), typingTimeout));
    renderTyping(channel);
}

function pruneTyping(players) {
    const connected = new Set(players.filter(player => player.connected).map(player => player.name));
    for (const channel of ["chat", "action"]) {
        for (const name of typingState[channel].keys()) {
            if (!connected.has(name)) clearTyping(channel, name);
        }
    }
}

function resetTyping() {
    clearTyping("chat");
    clearTyping("action");
    typingState.activePlayer = null;
    typingState.lastSent.chat = typingState.lastSent.action = -Infinity;
}

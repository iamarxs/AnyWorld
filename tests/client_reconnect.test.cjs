const assert = require("node:assert/strict");
const { test } = require("node:test");
const { readFileSync } = require("node:fs");
const { randomUUID, pbkdf2Sync, webcrypto } = require("node:crypto");
const vm = require("node:vm");
const path = require("node:path");

const source = ["state", "identity", "typing", "rendering", "transport", "accessibility", "journal", "scenarios", "app"]
    .map((name) => readFileSync(path.join(__dirname, `../static/js/${name}.js`), "utf8"))
    .join("\n");

function storage() {
    const values = new Map();
    return {
        getItem: (key) => values.get(key) ?? null,
        setItem: (key, value) => values.set(key, value),
    };
}

// Run the real client script with isolated browser surfaces; no server or inference.
function browser(localStorage = storage(), sessionStorage = storage()) {
    const nodes = new Map();
    const downloads = [];
    const blobs = [];
    let createdId = 0;
    function node(id) {
        if (!nodes.has(id)) nodes.set(id, {
            hidden: id === "grid-container", disabled: false, value: "", textContent: "",
            dataset: {}, style: {}, children: [], listeners: {},
            classList: { add() {}, remove() {} },
            addEventListener(type, callback) { this.listeners[type] = callback; },
            querySelector() { return node("button"); },
            querySelectorAll() { return []; },
            append(...children) { this.children.push(...children); },
            appendChild() {}, replaceChildren(...children) { this.children = children; },
            focus() {}, after() {},
            reset() { this.resetCalled = true; },
            click() { downloads.push({ href: this.href, download: this.download }); },
            setAttribute() {}, getClientRects() { return [1]; }, contains() { return false; },
        });
        return nodes.get(id);
    }
    const sockets = [];
    class Socket {
        static CONNECTING = 0;
        static OPEN = 1;
        static CLOSING = 2;
        constructor(url) {
            this.url = url;
            this.readyState = 0;
            this.listeners = {};
            this.sent = [];
            sockets.push(this);
        }
        addEventListener(type, callback) { this.listeners[type] = callback; }
        open() { this.readyState = 1; this.listeners.open(); }
        send(data) { this.sent.push(JSON.parse(data)); }
        close(code = 1006) { this.readyState = 3; this.listeners.close?.({ code }); }
        receive(type, payload) { this.listeners.message({ data: JSON.stringify({ type, payload }) }); }
    }
    const timers = new Map();
    let timerId = 0;
    const setTimeout = (callback, delay) => {
        timers.set(++timerId, { callback, delay });
        return timerId;
    };
    const clearTimeout = (id) => timers.delete(id);
    const window = {
        location: { protocol: "https:", host: "game.test:4141" },
        crypto: { randomUUID, subtle: webcrypto.subtle }, localStorage, sessionStorage, setTimeout,
        confirm: () => true,
    };
    const runtime = {
        window, sessionStorage, WebSocket: Socket, setTimeout, clearTimeout, console, Blob, TextEncoder,
        URL: { createObjectURL(blob) { blobs.push(blob); return "blob:test"; }, revokeObjectURL() {} },
        MutationObserver: class { observe() {} },
        document: { getElementById: node, createElement: (tag) => node(`${tag}-${++createdId}`), listeners: {},
            createDocumentFragment: () => node("fragment"),
            addEventListener(type, callback) { this.listeners[type] = callback; } },
    };
    vm.runInNewContext(source, runtime);
    return {
        runtime, downloads, blobs,
        session: vm.runInNewContext("clientSession", runtime),
        runTimer(delay) {
            const found = [...timers.entries()].find(([, timer]) => timer.delay === delay);
            assert.ok(found, `Expected a timer at ${delay} ms`);
            timers.delete(found[0]);
            found[1].callback();
        },
        sockets, node, localStorage, sessionStorage,
        async login(name = "Arxs", password = "party-password") {
            node("name-input").value = name;
            node("password-input").value = password;
            await node("login-form").listeners.submit({ preventDefault() {} });
        },
        accept(socket = sockets.at(-1), name = "Arxs", token = "private-token",
            isHost = false, state = "ACTIVE_TURN") {
            socket.receive("auth_ok", {
                name, reconnect_token: token, is_host: isHost, state,
                players: [], player_order: [],
            });
        },
        reconnect() {
            const timer = [...timers.values()].find(({ delay }) => delay >= 800 && delay <= 1200);
            assert.ok(timer, "A reconnect should be scheduled");
            timer.callback();
            return sockets.at(-1);
        },
    };
}

async function joined(local, session) {
    const tab = browser(local, session);
    tab.sockets[0].open();
    await tab.login();
    tab.accept();
    return tab;
}

test("turn sound plays once per own live turn and can be muted persistently", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    let played = 0;
    tab.runtime.AudioContext = class {
        state = "running";
        currentTime = 0;
        createOscillator() {
            return { frequency: {}, connect: target => target, start: () => played++, stop() {} };
        }
        createGain() {
            return { connect() {}, gain: { setValueAtTime() {}, linearRampToValueAtTime() {},
                exponentialRampToValueAtTime() {} } };
        }
    };
    tab.runtime.document.listeners.click();
    const checkbox = tab.node("turn-sound");
    assert.equal(checkbox.checked, true);
    const ownTurn = round_number => ({ round_number, active_player_id: tab.session.clientId });
    socket.receive("turn_directive", { round_number: 1, active_player_id: "other" });
    assert.equal(played, 0);
    tab.runtime.handleMessage({ type: "turn_directive", payload: ownTurn(1) }, true);
    assert.equal(played, 0);
    socket.receive("turn_directive", ownTurn(1));
    socket.receive("turn_directive", ownTurn(1));
    assert.equal(played, 1);
    checkbox.checked = false;
    checkbox.listeners.change();
    socket.receive("turn_directive", ownTurn(2));
    assert.equal(played, 1);
    assert.equal(browser(tab.localStorage).node("turn-sound").checked, false);
    checkbox.checked = true;
    checkbox.listeners.change();
    socket.receive("turn_directive", ownTurn(3));
    assert.equal(played, 2);
    socket.receive("auth_ok", { name: "Arxs", reconnect_token: "private-token",
        state: "ACTIVE_TURN", session_id: "new-game", players: [], player_order: [], ...ownTurn(1) });
    assert.equal(played, 2, "Snapshots stay silent");
    socket.receive("turn_directive", ownTurn(3));
    assert.equal(played, 3, "A new game resets round deduplication");
});

test("typing events are throttled and send no draft or secret text", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    socket.receive("turn_directive", { round_number: 1,
        active_player_id: socket.url.split("/").at(-1), active_player_name: "Arxs" });
    const chat = tab.node("chat-input");
    chat.value = "Private draft";
    chat.listeners.input();
    chat.listeners.input();
    const action = tab.node("action-input");
    action.value = "Waiting at gate";
    action.listeners.input();
    const secret = tab.node("secret-action-input");
    secret.value = "Hidden plan";
    secret.listeners.input();
    assert.deepEqual(socket.sent.filter(event => event.event_type === "typing"), [
        { event_type: "typing", data: { channel: "chat" } },
        { event_type: "typing", data: { channel: "action", round_number: 1 } },
    ]);
    socket.receive("turn_directive", { round_number: 1,
        active_player_id: "other", active_player_name: "Eska" });
    action.listeners.input();
    assert.equal(socket.sent.filter(event => event.event_type === "typing").length, 2);
});

test("typing indicators expire, clear on submissions and ignore stale action turns", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    const chat = tab.node("chat-typing");
    const action = tab.node("action-typing");
    socket.receive("typing", { name: "Eska", channel: "chat" });
    assert.match(chat.textContent, /Eska is typing/);
    socket.receive("typing", { name: "Mira", channel: "chat" });
    assert.match(chat.textContent, /Eska and Mira are typing/);
    socket.receive("chat_echo", { name: "Eska", chat: "Hello" });
    assert.match(chat.textContent, /Mira is typing/);
    tab.runTimer(4000);
    assert.equal(chat.hidden, true);
    socket.receive("turn_directive", { round_number: 2, active_player_id: "other", active_player_name: "Eska" });
    socket.receive("typing", { name: "Eska", channel: "action", round_number: 1 });
    assert.equal(action.hidden, true);
    socket.receive("typing", { name: "Eska", channel: "action", round_number: 2 });
    assert.match(action.textContent, /Eska is typing/);
    socket.receive("action_echo", { round_number: 2, player_name: "Eska", action: "Wait" });
    assert.equal(action.hidden, true);
    socket.receive("typing", { name: "Eska", channel: "action", round_number: 2 });
    assert.equal(action.hidden, true);
    socket.receive("typing", { name: "Eska", channel: "chat" });
    socket.close();
    assert.equal(chat.hidden, true);
    assert.equal(action.hidden, true);
});

function usageText(tab) {
    function collect(entry) {
        return [entry.textContent, ...entry.children.map(collect)].filter(Boolean).join("\n");
    }
    return collect(tab.node("token-details"));
}

test("host statistics identify the measured round and separate inference from other work", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    tab.accept(socket, "Arxs", "private-token", true);
    tab.session.roundNumber = 13;
    socket.receive("token_usage", {
        round_number: 12, round_work_seconds: 88, round_failures: 0,
        retained_context_tokens: 5000, context_window_size: 32000,
        round: { attempts: 5, errors: 1, retries: 1, latency_seconds: 70, total_tokens: null },
        game: { total_tokens: 12345 },
        round_by_kind: {
            dice: { attempts: 1, latency_seconds: 8, total_tokens: 100 },
            dice_audit: { attempts: 1, latency_seconds: 12, total_tokens: 200 },
            round: { attempts: 2, latency_seconds: 35, total_tokens: null },
            event_audit: { attempts: 1, latency_seconds: 15, total_tokens: 300 },
        },
    });
    const details = usageText(tab);
    assert.match(details, /Latest reported round: 12/);
    assert.match(details, /Inference attempts: 5 \| Errors: 1 \| Retries: 1/);
    assert.match(details, /Dice planning\n1\n8\.00 s\n100/);
    assert.match(details, /Dice audit\n1\n12\.00 s\n200/);
    assert.match(details, /Narrative generation\n2\n35\.00 s\nunknown/);
    assert.match(details, /Event audit\n1\n15\.00 s\n300/);
    assert.match(details, /Inference request time: 70\.00 s/);
    assert.match(details, /Other round processing: 18\.00 s/);
    assert.match(details, /Total round work: 88\.00 s/);
    assert.match(details, /Round tokens: unknown/);
    assert.doesNotMatch(details, /Latest reported round: 13/);
});

test("usage panel does not display private phases to players or invent missing timings", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    const usage = {
        round_number: 12, round: { attempts: 1 }, game: {},
        round_by_kind: { summary_audit: { attempts: 1 } },
    };
    socket.receive("token_usage", usage);
    assert.match(usageText(tab), /Latest reported round: 12/);
    assert.doesNotMatch(usageText(tab), /Summary audit|Other round processing/);
    tab.accept(socket, "Arxs", "private-token", true);
    socket.receive("token_usage", usage);
    assert.match(usageText(tab), /Summary audit\n1\nunknown\nunknown/);
    assert.match(usageText(tab), /Other round processing: unknown/);
    assert.match(usageText(tab), /Total round work: unknown/);
    socket.receive("token_usage", { round_number: null, game: { total_tokens: 100 } });
    assert.match(usageText(tab), /No action round reported/);
    assert.match(usageText(tab), /Game tokens: 100/);
    assert.doesNotMatch(usageText(tab), /Round tokens:|Summary audit|Total round work/);
});

test("secret drafts submit together and private replay has its own deduplication", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    socket.receive("auth_ok", { name: "Arxs", reconnect_token: "private-token", state: "ACTIVE_TURN",
        session_id: "secret-game", secret_actions_enabled: true, round_number: 1,
        active_player_id: socket.url.split("/").at(-1), players: [], player_order: [] });
    assert.equal(tab.node("secret-action-controls").hidden, false);
    tab.node("secret-action-input").value = "Pocket the key";
    const before = socket.sent.length;
    tab.node("input-pane").listeners.submit({ preventDefault() {} });
    assert.equal(socket.sent.length, before, "A regular action is mandatory");
    tab.node("action-input").value = "Wait";
    tab.node("input-pane").listeners.submit({ preventDefault() {} });
    const pair = socket.sent.at(-1).data;
    assert.equal(pair.secret_action, "Pocket the key");
    assert.equal(tab.node("secret-action-input").value, pair.secret_action);
    socket.receive("action_accepted", pair);
    assert.equal(tab.node("secret-action-input").value, "");
    const shown = [];
    tab.runtime.appendText = (container, text) => shown.push(text);
    const event = { type: "secret_result", payload: { session_id: "secret-game", event_id: 1,
        round_number: 1, action: "Pocket the key", resolution: "You have the key", dice_result: 73 } };
    socket.receive(event.type, event.payload);
    socket.receive("private_journal_page", { session_id: "secret-game", events: [event], cursor: 1 });
    assert.equal(shown.length, 1);
    assert.match(shown[0], /73\/100/);
    assert.equal(vm.runInContext("clientSession.cursor", tab.runtime), 0);
});

test("action controls stay disabled when another player owns the turn", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    socket.receive("auth_ok", { name: "Arxs", reconnect_token: "private-token", state: "ACTIVE_TURN",
        session_id: "secret-game", secret_actions_enabled: true, round_number: 1,
        active_player_id: "another-player", players: [], player_order: [] });
    assert.equal(tab.node("action-input").disabled, true);
    assert.equal(tab.node("secret-action-input").disabled, true);
    assert.equal(tab.node("button").disabled, true);
});

test("private History uses owner paging while export remains public", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    tab.node("private-history").checked = true;
    tab.node("private-history").listeners.change();
    assert.equal(socket.sent.at(-1).event_type, "private_journal_request");
    assert.equal(socket.sent.at(-1).data.mode, "history");
    socket.receive("private_journal_page", { events: [{ type: "secret_result",
        payload: { action: "Take key", resolution: "Key hidden" } }], mode: "history",
        cursor: 100, has_more: true });
    assert.equal(tab.node("history-next").disabled, false);
    tab.node("history-next").listeners.click();
    assert.equal(socket.sent.at(-1).event_type, "private_journal_request");
    assert.equal(socket.sent.at(-1).data.after, 100);
    tab.node("history-export").listeners.click();
    assert.equal(socket.sent.at(-1).event_type, "journal_request");
    assert.equal(socket.sent.at(-1).data.mode, "export");
});

test("identity changes clear private drafts and private rendering within the same game", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    const auth = { name: "Arxs", reconnect_token: "token", state: "ACTIVE_TURN",
        session_id: "same-game", secret_actions_enabled: true, round_number: 1,
        players: [], player_order: [] };
    socket.receive("auth_ok", { ...auth, client_id: "owner-one" });
    tab.node("action-input").value = "Wait";
    tab.node("secret-action-input").value = "Private draft";
    socket.receive("secret_result", { session_id: "same-game", event_id: 1,
        round_number: 1, action: "A private attempt", resolution: "A private result" });
    socket.receive("auth_ok", { ...auth, client_id: "owner-two" });
    assert.equal(tab.node("action-input").value, "");
    assert.equal(tab.node("secret-action-input").value, "");
    assert.equal(vm.runInContext("clientSession.privateCursor", tab.runtime), 0);
    assert.equal(vm.runInContext("clientSession.renderedSecrets.size", tab.runtime), 0);
});

test("reconnect clears an unaccepted pair from an earlier round", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    const auth = { name: "Arxs", reconnect_token: "token", state: "ACTIVE_TURN",
        session_id: "same-game", secret_actions_enabled: true, round_number: 1,
        active_player_id: socket.url.split("/").at(-1), players: [], player_order: [] };
    socket.receive("auth_ok", auth);
    tab.node("action-input").value = "Wait";
    tab.node("secret-action-input").value = "Take key";
    tab.node("input-pane").listeners.submit({ preventDefault() {} });
    socket.receive("auth_ok", { ...auth, round_number: 2 });
    assert.equal(tab.node("action-input").value, "");
    assert.equal(tab.node("secret-action-input").value, "");
    assert.equal(vm.runInContext("clientSession.pendingAction", tab.runtime), null);
});

test("private replay resumes a rate-limited page independently of public replay", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    let rendered = 0;
    tab.runtime.appendText = () => { rendered++; };
    socket.receive("auth_ok", { name: "Arxs", reconnect_token: "token", state: "ACTIVE_TURN",
        session_id: "private-pages", latest_private_event_id: 3205, latest_event_id: 0,
        players: [], player_order: [] });
    for (let after = 0; after < 3205; after += 100) {
        const request = socket.sent.at(-1);
        assert.equal(request.event_type, "private_journal_request");
        assert.equal(request.data.after, after);
        if (after === 3100) {
            socket.receive("error", { code: "journal_rate_limited", request: request.data,
                request_event_type: "private_journal_request", retry_after_seconds: 1 });
            tab.runTimer(1050);
            assert.deepEqual(socket.sent.at(-1), request);
        }
        const cursor = Math.min(after + 100, 3205);
        socket.receive("private_journal_page", { session_id: "private-pages", mode: "replay",
            cursor, has_more: cursor < 3205, events: Array.from({length: cursor - after}, (_, n) => ({
                type: "secret_result", payload: { event_id: after + n + 1, round_number: after + n + 1,
                    action: "A private action", resolution: "A private result" },
            })) });
    }
    assert.equal(rendered, 3205);
    assert.equal(tab.session.privateCursor, 3205);
    assert.equal(tab.session.cursor, 0);
});

test("same-tab disconnect automatically reuses authenticated credentials", async () => {
    const tab = await joined();
    const first = tab.sockets[0];
    assert.match(first.url, /^wss:\/\/game\.test:4141\/ws\/[0-9a-f-]{36}$/);
    first.close();
    const next = tab.reconnect();
    assert.equal(next.url, first.url);
    next.open();
    assert.equal(next.sent[0].data.reconnect_token, "private-token");
    assert.equal(next.sent[0].data.password_digest, first.sent[0].data.password_digest);
    assert.equal(tab.node("chat-input").disabled, true);
    tab.accept(next);
    assert.equal(tab.node("login-modal").hidden, true);
    assert.equal(tab.node("chat-input").disabled, false);
});

test("replacement requires explicit reclaim and authentication rejection stops retries", async () => {
    const tab = await joined();
    tab.sockets[0].close(4001);
    assert.equal(tab.node("reclaim-button").hidden, false);
    assert.throws(() => tab.reconnect(), /reconnect should be scheduled/);
    tab.node("reclaim-button").listeners.click();
    assert.equal(tab.sockets.length, 2);
    const reclaimed = tab.sockets.at(-1);
    reclaimed.open();
    reclaimed.close(1008);
    assert.equal(tab.node("login-modal").hidden, false);
    assert.equal(JSON.parse(tab.sessionStorage.getItem("artificialDungeonAuth")), null);
});

test("draft survives a lost acknowledgment and only its scoped ID clears it", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    socket.receive("auth_ok", { name: "Arxs", reconnect_token: "private-token", state: "ACTIVE_TURN",
        session_id: "session-a", round_number: 1, active_player_id: socket.url.split("/").at(-1),
        player_order: [], players: [] });
    tab.node("action-input").value = "Wait at the gate";
    tab.node("input-pane").listeners.submit({ preventDefault() {} });
    const sent = socket.sent.at(-1).data;
    assert.equal(sent.session_id, "session-a");
    assert.equal(tab.node("action-input").value, sent.action);
    socket.receive("action_accepted", { ...sent, round_number: 2 });
    assert.equal(tab.node("action-input").value, sent.action);
    socket.close();
    const next = tab.reconnect();
    next.open();
    next.receive("auth_ok", { name: "Arxs", reconnect_token: "private-token", state: "ACTIVE_TURN",
        session_id: "session-a", round_number: 1, active_player_id: socket.url.split("/").at(-1),
        player_order: [], players: [] });
    assert.equal(next.sent.at(-1).data.action_id, sent.action_id);
    next.receive("action_accepted", sent);
    assert.equal(tab.node("action-input").value, "");
});

test("scoped action rejection reenables the paired drafts without losing their submission ID", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    socket.receive("auth_ok", { name: "Arxs", reconnect_token: "private-token", state: "ACTIVE_TURN",
        session_id: "session-a", round_number: 1, active_player_id: socket.url.split("/").at(-1),
        secret_actions_enabled: true, player_order: [], players: [] });
    const action = tab.node("action-input");
    const secret = tab.node("secret-action-input");
    action.value = "Wait at the gate";
    secret.value = "Pocket the key";
    tab.node("input-pane").listeners.submit({ preventDefault() {} });
    const sent = socket.sent.at(-1).data;
    const rejection = { code: "action_rejected", msg: "Message rate exceeded; please wait.",
        action_id: sent.action_id, session_id: sent.session_id, round_number: sent.round_number,
        can_resubmit: true };
    assert.equal(action.disabled, true);
    socket.receive("error", { ...rejection, action_id: "other" });
    socket.receive("error", { ...rejection, round_number: 2 });
    socket.receive("error", { ...rejection, can_resubmit: false });
    assert.equal(action.disabled, true);
    socket.receive("error", rejection);
    assert.equal(action.disabled, false);
    assert.equal(secret.disabled, false);
    assert.equal(action.value, sent.action);
    assert.equal(secret.value, sent.secret_action);
    tab.node("input-pane").listeners.submit({ preventDefault() {} });
    assert.equal(socket.sent.at(-1).data.action_id, sent.action_id);
    socket.receive("action_accepted", sent);
    socket.receive("error", rejection);
    assert.equal(action.disabled, true);
    assert.equal(action.value, "");
    assert.equal(secret.value, "");
});

test("ordered replay renders missed outcomes and public dice once despite live duplicates", async () => {
    const tab = await joined();
    const shown = [];
    tab.runtime.appendState = (text, round) => shown.push(["state", round, text]);
    tab.runtime.appendText = (container, text) => { shown.push(["text", text]); return { dataset: {} }; };
    const outcome = { session_id: "session-a", event_id: 2, round_number: 1,
        global_narrative: "Gate opens", player_resolutions: { Arxs: "Entered" }, dice_results: { Arxs: 42 } };
    tab.sockets[0].receive("auth_ok", { name: "Arxs", reconnect_token: "private-token",
        state: "ACTIVE_TURN", session_id: "session-a", latest_event_id: 3, round_number: 2,
        latest_round: outcome, players: [], player_order: [] });
    assert.equal(tab.sockets[0].sent.at(-1).event_type, "journal_request");
    const next = { ...outcome, event_id: 4, round_number: 2, global_narrative: "Entered courtyard" };
    tab.sockets[0].receive("state_update", next);
    tab.sockets[0].receive("journal_page", { session_id: "session-a", mode: "replay", cursor: 3,
        has_more: false, events: [{ type: "state_update", payload: outcome }] });
    tab.sockets[0].receive("state_update", next);
    tab.sockets[0].receive("state_update", outcome);
    assert.deepEqual(shown.filter((entry) => entry[0] === "state").map((entry) => entry[1]), [1, 2]);
    assert.equal(shown.filter((entry) => entry[1] === "🎲 Arxs rolled 42/100").length, 2);
});

test("incoming chat preserves action focus and does not pull a reader to the bottom", async () => {
    const tab = await joined();
    let focused = 0;
    tab.node("action-input").focus = (options) => {
        assert.equal(options.preventScroll, true);
        focused += 1;
    };
    tab.runtime.applyTurn(tab.sockets[0].url.split("/").at(-1), "Arxs");
    const chat = tab.node("chat-messages");
    chat.scrollHeight = 1000;
    chat.scrollTop = 10;
    chat.clientHeight = 100;
    tab.sockets[0].receive("chat_echo", { name: "Other", chat: "Hello" });
    assert.equal(focused, 1);
    assert.equal(chat.scrollTop, 10);
});

test("history modal traps Tab in both directions and restores prior focus", async () => {
    const tab = await joined();
    const document = tab.runtime.document;
    for (const id of ["login-modal", "host-modal", "history-modal"]) tab.node(id).hidden = true;
    tab.runtime.syncModalFocus();
    const action = tab.node("action-input");
    action.focus = () => { document.activeElement = action; };
    action.focus();
    const first = tab.node("history-search");
    const last = tab.node("history-close");
    first.focus = () => { document.activeElement = first; };
    last.focus = () => { document.activeElement = last; };
    const modal = tab.node("history-modal");
    modal.querySelectorAll = () => [first, last];
    modal.contains = (element) => [first, last].includes(element);
    modal.hidden = false;
    tab.runtime.syncModalFocus();
    assert.equal(document.activeElement, first);
    document.listeners.keydown({ key: "Tab", shiftKey: true, preventDefault() {} });
    assert.equal(document.activeElement, last);
    document.listeners.keydown({ key: "Tab", shiftKey: false, preventDefault() {} });
    assert.equal(document.activeElement, first);
    modal.hidden = true;
    tab.runtime.syncModalFocus();
    assert.equal(document.activeElement, action);
});

test("a reopened tab recovers its identity after name and password entry", async () => {
    const first = await joined();
    const next = browser(first.localStorage);
    const pending = next.sockets[0];
    pending.open();
    assert.equal(pending.sent.length, 0, "Persistent storage must not auto-login");
    await next.login("arxs");
    const recovered = next.sockets.at(-1);
    assert.equal(recovered.url, first.sockets[0].url);
    assert.notEqual(recovered, pending);
    recovered.open();
    assert.equal(recovered.sent[0].data.reconnect_token, "private-token");
    assert.equal(recovered.sent[0].data.password_digest, first.sockets[0].sent[0].data.password_digest);
    next.accept(recovered);
    pending.close();
    pending.receive("error", { msg: "Old socket error" });
    assert.equal(next.node("connection-status").textContent, "Connected");
    assert.equal(next.node("login-modal").hidden, true);
    const record = JSON.parse(first.localStorage.getItem("artificialDungeonIdentity:arxs"));
    assert.deepEqual(Object.keys(record).sort(), ["clientId", "reconnectToken"]);
});

test("reloading the original tab keeps automatic login", async () => {
    const first = await joined();
    const reloaded = browser(first.localStorage, first.sessionStorage);
    reloaded.sockets[0].open();
    assert.equal(reloaded.sockets[0].url, first.sockets[0].url);
    assert.equal(reloaded.sockets[0].sent[0].data.reconnect_token, "private-token");
});

test("different players in new tabs keep separate identities", async () => {
    const first = await joined();
    const other = browser(first.localStorage);
    other.sockets[0].open();
    await other.login("Other");
    assert.notEqual(other.sockets[0].url, first.sockets[0].url);
    assert.equal(other.sockets[0].sent[0].data.reconnect_token, undefined);
    other.accept(other.sockets[0], "Other", "other-token");
    assert.notEqual(first.localStorage.getItem("artificialDungeonIdentity:arxs"),
        first.localStorage.getItem("artificialDungeonIdentity:other"));
});

test("recovery binds a newly entered password to the original client ID", async () => {
    const first = await joined();
    const next = browser(first.localStorage);
    next.sockets[0].open();
    await next.login("Arxs", "wrong-password");
    const socket = next.sockets.at(-1);
    socket.open();
    const id = socket.url.split("/").at(-1);
    assert.equal(socket.sent[0].data.password_digest,
        pbkdf2Sync("wrong-password", id, 600000, 32, "sha256").toString("hex"));
    socket.receive("error", { msg: "Invalid password for this session." });
    assert.equal(next.node("login-modal").hidden, false);
    assert.equal(next.node("chat-input").disabled, true);
});

test("blocked storage still permits login and in-memory socket recovery", async () => {
    const blocked = {
        getItem() { throw new Error("Blocked"); },
        setItem() { throw new Error("Blocked"); },
    };
    const tab = await joined(blocked, blocked);
    tab.sockets[0].close();
    const next = tab.reconnect();
    next.open();
    assert.equal(next.sent[0].data.reconnect_token, "private-token");
});

test("corrupt stored JSON does not prevent a fresh login", async () => {
    const local = storage();
    const session = storage();
    local.setItem("artificialDungeonIdentity:arxs", "not JSON");
    session.setItem("artificialDungeonAuth", "not JSON");
    const tab = await joined(local, session);
    assert.equal(tab.node("login-modal").hidden, true);
});

test("opening uses generated text and snapshots keep it separate from later rounds", async () => {
    const tab = await joined();
    const shown = [];
    tab.runtime.appendScenario = (text, original = false) => {
        if (text) shown.push([original ? "original" : "opening", text]);
    };
    tab.runtime.appendState = (text, round) => shown.push(["state", text, round]);
    tab.runtime.startRound = () => {};
    tab.runtime.syncActions = () => {};
    tab.runtime.markRoundComplete = () => {};
    tab.node("log-pane").querySelector = () => null;
    const snapshot = {
        state: "AWAITING_PLAYERS", players: [], player_order: [],
        original_scenario: "Raw host prompt", scenario_state: "Lobby preparation",
    };
    tab.runtime.applySnapshot(snapshot);
    assert.deepEqual(shown, [["original", "Raw host prompt"]]);
    shown.length = 0;
    tab.sockets[0].receive("state_update", {
        global_narrative: "Host the ranger and Player the mage arrive.", player_resolutions: {},
    });
    assert.equal(shown.length, 1);
    assert.equal(shown[0][1], "Host the ranger and Player the mage arrive.");
    shown.length = 0;
    tab.runtime.applySnapshot({
        ...snapshot, state: "ACTIVE_TURN", round_number: 1,
        opening_scenario: "Generated opening", scenario_state: "Generated opening",
    });
    assert.deepEqual(shown, [["original", "Raw host prompt"], ["opening", "Generated opening"]]);
    shown.length = 0;
    tab.runtime.applySnapshot({
        ...snapshot, state: "ACTIVE_TURN", round_number: 3, completed_round_number: 2,
        opening_scenario: "Generated opening", scenario_state: "Later state",
    });
    assert.deepEqual(shown, [
        ["original", "Raw host prompt"], ["opening", "Generated opening"], ["state", "Later state", 2],
    ]);
});

test("scenario validation errors remain visible in the host form", async () => {
    const tab = browser();
    const socket = tab.sockets[0];
    socket.open();
    await tab.login("Host");
    tab.accept(socket, "Host", "private-token", true, "SCENARIO_INJECTION");
    assert.equal(tab.node("host-modal").hidden, false);
    assert.equal(tab.node("scenario-step").hidden, false);

    tab.node("scenario-form").listeners.submit({ preventDefault() {} });
    socket.receive("dm_thinking", { active: true });
    assert.equal(tab.node("host-modal").hidden, false);
    socket.receive("error", { msg: "Freeform DM guidance cannot contain percentage events." });

    assert.equal(tab.node("host-status").textContent,
        "Freeform DM guidance cannot contain percentage events.");
    assert.equal(tab.node("scenario-form").querySelector().disabled, false);
});


test("only the ended host can restart, and a fresh session restores scenario creation", async () => {
    const tab = browser();
    const socket = tab.sockets[0];
    socket.open();
    await tab.login("Host");
    socket.receive("auth_ok", { name: "Host", reconnect_token: "host-token", is_host: true,
        state: "ACTIVE_TURN", session_id: "old-game", players: [], player_order: [] });
    assert.equal(tab.node("new-game-button").hidden, true);
    socket.receive("game_ended", { msg: "The host ended the game." });
    assert.equal(tab.node("new-game-button").hidden, false);
    tab.node("new-game-button").listeners.click();
    assert.deepEqual(socket.sent.at(-1), { event_type: "new_game", data: {} });
    assert.equal(tab.node("new-game-button").disabled, true);
    tab.node("action-input").value = "Old action";
    tab.session.pendingAction = { session_id: "old-game" };
    tab.node("start-button").disabled = true;
    socket.receive("auth_ok", { name: "Host", reconnect_token: "host-token", is_host: true,
        state: "SCENARIO_INJECTION", session_id: "new-game", players: [], player_order: [] });
    assert.equal(tab.node("host-modal").hidden, false);
    assert.equal(tab.node("scenario-step").hidden, false);
    assert.equal(tab.node("lobby-step").hidden, true);
    assert.equal(tab.node("scenario-form").resetCalled, true);
    assert.equal(tab.node("start-button").disabled, false);
    assert.equal(tab.node("new-game-button").hidden, true);
    assert.equal(tab.session.pendingAction, null);
    assert.equal(tab.node("action-input").value, "");
    assert.equal(tab.session.cursor, 0);
    assert.equal(tab.session.savedAuth.reconnect_token, "host-token");
    socket.receive("auth_ok", { name: "Host", reconnect_token: "host-token", is_host: true,
        state: "ENDED", session_id: "new-game", players: [], player_order: [] });
    assert.equal(tab.node("new-game-button").hidden, false);
    const player = await joined();
    player.sockets[0].receive("game_ended", { msg: "The host ended the game." });
    assert.equal(player.node("new-game-button").hidden, true);
});

test("a new game disconnects players without automatically rejoining", async () => {
    const tab = await joined();
    tab.sockets[0].close(4002);
    assert.equal(tab.node("login-modal").hidden, false);
    assert.equal(tab.node("grid-container").hidden, true);
    assert.equal(tab.session.savedAuth, null);
    assert.match(tab.node("login-error").textContent, /Join again/);
    assert.throws(() => tab.reconnect(), /reconnect should be scheduled/);
    await tab.login();
    assert.equal(tab.sockets.length, 2);
    tab.sockets[1].open();
    assert.equal(tab.sockets[1].sent[0].event_type, "auth");
});

for (const newSession of [false, true]) {
    test(`reload ${newSession ? "clears an old-game" : "preserves a same-game"} unsent draft`, async () => {
        const local = storage();
        const persisted = storage();
        const tab = await joined(local, persisted);
        tab.sockets[0].receive("auth_ok", { name: "Arxs", reconnect_token: "private-token",
            state: "ACTIVE_TURN", session_id: "old-game", players: [], player_order: [] });
        tab.node("action-input").value = "Use the brass key";
        tab.node("action-input").listeners.input();
        if (newSession) tab.sockets[0].close(4002);
        const reopened = browser(local, persisted);
        reopened.sockets[0].open();
        if (newSession) await reopened.login();
        const sessionId = newSession ? "new-game" : "old-game";
        reopened.sockets[0].receive("auth_ok", { name: "Arxs", reconnect_token: "fresh-token",
            state: "ACTIVE_TURN", session_id: sessionId, players: [], player_order: [] });
        const text = newSession ? "" : "Use the brass key";
        assert.equal(reopened.node("action-input").value, text);
        const draft = JSON.parse(persisted.getItem("artificialDungeonDraft"));
        assert.equal(draft.text, text);
        assert.equal(draft.session_id, sessionId);
        assert.equal(draft.pending, null);
    });
}

test("new sessions reset completed history searches and ignore late old replies", async () => {
    const tab = await joined();
    tab.sockets[0].receive("auth_ok", { name: "Host", reconnect_token: "host-token", is_host: true,
        state: "ENDED", session_id: "old-game", players: [], player_order: [] });
    tab.node("history-search").value = "old dragon";
    tab.node("history-button").listeners.click();
    tab.sockets[0].receive("journal_page", { session_id: "old-game", mode: "history",
        cursor: 120, has_more: true, events: [] });
    assert.equal(tab.session.historyCursor, 120);
    assert.equal(tab.node("history-next").disabled, false);
    tab.sockets[0].receive("auth_ok", { name: "Host", reconnect_token: "host-token", is_host: true,
        state: "SCENARIO_INJECTION", session_id: "new-game", players: [], player_order: [] });
    assert.equal(tab.session.historyCursor, 0);
    assert.equal(tab.node("history-search").value, "");
    assert.equal(tab.node("history-next").disabled, true);
    assert.equal(tab.node("history-export").disabled, false);
    tab.sockets[0].receive("journal_page", { session_id: "old-game", mode: "history",
        cursor: 240, has_more: true, events: [] });
    assert.equal(tab.session.historyCursor, 0);
    tab.node("history-button").listeners.click();
    assert.deepEqual(tab.sockets[0].sent.at(-1).data,
        { mode: "history", after: 0, limit: 100, search: "" });
});

for (const mode of ["replay", "export"]) {
    test(`${mode} resumes a rejected page beyond 3100 events and restores controls`, async () => {
        const tab = await joined();
        const socket = tab.sockets[0];
        let rendered = 0;
        tab.runtime.appendText = () => { rendered++; return { dataset: {} }; };
        socket.receive("auth_ok", { name: "Arxs", reconnect_token: "private-token",
            state: "ACTIVE_TURN", session_id: "long-session", latest_event_id: mode === "replay" ? 3101 : 0,
            players: [], player_order: [] });
        if (mode === "export") {
            tab.session.cursor = 3101;
            tab.node("history-export").listeners.click();
        }
        function page(after, end) {
            socket.receive("journal_page", { session_id: "long-session", mode, cursor: end,
                latest_event_id: 3101, has_more: end < 3101, events: Array.from({ length: end - after },
                    (_, index) => ({ type: "chat_echo", payload: { session_id: "long-session",
                        event_id: after + index + 1, name: "Arxs", chat: "Archived" } })) });
        }
        for (let after = 0; after < 3000; after += 100) page(after, after + 100);
        const request = socket.sent.at(-1).data;
        assert.equal(request.after, 3000);
        socket.receive("error", { code: "journal_rate_limited", request, retry_after_seconds: 10,
            msg: "Message rate exceeded; please wait." });
        const before = socket.sent.length;
        if (mode === "replay") {
            socket.receive("chat_echo", { session_id: "long-session", event_id: 3102,
                name: "Arxs", chat: "Live" });
            assert.equal(tab.session.liveEvents.length, 1);
            assert.equal(tab.session.replaying, true);
        }
        tab.runTimer(10050);
        assert.equal(socket.sent.length, before + 1);
        assert.deepEqual(socket.sent.at(-1).data, request);
        page(3000, 3100);
        page(3100, 3101);
        if (mode === "replay") {
            assert.equal(tab.session.replaying, false);
            assert.equal(tab.session.liveEvents.length, 0);
            assert.equal(rendered, 3102);
        } else {
            assert.equal(tab.node("history-export").disabled, false);
            assert.equal(tab.downloads.length, 1);
            const events = (await tab.blobs[0].text()).trim().split("\n").map(JSON.parse);
            assert.equal(events.length, 3101);
            assert.equal(events.at(-1).payload.event_id, 3101);
        }
    });
}

test("failed or disconnected history operations release buffers and controls", async () => {
    const tab = await joined();
    const socket = tab.sockets[0];
    socket.receive("auth_ok", { name: "Arxs", reconnect_token: "private-token",
        state: "ACTIVE_TURN", session_id: "session-a", latest_event_id: 1,
        players: [], player_order: [] });
    const replayRequest = socket.sent.at(-1).data;
    socket.receive("error", { code: "journal_request_failed", request: replayRequest, msg: "History failed" });
    assert.equal(tab.session.replaying, false);
    tab.node("history-export").listeners.click();
    const exportRequest = socket.sent.at(-1).data;
    socket.receive("error", { code: "journal_request_failed", request: exportRequest, msg: "History failed" });
    assert.equal(tab.node("history-export").disabled, false);
    tab.node("history-export").listeners.click();
    assert.equal(tab.node("history-export").disabled, true);
    socket.close();
    assert.equal(tab.node("history-export").disabled, false);
    assert.equal(tab.session.exportEvents.length, 0);
});

test("named scenarios round-trip every field across tabs without sending private content", () => {
    const local = storage();
    const tab = browser(local);
    const fields = {
        "scenario-input": "  A Finnish forest.\nHyvää iltaa!  ",
        "guidance-input": "\nThe guide is secretly a ghost.\n",
        "chance-percent": "0", "chance-cadence": "condition",
        "chance-trigger": "A player enters a building", "chance-eligibility": "It is unstable",
        "chance-effect": "The ceiling falls", "chance-scope": "per_player",
    };
    for (const [id, value] of Object.entries(fields)) tab.node(id).value = value;
    tab.node("secret-actions-enabled").checked = true;
    tab.node("password-input").value = "not-a-scenario-password";
    tab.node("secret-action-input").value = "not-a-scenario-action";
    const name = "<img src=x onerror=alert(1)>";
    tab.node("scenario-save-name").value = name;
    tab.node("save-scenario").listeners.click();
    const reopened = browser(local);
    assert.equal(reopened.node("saved-scenarios").children[1].textContent, name);
    assert.equal(reopened.node("load-scenario").disabled, true);
    reopened.node("saved-scenarios").value = name;
    reopened.node("saved-scenarios").listeners.change();
    assert.equal(reopened.node("load-scenario").disabled, false);
    reopened.node("load-scenario").listeners.click();
    for (const [id, value] of Object.entries(fields)) assert.equal(reopened.node(id).value, value);
    const saved = JSON.parse(local.getItem("artificialDungeonScenarios"))[0];
    assert.equal(saved.secretActionsEnabled, true);
    assert.equal(reopened.node("secret-actions-enabled").checked, true);
    assert.deepEqual(Object.keys(saved).sort(), ["fields", "name", "secretActionsEnabled"]);
    assert.ok(!JSON.stringify(saved).includes("not-a-scenario-password"));
    assert.ok(!JSON.stringify(saved).includes("not-a-scenario-action"));
    // Saving a draft does not require a valid chance rule. Loading replaces empty fields too.
    for (const percentage of ["", "100"]) {
        reopened.node("chance-percent").value = percentage;
        reopened.node("chance-eligibility").value = "";
        reopened.node("save-scenario").listeners.click();
        reopened.node("chance-eligibility").value = "stale eligibility";
        reopened.node("load-scenario").listeners.click();
        assert.equal(reopened.node("chance-percent").value, percentage);
        assert.equal(reopened.node("chance-eligibility").value, "");
    }
    assert.equal(local.getItem("artificialDungeonScenarios").includes("secretly a ghost"), true);
    assert.equal(tab.sockets[0].sent.length + reopened.sockets[0].sent.length, 0);
});

test("overwrite and deletion preserve other scenarios, current form, and unrelated storage", () => {
    const local = storage();
    local.setItem("unrelated", "keep me");
    const tab = browser(local);
    for (const name of ["First", "Second"]) {
        tab.node("scenario-save-name").value = name;
        tab.node("scenario-input").value = name;
        tab.node("save-scenario").listeners.click();
    }
    tab.node("scenario-input").value = "Edited second";
    const before = local.getItem("artificialDungeonScenarios");
    tab.runtime.window.confirm = () => false;
    tab.node("save-scenario").listeners.click();
    tab.node("delete-scenario").listeners.click();
    assert.equal(local.getItem("artificialDungeonScenarios"), before);
    tab.runtime.window.confirm = () => true;
    tab.node("save-scenario").listeners.click();
    assert.equal(JSON.parse(local.getItem("artificialDungeonScenarios"))[1].fields.scenario, "Edited second");
    tab.node("delete-scenario").listeners.click();
    assert.deepEqual(JSON.parse(local.getItem("artificialDungeonScenarios")).map((entry) => entry.name), ["First"]);
    assert.equal(tab.node("scenario-input").value, "Edited second");
    assert.equal(local.getItem("unrelated"), "keep me");
    assert.equal(tab.node("delete-scenario").disabled, true);
    tab.node("saved-scenarios").value = "First";
    tab.node("delete-scenario").listeners.click();
    assert.deepEqual(JSON.parse(local.getItem("artificialDungeonScenarios")), []);
    assert.equal(tab.node("saved-scenarios").children[0].textContent, "No saved scenarios");
});

test("scenario files round-trip private fields and drafts independently of browser storage", async () => {
    const blockedStorage = { getItem() { throw new Error("Storage blocked"); },
        setItem() { throw new Error("Storage blocked"); } };
    const tab = browser(blockedStorage);
    const fields = {
        "scenario-input": "  Hyvää iltaa!\nAn unfinished forest adventure.  ",
        "guidance-input": "\nThe guide is secretly a ghost.\n",
        "chance-percent": "0", "chance-cadence": "condition",
        "chance-trigger": "  A player enters a building  ", "chance-eligibility": "",
        "chance-effect": "The ceiling falls", "chance-scope": "per_player",
    };
    for (const percentage of ["0", "100", ""]) {
        tab.node("secret-actions-enabled").checked = percentage !== "";
        fields["chance-percent"] = percentage;
        for (const [id, value] of Object.entries(fields)) tab.node(id).value = value;
        tab.node("scenario-save-name").value = "Forest / adventure";
        tab.node("export-scenario").listeners.click();
        assert.equal(tab.downloads.at(-1).download, "Forest _ adventure.json");
        const file = tab.blobs.at(-1);
        assert.equal(file.type, "application/json");
        const loaded = browser(blockedStorage);
        loaded.node("scenario-file").files = [file];
        loaded.node("scenario-file").value = "chosen.json";
        await loaded.node("scenario-file").listeners.change();
        for (const [id, value] of Object.entries(fields)) assert.equal(loaded.node(id).value, value);
        assert.equal(loaded.node("secret-actions-enabled").checked, percentage !== "");
        assert.equal(loaded.node("scenario-save-name").value, "Forest / adventure");
        assert.equal(loaded.node("scenario-file").value, "");
        assert.match(loaded.node("scenario-storage-status").textContent, /file loaded/);
        assert.equal(loaded.sockets[0].sent.length, 0);
    }
    tab.node("scenario-save-name").value = "";
    tab.node("export-scenario").listeners.click();
    assert.equal(tab.downloads.at(-1).download, "Scenario.json");
    tab.node("import-scenario").listeners.click();
    assert.equal(tab.downloads.length, 5); // The native file picker was clicked.
    assert.equal(tab.sockets[0].sent.length, 0);
});

test("invalid or unreadable scenario files leave the form and browser saves unchanged", async () => {
    const tab = browser();
    tab.node("scenario-save-name").value = "Keep";
    tab.node("scenario-input").value = "Keep this draft";
    tab.node("guidance-input").value = "Keep private guidance";
    tab.node("save-scenario").listeners.click();
    const saved = tab.localStorage.getItem("artificialDungeonScenarios");
    const entry = JSON.parse(saved)[0];
    for (const text of ["{", "null", "[]", JSON.stringify({ name: "Broken", fields: {} }),
        JSON.stringify({ ...entry, fields: { ...entry.fields, guidance: 42 } }),
        JSON.stringify({ ...entry, fields: { ...entry.fields, chanceCadence: "unknown" } }),
        JSON.stringify({ ...entry, fields: { ...entry.fields, chanceScope: "unknown" } })]) {
        tab.node("scenario-file").files = [new Blob([text])];
        await tab.node("scenario-file").listeners.change();
        assert.equal(tab.node("scenario-input").value, "Keep this draft");
        assert.equal(tab.node("guidance-input").value, "Keep private guidance");
        assert.equal(tab.node("scenario-save-name").value, "Keep");
        assert.equal(tab.localStorage.getItem("artificialDungeonScenarios"), saved);
        assert.match(tab.node("scenario-storage-status").textContent, /Could not load/);
    }
    tab.node("scenario-file").files = [{ text: async () => { throw new Error("Read failed"); } }];
    await tab.node("scenario-file").listeners.change();
    assert.match(tab.node("scenario-storage-status").textContent, /Could not load/);
    tab.node("scenario-file").files = [];
    await tab.node("scenario-file").listeners.change();
    assert.equal(tab.node("scenario-input").value, "Keep this draft");
});

test("scenario storage errors do not erase saves or alter the form", () => {
    for (const invalid of ["{", "null", "{}", '[{"name":"Broken","fields":{}}]']) {
        const local = storage();
        local.setItem("artificialDungeonScenarios", invalid);
        const tab = browser(local);
        tab.node("scenario-input").value = "Keep this draft";
        tab.node("scenario-save-name").value = "Draft";
        tab.node("save-scenario").listeners.click();
        tab.node("saved-scenarios").value = "Broken";
        tab.node("load-scenario").listeners.click();
        tab.node("delete-scenario").listeners.click();
        assert.equal(local.getItem("artificialDungeonScenarios"), invalid);
        assert.equal(tab.node("scenario-input").value, "Keep this draft");
        assert.match(tab.node("scenario-storage-status").textContent, /Could not access/);
    }
    const local = storage();
    const tab = browser(local);
    tab.node("save-scenario").listeners.click();
    assert.match(tab.node("scenario-storage-status").textContent, /Enter a name/);
    tab.node("scenario-save-name").value = "Draft";
    local.setItem = () => { throw new Error("Quota exceeded"); };
    tab.node("save-scenario").listeners.click();
    assert.equal(local.getItem("artificialDungeonScenarios"), null);
    assert.match(tab.node("scenario-storage-status").textContent, /Could not access/);
    local.getItem = () => { throw new Error("Storage blocked"); };
    const blocked = browser(local);
    assert.match(blocked.node("scenario-storage-status").textContent, /Could not access/);
    assert.equal(blocked.sockets.length, 1);
});

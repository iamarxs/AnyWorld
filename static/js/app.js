"use strict";

let turnAudio;
let lastSoundRound = null;
elements.turnSound.checked = readStored("localStorage", "anyworldTurnSound") !== "false";
elements.turnSound.addEventListener("change", () => {
    writeStored("localStorage", "anyworldTurnSound", String(elements.turnSound.checked));
    unlockTurnSound();
});

// Browsers require a user gesture before audio can play.
function unlockTurnSound() {
    if (!elements.turnSound.checked) return;
    try {
        turnAudio ??= new AudioContext();
        if (turnAudio.state === "suspended") turnAudio.resume().catch(() => {});
    } catch {
        // Audio is optional; unsupported or blocked playback must not affect turns.
    }
}
document.addEventListener("click", unlockTurnSound);
document.addEventListener("keyup", unlockTurnSound);

function playTurnSound() {
    if (!elements.turnSound.checked || turnAudio?.state !== "running") return;
    try {
        const now = turnAudio.currentTime;
        const tone = turnAudio.createOscillator();
        const volume = turnAudio.createGain();
        tone.frequency.value = 880;
        volume.gain.setValueAtTime(0, now);
        volume.gain.linearRampToValueAtTime(0.15, now + 0.01);
        volume.gain.exponentialRampToValueAtTime(0.001, now + 0.22);
        tone.connect(volume).connect(turnAudio.destination);
        tone.start(now);
        tone.stop(now + 0.23);
    } catch {
        // Playback failures are non-fatal.
    }
}

function handleMessage(message, replayed = false) {
    // Snapshots rebuild the current view after reconnect; live events then update
    // only the affected bounded log, roster, status or input-control state.
    const { type, payload } = message;
    if (!clientSession.authenticated && type !== "auth_ok" && type !== "error") {
        return;
    }
    if (type !== "auth_ok" && payload.session_id && payload.session_id !== clientSession.sessionId) return;
    if (type === "journal_page") {
        if (payload.mode !== "history" || !elements.privateHistory.checked) handleJournalPage(payload);
        return;
    }
    if (type === "private_journal_page") {
        if (payload.mode === "history") {
            if (elements.privateHistory.checked) handleJournalPage(payload);
            return;
        }
        clearJournalRequest("private-replay");
        (payload.events || []).forEach(renderSecretResult);
        clientSession.privateCursor = Math.max(clientSession.privateCursor, payload.cursor || 0);
        if (payload.has_more) requestJournal("replay", payload.cursor, "", true);
        return;
    }
    if (type === "secret_result") { renderSecretResult(message); return; }
    if (type === "typing") {
        if (!replayed && !clientSession.replaying) receiveTyping(payload);
        return;
    }
    if (clientSession.replaying && !replayed &&
        !["auth_ok", "error", "token_usage", "action_accepted"].includes(type)) {
        if (clientSession.liveEvents.length >= 512) {
            clientSession.ws.close();
            return;
        }
        clientSession.liveEvents.push(message);
        return;
    }
    if (Number.isInteger(payload.event_id)) {
        if (payload.event_id <= clientSession.cursor) return;
        clientSession.cursor = payload.event_id;
    }
    if (type === "auth_ok") {
        resetTyping();
        clientSession.liveEvents = [];
        const owner = payload.client_id || clientSession.clientId;
        const previousOwner = clientSession.authenticatedOwner || clientSession.draftClientId;
        const identityChanged = previousOwner && previousOwner !== owner;
        if (identityChanged || (payload.session_id && payload.session_id !== clientSession.sessionId)) {
            lastSoundRound = null;
            clientSession.replaying = false;
            resetJournalRequests();
            clientSession.cursor = 0;
            clientSession.privateCursor = 0;
            clientSession.renderedSecrets.clear();
            clientSession.renderedRounds.clear();
            renderedActions.clear();
            playerColors.clear();
            clientSession.lastStartedRound = 0;
            const banner = document.getElementById("game-banner");
            elements.log.replaceChildren(banner);
            elements.chatMessages.replaceChildren();
            elements.historyEntries.replaceChildren();
            elements.historyModal.hidden = true;
            clientSession.historyCursor = 0;
            elements.historySearch.value = "";
            elements.privateHistory.checked = false;
            elements.historyNext.disabled = true;
            elements.historyExport.disabled = false;
            clientSession.exportEvents = [];
            clientSession.exportUntil = null;
            elements.title.textContent = "Awaiting scenario initialization...";
            elements.tokenUsage.hidden = true;
            elements.tokenUsage.open = false;
            document.getElementById("token-details").replaceChildren();
            if (identityChanged || clientSession.sessionId || clientSession.draftSessionId !== payload.session_id ||
                (clientSession.pendingAction &&
                    clientSession.pendingAction.session_id !== payload.session_id)) {
                clientSession.pendingAction = null;
                elements.actionInput.value = "";
                elements.secretActionInput.value = "";
            }
            elements.chatInput.value = "";
            if (payload.is_host && payload.state === "SCENARIO_INJECTION") {
                elements.scenarioForm.reset();
                clientSession.scenarioSubmitting = false;
                elements.hostStatus.textContent = "";
                elements.hostStatus.classList.remove("error");
                elements.scenarioForm.querySelector('button[type="submit"]').disabled = false;
                elements.startButton.disabled = false;
            }
        }
        elements.newGameButton.disabled = false;
        clientSession.replaying = Boolean(payload.session_id && payload.latest_event_id > clientSession.cursor);
        clientSession.replaySnapshot = payload;
        clientSession.reconnectAttempts = 0;
        clientSession.replaced = false;
        elements.reclaimButton.hidden = true;
        clientSession.sessionId = payload.session_id || clientSession.sessionId;
        if (clientSession.draftRoundNumber && payload.round_number &&
            clientSession.draftRoundNumber !== payload.round_number) {
            clientSession.pendingAction = null;
            elements.actionInput.value = "";
            elements.secretActionInput.value = "";
        }
        clientSession.roundNumber = payload.round_number || null;
        saveDraft();
        (payload.accepted_actions || []).forEach(acceptAction);
        rememberAuth({ ...clientSession.savedAuth, name: payload.name, reconnect_token: payload.reconnect_token });
        // Persist only the identity proof, never the password or password digest.
        // A reopened tab still asks for credentials before it can reclaim this player.
        writeStored("localStorage", identityKey(payload.name), JSON.stringify({
            clientId: clientSession.clientId,
            reconnectToken: payload.reconnect_token,
        }));
        clientSession.authenticated = true;
        clientSession.authenticatedOwner = owner;
        clientSession.draftClientId = owner;
        clientSession.secretActionsEnabled = payload.secret_actions_enabled === true;
        elements.secretActionControls.hidden = !clientSession.secretActionsEnabled;
        if (payload.latest_private_event_id > clientSession.privateCursor) {
            requestJournal("replay", clientSession.privateCursor, "", true);
        }
        elements.chatInput.disabled = false;
        elements.connectionStatus.textContent = "Connected";
        elements.loginModal.hidden = true;
        elements.grid.hidden = false;
        elements.loginError.textContent = "";
        applySnapshot(payload);
        if (clientSession.replaying) requestJournal("replay", clientSession.cursor);
        const pending = clientSession.pendingAction;
        // Reuse the original ID only in its original session and round.
        if (pending && pending.session_id === clientSession.sessionId &&
            pending.round_number === clientSession.roundNumber && payload.state === "ACTIVE_TURN" &&
            payload.active_player_id === clientSession.clientId) {
            send("action", pending);
            elements.actionInput.disabled = true;
            elements.secretActionInput.disabled = true;
            elements.actionSubmitButton.disabled = true;
        }
    } else if (type === "action_accepted") {
        acceptAction(payload);
    } else if (type === "turn_directive") {
        clientSession.roundNumber = payload.round_number;
        startRound(payload.round_number);
        syncActions(payload.round_number, payload.submitted_actions);
        applyTurn(payload.active_player_id, payload.active_player_name);
        if (!replayed && payload.active_player_id === clientSession.clientId &&
            lastSoundRound !== payload.round_number) {
            lastSoundRound = payload.round_number;
            playTurnSound();
        }
    } else if (type === "round_start") {
        setTypingTurn();
        clientSession.roundNumber = payload.round_number;
        startRound(payload.round_number);
    } else if (type === "action_echo") {
        if (!replayed && payload.player_name === typingState.activePlayer) setTypingTurn();
        showAction(
            payload.round_number,
            payload.player_name,
            payload.action,
            payload.player_color_index,
        );
    } else if (type === "state_update") {
        if (!replayed) setTypingTurn();
        appendScenario(payload.original_scenario, true);
        if (!replayed) setThinking(false);
        setPlayerOrder(payload.player_order);
        if (payload.scenario_title) {
            elements.title.textContent = displayGameTitle(payload.scenario_title);
        }
        renderResolution(payload);
    } else if (type === "player_roster") {
        renderPlayers(payload.players);
    } else if (type === "dm_thinking") {
        setThinking(Boolean(payload.active));
        if (payload.active) {
            setTypingTurn();
            elements.retryRoundButton.hidden = true;
            elements.endGameButton.hidden = !clientSession.isHost;
            if (!clientSession.scenarioSubmitting) {
                elements.hostModal.hidden = true;
            }
        }
    } else if (type === "chat_echo") {
        if (!replayed) clearTyping("chat", payload.name);
        appendText(
            elements.chatMessages,
            `${payload.name}: ${payload.chat}`,
            "chat-entry",
            MAX_CHAT_ENTRIES,
        );
    } else if (type === "system_msg") {
        appendText(
            elements.chatMessages,
            `System: ${payload.msg}`,
            "chat-entry",
            MAX_CHAT_ENTRIES,
        );
        if (payload.msg === "The game has started.") {
            elements.hostModal.hidden = true;
        }
    } else if (type === "token_usage") {
        renderTokenUsage(payload);
    } else if (type === "game_ended") {
        resetTyping();
        setThinking(false);
        elements.actionInput.disabled = true;
        elements.secretActionInput.disabled = true;
        elements.actionSubmitButton.disabled = true;
        elements.endGameButton.hidden = true;
        elements.retryRoundButton.hidden = true;
        elements.newGameButton.hidden = !clientSession.isHost;
        appendText(elements.chatMessages, `System: ${payload.msg}`, "chat-entry", MAX_CHAT_ENTRIES);
    } else if (type === "scenario_ready") {
        clientSession.secretActionsEnabled = payload.secret_actions_enabled === true;
        elements.secretActionControls.hidden = !clientSession.secretActionsEnabled;
        clientSession.scenarioSubmitting = false;
        appendScenario(payload.original_scenario, true);
        elements.hostModal.hidden = false;
        elements.endGameButton.hidden = true;
        elements.title.textContent = payload.title;
        elements.hostStatus.classList.remove("error");
        elements.hostStatus.textContent = `“${payload.title}” is ready.`;
        elements.scenarioStep.hidden = true;
        elements.lobbyStep.hidden = false;
        elements.scenarioForm.querySelector('button[type="submit"]').disabled = false;
    } else if (type === "error") {
        if (handleJournalError(payload)) return;
        const pending = clientSession.pendingAction;
        if (payload.code === "action_rejected" && payload.can_resubmit === true &&
            pending && pending.action_id === payload.action_id &&
            pending.session_id === payload.session_id && pending.round_number === payload.round_number &&
            clientSession.roundNumber === payload.round_number) {
            // Keep both drafts and the original submission ID for an explicit retry.
            applyTurn(clientSession.clientId);
        }
        const message = (payload.msg || "Unknown server error.") +
            (clientSession.isHost && payload.diagnosis ? "\n" + payload.diagnosis : "");
        if (clientSession.scenarioSubmitting) {
            clientSession.scenarioSubmitting = false;
            showScenarioError(message);
        } else {
            showError(message);
        }
        elements.scenarioForm.querySelector('button[type="submit"]').disabled = false;
        elements.startButton.disabled = false;
        elements.newGameButton.disabled = false;
        if (payload.state) {
            showHostStep(payload.state);
            elements.hostStatus.textContent = payload.msg;
            elements.endGameButton.hidden = !clientSession.isHost ||
                !["ACTIVE_TURN", "AWAITING_LLM"].includes(payload.state);
        }
        if (payload.round_paused) {
            setThinking(false);
            elements.retryRoundButton.hidden = !clientSession.isHost;
            elements.actionInput.disabled = true;
            elements.secretActionInput.disabled = true;
            elements.actionSubmitButton.disabled = true;
        }
    }
}

elements.loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    unlockTurnSound();
    elements.loginError.textContent = "";
    try {
        const name = elements.name.value.trim();
        const identity = rememberedIdentity(name);
        const targetId = identity?.clientId || clientSession.clientId;
        const auth = {
            name,
            password_digest: await passwordDigest(elements.password.value, targetId),
            reconnect_token: identity?.reconnectToken || (
                clientSession.savedAuth?.name?.toLowerCase() === name.toLowerCase()
                    ? clientSession.savedAuth.reconnect_token : undefined
            ),
        };
        rememberAuth(auth);
        elements.password.value = "";
        if (targetId !== clientSession.clientId || clientSession.ws.readyState !== WebSocket.OPEN) {
            clientSession.clientId = targetId;
            writeStored("sessionStorage", "artificialDungeonClientId", clientSession.clientId);
            connectSocket();
        } else {
            send("auth", auth);
        }
    } catch (error) {
        showError(error.message);
    }
});

elements.scenarioForm.addEventListener("submit", (event) => {
    event.preventDefault();
    let rule;
    try { rule = structuredChanceRule(); } catch (error) { showScenarioError(error.message); return; }
    if (
        send("scenario_init", {
            scenario: elements.scenario.value.trim(),
            chance_rule: rule,
            guidance: elements.guidance.value.trim(),
            secret_actions_enabled: elements.secretActionsEnabled.checked,
        })
    ) {
        clientSession.scenarioSubmitting = true;
        elements.scenarioForm.querySelector('button[type="submit"]').disabled = true;
        elements.hostStatus.classList.remove("error");
        elements.hostStatus.textContent = "Generating the scenario...";
    }
});

function structuredChanceRule() {
    if (!elements.chancePercent.value.trim()) return null;
    const percentage = Number(elements.chancePercent.value);
    if (!Number.isInteger(percentage) || percentage < 0 || percentage > 100) {
        throw new Error("Chance must be a whole percentage from 0 to 100.");
    }
    const rule = { chance_percent: percentage, cadence: elements.chanceCadence.value,
        trigger: elements.chanceTrigger.value.trim(), eligibility: elements.chanceEligibility.value.trim(),
        effect: elements.chanceEffect.value.trim(), scope: elements.chanceScope.value };
    if (!rule.effect || (rule.cadence === "condition" && !rule.trigger) ||
        (rule.cadence === "per_round" && rule.trigger)) {
        throw new Error("Specify an effect and an occurrence trigger only for conditional cadence.");
    }
    return rule;
}
elements.endGameButton.addEventListener("click", () => {
    if (window.confirm("End this game for every player?")) {
        send("end_game", {});
    }
});

elements.retryRoundButton.addEventListener("click", () => {
    send("retry_round", {});
});

elements.newGameButton.addEventListener("click", () => {
    if (send("new_game", {})) elements.newGameButton.disabled = true;
});

elements.startButton.addEventListener("click", () => {
    if (send("start_game", {})) {
        elements.startButton.disabled = true;
        elements.hostStatus.textContent = "Starting game...";
    }
});

elements.chatForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const message = elements.chatInput.value.trim();
    if (message && send("chat", { message })) {
        elements.chatInput.value = "";
        typingState.lastSent.chat = -Infinity;
    }
});

elements.actionForm.addEventListener("submit", (event) => {
    event.preventDefault();
    const action = elements.actionInput.value.trim();
    const secret_action = clientSession.secretActionsEnabled ? elements.secretActionInput.value.trim() : "";
    if (action && !elements.actionInput.disabled) {
        const previous = clientSession.pendingAction;
        clientSession.pendingAction = previous && previous.action === action &&
            (previous.secret_action || "") === secret_action &&
            previous.session_id === clientSession.sessionId && previous.round_number === clientSession.roundNumber
            ? previous : { action, secret_action, action_id: createClientId(), session_id: clientSession.sessionId,
                round_number: clientSession.roundNumber };
        saveDraft();
        if (send("action", clientSession.pendingAction)) {
            elements.actionInput.disabled = true;
            elements.secretActionInput.disabled = true;
            elements.actionSubmitButton.disabled = true;
        }
    }
});

elements.chatInput.addEventListener("input", () => reportTyping("chat"));
elements.actionInput.addEventListener("input", () => {
    saveDraft();
    reportTyping("action");
});
elements.secretActionInput.addEventListener("input", saveDraft);
elements.reclaimButton.addEventListener("click", () => {
    clientSession.replaced = false;
    elements.reclaimButton.hidden = true;
    connectSocket();
});


connectSocket();

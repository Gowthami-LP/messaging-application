(() => {
  const defaultApiBase =
    window.location.protocol === "http:" || window.location.protocol === "https:"
      ? window.location.origin
      : "http://localhost:8000";

  const state = {
    apiBase: localStorage.getItem("pulsechat_api_base") || defaultApiBase,
    // Keep authentication per tab/window so two users can sign in side by side.
    token: sessionStorage.getItem("pulsechat_token") || "",
    user: null,
    users: [],
    conversations: [],
    groups: [],
    activePeerId: null,
    activeGroupId: null,
    activeConversationId: null,
    chatGeneration: 0,
    messages: [],
    replyTo: null,
    editingMessage: null,
    forwardingMessage: null,
    ws: null,
    wsReconnectTimer: null,
    wsReconnectAttempts: 0,
    mediaRecorder: null,
    audioChunks: [],
    recordingStartedAt: 0,
    peerConnection: null,
    callStream: null,
    callPeerId: null,
    onlineUsers: new Set(),
    blockedUsers: new Set(),
  };

  const $ = (id) => document.getElementById(id);

  function announce(text) {
    const el = $("status-announcer");
    if (el) el.textContent = text;
  }

  function wsBaseUrl() {
    const base = state.apiBase.replace(/\/+$/, "");
    return base.replace(/^http:/i, "ws:").replace(/^https:/i, "wss:");
  }

  async function apiFetch(path, options = {}) {
    const headers = new Headers(options.headers || {});
    if (state.token) {
      headers.set("Authorization", `Bearer ${state.token}`);
    }
    if (options.json !== undefined) {
      headers.set("Content-Type", "application/json");
    }

    const res = await fetch(`${state.apiBase.replace(/\/+$/, "")}${path}`, {
      method: options.method || "GET",
      headers,
      body: options.json !== undefined ? JSON.stringify(options.json) : options.body,
    });

    if (!res.ok) {
      let detail = `Request failed (${res.status})`;
      try {
        const err = await res.json();
        detail = err.detail || detail;
      } catch {
        // ignore non-JSON error
      }
      throw new Error(detail);
    }
    return res.json();
  }

  function setupDialogFallbacks() {
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      for (const dialog of document.querySelectorAll('dialog[closedby="any"]')) {
        dialog.addEventListener("click", (event) => {
          if (event.target !== dialog) return;
          const rect = dialog.getBoundingClientRect();
          const inside =
            rect.top <= event.clientY &&
            event.clientY <= rect.top + rect.height &&
            rect.left <= event.clientX &&
            event.clientX <= rect.left + rect.width;
          if (!inside) dialog.close();
        });
      }
    }
  }

  function showAuthError(msg) {
    const box = $("auth-error");
    if (!msg) {
      box.textContent = "";
      box.classList.add("hidden");
      return;
    }
    box.textContent = msg;
    box.classList.remove("hidden");
  }

  function switchAuthTab(mode) {
    const isLogin = mode === "login";
    $("tab-login").classList.toggle("active", isLogin);
    $("tab-login").setAttribute("aria-selected", String(isLogin));
    $("tab-register").classList.toggle("active", !isLogin);
    $("tab-register").setAttribute("aria-selected", String(!isLogin));
    $("login-form").classList.toggle("hidden", !isLogin);
    $("register-form").classList.toggle("hidden", isLogin);
    showAuthError("");
  }

  function setWsStatus(connected) {
    const badge = $("ws-indicator");
    badge.textContent = connected ? "Live" : "Offline";
    badge.classList.toggle("online", connected);
    badge.classList.toggle("offline", !connected);
  }

  function connectWebSocket() {
    if (!state.token) return;
    if (state.ws) {
      state.ws.close();
      state.ws = null;
    }

    const url = `${wsBaseUrl()}/ws?token=${encodeURIComponent(state.token)}`;
    const ws = new WebSocket(url);
    state.ws = ws;

    ws.addEventListener("open", () => {
      setWsStatus(true);
      state.wsReconnectAttempts = 0;
      if (state.activeGroupId || state.activePeerId) loadMessages().catch(() => {});
      loadGroups().catch(() => {});
      loadConversations().catch(() => {});
    });

    ws.addEventListener("close", () => {
      setWsStatus(false);
      if (state.ws !== ws || !state.token) return;
      state.ws = null;
      const delay = Math.min(1000 * (2 ** state.wsReconnectAttempts), 30000);
      state.wsReconnectAttempts += 1;
      clearTimeout(state.wsReconnectTimer);
      state.wsReconnectTimer = setTimeout(connectWebSocket, delay);
    });

    ws.addEventListener("message", async (event) => {
      let data;
      try {
        data = JSON.parse(event.data);
      } catch {
        return;
      }

      if (data.type === "group_message") {
        if (data.conversation_type === "group" && data.conversation_id === state.activeConversationId && data.group_id === state.activeGroupId) {
          upsertMessage(data);
          renderMessages();
          $("chat-send-error").classList.add("hidden");
        }
        await loadGroups();
      } else if (data.type === "group_updated") {
        await loadGroups();
        const currentGroup = state.groups.find((group) => group.group_id === state.activeGroupId);
        if (currentGroup) {
          $("chat-peer-status").textContent = `Group · ${currentGroup.members.length} members`;
          $("btn-add-members").hidden = !(currentGroup.admins || [currentGroup.owner_id]).includes(state.user.id);
          $("btn-group-info").hidden = false;
          $("btn-info-add-members").hidden = !(currentGroup.admins || [currentGroup.owner_id]).includes(state.user.id);
        }
      } else if (data.type === "group_added" || data.type === "group_removed" || data.type === "group_deleted") {
        await loadGroups();
        if (data.type !== "group_added" && state.activeGroupId === data.group_id) {
          state.activeGroupId = null;
          state.messages = [];
          $("active-chat").classList.add("hidden");
          $("empty-chat-state").classList.remove("hidden");
        }
      } else if (data.type === "new_message" || data.type === "message_sent") {
        const isCurrentChat = data.conversation_type === "direct"
          && data.conversation_id
          && data.conversation_id === state.activeConversationId
          && Boolean(state.activePeerId);

        if (isCurrentChat) {
          upsertMessage(data);
          renderMessages();
          if (data.type === "new_message" && data.sender_id === state.activePeerId) {
            await markActiveChatRead(data.conversation_id);
          }
        }
        await loadConversations();
        if (data.type === "new_message" && state.user.notifications_enabled && document.hidden && "Notification" in window && Notification.permission === "granted") {
          new Notification("New PulseChat message", { body: data.content || "You received a message" });
        }
      } else if (data.type === "message_edited") {
        const target = state.messages.find((m) => m.id === data.id);
        if (target) {
          target.content = data.content;
          target.edited = true;
          target.edited_at = data.edited_at;
          renderMessages();
        }
      } else if (data.type === "message_deleted") {
        state.messages = state.messages.filter((m) => m.id !== data.id);
        renderMessages();
      } else if (data.type === "reaction_updated") {
        const target = state.messages.find((m) => m.id === data.message_id);
        if (target) {
          target.reactions = data.reactions || [];
          renderMessages();
        }
      } else if (data.type === "pin_updated") {
        const target = state.messages.find((m) => m.id === data.message_id);
        if (target) {
          target.is_pinned = Boolean(data.is_pinned);
          renderMessages();
          renderPinnedBanner();
        }
      } else if (data.type === "status_update" || data.type === "messages_read") {
        const ids = new Set(data.message_ids || []);
        for (const msg of state.messages) {
          if (ids.has(msg.id)) {
            if (data.type === "messages_read") {
              msg.delivery_status = "read";
              msg.read_at = data.read_at;
            } else {
              msg.delivery_status = data.delivery_status || "delivered";
              msg.delivered_at = data.delivered_at;
            }
          }
        }
        renderMessages();
      } else if (data.type === "group_read" || data.type === "group_delivery_update") {
        for (const msg of state.messages) {
          if (!(data.message_ids || [data.message_id]).includes(msg.id)) continue;
          msg.delivery_by = msg.delivery_by || {};
          msg.delivery_by[data.reader_id || data.recipient_id] = data.type === "group_read" ? "read" : data.delivery_status;
          if (data.type === "group_read") { msg.read_by = msg.read_by || {}; msg.read_by[data.reader_id] = data.read_at; }
        }
        renderMessages();
      } else if (data.type === "disappearing_updated") {
        if (data.conversation_id === state.activeConversationId) {
          $("disappearing-select").value = String(data.disappearing_seconds || 0);
        }
        await loadConversations();
      } else if (data.type === "typing" && data.sender_id === state.activePeerId) {
        $("chat-peer-status").textContent = data.is_typing ? "Typing..." : "";
      } else if (data.type === "presence") {
        if (data.online) state.onlineUsers.add(data.user_id);
        else state.onlineUsers.delete(data.user_id);
        if (data.user_id === state.activePeerId) updatePeerStatus();
      } else if (data.type === "call_offer") {
        await receiveCall(data);
      } else if (data.type === "call_answer" && state.peerConnection) {
        await state.peerConnection.setRemoteDescription(data.answer);
        $("call-status").textContent = "Connected";
      } else if (data.type === "call_ice" && state.peerConnection && data.candidate) {
        await state.peerConnection.addIceCandidate(data.candidate);
      } else if (data.type === "call_end" || data.type === "call_reject") {
        endCall(false);
      } else if (data.type === "call_error") {
        announce(data.detail || "Call could not be started");
        endCall(false);
      } else if (data.error) {
        announce(data.error);
      }
    });
  }

  function upsertMessage(msg) {
    const idx = state.messages.findIndex((m) => m.id === msg.id);
    if (idx >= 0) {
      state.messages[idx] = { ...state.messages[idx], ...msg };
    } else {
      state.messages.push(msg);
    }
  }

  async function enterApp() {
    state.user = await apiFetch("/users/me");
    $("auth-screen").classList.add("hidden");
    $("app-shell").classList.remove("hidden");
    $("current-user-label").textContent = `${state.user.username} (${state.user.email})`;
    updateReadReceiptsButton();
    $("btn-notifications").textContent = `Notifications: ${state.user.notifications_enabled ? "On" : "Off"}`;
    connectWebSocket();
    const [blocked] = await Promise.all([apiFetch("/users/me/blocked"), loadUsers(), loadConversations(), loadGroups()]);
    state.blockedUsers = new Set(blocked.map((user) => user.id));
  }

  function updateReadReceiptsButton() {
    const enabled = state.user?.read_receipts_enabled !== false;
    const btn = $("btn-read-receipts");
    btn.setAttribute("aria-pressed", String(enabled));
    btn.textContent = `Read Receipts: ${enabled ? "On" : "Off"}`;
  }

  async function loadUsers() {
    state.users = await apiFetch("/users");
    const list = $("users-list");
    list.textContent = "";
    for (const user of state.users) {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chat-item-btn";
      if (state.activePeerId === user.id) btn.classList.add("active");

      const top = document.createElement("div");
      top.className = "chat-item-top";
      top.textContent = user.username;

      const sub = document.createElement("div");
      sub.className = "chat-item-sub";
      sub.textContent = user.email;

      btn.append(top, sub);
      btn.addEventListener("click", () => openChatWithUser(user));
      li.appendChild(btn);
      list.appendChild(li);
    }
  }

  async function loadConversations() {
    state.conversations = await apiFetch("/conversations");
    const list = $("conversations-list");
    list.textContent = "";

    for (const conv of state.conversations) {
      if (!conv.other_user) continue;
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chat-item-btn";
      if (state.activePeerId === conv.other_user.id) btn.classList.add("active");

      const top = document.createElement("div");
      top.className = "chat-item-top";
      const nameSpan = document.createElement("span");
      nameSpan.textContent = conv.other_user.username;
      top.appendChild(nameSpan);

      if (conv.unread) {
        const badge = document.createElement("span");
        badge.className = "unread-badge";
        badge.textContent = conv.unread_count > 0 ? String(conv.unread_count) : "Unread";
        top.appendChild(badge);
      }

      const sub = document.createElement("div");
      sub.className = "chat-item-sub";
      sub.textContent = conv.last_message ? conv.last_message.content : "No messages yet";

      btn.append(top, sub);
      btn.addEventListener("click", () => openChatWithUser(conv.other_user, conv));
      li.appendChild(btn);
      list.appendChild(li);
    }
  }

  async function loadGroups() {
    state.groups = await apiFetch("/groups");
    const list = $("groups-list");
    list.textContent = "";
    for (const group of state.groups) {
      const li = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = `chat-item-btn${state.activeGroupId === group.group_id ? " active" : ""}`;
      const title = document.createElement("div"); title.className = "chat-item-top"; title.textContent = group.name;
      if (group.unread_count > 0) { const badge = document.createElement("span"); badge.className = "unread-badge"; badge.textContent = String(group.unread_count); title.appendChild(badge); }
      const subtitle = document.createElement("div"); subtitle.className = "chat-item-sub";
      subtitle.textContent = group.last_message?.content || `${group.members.length} members`;
      button.append(title, subtitle);
      button.addEventListener("click", () => openGroup(group));
      li.appendChild(button); list.appendChild(li);
    }
  }

  async function openGroup(group) {
    const generation = ++state.chatGeneration;
    state.activePeerId = null;
    state.activeGroupId = group.group_id;
    state.activeConversationId = group.group_id;
    $("empty-chat-state").classList.add("hidden");
    $("active-chat").classList.remove("hidden");
    $("chat-peer-name").textContent = group.name;
    $("btn-add-members").hidden = false;
    $("btn-group-info").hidden = false;
    const isAdmin = (group.admins || [group.owner_id]).includes(state.user.id);
    $("btn-add-members").hidden = !isAdmin;
    $("btn-info-add-members").hidden = !isAdmin;
    $("chat-header").dataset.chatKind = "group";
    $("chat-peer-status").textContent = `Group · ${group.members.length} members`;
    $("disappearing-select").value = "0";
    state.messages = [];
    renderMessages();
    await loadMessages(generation);
    if (generation !== state.chatGeneration) return;
    await apiFetch(`/groups/${group.group_id}/read`, { method: "POST" }).catch(() => {});
    if (generation === state.chatGeneration) await loadGroups();
  }

  async function openChatWithUser(user, existingConv = null) {
    const generation = ++state.chatGeneration;
    state.activePeerId = user.id;
    state.activeGroupId = null;
    state.activeConversationId = existingConv?.conversation_id
      || state.conversations.find((c) => c.other_user?.id === user.id)?.conversation_id
      || null;
    $("btn-add-members").hidden = true;
    $("btn-group-info").hidden = true;
    let conv = existingConv || state.conversations.find((c) => c.other_user?.id === user.id);
    if (!conv) {
      const created = await apiFetch("/conversations", {
        method: "POST",
        json: { other_user_id: user.id },
      });
      if (generation !== state.chatGeneration) return;
      conv = created;
      state.activeConversationId = created.conversation_id;
      $("disappearing-select").value = String(created.disappearing_seconds || 0);
    } else {
      state.activeConversationId = conv.conversation_id;
      $("disappearing-select").value = String(conv.disappearing_seconds || 0);
    }

    $("empty-chat-state").classList.add("hidden");
    $("active-chat").classList.remove("hidden");
    $("chat-peer-name").textContent = user.username;
    $("chat-header").dataset.chatKind = "direct";
    state.messages = [];
    renderMessages();
    updatePeerStatus();
    try {
      const presence = await apiFetch(`/users/${user.id}/presence`);
      if (generation !== state.chatGeneration) return;
      if (presence.online) state.onlineUsers.add(user.id); else state.onlineUsers.delete(user.id);
      updatePeerStatus();
    } catch { /* live WebSocket presence remains available */ }

    await loadMessages(generation);
    if (generation !== state.chatGeneration) return;
    await markActiveChatRead();
    await Promise.all([loadConversations(), loadUsers()]);
  }

  function updatePeerStatus() {
    $("chat-peer-status").textContent = state.onlineUsers.has(state.activePeerId) ? "Online" : "Offline";
  }

  async function loadMessages(generation = state.chatGeneration) {
    const groupId = state.activeGroupId;
    const peerId = state.activePeerId;
    const conversationId = state.activeConversationId;
    if (!conversationId || (!groupId && !peerId)) return;
    const messages = groupId
      ? await apiFetch(`/groups/${groupId}/messages?limit=100`)
      : await apiFetch(`/messages/conversation/${conversationId}?limit=100`);
    if (generation !== state.chatGeneration || state.activeConversationId !== conversationId || state.activeGroupId !== groupId || state.activePeerId !== peerId) return;
    state.messages = messages;
    renderMessages();
    $("chat-send-error").classList.add("hidden");
    renderPinnedBanner();
  }

  async function markActiveChatRead(conversationId = state.activeConversationId) {
    if (!conversationId || !state.activePeerId) return;
    await apiFetch(`/conversations/${conversationId}/read`, { method: "POST" });
  }

  async function openAddMembersDialog(fromGroupInfo = false) {
    const groupId = state.activeGroupId;
    if (!groupId) return;
    const openButton = $("btn-add-members");
    if (openButton) openButton.disabled = true;
    const errorBox = $("add-members-error");
    errorBox.classList.add("hidden");
    try {
      const [group, users] = await Promise.all([
        apiFetch(`/groups/${groupId}`),
        apiFetch("/users"),
      ]);
      if (state.activeGroupId !== groupId) return;
      state.users = users;
      const members = new Set(group.members || []);
      const candidates = users.filter((user) => !members.has(user.id));
      const fieldset = $("add-member-options");
      fieldset.textContent = "";
      const legend = document.createElement("legend");
      legend.textContent = "Select registered users";
      fieldset.appendChild(legend);
      for (const user of candidates) {
        const label = document.createElement("label");
        label.className = "group-member-option";
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = user.id;
        if (user.avatar_url) {
          const avatar = document.createElement("img");
          avatar.className = "group-member-avatar";
          avatar.src = user.avatar_url;
          avatar.alt = "";
          avatar.referrerPolicy = "no-referrer";
          label.append(checkbox, avatar, document.createTextNode(`${user.username} (${user.email})`));
        } else {
          label.append(checkbox, document.createTextNode(`${user.username} (${user.email})`));
        }
        fieldset.appendChild(label);
      }
      if (!candidates.length) {
        const note = document.createElement("p");
        note.textContent = "Everyone in your directory is already in this group.";
        fieldset.appendChild(note);
      }
      $("add-members-form").dataset.groupId = groupId;
      $("add-members-form").dataset.fromGroupInfo = String(fromGroupInfo);
      $("btn-confirm-add-members").disabled = candidates.length === 0;
      if (fromGroupInfo && $("group-info-dialog").open) $("group-info-dialog").close();
      $("add-members-dialog").showModal();
    } catch (error) {
      announce(`Could not load eligible group members: ${error.message}`);
    } finally {
      if (openButton) openButton.disabled = false;
    }
  }

  function renderPinnedBanner() {
    const pinned = state.messages.filter((m) => m.is_pinned);
    const banner = $("pinned-banner");
    if (pinned.length === 0) {
      banner.classList.add("hidden");
      return;
    }
    const latest = pinned[pinned.length - 1];
    $("pinned-banner-text").textContent = `Pinned (${pinned.length}): ${latest.content}`;
    banner.classList.remove("hidden");
  }

  function formatTime(iso) {
    if (!iso) return "";
    const date = parseTimestamp(iso);
    if (Number.isNaN(date.getTime())) return "";
    const timeOptions = { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: true };
    const time = new Intl.DateTimeFormat("en-IN", timeOptions).format(date);
    const dayKey = (value) => new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit" }).format(value);
    const today = new Date();
    const yesterday = new Date(today.getTime() - 86400000);
    if (dayKey(date) === dayKey(today)) return time;
    if (dayKey(date) === dayKey(yesterday)) return `Yesterday ${time}`;
    return new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", dateStyle: "medium", timeStyle: "short" }).format(date);
  }

  function parseTimestamp(value) {
    if (typeof value !== "string") return new Date(value);
    // Treat legacy timestamps without an offset as UTC, matching MongoDB BSON dates.
    const normalized = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(value) ? value : `${value}Z`;
    return new Date(normalized);
  }

  function mediaUrlWithToken(relativeUrl) {
    const base = state.apiBase.replace(/\/+$/, "");
    const sep = relativeUrl.includes("?") ? "&" : "?";
    return `${base}${relativeUrl}${sep}token=${encodeURIComponent(state.token)}`;
  }

  function renderMessages() {
    const list = $("message-list");
    list.textContent = "";

    let previousDay = "";
    for (const msg of state.messages) {
      const day = parseTimestamp(msg.created_at);
      const dayKey = new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata", year: "numeric", month: "2-digit", day: "2-digit" }).format(day);
      if (dayKey !== previousDay) {
        const divider = document.createElement("li");
        divider.className = "date-divider";
        divider.textContent = new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", dateStyle: "full" }).format(day);
        list.appendChild(divider);
        previousDay = dayKey;
      }
      const isMine = msg.sender_id === state.user.id;
      const li = document.createElement("li");
      li.className = `message-row ${isMine ? "outgoing" : "incoming"}`;

      const bubble = document.createElement("div");
      bubble.className = "message-bubble";

      if (state.activeGroupId && !isMine) {
        const senderName = document.createElement("strong");
        senderName.className = "group-sender-name";
        senderName.textContent = msg.sender_name || "Member";
        bubble.appendChild(senderName);
      }

      if (msg.forwarded_from) {
        const tag = document.createElement("span");
        tag.className = "msg-tag";
        tag.textContent = "Forwarded";
        bubble.appendChild(tag);
      }

      if (msg.reply_to) {
        const quoted = state.messages.find((m) => m.id === msg.reply_to);
        const quote = document.createElement("div");
        quote.className = "msg-quote";
        quote.textContent = quoted ? `Reply: ${quoted.content}` : `Replying to #${msg.reply_to.slice(-6)}`;
        bubble.appendChild(quote);
      }

      if (msg.attachment && msg.attachment.url) {
        const fileUrl = mediaUrlWithToken(msg.attachment.url);
        if (msg.message_type === "image") {
          const img = document.createElement("img");
          img.className = "msg-media-img";
          img.src = fileUrl;
          img.alt = msg.attachment.original_filename || "Shared image";
          img.loading = "lazy";
          bubble.appendChild(img);
        } else if (msg.message_type === "video") {
          const video = document.createElement("video");
          video.className = "msg-media-video";
          video.controls = true;
          video.src = fileUrl;
          bubble.appendChild(video);
        } else if (msg.message_type === "voice") {
          if (Array.isArray(msg.attachment.waveform) && msg.attachment.waveform.length > 0) {
            const wave = document.createElement("div");
            wave.className = "waveform-row";
            for (const level of msg.attachment.waveform) {
              const bar = document.createElement("span");
              bar.className = "waveform-bar";
              bar.style.height = `${Math.max(15, level)}%`;
              wave.appendChild(bar);
            }
            bubble.appendChild(wave);
          }
          const audio = document.createElement("audio");
          audio.controls = true;
          audio.src = fileUrl;
          bubble.appendChild(audio);
        } else {
          const link = document.createElement("a");
          link.href = fileUrl;
          link.download = msg.attachment.original_filename || "document";
          link.target = "_blank";
          link.rel = "noopener";
          link.textContent = `Download: ${msg.attachment.original_filename || "file"}`;
          bubble.appendChild(link);
        }
      }

      const bodyText = document.createElement("p");
      bodyText.textContent = msg.content;
      bubble.appendChild(bodyText);

      const meta = document.createElement("div");
      meta.className = "msg-meta";
      const timeSpan = document.createElement("span");
      timeSpan.textContent = formatTime(msg.created_at);
      meta.appendChild(timeSpan);

      if (msg.edited) {
        const editedSpan = document.createElement("span");
        editedSpan.textContent = "(edited)";
        meta.appendChild(editedSpan);
      }
      if (msg.is_starred) {
        const starSpan = document.createElement("span");
        starSpan.textContent = "★";
        meta.appendChild(starSpan);
      }
      if (msg.is_pinned) {
        const pinSpan = document.createElement("span");
        pinSpan.textContent = "📌";
        meta.appendChild(pinSpan);
      }
      if (msg.unread_by_me) {
        const unreadSpan = document.createElement("span");
        unreadSpan.textContent = "Unread";
        meta.appendChild(unreadSpan);
      }
      if (msg.expires_at) {
        const expSpan = document.createElement("span");
        expSpan.textContent = `Expires ${formatTime(msg.expires_at)}`;
        meta.appendChild(expSpan);
      }
      if (isMine) {
        const tick = document.createElement("span");
        if (msg.delivery_status === "read") {
          tick.textContent = "✓✓ Read";
          tick.className = "status-read";
        } else if (msg.delivery_status === "delivered") {
          tick.textContent = "✓✓";
        } else {
          tick.textContent = "✓";
        }
        meta.appendChild(tick);
      }
      if (msg.send_failed) {
        const failed = document.createElement("span");
        failed.className = "status-failed";
        failed.textContent = "Not sent";
        meta.appendChild(failed);
      }
      bubble.appendChild(meta);

      if (Array.isArray(msg.reactions) && msg.reactions.length > 0) {
        const grouped = new Map();
        for (const r of msg.reactions) {
          const entry = grouped.get(r.emoji) || { count: 0, mine: false };
          entry.count += 1;
          if (r.user_id === state.user.id) entry.mine = true;
          grouped.set(r.emoji, entry);
        }
        const reactionRow = document.createElement("div");
        reactionRow.className = "reaction-row";
        for (const [emoji, info] of grouped.entries()) {
          const chip = document.createElement("button");
          chip.type = "button";
          chip.className = "reaction-chip";
          chip.textContent = `${emoji} ${info.count}`;
          chip.addEventListener("click", () => toggleReaction(msg, emoji, info.mine));
          reactionRow.appendChild(chip);
        }
        bubble.appendChild(reactionRow);
      }

      const actions = document.createElement("div");
      actions.className = "msg-actions";
      addActionBtn(actions, "Reply", () => startReply(msg));
      addActionBtn(actions, "React", () => openEmojiPicker(msg));
      addDeleteMenu(actions, msg, isMine);
      addMoreMenu(actions, msg, isMine);

      li.append(actions, bubble);
      list.appendChild(li);
    }

    list.scrollTop = list.scrollHeight;
  }

  function addActionBtn(container, label, handler) {
    const icons = {
      Reply: '<path d="M9 17 4 12l5-5"/><path d="M4 12h10a6 6 0 0 1 6 6v1"/>',
      Forward: '<path d="m15 17 5-5-5-5"/><path d="M20 12H10a6 6 0 0 0-6 6v1"/>',
      Copy: '<rect x="8" y="8" width="12" height="12" rx="2"/><path d="M16 8V5a2 2 0 0 0-2-2H5a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h3"/>',
      React: '<circle cx="12" cy="12" r="9"/><path d="M8 14s1.5 2 4 2 4-2 4-2"/><path d="M9 9h.01M15 9h.01"/>',
      Star: '<path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-3-5.6 3 1.1-6.2L3 9.6l6.2-.9L12 3Z"/>',
      Unstar: '<path d="m12 3 2.8 5.7 6.2.9-4.5 4.4 1.1 6.2-5.6-3-5.6 3 1.1-6.2L3 9.6l6.2-.9L12 3Z" fill="currentColor"/>',
      Pin: '<path d="m16 3 5 5-4 1-4 4-1 5-2-2-4 4"/><path d="m8 8 8 8"/>',
      Unpin: '<path d="m16 3 5 5-4 1-4 4-1 5-2-2-4 4"/><path d="m8 8 8 8"/>',
      Unread: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m3 7 9 6 9-6"/>',
      Info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5M12 8h.01"/>',
      Edit: '<path d="M12 20h9"/><path d="m16.5 3.5 4 4L8 20l-5 1 1-5 12.5-12.5Z"/>',
      Delete: '<path d="M3 6h18M8 6V4h8v2m3 0-1 14H6L5 6m4 4v6m6-6v6"/>',
      "Delete for everyone": '<path d="M3 6h18M8 6V4h8v2m3 0-1 14H6L5 6m4 4v6m6-6v6"/><path d="m9 11 6 6m0-6-6 6"/>',
    };
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "message-action";
    btn.setAttribute("aria-label", label);
    btn.title = label;
    btn.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${icons[label] || icons.Info}</svg>`;
    btn.addEventListener("click", handler);
    container.appendChild(btn);
  }

  function addDeleteMenu(container, msg, isMine) {
    const menu = document.createElement("details");
    menu.className = "message-menu delete-menu";
    const summary = document.createElement("summary");
    summary.title = "Delete options";
    summary.setAttribute("aria-label", "Delete options");
    summary.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18M8 6V4h8v2m3 0-1 14H6L5 6m4 4v6m6-6v6"/></svg>';
    const popup = document.createElement("div"); popup.className = "message-menu-popup";
    const choices = [["Delete for me", deleteForMe]];
    if (isMine) choices.push(["Delete for everyone", deleteForEveryone]);
    for (const [label, action] of choices) {
      const button = document.createElement("button"); button.type = "button"; button.textContent = label; button.title = label;
      button.addEventListener("click", async () => { menu.open = false; await action(msg); });
      popup.appendChild(button);
    }
    menu.append(summary, popup); container.appendChild(menu);
  }

  function addMoreMenu(container, msg, isMine) {
    const menu = document.createElement("details");
    menu.className = "message-menu more-menu";
    const summary = document.createElement("summary");
    summary.title = "More message actions";
    summary.setAttribute("aria-label", "More message actions");
    summary.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="currentColor"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>';
    const popup = document.createElement("div"); popup.className = "message-menu-popup more-popup";
    const entries = [
      ["Forward", () => openForwardDialog(msg)],
      ["Copy", () => copyMessage(msg)],
      [msg.is_starred ? "Unstar" : "Star", () => toggleStar(msg)],
      [msg.is_pinned ? "Unpin" : "Pin", () => togglePin(msg)],
      ["Unread", () => markMessageUnread(msg)],
      ["Info", () => openInfoDialog(msg)],
    ];
    if (isMine && msg.message_type === "text") entries.push(["Edit", () => startEdit(msg)]);
    for (const [label, action] of entries) {
      const wrap = document.createElement("div"); wrap.className = "overflow-action";
      addActionBtn(wrap, label, () => { menu.open = false; action(); });
      popup.appendChild(wrap);
    }
    menu.append(summary, popup); container.appendChild(menu);
  }

  function hasMyReaction(msg, emoji) {
    return (msg.reactions || []).some((r) => r.user_id === state.user.id && r.emoji === emoji);
  }

  async function toggleReaction(msg, emoji, remove) {
    if (remove) {
      const res = await apiFetch(
        `/messages/${msg.id}/reaction?emoji=${encodeURIComponent(emoji)}`,
        { method: "DELETE" },
      );
      msg.reactions = res.reactions || [];
    } else {
      const res = await apiFetch(`/messages/${msg.id}/reaction`, {
        method: "POST",
        json: { emoji },
      });
      msg.reactions = res.reactions || [];
    }
    renderMessages();
  }

  const reactionEmojis = (() => {
    const values = [];
    for (const [start, end] of [[0x2600, 0x27bf], [0x1f300, 0x1faff]]) {
      for (let point = start; point <= end; point += 1) {
        const emoji = String.fromCodePoint(point);
        if (/\p{Extended_Pictographic}/u.test(emoji)) values.push(emoji);
      }
    }
    for (let first = 0x1f1e6; first <= 0x1f1ff; first += 1) {
      for (let second = 0x1f1e6; second <= 0x1f1ff; second += 1) values.push(String.fromCodePoint(first, second));
    }
    values.push("0️⃣", "1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "#️⃣", "*️⃣");
    return Array.from(new Set(values));
  })();

  function openEmojiPicker(msg) {
    const picker = $("emoji-picker");
    picker.textContent = "";
    for (const emoji of reactionEmojis) {
      const button = document.createElement("button");
      button.type = "button"; button.textContent = emoji; button.title = `React ${emoji}`;
      button.addEventListener("click", async () => {
        await toggleReaction(msg, emoji, hasMyReaction(msg, emoji));
        $("emoji-dialog").close();
      });
      picker.appendChild(button);
    }
    $("emoji-dialog").showModal();
  }

  async function sendCallSignal(type, payload = {}) {
    if (!state.callPeerId) return;
    try {
      await apiFetch("/calls/signal", { method: "POST", json: { type, to: state.callPeerId, ...payload } });
    } catch (error) { announce(error.message || "Call signal failed"); }
  }

  async function prepareCall(peerId) {
    if (!navigator.mediaDevices?.getUserMedia || !window.RTCPeerConnection) throw new Error("Voice calling requires HTTPS or localhost and WebRTC support.");
    state.callPeerId = peerId;
    state.callStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    state.peerConnection = new RTCPeerConnection({ iceServers: [{ urls: "stun:stun.l.google.com:19302" }] });
    state.callStream.getTracks().forEach((track) => state.peerConnection.addTrack(track, state.callStream));
    state.peerConnection.ontrack = (event) => { $("remote-audio").srcObject = event.streams[0]; };
    state.peerConnection.onicecandidate = (event) => { if (event.candidate) sendCallSignal("call_ice", { candidate: event.candidate }); };
    $("call-dialog").showModal();
  }

  async function startCall() {
    if (!state.activePeerId) return announce("Choose someone to call first.");
    try {
      await prepareCall(state.activePeerId);
      $("call-status").textContent = "Calling…";
      const offer = await state.peerConnection.createOffer();
      await state.peerConnection.setLocalDescription(offer);
      sendCallSignal("call_offer", { offer });
    } catch (error) { endCall(false); announce(error.message || "Microphone access failed"); }
  }

  async function receiveCall(data) {
    const user = state.users.find((item) => item.id === data.from);
    if (!window.confirm(`Incoming voice call${user ? ` from ${user.username}` : ""}. Answer?`)) {
      state.callPeerId = data.from; sendCallSignal("call_reject"); state.callPeerId = null; return;
    }
    try {
      await prepareCall(data.from);
      await state.peerConnection.setRemoteDescription(data.offer);
      const answer = await state.peerConnection.createAnswer();
      await state.peerConnection.setLocalDescription(answer);
      sendCallSignal("call_answer", { answer });
      $("call-status").textContent = "Connected";
    } catch (error) { endCall(true); announce(error.message || "Could not answer call"); }
  }

  function endCall(notifyPeer = true) {
    if (notifyPeer) sendCallSignal("call_end");
    if (state.peerConnection) state.peerConnection.close();
    state.callStream?.getTracks().forEach((track) => track.stop());
    state.peerConnection = null; state.callStream = null; state.callPeerId = null;
    $("remote-audio").srcObject = null;
    if ($("call-dialog").open) $("call-dialog").close();
  }

  async function toggleStar(msg) {
    if (msg.is_starred) {
      await apiFetch(`/messages/${msg.id}/star`, { method: "DELETE" });
      msg.is_starred = false;
    } else {
      await apiFetch(`/messages/${msg.id}/star`, { method: "POST" });
      msg.is_starred = true;
    }
    renderMessages();
  }

  async function togglePin(msg) {
    if (msg.is_pinned) {
      await apiFetch(`/messages/${msg.id}/pin`, { method: "DELETE" });
      msg.is_pinned = false;
    } else {
      await apiFetch(`/messages/${msg.id}/pin`, { method: "POST" });
      msg.is_pinned = true;
    }
    renderMessages();
    renderPinnedBanner();
  }

  async function markMessageUnread(msg) {
    await apiFetch(`/messages/${msg.id}/unread`, { method: "POST" });
    msg.unread_by_me = true;
    renderMessages();
    await loadConversations();
    announce("Message marked as unread");
  }

  async function copyMessage(msg) {
    const data = await apiFetch(`/messages/${msg.id}/copy`);
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(data.copy_text);
    }
    announce("Copied message to clipboard");
  }

  function startReply(msg) {
    cancelEdit();
    state.replyTo = msg;
    $("reply-banner-text").textContent = msg.content;
    $("reply-banner").classList.remove("hidden");
    $("message-input").focus();
  }

  function cancelReply() {
    state.replyTo = null;
    $("reply-banner").classList.add("hidden");
  }

  function startEdit(msg) {
    cancelReply();
    state.editingMessage = msg;
    $("edit-banner-text").textContent = msg.content;
    $("edit-banner").classList.remove("hidden");
    $("message-input").value = msg.content;
    $("message-input").focus();
  }

  function cancelEdit() {
    state.editingMessage = null;
    $("edit-banner").classList.add("hidden");
  }

  async function deleteForMe(msg) {
    await apiFetch(`/messages/${msg.id}/me`, { method: "DELETE" });
    state.messages = state.messages.filter((m) => m.id !== msg.id);
    renderMessages();
  }

  async function deleteForEveryone(msg) {
    await apiFetch(`/messages/${msg.id}/everyone`, { method: "DELETE" });
    state.messages = state.messages.filter((m) => m.id !== msg.id);
    renderMessages();
    renderPinnedBanner();
  }

  async function openInfoDialog(msg) {
    const info = await apiFetch(`/messages/${msg.id}/info`);
    const dl = $("info-dialog-body");
    dl.textContent = "";

    const rows = [
      ["Message ID", info.message_id],
      ["Type", info.message_type],
      ["Delivery Status", info.delivery_status],
      ["Created At", info.created_at || "-"],
      ["Delivered At", info.delivered_at || "-"],
      ["Read At", info.read_at || "-"],
      ["Edited", info.edited ? `Yes (${info.edited_at || ""})` : "No"],
      ["Starred", info.is_starred ? "Yes" : "No"],
      ["Pinned", info.is_pinned ? "Yes" : "No"],
      ["Expires At", info.expires_at || "Never"],
      ["SHA-256", info.attachment?.sha256 || "-"],
    ];

    for (const [label, value] of rows) {
      const dt = document.createElement("dt");
      dt.textContent = label;
      const dd = document.createElement("dd");
      dd.textContent = String(value);
      dl.append(dt, dd);
    }

    $("info-dialog").showModal();
  }

  function openForwardDialog(msg) {
    state.forwardingMessage = msg;
    $("forward-preview").textContent = msg.content;
    const list = $("forward-users-list");
    list.textContent = "";

    for (const user of state.users) {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chat-item-btn";
      btn.textContent = `${user.username} (${user.email})`;
      btn.addEventListener("click", async () => {
        await apiFetch(`/messages/${msg.id}/forward`, {
          method: "POST",
          json: { receiver_id: user.id },
        });
        $("forward-dialog").close();
        announce(`Message forwarded to ${user.username}`);
        await loadConversations();
      });
      li.appendChild(btn);
      list.appendChild(li);
    }

    $("forward-dialog").showModal();
  }

  async function openCollectionDialog(kind) {
    const title = kind === "starred" ? "Starred Messages" : "Pinned Messages";
    $("collection-dialog-title").textContent = title;
    const path =
      kind === "starred"
        ? "/messages/starred"
        : state.activePeerId
          ? `/messages/pinned?other_user_id=${encodeURIComponent(state.activePeerId)}`
          : "/messages/pinned";

    const items = await apiFetch(path);
    const list = $("collection-dialog-list");
    list.textContent = "";

    if (items.length === 0) {
      const li = document.createElement("li");
      li.textContent = `No ${kind} messages found.`;
      list.appendChild(li);
    } else {
      for (const item of items) {
        const li = document.createElement("li");
        li.className = "panel-box";
        li.textContent = `[${formatTime(item.created_at)}] ${item.content}`;
        list.appendChild(li);
      }
    }
    $("collection-dialog").showModal();
  }

  async function openWorkersDialog() {
    const stats = await apiFetch("/system/concurrency");
    $("workers-dialog-body").textContent = JSON.stringify(stats, null, 2);
    $("workers-dialog").showModal();
  }

  async function handleComposerSubmit(event) {
    event.preventDefault();
    if (!state.activePeerId && !state.activeGroupId) return;
    const generation = state.chatGeneration;
    const conversationId = state.activeConversationId;
    const peerId = state.activePeerId;
    const groupId = state.activeGroupId;

    const input = $("message-input");
    const content = input.value.trim();
    if (!content) return;

    if (state.editingMessage) {
      const updated = await apiFetch(`/messages/${state.editingMessage.id}`, {
        method: "PATCH",
        json: { content },
      });
      if (generation !== state.chatGeneration) return;
      upsertMessage(updated);
      cancelEdit();
      input.value = "";
      renderMessages();
      return;
    }

    if (state.replyTo) {
      const replied = await apiFetch(`/messages/${state.replyTo.id}/reply`, {
        method: "POST",
        json: { content },
      });
      if (generation !== state.chatGeneration) return;
      upsertMessage(replied);
      cancelReply();
      input.value = "";
      renderMessages();
      await loadConversations();
      return;
    }

    const sendButton = $("btn-send");
    const sendError = $("chat-send-error");
    sendError.classList.add("hidden");
    sendButton.disabled = true;
    const pending = {
      id: `pending-${Date.now()}-${Math.random().toString(16).slice(2)}`,
      sender_id: state.user.id,
      receiver_id: peerId,
      group_id: groupId,
      conversation_id: conversationId,
      conversation_type: groupId ? "group" : "direct",
      content,
      message_type: "text",
      created_at: new Date().toISOString(),
      delivery_status: "sent",
      reactions: [],
      send_failed: false,
    };
    state.messages.push(pending);
    renderMessages();
    try {
      const created = await apiFetch(groupId ? `/groups/${groupId}/messages` : "/messages", {
        method: "POST",
        json: groupId ? { content } : { receiver_id: peerId, content },
      });
      if (generation !== state.chatGeneration || state.activeConversationId !== conversationId) return;
      state.messages = state.messages.filter((message) => message.id !== pending.id);
      upsertMessage(created);
      input.value = "";
      renderMessages();
      (groupId ? loadGroups() : loadConversations()).catch(() => {});
    } catch (error) {
      if (generation !== state.chatGeneration || state.activeConversationId !== conversationId) return;
      pending.send_failed = true;
      sendError.textContent = `Message not sent: ${error.message}. Check the connection or whether this user is blocked.`;
      sendError.classList.remove("hidden");
      renderMessages();
    } finally {
      sendButton.disabled = false;
      input.focus();
    }
  }

  async function uploadMediaFile(file) {
    if (!file || !state.activePeerId) return;
    const formData = new FormData();
    formData.append("receiver_id", state.activePeerId);
    formData.append("file", file);
    if (state.replyTo) formData.append("reply_to", state.replyTo.id);

    const created = await apiFetch("/messages/media", {
      method: "POST",
      body: formData,
    });
    upsertMessage(created);
    cancelReply();
    renderMessages();
    await loadConversations();
  }

  async function uploadVoiceFile(file, durationSeconds = null) {
    if (!file || !state.activePeerId) return;
    const formData = new FormData();
    formData.append("receiver_id", state.activePeerId);
    formData.append("file", file);
    if (durationSeconds !== null) {
      formData.append("duration_seconds", String(durationSeconds));
    }
    if (state.replyTo) formData.append("reply_to", state.replyTo.id);

    const created = await apiFetch("/messages/voice", {
      method: "POST",
      body: formData,
    });
    upsertMessage(created);
    cancelReply();
    renderMessages();
    await loadConversations();
  }

  async function toggleVoiceRecording() {
    const btn = $("btn-record-voice");
    if (state.mediaRecorder && state.mediaRecorder.state === "recording") {
      state.mediaRecorder.stop();
      btn.textContent = "Voice";
      btn.classList.remove("recording");
      return;
    }

    if (!navigator.mediaDevices || !window.MediaRecorder) {
      $("voice-file-input").click();
      return;
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const recorder = new MediaRecorder(stream);
      state.mediaRecorder = recorder;
      state.audioChunks = [];
      state.recordingStartedAt = Date.now();

      recorder.addEventListener("dataavailable", (e) => {
        if (e.data.size > 0) state.audioChunks.push(e.data);
      });

      recorder.addEventListener("stop", async () => {
        const duration = Math.max(0.5, (Date.now() - state.recordingStartedAt) / 1000);
        const blob = new Blob(state.audioChunks, { type: "audio/webm" });
        const file = new File([blob], "voice-note.webm", { type: "audio/webm" });
        stream.getTracks().forEach((track) => track.stop());
        await uploadVoiceFile(file, Number(duration.toFixed(1)));
      });

      recorder.start();
      btn.textContent = "Stop";
      btn.classList.add("recording");
    } catch {
      $("voice-file-input").click();
    }
  }

  function bindEvents() {
    setupDialogFallbacks();

    const apiInput = $("api-base-url");
    apiInput.value = state.apiBase;
    apiInput.addEventListener("change", () => {
      state.apiBase = apiInput.value.trim() || defaultApiBase;
      localStorage.setItem("pulsechat_api_base", state.apiBase);
    });

    $("tab-login").addEventListener("click", () => switchAuthTab("login"));
    $("tab-register").addEventListener("click", () => switchAuthTab("register"));

    $("login-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      showAuthError("");
      try {
        const data = await apiFetch("/auth/login", {
          method: "POST",
          json: {
            email: $("login-email").value.trim(),
            password: $("login-password").value,
          },
        });
        state.token = data.access_token;
        sessionStorage.setItem("pulsechat_token", state.token);
        await enterApp();
      } catch (err) {
        showAuthError(err.message);
      }
    });

    $("register-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      showAuthError("");
      try {
        await apiFetch("/auth/register", {
          method: "POST",
          json: {
            username: $("reg-username").value.trim(),
            email: $("reg-email").value.trim(),
            password: $("reg-password").value,
          },
        });
        const loginData = await apiFetch("/auth/login", {
          method: "POST",
          json: {
            email: $("reg-email").value.trim(),
            password: $("reg-password").value,
          },
        });
        state.token = loginData.access_token;
        sessionStorage.setItem("pulsechat_token", state.token);
        await enterApp();
      } catch (err) {
        showAuthError(err.message);
      }
    });

    $("btn-logout").addEventListener("click", () => {
      sessionStorage.removeItem("pulsechat_token");
      state.token = "";
      state.user = null;
      state.activePeerId = null;
      state.activeGroupId = null;
      state.activeConversationId = null;
      state.messages = [];
      state.conversations = [];
      state.groups = [];
      if (state.ws) state.ws.close();
      $("active-chat").classList.add("hidden");
      $("empty-chat-state").classList.remove("hidden");
      $("message-list").textContent = "";
      $("app-shell").classList.add("hidden");
      $("auth-screen").classList.remove("hidden");
    });

    $("btn-refresh-chats").addEventListener("click", () => {
      loadConversations();
      loadUsers();
      loadGroups();
    });

    $("btn-create-group").addEventListener("click", () => {
      const fieldset = $("group-member-options");
      fieldset.textContent = "";
      const legend = document.createElement("legend"); legend.textContent = "Choose members"; fieldset.appendChild(legend);
      for (const user of state.users) {
        const label = document.createElement("label"); label.className = "group-member-option";
        const checkbox = document.createElement("input"); checkbox.type = "checkbox"; checkbox.value = user.id;
        label.append(checkbox, document.createTextNode(`${user.username} (${user.email})`));
        fieldset.appendChild(label);
      }
      $("group-name").value = "";
      $("group-dialog").showModal();
    });
    $("btn-cancel-group").addEventListener("click", () => $("group-dialog").close());
    $("group-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const memberIds = Array.from($("group-member-options").querySelectorAll("input:checked"), (input) => input.value);
      if (!memberIds.length) return announce("Choose at least one other group member.");
      try {
        const group = await apiFetch("/groups", { method: "POST", json: { name: $("group-name").value.trim(), member_ids: memberIds } });
        $("group-dialog").close();
        await loadGroups();
        await openGroup(group);
      } catch (error) { announce(`Could not create group: ${error.message}`); }
    });
    $("btn-add-members").addEventListener("click", () => openAddMembersDialog(false));
    $("btn-info-add-members").addEventListener("click", () => openAddMembersDialog(true));
    $("btn-group-info").addEventListener("click", async () => {
      if (!state.activeGroupId) return;
      try {
        const group = await apiFetch(`/groups/${state.activeGroupId}`);
        const canManage = (group.admins || [group.owner_id]).includes(state.user.id);
        $("group-info-name").textContent = group.name;
        $("group-info-description").textContent = group.description || "No description";
        $("group-info-count").textContent = `${group.member_count} members`;
        $("group-edit-name").value = group.name;
        $("group-edit-description").value = group.description || "";
        $("group-edit-name").disabled = !canManage;
        $("group-edit-description").disabled = !canManage;
        $("btn-save-group").hidden = !canManage;
        $("btn-info-add-members").hidden = !canManage;
        $("btn-leave-group").hidden = group.owner_id === state.user.id;
        const memberList = $("group-info-members");
        memberList.textContent = "";
        for (const member of group.member_details || []) {
          const li = document.createElement("li");
          if (member.avatar_url) {
            const avatar = document.createElement("img"); avatar.className = "group-member-avatar"; avatar.src = member.avatar_url; avatar.alt = ""; avatar.referrerPolicy = "no-referrer"; li.appendChild(avatar);
          }
          const label = document.createElement("span"); label.textContent = `${member.username}${member.role === "admin" ? " · Admin" : ""}${member.email ? ` (${member.email})` : ""}`; li.appendChild(label);
          if ((group.admins || []).includes(state.user.id) && member.id !== group.owner_id) {
            const remove = document.createElement("button"); remove.type = "button"; remove.className = "btn small ghost"; remove.textContent = "Remove";
            remove.addEventListener("click", async () => { await apiFetch(`/groups/${group.group_id}/members/${member.id}`, { method: "DELETE" }); await loadGroups(); $("btn-group-info").click(); });
            li.append(" ", remove);
          }
          memberList.appendChild(li);
        }
        $("group-info-dialog").showModal();
      } catch (error) { announce(`Could not load group information: ${error.message}`); }
    });
    $("btn-save-group").addEventListener("click", async () => {
      if (!state.activeGroupId) return;
      try {
        const updated = await apiFetch(`/groups/${state.activeGroupId}`, { method: "PATCH", json: { name: $("group-edit-name").value.trim(), description: $("group-edit-description").value.trim() } });
        $("group-info-dialog").close(); await loadGroups(); await openGroup(updated); announce("Group details updated");
      } catch (error) { announce(`Could not update group: ${error.message}`); }
    });
    $("btn-leave-group").addEventListener("click", async () => {
      if (!state.activeGroupId) return;
      try { await apiFetch(`/groups/${state.activeGroupId}/leave`, { method: "POST" }); $("group-info-dialog").close(); state.activeGroupId = null; $("active-chat").classList.add("hidden"); $("empty-chat-state").classList.remove("hidden"); await loadGroups(); }
      catch (error) { announce(`Could not leave group: ${error.message}`); }
    });
    $("btn-close-group-info").addEventListener("click", () => $("group-info-dialog").close());
    $("btn-cancel-add-members").addEventListener("click", () => $("add-members-dialog").close());
    $("add-members-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const groupId = $("add-members-form").dataset.groupId;
      if (!groupId) return;
      const userIds = Array.from($("add-member-options").querySelectorAll("input:checked"), (input) => input.value);
      if (!userIds.length) return announce("Select at least one person to add.");
      const submitButton = $("btn-confirm-add-members");
      const errorBox = $("add-members-error");
      submitButton.disabled = true;
      submitButton.textContent = "Adding…";
      errorBox.textContent = "";
      errorBox.classList.add("hidden");
      let group;
      try {
        group = await apiFetch(`/groups/${groupId}/members`, { method: "POST", json: { user_ids: userIds } });
      } catch (error) {
        errorBox.textContent = `Could not add members: ${error.message}`;
        errorBox.classList.remove("hidden");
        submitButton.disabled = false;
        submitButton.textContent = "Add Members";
        return;
      }
      try {
        state.groups = state.groups.map((existing) => existing.group_id === groupId ? { ...existing, ...group } : existing);
        $("add-members-dialog").close();
        if (state.activeGroupId === groupId) {
          $("chat-peer-status").textContent = `Group · ${group.member_count} members`;
          await openGroup(state.groups.find((item) => item.group_id === groupId) || group);
        }
        announce("Group members added");
        await loadGroups();
        if ($("add-members-form").dataset.fromGroupInfo === "true" && state.activeGroupId === groupId) $("btn-group-info").click();
      } catch (error) {
        announce(`Members were added, but the group view could not refresh: ${error.message}`);
      } finally {
        submitButton.disabled = false;
        submitButton.textContent = "Add Members";
      }
    });

    $("search-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const q = $("search-input").value.trim();
      if (!q) return;
      const results = await apiFetch(`/messages/search?q=${encodeURIComponent(q)}`);
      const list = $("search-results-list");
      list.textContent = "";
      if (results.length === 0) {
        const li = document.createElement("li");
        li.textContent = "No matching messages.";
        list.appendChild(li);
      } else {
        for (const item of results) {
          const li = document.createElement("li");
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "chat-item-btn";
          btn.textContent = `${item.content} (${formatTime(item.created_at)})`;
          btn.addEventListener("click", () => {
            const peerId = item.sender_id === state.user.id ? item.receiver_id : item.sender_id;
            const user = state.users.find((u) => u.id === peerId);
            if (user) openChatWithUser(user);
          });
          li.appendChild(btn);
          list.appendChild(li);
        }
      }
      $("search-results-panel").classList.remove("hidden");
    });

    $("btn-close-search").addEventListener("click", () => {
      $("search-results-panel").classList.add("hidden");
      $("search-input").value = "";
    });

    $("disappearing-select").addEventListener("change", async (e) => {
      if (!state.activeConversationId) return;
      const val = Number(e.target.value);
      await apiFetch(`/conversations/${state.activeConversationId}/disappearing`, {
        method: "PUT",
        json: { disappearing_seconds: val > 0 ? val : null },
      });
      announce(val > 0 ? `Disappearing messages set to ${val}s` : "Disappearing messages turned off");
    });

    $("btn-mark-conv-unread").addEventListener("click", async () => {
      if (!state.activeConversationId) return;
      await apiFetch(`/conversations/${state.activeConversationId}/unread`, { method: "POST" });
      await loadConversations();
      announce("Conversation marked as unread");
    });

    $("btn-export-chat").addEventListener("click", async () => {
      if (!state.activePeerId) return;
      const payload = await apiFetch(`/messages/${state.activePeerId}/export`);
      $("collection-dialog-title").textContent = `Chat Export (${payload.total_messages} messages)`;
      const list = $("collection-dialog-list");
      list.textContent = "";
      const pre = document.createElement("pre");
      pre.className = "code-box";
      pre.textContent = payload.transcript || "No messages to export.";
      list.appendChild(pre);
      $("collection-dialog").showModal();
    });

    $("btn-starred").addEventListener("click", () => openCollectionDialog("starred"));
    $("btn-pinned").addEventListener("click", () => openCollectionDialog("pinned"));
    $("btn-view-pinned").addEventListener("click", () => openCollectionDialog("pinned"));
    $("btn-workers").addEventListener("click", openWorkersDialog);
    $("btn-refresh-workers").addEventListener("click", openWorkersDialog);
    $("btn-notifications").addEventListener("click", async () => {
      if (!("Notification" in window)) return announce("Browser notifications are unavailable.");
      const enabled = !state.user.notifications_enabled;
      if (enabled && Notification.permission !== "granted") {
        const permission = await Notification.requestPermission();
        if (permission !== "granted") return announce("Notification permission was not granted");
      }
      const result = await apiFetch("/users/me/settings", { method: "PATCH", json: { read_receipts_enabled: state.user.read_receipts_enabled !== false, notifications_enabled: enabled } });
      state.user.notifications_enabled = result.notifications_enabled;
      $("btn-notifications").textContent = `Notifications: ${enabled ? "On" : "Off"}`;
      announce(`Notifications ${enabled ? "enabled" : "disabled"}`);
    });
    $("btn-profile").addEventListener("click", () => {
      $("profile-username").value = state.user.username;
      $("profile-email").textContent = state.user.email;
      $("btn-block-user").textContent = state.blockedUsers.has(state.activePeerId) ? "Unblock this user" : "Block this user";
      $("profile-dialog").showModal();
    });
    $("profile-form").addEventListener("submit", async (event) => {
      event.preventDefault();
      const result = await apiFetch("/users/me/profile", { method: "PATCH", json: { username: $("profile-username").value.trim() } });
      state.user.username = result.username;
      $("current-user-label").textContent = `${result.username} (${state.user.email})`;
      $("profile-dialog").close(); await loadUsers(); announce("Profile updated");
    });
    $("btn-block-user").addEventListener("click", async () => {
      if (!state.activePeerId) return announce("Open a user chat first.");
      const isBlocked = state.blockedUsers.has(state.activePeerId);
      await apiFetch(`/users/${state.activePeerId}/block`, { method: isBlocked ? "DELETE" : "POST" });
      if (isBlocked) state.blockedUsers.delete(state.activePeerId); else state.blockedUsers.add(state.activePeerId);
      $("profile-dialog").close(); await loadUsers(); announce(isBlocked ? "User unblocked" : "User blocked");
    });
    $("btn-report-user").addEventListener("click", async () => {
      if (!state.activePeerId) return announce("Open a user chat first.");
      const reason = window.prompt("Why are you reporting this user?");
      if (reason?.trim()) { await apiFetch("/users/report", { method: "POST", json: { user_id: state.activePeerId, reason: reason.trim() } }); announce("Report submitted"); }
    });
    $("btn-call").addEventListener("click", startCall);
    $("btn-end-call").addEventListener("click", () => endCall(true));
    $("btn-emoji").addEventListener("click", () => {
      const last = state.messages[state.messages.length - 1];
      if (last) openEmojiPicker(last);
      else announce("Send a message before adding a reaction.");
    });

    $("btn-read-receipts").addEventListener("click", async () => {
      const nextValue = state.user?.read_receipts_enabled === false;
      const updated = await apiFetch("/users/me/settings", {
        method: "PATCH",
        json: { read_receipts_enabled: nextValue },
      });
      state.user.read_receipts_enabled = updated.read_receipts_enabled;
      updateReadReceiptsButton();
    });

    $("btn-cancel-reply").addEventListener("click", cancelReply);
    $("btn-cancel-edit").addEventListener("click", cancelEdit);

    $("btn-attach-media").addEventListener("click", () => $("media-file-input").click());
    $("media-file-input").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (file) await uploadMediaFile(file);
      e.target.value = "";
    });

    $("btn-record-voice").addEventListener("click", toggleVoiceRecording);
    $("btn-upload-voice").addEventListener("click", () => $("voice-file-input").click());
    $("voice-file-input").addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (file) await uploadVoiceFile(file);
      e.target.value = "";
    });

    const msgInput = $("message-input");
    const composerForm = $("composer-form");
    msgInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        if (event.isComposing || event.keyCode === 229) return;
        composerForm.requestSubmit();
      }
    });
    composerForm.addEventListener("submit", handleComposerSubmit);
  }

  document.addEventListener("DOMContentLoaded", async () => {
    bindEvents();
    if (state.token) {
      try {
        await enterApp();
      } catch {
        sessionStorage.removeItem("pulsechat_token");
        state.token = "";
      }
    }
  });
})();


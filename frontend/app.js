(() => {
  const defaultApiBase =
    window.location.protocol === "http:" || window.location.protocol === "https:"
      ? window.location.origin
      : "http://localhost:8000";

  const state = {
    apiBase: localStorage.getItem("pulsechat_api_base") || defaultApiBase,
    token: localStorage.getItem("pulsechat_token") || "",
    user: null,
    users: [],
    conversations: [],
    activePeerId: null,
    activeConversationId: null,
    messages: [],
    replyTo: null,
    editingMessage: null,
    forwardingMessage: null,
    ws: null,
    mediaRecorder: null,
    audioChunks: [],
    recordingStartedAt: 0,
    call: {
      peerConnection: null,
      remoteStream: null,
      localStream: null,
      active: false,
      partnerId: null,
      initiator: false,
    },
    groups: [],
    activeGroupId: null,
    selectedGroupMembers: new Set(),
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

  function saveTokens(data) {
    state.token = data.access_token;
    localStorage.setItem("pulsechat_token", data.access_token);
    localStorage.setItem("pulsechat_refresh", data.refresh_token);
  }

  function endSession() {
    localStorage.removeItem("pulsechat_token");
    localStorage.removeItem("pulsechat_refresh");
    state.token = "";
    state.user = null;
    state.users = [];
    state.conversations = [];
    state.groups = [];
    state.activePeerId = null;
    state.activeGroupId = null;
    state.activeConversationId = null;
    state.messages = [];
    state.replyTo = null;
    state.editingMessage = null;
    state.forwardingMessage = null;
    if (state.ws) state.ws.close();
    for (const dialog of document.querySelectorAll("dialog[open]")) {
      dialog.close();
    }
    $("active-chat").classList.add("hidden");
    $("empty-chat-state").classList.remove("hidden");
    $("app-shell").classList.add("hidden");
    $("auth-screen").classList.remove("hidden");
    switchAuthTab("login");
  }

  // A refresh token works only once, so only one tab or request may use it at a time.
  async function refreshTokens(failedToken) {
    const run = async () => {
      const latest = localStorage.getItem("pulsechat_token");
      if (latest && latest !== failedToken) {
        state.token = latest;
        return true;
      }
      const refreshToken = localStorage.getItem("pulsechat_refresh");
      if (!refreshToken) return false;
      const res = await fetch(`${state.apiBase.replace(/\/+$/, "")}/auth/refresh`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });
      if (!res.ok) return false;
      saveTokens(await res.json());
      return true;
    };
    return navigator.locks ? navigator.locks.request("pulsechat-refresh", run) : run();
  }

  async function apiFetch(path, options = {}, retried = false) {
    const usedToken = state.token;
    const headers = new Headers(options.headers || {});
    if (usedToken) {
      headers.set("Authorization", `Bearer ${usedToken}`);
    }
    if (options.json !== undefined) {
      headers.set("Content-Type", "application/json");
    }

    const res = await fetch(`${state.apiBase.replace(/\/+$/, "")}${path}`, {
      method: options.method || "GET",
      headers,
      body: options.json !== undefined ? JSON.stringify(options.json) : options.body,
    });

    if (res.status === 401 && usedToken && !retried) {
      if (await refreshTokens(usedToken)) {
        if (!state.ws || state.ws.readyState > 1) connectWebSocket();
        return apiFetch(path, options, true);
      }
      endSession();
    }

    if (!res.ok) {
      let detail = `Request failed (${res.status})`;
      try {
        const err = await res.json();
        detail = Array.isArray(err.detail)
          ? err.detail.map((item) => item.msg.replace("Value error, ", "")).join(". ")
          : err.detail || detail;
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
    });

    ws.addEventListener("close", () => {
      setWsStatus(false);
    });

    ws.addEventListener("message", async (event) => {
      let data;
      try {
        data = JSON.parse(event.data);
      } catch {
        return;
      }

      if (data.type === "new_message" || data.type === "message_sent") {
        const isCurrentChat =
          state.activePeerId &&
          (data.sender_id === state.activePeerId || data.receiver_id === state.activePeerId);

        if (isCurrentChat) {
          upsertMessage(data);
          renderMessages();
          if (data.type === "new_message" && data.sender_id === state.activePeerId) {
            await markActiveChatRead();
          }
        }
        await loadConversations();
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
      } else if (data.type === "disappearing_updated") {
        if (data.conversation_id === state.activeConversationId) {
          $("disappearing-select").value = String(data.disappearing_seconds || 0);
        }
        await loadConversations();
      } else if (data.type === "typing" && data.sender_id === state.activePeerId) {
        $("chat-peer-status").textContent = data.is_typing ? "Typing..." : "";
      } else if (data.type === "group_message") {
        if (state.activeGroupId && data.group_id === state.activeGroupId) {
          upsertMessage(data);
          renderMessages();
          if (data.sender_id !== state.user.id) {
            await markGroupRead(state.activeGroupId);
          }
        }
        await loadGroups();
      } else if (
        data.type === "group_updated" ||
        data.type === "group_added" ||
        data.type === "group_removed" ||
        data.type === "group_deleted"
      ) {
        if (
          (data.type === "group_removed" || data.type === "group_deleted") &&
          state.activeGroupId === data.group_id
        ) {
          state.activeGroupId = null;
          state.messages = [];
          $("active-chat").classList.add("hidden");
          $("empty-chat-state").classList.remove("hidden");
        }
        await loadGroups();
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
    connectWebSocket();
    await Promise.all([loadUsers(), loadConversations(), loadGroups()]);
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
    renderGroups();
  }

  function renderGroups() {
    const list = $("groups-list");
    list.textContent = "";
    for (const group of state.groups) {
      const li = document.createElement("li");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chat-item-btn";
      if (state.activeGroupId === group.group_id) btn.classList.add("active");

      const top = document.createElement("div");
      top.className = "chat-item-top";
      const nameSpan = document.createElement("span");
      nameSpan.textContent = group.name;
      top.appendChild(nameSpan);

      if (group.unread_count) {
        const badge = document.createElement("span");
        badge.className = "unread-badge";
        badge.textContent = group.unread_count > 0 ? String(group.unread_count) : "Unread";
        top.appendChild(badge);
      }

      const sub = document.createElement("div");
      sub.className = "chat-item-sub";
      sub.textContent = `${group.member_count} members · ${group.last_message ? group.last_message.content : "No messages yet"}`;

      btn.append(top, sub);
      btn.addEventListener("click", () => openGroupChat(group));
      li.appendChild(btn);
      list.appendChild(li);
    }
  }

  async function openGroupChat(group) {
    state.activeGroupId = group.group_id;
    state.activePeerId = null;
    state.activeConversationId = null;
    state.messages = [];
    state.selectedGroupMembers = new Set();

    $("empty-chat-state").classList.add("hidden");
    $("active-chat").classList.remove("hidden");
    $("chat-peer-name").textContent = group.name;
    $("chat-peer-status").textContent = `Group · ${group.member_count} members`;

    await loadGroupMessages(group.group_id);
    await markGroupRead(group.group_id);
    await Promise.all([loadGroups(), loadConversations(), loadUsers()]);
  }

  async function loadGroupMessages(groupId) {
    state.messages = await apiFetch(`/groups/${groupId}/messages?limit=100`);
    renderMessages();
    renderPinnedBanner();
  }

  async function markGroupRead(groupId) {
    await apiFetch(`/groups/${groupId}/read`, { method: "POST" });
  }

  async function openChatWithUser(user, existingConv = null) {
    state.activePeerId = user.id;
    state.activeGroupId = null;
    state.messages = [];
    if (!existingConv) {
      const created = await apiFetch("/conversations", {
        method: "POST",
        json: { other_user_id: user.id },
      });
      state.activeConversationId = created.conversation_id;
      $("disappearing-select").value = String(created.disappearing_seconds || 0);
    } else {
      state.activeConversationId = existingConv.conversation_id;
      $("disappearing-select").value = String(existingConv.disappearing_seconds || 0);
    }

    $("empty-chat-state").classList.add("hidden");
    $("active-chat").classList.remove("hidden");
    $("chat-peer-name").textContent = user.username;
    $("chat-peer-status").textContent = user.email;

    await loadMessages();
    await markActiveChatRead();
    await Promise.all([loadConversations(), loadUsers()]);
  }

  async function loadMessages() {
    if (!state.activePeerId) return;
    state.messages = await apiFetch(`/messages/${state.activePeerId}?limit=100`);
    renderMessages();
    renderPinnedBanner();
  }

  async function markActiveChatRead() {
    if (!state.activePeerId) return;
    await apiFetch(`/messages/read/${state.activePeerId}`, { method: "POST" });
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
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return "";
    return new Intl.DateTimeFormat("en-IN", {
      timeZone: "Asia/Kolkata",
      day: "2-digit",
      month: "short",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: true,
    }).format(date);
  }

  function mediaUrlWithToken(relativeUrl) {
    const base = state.apiBase.replace(/\/+$/, "");
    const sep = relativeUrl.includes("?") ? "&" : "?";
    return `${base}${relativeUrl}${sep}token=${encodeURIComponent(state.token)}`;
  }

  function renderMessages() {
    const list = $("message-list");
    list.textContent = "";

    for (const msg of state.messages) {
      const isMine = msg.sender_id === state.user.id;
      const li = document.createElement("li");
      li.className = `message-row ${isMine ? "outgoing" : "incoming"}`;

      const bubble = document.createElement("div");
      bubble.className = "message-bubble";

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

      // Only a handful of actions stay visible directly under the message.
      addIconBtn(actions, "↩️", "Reply", () => startReply(msg));

      // Everything else lives in the three-dots "More options" menu.
      const moreWrap = document.createElement("div");
      moreWrap.className = "msg-more" + (isMine ? " msg-more--out" : "");

      const moreBtn = document.createElement("button");
      moreBtn.type = "button";
      moreBtn.className = "msg-action-btn msg-more-btn";
      moreBtn.setAttribute("aria-label", "More options");
      moreBtn.title = "More options";
      moreBtn.textContent = "⋮";

      const menu = document.createElement("div");
      menu.className = "msg-menu hidden";

      const closeMenu = () => menu.classList.add("hidden");

      const openMenu = (event) => {
        event.stopPropagation();
        document.querySelectorAll(".msg-menu").forEach((m) => {
          if (m !== menu) m.classList.add("hidden");
        });
        menu.classList.toggle("hidden");
      };

      moreBtn.addEventListener("click", openMenu);

      const addMenuItem = (icon, label, handler, condition = true) => {
        if (!condition) return;
        const item = document.createElement("button");
        item.type = "button";
        item.className = "msg-menu-item";
        item.setAttribute("aria-label", label);
        item.title = label;
        const iconSpan = document.createElement("span");
        iconSpan.className = "msg-menu-icon";
        iconSpan.textContent = icon;
        const textSpan = document.createElement("span");
        textSpan.className = "msg-menu-text";
        textSpan.textContent = label;
        item.append(iconSpan, textSpan);
        item.addEventListener("click", (event) => {
          event.stopPropagation();
          handler();
          closeMenu();
        });
        menu.appendChild(item);
      };

      if (isMine && msg.message_type === "text") {
        addMenuItem("✏️", "Edit", () => startEdit(msg));
      }
      addMenuItem("📤", "Forward", () => openForwardDialog(msg));
      addMenuItem("📋", "Copy", () => copyMessage(msg));
      addMenuItem(
        msg.is_starred ? "⭐" : "☆",
        msg.is_starred ? "Unstar" : "Star",
        () => toggleStar(msg),
      );
      addMenuItem(
        msg.is_pinned ? "📌" : "📍",
        msg.is_pinned ? "Unpin" : "Pin",
        () => togglePin(msg),
      );
      addMenuItem("ℹ️", "Info", () => openInfoDialog(msg));
      addMenuItem("🔔", "Mark unread", () => markMessageUnread(msg));
      addMenuItem("🗑️", "Delete for me", () => deleteForMe(msg));
      if (isMine) {
        addMenuItem("🗑️", "Delete for everyone", () => deleteForEveryone(msg));
      }

      moreWrap.appendChild(moreBtn);
      moreWrap.appendChild(menu);
      actions.appendChild(moreWrap);

      li.append(bubble, actions);
      list.appendChild(li);
    }

    list.scrollTop = list.scrollHeight;
  }

  function addIconBtn(container, icon, label, handler) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "msg-action-btn";
    btn.setAttribute("aria-label", label);
    btn.title = label;
    btn.textContent = icon;
    btn.addEventListener("click", handler);
    container.appendChild(btn);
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

    const input = $("message-input");
    const content = input.value.trim();
    if (!content) return;

    if (state.editingMessage) {
      const updated = await apiFetch(`/messages/${state.editingMessage.id}`, {
        method: "PATCH",
        json: { content },
      });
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
      upsertMessage(replied);
      cancelReply();
      input.value = "";
      renderMessages();
      if (state.activeGroupId) {
        await loadGroups();
      } else {
        await loadConversations();
      }
      return;
    }

    if (state.activeGroupId) {
      const created = await apiFetch(`/groups/${state.activeGroupId}/messages`, {
        method: "POST",
        json: { content },
      });
      upsertMessage(created);
      renderMessages();
      await loadGroups();
      input.value = "";
      return;
    }

    if (state.ws && state.ws.readyState === WebSocket.OPEN) {
      state.ws.send(JSON.stringify({ receiver_id: state.activePeerId, content }));
    } else {
      const created = await apiFetch("/messages", {
        method: "POST",
        json: { receiver_id: state.activePeerId, content },
      });
      upsertMessage(created);
      renderMessages();
      await loadConversations();
    }
    input.value = "";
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

    // Close any open three-dots menu when clicking outside of it.
    document.addEventListener("click", (event) => {
      if (!event.target.closest(".msg-more")) {
        document.querySelectorAll(".msg-menu").forEach((m) => m.classList.add("hidden"));
      }
    });

    const apiInput = $("api-base-url");
    apiInput.value = state.apiBase;
    apiInput.addEventListener("change", () => {
      state.apiBase = apiInput.value.trim() || defaultApiBase;
      localStorage.setItem("pulsechat_api_base", state.apiBase);
    });

    $("tab-login").addEventListener("click", () => switchAuthTab("login"));
    $("tab-register").addEventListener("click", () => switchAuthTab("register"));

    $("btn-refresh-chats").addEventListener("click", () => {
      loadConversations();
      loadUsers();
      loadGroups();
    });

    $("btn-create-group").addEventListener("click", () => {
      state.selectedGroupMembers = new Set();
      const picker = $("group-members-picker");
      picker.textContent = "";
      for (const user of state.users) {
        const label = document.createElement("label");
        label.className = "chat-item-btn";
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = user.id;
        checkbox.addEventListener("change", () => {
          if (checkbox.checked) {
            state.selectedGroupMembers.add(user.id);
          } else {
            state.selectedGroupMembers.delete(user.id);
          }
        });
        const span = document.createElement("span");
        span.textContent = ` ${user.username} (${user.email})`;
        label.append(checkbox, span);
        picker.appendChild(label);
      }
      $("create-group-form").reset();
      $("create-group-dialog").showModal();
    });

    $("create-group-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = $("group-name").value.trim();
      const memberIds = Array.from(state.selectedGroupMembers);
      if (name.length < 2 || memberIds.length === 0) {
        announce("Enter a group name and select at least one member");
        return;
      }
      const group = await apiFetch("/groups", {
        method: "POST",
        json: { name, member_ids: memberIds },
      });
      $("create-group-dialog").close();
      await loadGroups();
      await openGroupChat(group);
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

  // Used by auth.js
  window.pulse = {
    state,
    apiFetch,
    enterApp,
    showAuthError,
    switchAuthTab,
    saveTokens,
    endSession,
  };

  document.addEventListener("DOMContentLoaded", async () => {
    window.addEventListener("error", (event) => {
      announce(event.message || "An unexpected error occurred");
    });
    window.addEventListener("unhandledrejection", (event) => {
      const reason = event.reason;
      const message = reason instanceof Error ? reason.message : String(reason || "Request failed");
      announce(message);
    });
    bindEvents();
    if (state.token) {
      try {
        await enterApp();
      } catch {
        localStorage.removeItem("pulsechat_token");
        state.token = "";
      }
    }
  });
})();


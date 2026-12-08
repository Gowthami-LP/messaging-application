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
    await Promise.all([loadUsers(), loadConversations()]);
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

  async function openChatWithUser(user, existingConv = null) {
    state.activePeerId = user.id;
    let conv = existingConv || state.conversations.find((c) => c.other_user?.id === user.id);
    if (!conv) {
      const created = await apiFetch("/conversations", {
        method: "POST",
        json: { other_user_id: user.id },
      });
      state.activeConversationId = created.conversation_id;
      $("disappearing-select").value = String(created.disappearing_seconds || 0);
    } else {
      state.activeConversationId = conv.conversation_id;
      $("disappearing-select").value = String(conv.disappearing_seconds || 0);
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

      addActionBtn(actions, "Reply", () => startReply(msg));
      addActionBtn(actions, "Forward", () => openForwardDialog(msg));
      addActionBtn(actions, "Copy", () => copyMessage(msg));
      addActionBtn(actions, "👍", () => toggleReaction(msg, "👍", hasMyReaction(msg, "👍")));
      addActionBtn(actions, "❤️", () => toggleReaction(msg, "❤️", hasMyReaction(msg, "❤️")));
      addActionBtn(actions, msg.is_starred ? "Unstar" : "Star", () => toggleStar(msg));
      addActionBtn(actions, msg.is_pinned ? "Unpin" : "Pin", () => togglePin(msg));
      addActionBtn(actions, "Unread", () => markMessageUnread(msg));
      addActionBtn(actions, "Info", () => openInfoDialog(msg));
      if (isMine && msg.message_type === "text") {
        addActionBtn(actions, "Edit", () => startEdit(msg));
      }
      addActionBtn(actions, "Del Me", () => deleteForMe(msg));
      if (isMine) {
        addActionBtn(actions, "Del All", () => deleteForEveryone(msg));
      }

      li.append(bubble, actions);
      list.appendChild(li);
    }

    list.scrollTop = list.scrollHeight;
  }

  function addActionBtn(container, label, handler) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.textContent = label;
    btn.addEventListener("click", handler);
    container.appendChild(btn);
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
    if (!state.activePeerId) return;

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
      await loadConversations();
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
        localStorage.setItem("pulsechat_token", state.token);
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
        localStorage.setItem("pulsechat_token", state.token);
        await enterApp();
      } catch (err) {
        showAuthError(err.message);
      }
    });

    $("btn-logout").addEventListener("click", () => {
      localStorage.removeItem("pulsechat_token");
      state.token = "";
      state.user = null;
      if (state.ws) state.ws.close();
      $("app-shell").classList.add("hidden");
      $("auth-screen").classList.remove("hidden");
    });

    $("btn-refresh-chats").addEventListener("click", () => {
      loadConversations();
      loadUsers();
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

  document.addEventListener("DOMContentLoaded", async () => {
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


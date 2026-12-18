(() => {
  const PUBLIC_THREAD_KEY = "cc_public_thread_id";
  const POLL_INTERVAL_MS = 2500;

  const state = {
    user: null,
    threadId: null,
    isSending: false,
    pollTimerId: null,
    renderedMessageKeys: new Set(),
    watchedPendingOrders: new Map(), // order_number -> status
  };

  const els = {
    sidebar: document.getElementById("sidebar"),
    sidebarBackdrop: document.getElementById("sidebarBackdrop"),
    menuToggleBtn: document.getElementById("menuToggleBtn"),
    newChatBtn: document.getElementById("newChatBtn"),
    guestAccountBox: document.getElementById("guestAccountBox"),
    authedAccountBox: document.getElementById("authedAccountBox"),
    accountName: document.getElementById("accountName"),
    accountEmail: document.getElementById("accountEmail"),
    marketingConsentToggle: document.getElementById("marketingConsentToggle"),
    openAuthBtn: document.getElementById("openAuthBtn"),
    headerAuthBtn: document.getElementById("headerAuthBtn"),
    logoutBtn: document.getElementById("logoutBtn"),
    threadsPanel: document.getElementById("threadsPanel"),
    threadsList: document.getElementById("threadsList"),
    ordersPanel: document.getElementById("ordersPanel"),
    sidebarOrders: document.getElementById("sidebarOrders"),
    threadLabel: document.getElementById("threadLabel"),
    threadShortId: document.getElementById("threadShortId"),
    statusPill: document.getElementById("statusPill"),
    statusText: document.getElementById("statusText"),
    welcomeView: document.getElementById("welcomeView"),
    messagesList: document.getElementById("messagesList"),
    chatFeed: document.getElementById("chatFeed"),
    typingIndicator: document.getElementById("typingIndicator"),
    errorBanner: document.getElementById("errorBanner"),
    errorText: document.getElementById("errorText"),
    dismissErrorBtn: document.getElementById("dismissErrorBtn"),
    chatForm: document.getElementById("chatForm"),
    messageInput: document.getElementById("messageInput"),
    sendBtn: document.getElementById("sendBtn"),
    authModal: document.getElementById("authModal"),
    closeAuthBtn: document.getElementById("closeAuthBtn"),
    tabLoginBtn: document.getElementById("tabLoginBtn"),
    tabRegisterBtn: document.getElementById("tabRegisterBtn"),
    authError: document.getElementById("authError"),
    loginForm: document.getElementById("loginForm"),
    registerForm: document.getElementById("registerForm"),
    loginEmail: document.getElementById("loginEmail"),
    loginPassword: document.getElementById("loginPassword"),
    regName: document.getElementById("regName"),
    regEmail: document.getElementById("regEmail"),
    regPhone: document.getElementById("regPhone"),
    regPassword: document.getElementById("regPassword"),
    regMarketing: document.getElementById("regMarketing"),
  };

  function escapeHtml(text) {
    return String(text ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatDisplayText(text) {
    return escapeHtml(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  }

  function formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function orderBadgeClass(status) {
    if (status === "ACCEPTED" || status === "COLLECTED") return "badge-approved";
    if (status === "REJECTED" || status === "CANCELLED") return "badge-declined";
    return "badge-pending";
  }

  function showError(msg) {
    els.errorText.textContent = msg;
    els.errorBanner.classList.remove("hidden");
  }

  function hideError() {
    els.errorBanner.classList.add("hidden");
    els.errorText.textContent = "";
  }

  function showAuthError(msg) {
    els.authError.textContent = msg;
    els.authError.classList.remove("hidden");
  }

  function hideAuthError() {
    els.authError.classList.add("hidden");
    els.authError.textContent = "";
  }

  function setTyping(visible) {
    els.typingIndicator.classList.toggle("hidden", !visible);
    if (visible) scrollToBottom();
  }

  function scrollToBottom() {
    requestAnimationFrame(() => {
      els.chatFeed.scrollTop = els.chatFeed.scrollHeight;
    });
  }

  function updateSendButtonState() {
    els.sendBtn.disabled = state.isSending || els.messageInput.value.trim().length === 0;
  }

  function autoResizeInput() {
    els.messageInput.style.height = "auto";
    els.messageInput.style.height = `${Math.min(els.messageInput.scrollHeight, 150)}px`;
  }

  function updateAuthUI() {
    if (state.user) {
      els.guestAccountBox.classList.add("hidden");
      els.authedAccountBox.classList.remove("hidden");
      els.accountName.textContent = state.user.name;
      els.accountEmail.textContent = state.user.email;
      if (els.marketingConsentToggle) {
        els.marketingConsentToggle.checked = Boolean(state.user.marketing_consent);
      }
      els.headerAuthBtn.textContent = state.user.name.split(" ")[0];
      els.threadLabel.textContent = "Authenticated";
      els.statusPill.className = "status-pill status-online";
      els.statusText.textContent = `Signed in · ${state.user.name.split(" ")[0]}`;
    } else {
      els.guestAccountBox.classList.remove("hidden");
      els.authedAccountBox.classList.add("hidden");
      els.threadsPanel.classList.add("hidden");
      els.ordersPanel.classList.add("hidden");
      els.headerAuthBtn.textContent = "Sign In";
      els.threadLabel.textContent = "Public Mode";
      els.statusPill.className = "status-pill status-online";
      els.statusText.textContent = "Guest · Public FAQs";
    }
    els.threadShortId.textContent = state.threadId ? state.threadId.slice(0, 8) : "New";
  }

  function buildPendingOrderCard(order) {
    return `
      <div class="order-card" data-order-card="${escapeHtml(order.order_number)}">
        <div class="order-card-header">
          <span>Order ${escapeHtml(order.order_number)}</span>
          <span class="approval-badge ${orderBadgeClass(order.status)}" data-order-badge="${escapeHtml(order.order_number)}">
            ${escapeHtml(order.status)}
          </span>
        </div>
        <div>Total: <strong>Rs ${escapeHtml(order.total_amount_inr)}</strong>${order.pickup_date ? ` · Pickup: <strong>${escapeHtml(order.pickup_date)}</strong>` : ""}</div>
      </div>
    `;
  }

  function renderMessage(msg) {
    if (!msg) return;
    const key = msg.message_id ? `db-${msg.message_id}` : msg.tempId;
    if (!key || state.renderedMessageKeys.has(key)) return;
    state.renderedMessageKeys.add(key);
    els.welcomeView.classList.add("hidden");

    const isUser = msg.sender_role === "user";
    const row = document.createElement("div");
    row.className = `message-row ${isUser ? "message-user" : "message-assistant"}`;
    row.dataset.messageKey = key;

    const pendingOrders = (msg.metadata && msg.metadata.pending_orders) || [];
    const cardsHtml = pendingOrders.map(buildPendingOrderCard).join("");
    const timeLabel = formatTime(msg.created_at);

    const bubbleHtml = `
      <div class="message-content-wrap">
        <div class="bubble ${isUser ? "bubble-user" : "bubble-assistant"}">
          <div class="bubble-text">${formatDisplayText(msg.content)}</div>
          ${cardsHtml}
        </div>
        ${timeLabel ? `<span class="msg-time">${escapeHtml(timeLabel)}</span>` : ""}
      </div>
    `;

    if (isUser) {
      row.innerHTML = `${bubbleHtml}<div class="avatar avatar-user">You</div>`;
    } else {
      row.innerHTML = `<div class="avatar avatar-bot">CC</div>${bubbleHtml}`;
    }
    els.messagesList.appendChild(row);
    scrollToBottom();
  }

  function clearMessagesView() {
    state.renderedMessageKeys.clear();
    els.messagesList.innerHTML = "";
    els.welcomeView.classList.remove("hidden");
  }

  async function loadThreadHistory(threadId) {
    if (!threadId) {
      clearMessagesView();
      return;
    }
    try {
      const res = await fetch(`/api/conversations/${encodeURIComponent(threadId)}`);
      if (!res.ok) {
        clearMessagesView();
        return;
      }
      const data = await res.json();
      clearMessagesView();
      (data.messages || []).forEach(renderMessage);
    } catch {
      clearMessagesView();
    }
  }

  async function refreshThreads() {
    if (!state.user) return;
    const res = await fetch("/api/conversations");
    if (!res.ok) return;
    const data = await res.json();
    const convs = data.conversations || [];
    if (convs.length === 0) {
      els.threadsPanel.classList.add("hidden");
      return;
    }
    els.threadsPanel.classList.remove("hidden");
    els.threadsList.innerHTML = convs
      .map(
        (c) => `
          <button type="button" class="thread-item ${c.thread_id === state.threadId ? "active" : ""}" data-tid="${escapeHtml(c.thread_id)}">
            ${escapeHtml(c.title || "Chat")}
          </button>
        `
      )
      .join("");

    els.threadsList.querySelectorAll(".thread-item").forEach((btn) => {
      btn.addEventListener("click", async () => {
        state.threadId = btn.getAttribute("data-tid");
        updateAuthUI();
        await loadThreadHistory(state.threadId);
        await refreshThreads();
      });
    });
  }

  async function refreshOrders() {
    if (!state.user) return;
    const res = await fetch("/api/orders");
    if (!res.ok) return;
    const data = await res.json();
    const orders = data.orders || [];
    if (orders.length === 0) {
      els.ordersPanel.classList.add("hidden");
      return;
    }

    els.ordersPanel.classList.remove("hidden");
    let hasPending = false;
    state.watchedPendingOrders.clear();

    els.sidebarOrders.innerHTML = orders
      .slice(0, 8)
      .map((o) => {
        if (o.status === "PENDING") {
          hasPending = true;
          state.watchedPendingOrders.set(o.order_number, o.status);
        }
        const reasonNote = o.cancellation_reason || o.rejection_reason;
        return `
          <div class="sidebar-order-item">
            <div class="sidebar-order-top">
              <span>${escapeHtml(o.order_number)}</span>
              <span class="approval-badge ${orderBadgeClass(o.status)}">${escapeHtml(o.status)}</span>
            </div>
            <div class="sidebar-order-meta">Rs ${escapeHtml(o.total_amount)}${o.pickup_date ? ` · Pickup ${escapeHtml(o.pickup_date)}` : ""}${reasonNote ? ` · ${escapeHtml(reasonNote)}` : ""}</div>
          </div>
        `;
      })
      .join("");

    if (hasPending) {
      els.statusPill.className = "status-pill status-pending";
      els.statusText.textContent = "Order Pending Owner Approval";
      scheduleOrderPolling();
    } else {
      updateAuthUI();
    }
  }

  function stopPolling() {
    if (state.pollTimerId !== null) {
      clearTimeout(state.pollTimerId);
      state.pollTimerId = null;
    }
  }

  function scheduleOrderPolling() {
    stopPolling();
    if (!state.user || state.watchedPendingOrders.size === 0) return;
    state.pollTimerId = setTimeout(pollPendingOrders, POLL_INTERVAL_MS);
  }

  async function pollPendingOrders() {
    if (!state.user || state.watchedPendingOrders.size === 0) {
      stopPolling();
      return;
    }

    let changed = false;
    for (const orderNum of Array.from(state.watchedPendingOrders.keys())) {
      try {
        const res = await fetch(`/api/orders/${encodeURIComponent(orderNum)}/status`);
        if (!res.ok) continue;
        const data = await res.json();
        if (data.status !== "PENDING") {
          changed = true;
          state.watchedPendingOrders.delete(orderNum);
          document.querySelectorAll(`[data-order-badge="${CSS.escape(orderNum)}"]`).forEach((b) => {
            b.className = `approval-badge ${orderBadgeClass(data.status)}`;
            b.textContent = data.status;
          });
        }
      } catch {
        // Retry next interval
      }
    }

    if (changed) {
      await refreshOrders();
      if (state.threadId) {
        await loadThreadHistory(state.threadId);
      }
    }

    if (state.watchedPendingOrders.size > 0) {
      scheduleOrderPolling();
    }
  }

  async function sendMessage(text) {
    const trimmed = text.trim();
    if (!trimmed || state.isSending) return;

    hideError();
    state.isSending = true;
    updateSendButtonState();

    const tempId = `tmp-${Date.now()}-${Math.random().toString(16).slice(2)}`;
    renderMessage({
      tempId,
      sender_role: "user",
      content: trimmed,
      created_at: new Date().toISOString(),
    });

    els.messageInput.value = "";
    autoResizeInput();
    setTyping(true);

    try {
      const res = await fetch("/api/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          message: trimmed,
          thread_id: state.threadId,
        }),
      });

      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showError(data.detail || "Unable to send message. Please try again.");
        return;
      }

      if (data.thread_id) {
        state.threadId = data.thread_id;
        if (!state.user) {
          sessionStorage.setItem(PUBLIC_THREAD_KEY, state.threadId);
        }
        updateAuthUI();
      }

      if (data.user_message && data.user_message.message_id) {
        state.renderedMessageKeys.add(`db-${data.user_message.message_id}`);
      }

      if (data.assistant_message) {
        renderMessage(data.assistant_message);
      }

      if (state.user) {
        await refreshThreads();
        if ((data.pending_orders || []).length > 0) {
          await refreshOrders();
        }
      }
    } catch {
      showError("Network error while communicating with City Computers.");
    } finally {
      state.isSending = false;
      setTyping(false);
      updateSendButtonState();
      els.messageInput.focus();
    }
  }

  async function initApp() {
    try {
      const res = await fetch("/api/auth/me");
      const data = await res.json();
      if (data.authenticated && data.user) {
        state.user = data.user;
        updateAuthUI();
        await refreshThreads();
        const firstThread = els.threadsList.querySelector(".thread-item");
        if (firstThread) {
          state.threadId = firstThread.getAttribute("data-tid");
          updateAuthUI();
          await loadThreadHistory(state.threadId);
          await refreshThreads();
        }
        await refreshOrders();
        return;
      }
    } catch {
      // Guest fallback
    }

    state.user = null;
    state.threadId = sessionStorage.getItem(PUBLIC_THREAD_KEY);
    updateAuthUI();
    if (state.threadId) {
      await loadThreadHistory(state.threadId);
    }
  }

  // Auth Modal controls
  function openAuthModal(tab = "login") {
    hideAuthError();
    const isLogin = tab === "login";
    els.tabLoginBtn.classList.toggle("active", isLogin);
    els.tabRegisterBtn.classList.toggle("active", !isLogin);
    els.loginForm.classList.toggle("hidden", !isLogin);
    els.registerForm.classList.toggle("hidden", isLogin);
    els.authModal.classList.remove("hidden");
  }

  function closeAuthModal() {
    els.authModal.classList.add("hidden");
  }

  els.openAuthBtn.addEventListener("click", () => openAuthModal("login"));
  els.headerAuthBtn.addEventListener("click", () => {
    if (!state.user) openAuthModal("login");
  });
  els.closeAuthBtn.addEventListener("click", closeAuthModal);
  els.tabLoginBtn.addEventListener("click", () => openAuthModal("login"));
  els.tabRegisterBtn.addEventListener("click", () => openAuthModal("register"));

  els.loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideAuthError();
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email: els.loginEmail.value,
        password: els.loginPassword.value,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showAuthError(data.detail || "Sign in failed.");
      return;
    }
    state.user = data.user;
    state.threadId = data.thread_id;
    sessionStorage.removeItem(PUBLIC_THREAD_KEY);
    closeAuthModal();
    updateAuthUI();
    await loadThreadHistory(state.threadId);
    await refreshThreads();
    await refreshOrders();
  });

  els.registerForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideAuthError();
    const res = await fetch("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: els.regName.value,
        email: els.regEmail.value,
        phone: els.regPhone.value || null,
        password: els.regPassword.value,
        marketing_consent: els.regMarketing.checked,
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      showAuthError(data.detail || "Registration failed.");
      return;
    }
    state.user = data.user;
    state.threadId = data.thread_id;
    sessionStorage.removeItem(PUBLIC_THREAD_KEY);
    closeAuthModal();
    updateAuthUI();
    clearMessagesView();
    await refreshThreads();
    await refreshOrders();
  });

  els.logoutBtn.addEventListener("click", async () => {
    stopPolling();
    await fetch("/api/auth/logout", { method: "POST" });
    state.user = null;
    state.threadId = null;
    sessionStorage.removeItem(PUBLIC_THREAD_KEY);
    clearMessagesView();
    updateAuthUI();
  });

  if (els.marketingConsentToggle) {
    els.marketingConsentToggle.addEventListener("change", async () => {
      if (!state.user) return;
      const desired = els.marketingConsentToggle.checked;
      els.marketingConsentToggle.disabled = true;
      try {
        const res = await fetch("/api/auth/marketing-consent", {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ marketing_consent: desired }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || !data.ok) {
          els.marketingConsentToggle.checked = !desired;
          showError(data.detail || "Could not update promotional email preference.");
          return;
        }
        state.user = data.user;
        els.marketingConsentToggle.checked = Boolean(data.user.marketing_consent);
      } catch (err) {
        els.marketingConsentToggle.checked = !desired;
        showError(err.message || "Could not update promotional email preference.");
      } finally {
        els.marketingConsentToggle.disabled = false;
      }
    });
  }

  els.newChatBtn.addEventListener("click", async () => {
    els.sidebar.classList.remove("open");
    els.sidebarBackdrop.classList.remove("visible");
    if (state.user) {
      const res = await fetch("/api/conversations", { method: "POST" });
      if (res.ok) {
        const conv = await res.json();
        state.threadId = conv.thread_id;
        clearMessagesView();
        updateAuthUI();
        await refreshThreads();
        return;
      }
    }
    state.threadId = null;
    sessionStorage.removeItem(PUBLIC_THREAD_KEY);
    clearMessagesView();
    updateAuthUI();
  });

  els.chatForm.addEventListener("submit", (e) => {
    e.preventDefault();
    sendMessage(els.messageInput.value);
  });

  els.messageInput.addEventListener("input", () => {
    autoResizeInput();
    updateSendButtonState();
  });

  els.messageInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!els.sendBtn.disabled) sendMessage(els.messageInput.value);
    }
  });

  els.dismissErrorBtn.addEventListener("click", hideError);

  document.querySelectorAll(".starter-card").forEach((btn) => {
    btn.addEventListener("click", () => {
      const prompt = btn.getAttribute("data-prompt") || "";
      if (prompt) sendMessage(prompt);
    });
  });

  els.menuToggleBtn.addEventListener("click", () => {
    els.sidebar.classList.toggle("open");
    els.sidebarBackdrop.classList.toggle("visible");
  });
  els.sidebarBackdrop.addEventListener("click", () => {
    els.sidebar.classList.remove("open");
    els.sidebarBackdrop.classList.remove("visible");
  });

  initApp();
})();

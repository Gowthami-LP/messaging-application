// Sign up, email verification, login, recovery, account settings and logout.
(() => {
  const { apiFetch, enterApp, showAuthError } = window.pulse;
  const $ = (id) => document.getElementById(id);
  const flow = { email: "", flowToken: "", recoveryToken: "" };
  const extraForms = ["verify-form", "forgot-form", "reset-otp-form", "answers-form", "new-password-form"];

  function showForm(id) {
    for (const form of ["login-form", "register-form", ...extraForms]) {
      $(form).classList.toggle("hidden", form !== id);
    }
    showAuthError("");
  }

  function notice(text) {
    $("auth-notice").textContent = text;
    $("auth-notice").classList.toggle("hidden", !text);
  }

  function onSubmit(formId, handler) {
    $(formId).addEventListener("submit", async (event) => {
      event.preventDefault();
      showAuthError("");
      const button = event.submitter;
      if (button) button.disabled = true;
      try {
        await handler();
      } catch (err) {
        showAuthError(err.message);
      } finally {
        if (button) button.disabled = false;
      }
    });
  }

  const post = (path, json) => apiFetch(path, { method: "POST", json });
  const value = (id) => $(id).value.trim();

  function answersFrom(container) {
    return [...container.querySelectorAll("[data-answer]")].map((input) => ({
      question_id: Number(input.dataset.questionId || input.previousElementSibling.value),
      answer: input.value,
    }));
  }

  async function signIn(identifier, password) {
    const data = await post("/auth/login", { username_or_email: identifier, password });
    window.pulse.saveTokens(data);
    for (const id of ["login-password", "reg-password"]) $(id).value = "";
    notice("");
    await enterApp();
    if (data.security_setup_required) await openAccount();
  }

  onSubmit("login-form", async () => {
    const identifier = value("login-email");
    try {
      await signIn(identifier, $("login-password").value);
    } catch (err) {
      if (err.message === "Please verify your email first" && identifier.includes("@")) {
        flow.email = identifier;
        showForm("verify-form");
        notice("Enter your code, or press Resend code.");
        return;
      }
      throw err;
    }
  });

  onSubmit("register-form", async () => {
    const email = value("reg-email");
    await post("/auth/register", {
      username: value("reg-username"),
      email,
      password: $("reg-password").value,
    });
    flow.email = email;
    showForm("verify-form");
    notice(`We sent a 6-digit code to ${email}.`);
  });

  onSubmit("verify-form", async () => {
    const data = await post("/auth/verify-email", { email: flow.email, otp: value("verify-otp") });
    $("verify-otp").value = "";
    window.pulse.switchAuthTab("login");
    $("login-email").value = flow.email;
    notice(data.message);
  });

  $("btn-resend").addEventListener("click", async () => {
    try {
      notice((await post("/auth/resend-verification", { email: flow.email })).message);
    } catch (err) {
      showAuthError(err.message);
    }
  });

  onSubmit("forgot-form", async () => {
    flow.email = value("forgot-email");
    const data = await post("/auth/forgot-password", { email: flow.email });
    showForm("reset-otp-form");
    notice(data.message);
  });

  onSubmit("reset-otp-form", async () => {
    const data = await post("/auth/verify-reset-otp", { email: flow.email, otp: value("reset-otp") });
    flow.flowToken = data.flow_token;
    $("reset-otp").value = "";
    const box = $("answers-fields");
    box.textContent = "";
    for (const question of data.questions) {
      const label = document.createElement("label");
      label.textContent = question.question_text;
      const input = document.createElement("input");
      input.type = "password";
      input.required = true;
      input.dataset.answer = "";
      input.dataset.questionId = question.id;
      label.appendChild(input);
      box.appendChild(label);
    }
    showForm("answers-form");
    notice("");
  });

  onSubmit("answers-form", async () => {
    const data = await post("/auth/verify-security-answers", {
      flow_token: flow.flowToken,
      answers: answersFrom($("answers-fields")),
    });
    flow.recoveryToken = data.recovery_token;
    $("answers-fields").textContent = "";
    showForm("new-password-form");
  });

  onSubmit("new-password-form", async () => {
    const data = await post("/auth/reset-password", {
      recovery_token: flow.recoveryToken,
      new_password: $("new-password").value,
      confirm_password: $("confirm-password").value,
    });
    $("new-password-form").reset();
    window.pulse.switchAuthTab("login");
    notice(data.message);
  });

  $("btn-forgot").addEventListener("click", () => {
    showForm("forgot-form");
    notice("");
  });
  for (const button of document.querySelectorAll("[data-back]")) {
    button.addEventListener("click", () => {
      window.pulse.switchAuthTab("login");
      notice("");
    });
  }
  for (const tab of ["tab-login", "tab-register"]) {
    $(tab).addEventListener("click", () => {
      for (const id of extraForms) $(id).classList.add("hidden");
      notice("");
    });
  }

  // ----- Account dialog: security questions and change password -----
  function accountMessage(text) {
    $("account-message").textContent = text;
  }

  async function openAccount() {
    const questions = await apiFetch("/security/questions");
    const selects = [...document.querySelectorAll("#security-form select")];
    selects.forEach((select, index) => {
      select.textContent = "";
      questions.forEach((question, position) => {
        // Marked as the default too, so that form.reset() keeps three different ones.
        const chosen = position === index;
        select.add(new Option(question.question_text, question.id, chosen, chosen));
      });
    });
    accountMessage("");
    $("account-dialog").showModal();
  }

  $("btn-account").addEventListener("click", async () => {
    try {
      await openAccount();
    } catch (err) {
      showAuthError(err.message);
    }
  });

  $("security-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const data = await post("/security/setup", {
        answers: answersFrom($("security-form")),
        current_password: $("security-current-password").value || null,
      });
      $("security-form").reset();
      accountMessage(data.message);
    } catch (err) {
      accountMessage(err.message);
    }
  });

  $("change-password-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    try {
      const data = await post("/auth/change-password", {
        current_password: $("change-current").value,
        new_password: $("change-new").value,
        confirm_password: $("change-confirm").value,
      });
      $("change-password-form").reset();
      window.pulse.endSession();
      notice(data.message);
    } catch (err) {
      accountMessage(err.message);
    }
  });

  $("btn-logout").addEventListener("click", async () => {
    try {
      await post("/auth/logout");
    } catch {
      // The session may already be over; still clear this browser.
    }
    window.pulse.endSession();
  });
})();

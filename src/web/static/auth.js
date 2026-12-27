/* QwQ login / setup / invite-registration forms. */
(function () {
  "use strict";

  const mode = document.body.dataset.authMode || "login";
  const form = document.getElementById("authForm");
  const messageEl = document.getElementById("message");
  const submitBtn = document.getElementById("submitBtn");
  const usernameEl = document.getElementById("username");
  const passwordEl = document.getElementById("password");
  const passwordConfirmEl = document.getElementById("passwordConfirm");
  const inviteEl = document.getElementById("invite");

  const endpoint =
    mode === "setup"
      ? "/api/auth/setup"
      : mode === "register"
        ? "/api/auth/register"
        : "/api/auth/login";

  if (mode === "register" && inviteEl) {
    const params = new URLSearchParams(window.location.search);
    const invite = params.get("invite");
    if (invite) inviteEl.value = invite;
  }

  function showMessage(text) {
    messageEl.textContent = text;
    messageEl.classList.remove("hidden");
  }

  function clearMessage() {
    messageEl.textContent = "";
    messageEl.classList.add("hidden");
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    clearMessage();
    if (mode !== "login" && passwordConfirmEl && passwordEl.value !== passwordConfirmEl.value) {
      showMessage("两次输入的密码不一致");
      passwordConfirmEl.focus();
      return;
    }
    const payload = {
      username: usernameEl.value.trim(),
      password: passwordEl.value,
    };
    if (mode === "register") payload.invite = inviteEl ? inviteEl.value.trim() : "";
    submitBtn.disabled = true;
    try {
      const response = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify(payload),
      });
      let data;
      try {
        data = await response.json();
      } catch (err) {
        throw new Error(`服务器返回了非 JSON 响应（HTTP ${response.status}）`);
      }
      if (!response.ok || data.ok === false) {
        showMessage(data.error || `请求失败（HTTP ${response.status}）`);
        return;
      }
      window.location.href = "/";
    } catch (err) {
      showMessage(err && err.message ? err.message : String(err));
    } finally {
      submitBtn.disabled = false;
    }
  });
})();

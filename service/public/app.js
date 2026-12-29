(() => {
  "use strict";

  // This script runs in the head, before the page or its other assets load.
  function takeLink() {
    const fragment = location.hash.slice(1);
    const linked = location.href.includes("#");
    if (linked || location.search) history.replaceState(null, "", location.pathname);
    if (!linked) return null;
    return location.pathname === "/sign-in" && /^[a-f0-9]{64}$/.test(fragment) ? fragment : false;
  }

  const firstLink = takeLink();
  document.addEventListener("DOMContentLoaded", () => {
    const el = (id) => document.getElementById(id);
    const primary = el("primary");
    const cancel = el("cancel");
    let active = null;
    let session = null;
    let timer = null;

    function show(title, description, { label = "", click, cancelClick, key, invite, done, code, error } = {}) {
      const changed = el("title").textContent !== title;
      document.title = title.endsWith("Astra FS") ? title : title + " · Astra FS";
      el("title").textContent = title;
      el("description").textContent = description;
      el("success").toggleAttribute("hidden", !done);
      el("comparison").hidden = !code;
      el("code").textContent = code ? code.slice(0, 3) + " " + code.slice(3) : "";
      el("code").setAttribute("aria-label", code ? "Code " + code.split("").join(" ") : "");
      el("invite").hidden = !invite;
      el("panel").hidden = false;
      el("error").textContent = error || "";
      el("passkey").toggleAttribute("hidden", !key);
      el("primary-label").textContent = label;
      el("actions").hidden = !label && !cancelClick;
      if (code) primary.setAttribute("aria-describedby", "code expiry");
      else primary.removeAttribute("aria-describedby");
      primary.hidden = !label;
      primary.disabled = !click;
      primary.onclick = click || null;
      cancel.hidden = !cancelClick;
      cancel.onclick = cancelClick || null;
      el("status").textContent = click ? "" : label;
      if (changed) el("title").focus({ preventScroll: true });
    }

    async function post(endpoint, body, token, keepalive = false) {
      const headers = { "Content-Type": "application/json", Accept: "application/json" };
      if (token) headers.Authorization = "Bearer " + token;
      // WebKit sends Origin: null on these POSTs with no-referrer. The page
      // URL has already been scrubbed, and the worker checks the exact origin.
      const response = await fetch("/v1/" + endpoint, {
        method: "POST", mode: "same-origin", redirect: "error", credentials: "omit",
        cache: "no-store", referrerPolicy: "same-origin", headers, body: JSON.stringify(body),
        signal: AbortSignal.timeout(20000), keepalive,
      });
      if (!response.ok) throw Object.assign(new Error(), { status: response.status });
      return response.json();
    }

    function reset() {
      clearTimeout(timer);
      if (active) active.prompt?.abort();
      active = null;
      session = null;
    }

    function home(error) {
      reset();
      show("Sign in to Astra FS", "Confirm it’s you with your fingerprint, face, or device PIN.", {
        label: "Sign in with a passkey", click: () => begin(null), key: true, invite: true, error,
      });
    }

    function expired() {
      const mac = active?.mac;
      reset();
      if (mac) show("This link has expired", "Return to Astra FS on your Mac and start again for a new code.");
      else home("Your sign-in expired. Please try again.");
    }

    function countdown() {
      if (!active?.expires) return;
      clearTimeout(timer);
      const remaining = active.expires * 1000 - Date.now();
      if (remaining <= 0) return expired();
      const left = Math.ceil(remaining / 1000);
      el("expiry").textContent = "Expires in " + Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0");
      timer = setTimeout(countdown, Math.min(remaining, 1000));
    }

    async function cancelRequest(request) {
      if (active !== request) return;
      reset();
      const cancelling = { mac: request.mac, id: request.id };
      active = cancelling;
      show("Cancel sign-in", "Telling Astra FS to stop this request.", { label: "Cancelling…" });
      try {
        await post("browser/cancel", { id: request.id });
      } catch (error) {
        if (active !== cancelling) return;
        if (error.status === 404 || error.status === 410) return expired();
        show("Couldn’t confirm cancellation", "Check your connection and try cancelling again.", {
          label: "Retry cancellation", click: () => cancelRequest(cancelling),
        });
        return;
      }
      if (active !== cancelling) return;
      reset();
      if (request.mac) show("Sign-in cancelled", "You can close this tab and return to Astra FS on your Mac.");
      else home();
    }

    function compare(request, error) {
      const create = request.create;
      show(create ? "Create a passkey" : "Confirm your Mac",
        "Compare this code with the one in Astra FS on your Mac. Cancel if you didn’t start this request.", {
          label: create ? "Codes match · Create passkey" : "Codes match · Use passkey",
          key: true, click: () => authenticate(request), cancelClick: () => cancelRequest(request),
          code: request.code, error,
        });
      countdown();
    }

    function hex(bytes) {
      return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    }

    async function begin(id) {
      reset();
      const request = { id, mac: id !== null };
      active = request;
      show(request.mac ? "Checking your link" : "Sign in to Astra FS",
        request.mac ? "Getting the code to compare with your Mac." : "Getting ready to use your passkey.", {
          label: "Connecting…", cancelClick: request.mac ? () => cancelRequest(request) : null,
        });
      try {
        if (!request.mac) {
          request.verifier = hex(crypto.getRandomValues(new Uint8Array(32)));
          const bytes = new TextEncoder().encode(request.verifier);
          request.id = hex(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)));
          if (active !== request) return;
          await post("device", { id: request.id });
          if (active !== request) return;
        }
        const data = await post("browser/options", { id: request.id });
        if (active !== request) return;
        if (typeof data.code !== "string" || !/^\d{6}$/.test(data.code) ||
            !Number.isSafeInteger(data.expires) || !data.options ||
            (data.state !== "login" && !(request.mac && data.state === "register"))) {
          throw new Error();
        }
        request.create = data.state === "register";
        request.publicKey = request.create
          ? PublicKeyCredential.parseCreationOptionsFromJSON(data.options)
          : PublicKeyCredential.parseRequestOptionsFromJSON(data.options);
        request.code = data.code;
        request.expires = data.expires;
        if (Date.now() >= data.expires * 1000) return expired();
        if (request.mac) compare(request);
        else {
          countdown();
          authenticate(request);
        }
      } catch (error) {
        if (active !== request) return;
        if (request.mac && [400, 403, 404, 409, 410].includes(error.status)) return expired();
        const message = error.status === 429
          ? "Too many attempts. Wait a minute before trying again."
          : "Astra FS couldn’t start sign-in. Check your connection and try again.";
        if (request.mac) {
          show("Can’t load your code", message, {
            label: "Try again", click: () => begin(id), cancelClick: () => cancelRequest(request),
          });
        } else home(message);
      }
    }

    async function authenticate(request) {
      if (active !== request || request.prompt) return;
      if (Date.now() >= request.expires * 1000) return expired();
      request.prompt = new AbortController();
      show(request.create ? "Create your passkey" : "Use your passkey",
        "Follow the prompt on your device to continue.", {
          label: "Waiting for your device…", cancelClick: () => cancelRequest(request),
        });
      let response;
      try {
        const options = { publicKey: request.publicKey, signal: request.prompt.signal };
        const credential = request.create
          ? await navigator.credentials.create(options)
          : await navigator.credentials.get(options);
        if (active !== request) return;
        response = credential.toJSON();
      } catch (error) {
        if (active !== request) return;
        request.prompt = null;
        if (Date.now() >= request.expires * 1000) return expired();
        const message = error.name === "InvalidStateError"
          ? "A passkey already exists on this device. Choose sign-in in the Mac app."
          : "The passkey prompt didn’t finish. Try again or choose another device.";
        if (request.mac) compare(request, message);
        else {
          // Retry directly from a new user gesture, without another network
          // round trip between the button and the system passkey prompt.
          show("Use your passkey", message, {
            label: "Try again", key: true, click: () => authenticate(request),
            cancelClick: () => cancelRequest(request), invite: true,
          });
        }
        return;
      }
      if (Date.now() >= request.expires * 1000) return expired();
      // After sending the credential, only the service can confirm the outcome.
      clearTimeout(timer);
      request.expires = null;
      show("Finishing sign-in", "Astra FS is checking your passkey.", { label: "Verifying…" });
      try {
        const result = await post("browser/complete", { id: request.id, response });
        if (active !== request) return;
        if (result.ok !== true) throw new Error();
        if (request.mac) {
          reset();
          show(request.create ? "Passkey created" : "Sign-in approved",
            "Return to Astra FS on your Mac to finish. You can close this tab.", { done: true });
          return;
        }
        const resultSession = await post("poll", { verifier: request.verifier });
        if (active !== request) return;
        if (typeof resultSession.account !== "string" || !/^[a-f0-9]{32}$/.test(resultSession.account) ||
            typeof resultSession.token !== "string" || !/^[a-f0-9]{64}$/.test(resultSession.token) ||
            !Number.isSafeInteger(resultSession.expires) || Date.now() >= resultSession.expires * 1000) {
          throw new Error();
        }
        reset();
        session = { token: resultSession.token, expires: resultSession.expires };
        account();
        checkSession();
      } catch (error) {
        if (active !== request) return;
        reset();
        if (request.mac) {
          show("Check your Mac", "We couldn’t confirm the result. Check Astra FS on your Mac before starting again.");
        } else {
          home(error.status === 401 || error.status === 403
            ? "That passkey couldn’t sign you in. Choose your Astra FS passkey."
            : "We couldn’t finish sign-in. Check your connection and try again.");
        }
      }
    }

    function checkSession() {
      if (!session) return;
      clearTimeout(timer);
      const remaining = session.expires * 1000 - Date.now();
      if (remaining <= 0) home("This browser session has expired.");
      else timer = setTimeout(checkSession, Math.min(remaining, 86400000));
    }

    function account(error) {
      show("You’re signed in",
        "This session lasts only in this tab. Open Astra FS on your devices to access files and manage storage.", {
          done: true, label: "Sign out", click: logout, error,
        });
    }

    async function logout() {
      const current = session;
      if (!current) return;
      show("Signing out", "Ending this browser session.", { label: "Signing out…" });
      try {
        await post("logout", {}, current.token);
      } catch (error) {
        if (session !== current) return;
        if (error.status !== 401) {
          account("We couldn’t sign you out. Check your connection and try again.");
          return;
        }
      }
      if (session === current) home();
    }

    function start(id) {
      if (id === false || window.top !== window) {
        show("Open a new link", "Start again from Astra FS on your Mac, then open the link in your browser.");
        return;
      }
      if (!window.isSecureContext || !window.crypto?.subtle || !navigator.credentials ||
          !window.PublicKeyCredential || !PublicKeyCredential.prototype.toJSON ||
          !PublicKeyCredential.parseRequestOptionsFromJSON ||
          !PublicKeyCredential.parseCreationOptionsFromJSON || !window.AbortSignal?.timeout) {
        show("Use a current browser",
          "Update Safari, Chrome, Edge, or Firefox and open Astra FS over HTTPS.", { invite: !id });
        return;
      }
      if (id) begin(id);
      else home();
    }

    function leave() {
      if (session) post("logout", {}, session.token, true).catch(() => {});
      reset();
      el("panel").hidden = true;
    }

    window.addEventListener("pagehide", leave);
    window.addEventListener("pageshow", (event) => { if (event.persisted) start(null); });
    window.addEventListener("hashchange", () => {
      const id = takeLink();
      leave();
      start(id);
    });
    document.addEventListener("visibilitychange", () => {
      countdown();
      checkSession();
    });
    start(firstLink);
  }, { once: true });
})();

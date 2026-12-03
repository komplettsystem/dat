"use strict";
(function () {
  const $ = (id) => document.getElementById(id);

  function say(text, kind) {
    $("msg").textContent = text;
    $("msg").className = "msg" + (kind ? " " + kind : "");
  }

  async function ask() {
    $("send").disabled = true;
    say("");
    try {
      const response = await fetch("/invitation-requests", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({email: $("email").value, website: $("website").value}),
      });
      const body = await response.json();
      if (response.status === 202) {
        say(body.message, "ok");
        $("email").value = "";
        return;
      }
      if (response.status === 429) {
        const minutes = Math.max(1, Math.ceil((body.retry_after_seconds || 60) / 60));
        say("Too many tries from your address. Try again in about " + minutes + " minute(s).", "bad");
      } else {
        say(body.error || "The request could not be saved.", "bad");
      }
    } catch (e) {
      say("The service could not be reached: " + e.message, "bad");
    } finally {
      $("send").disabled = false;
    }
  }

  $("send").addEventListener("click", ask);
  $("email").addEventListener("keydown", (e) => { if (e.key === "Enter") ask(); });
})();

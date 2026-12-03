"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  const code = decodeURIComponent(location.pathname.split("/")[2] || "");
  const notice = Number(document.body.dataset.notice);
  let token = "";

  async function claim() {
    $("msg").textContent = "";
    try {
      const response = await fetch("/invite/" + encodeURIComponent(code) + "/claim", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({accept: notice}),
      });
      const body = await response.json();
      if (response.status !== 201) {
        $("before").hidden = true;
        $("msg").textContent = body.error || "The invitation could not be used.";
        $("msg").className = "msg bad";
        return;
      }
      token = body.token;
      $("token").textContent = token;
      $("before").hidden = true;
      $("after").hidden = false;
    } catch (e) {
      $("before").hidden = true;
      $("msg").textContent = "The service could not be reached: " + e.message + ". Reload this page to try again.";
      $("msg").className = "msg bad";
    }
  }

  $("agree").addEventListener("change", () => { $("get").disabled = !$("agree").checked; });
  $("get").addEventListener("click", async () => {
    $("get").disabled = true;
    await claim();
    if ($("after").hidden) $("get").disabled = !$("agree").checked;
  });

  $("copy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(token);
      $("msg").textContent = "Copied.";
      $("msg").className = "msg ok";
    } catch (e) {
      $("msg").textContent = "Copying was not allowed. Select the token above and copy it by hand.";
      $("msg").className = "msg bad";
    }
  });

  $("open").addEventListener("click", () => {
    sessionStorage.setItem("token", token);
    location.href = "/";
  });
})();

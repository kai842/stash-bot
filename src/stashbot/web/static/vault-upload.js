// StashBot – vault upload: each file is sent as the raw request body (no multipart, so the
// server never spools plaintext to disk). Encryption happens on the server in RAM.
"use strict";

document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("vault-upload");
  if (!form) return;
  const list = document.getElementById("upload-status");
  const maxBytes = Number(form.dataset.maxMb) * 1024 * 1024;

  const line = (name, text, ok) => {
    const li = document.createElement("li");
    li.className = ok === undefined ? "" : ok ? "ok" : "err";
    li.textContent = `${name}: ${text}`;
    list.appendChild(li);
    return li;
  };

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const input = form.elements.namedItem("files");
    const title = form.elements.namedItem("title").value.trim();
    const button = form.querySelector("button[type=submit]");
    const files = Array.from(input.files || []);
    if (!files.length) return;
    button.disabled = true;
    list.replaceChildren();
    for (const file of files) {
      const li = line(file.name, "wird gespeichert …");
      if (file.size > maxBytes) {
        li.className = "err";
        li.textContent = `${file.name}: ✗ zu groß`;
        continue;
      }
      const headers = {
        "X-CSRF-Token": form.dataset.csrf,
        "X-Filename": encodeURIComponent(file.name),
        "Content-Type": file.type || "application/octet-stream",
      };
      if (title) headers["X-Title"] = encodeURIComponent(title);
      try {
        const response = await fetch("/vault/upload", {
          method: "POST",
          headers,
          body: file,
          credentials: "same-origin",
          cache: "no-store",
        });
        const data = await response.json().catch(() => ({}));
        li.className = response.ok ? "ok" : "err";
        li.textContent = response.ok
          ? `${file.name}: ✓ verschlüsselt gespeichert`
          : `${file.name}: ✗ ${data.error || (response.status === 413 ? "zu groß" : "Fehler " + response.status)}`;
      } catch {
        li.className = "err";
        li.textContent = `${file.name}: ✗ keine Verbindung zum Server`;
      }
    }
    input.value = "";
    button.disabled = false;
  });
});

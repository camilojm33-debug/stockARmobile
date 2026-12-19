(() => {
  "use strict";
  document.querySelectorAll("[data-fiscal-issue-form]").forEach((form) => {
    if (form.dataset.fiscalIssueBound === "1") return;
    form.dataset.fiscalIssueBound = "1";
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = form.querySelector("button[type='submit']");
      const feedback = form.querySelector("[data-fiscal-issue-feedback]");
      if (!button || button.disabled) return;
      const pending = ["pending", "unknown"].includes(String(form.dataset.fiscalStatus || "").toLowerCase());
      const prompt = pending
        ? "Ya existe un intento de emisión. Se consultará ese mismo comprobante en ARCA; no se creará otro. ¿Continuar?"
        : "Se solicitará a ARCA el CAE de la factura seleccionada para esta venta. ¿Continuar?";
      if (!window.confirm(prompt)) return;
      const originalLabel = button.textContent.trim();
      button.disabled = true;
      button.textContent = pending ? "Consultando ARCA…" : "Solicitando CAE…";
      if (feedback) feedback.textContent = "Comunicando con ARCA…";
      try {
        const response = await fetch(form.dataset.fiscalUrl, {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-CSRFToken": form.dataset.fiscalCsrf || "",
            "X-CSRF-Token": form.dataset.fiscalCsrf || "",
            "Accept": "application/json"
          }
        });
        let data = {};
        try {
          data = await response.json();
        } catch (_) {
          throw new Error("El servidor no devolvió una respuesta válida. Consultá el estado fiscal antes de intentar otra emisión.");
        }
        if (data.status === "unknown" || data.status === "pending" || response.status === 202) {
          const message = data.error || data.message || "ARCA todavía no confirmó el resultado. Volvé a consultar el mismo intento; no emitas otra factura.";
          form.dataset.fiscalStatus = data.status || "unknown";
          button.textContent = "Consultar ARCA";
          if (feedback) feedback.textContent = message;
          window.alert(message);
          return;
        }
        if (response.ok && data.success) {
          const details = ["ARCA autorizó el comprobante.", "CAE: " + (data.cae || "no informado"), data.cae_due_date ? "Vencimiento: " + data.cae_due_date : ""].filter(Boolean).join("\n");
          if (feedback) feedback.textContent = details.replaceAll("\n", " · ");
          window.alert(details);
          window.location.reload();
          return;
        }
        const message = data.error || data.message || "ARCA no autorizó el comprobante. Revisá el estado fiscal antes de continuar.";
        if (feedback) feedback.textContent = message;
        window.alert(message);
        if (data.status === "rejected") {
          form.dataset.fiscalStatus = "rejected";
          button.disabled = true;
          button.textContent = "Rechazado · revisar";
          if (feedback) feedback.textContent = "El rechazo quedó registrado. Un administrador debe revisar las observaciones y corregir los datos antes de emitir nuevamente.";
          return;
        }
      } catch (error) {
        const message = error && error.message ? error.message : "No se pudo confirmar la respuesta de ARCA. Consultá el estado antes de volver a emitir.";
        form.dataset.fiscalStatus = "unknown";
        button.textContent = "Consultar ARCA";
        if (feedback) feedback.textContent = message;
        window.alert(message);
      } finally {
        if (form.dataset.fiscalStatus !== "rejected") {
          button.disabled = false;
          if (button.textContent === "Solicitando CAE…" || button.textContent === "Consultando ARCA…") button.textContent = originalLabel;
        }
      }
    });
  });
})();

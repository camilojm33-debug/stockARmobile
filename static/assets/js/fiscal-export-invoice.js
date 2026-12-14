(function () {
  "use strict";

  const form = document.getElementById("factura-e-form");
  if (!form) return;

  const byId = (id) => document.getElementById(id);
  const csrf = form.dataset.csrf;
  const feedback = byId("factura-e-feedback");
  const quoteDate = byId("factura-e-quote-date");
  const currency = byId("factura-e-currency");
  const rate = byId("factura-e-exchange-rate");
  const referenceRate = byId("factura-e-reference-rate");
  const loadButton = byId("factura-e-load-parameters");
  const submitButton = byId("factura-e-submit");
  const paymentDate = byId("factura-e-payment-date");
  let quotes = [];

  const toIso = (date) => {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, "0");
    const day = String(date.getDate()).padStart(2, "0");
    return year + "-" + month + "-" + day;
  };
  const toArcaDate = (value) => String(value || "").replaceAll("-", "");
  const previousBusinessDay = (iso) => {
    const date = iso ? new Date(iso + "T12:00:00") : new Date();
    date.setDate(date.getDate() - 1);
    while ([0, 6].includes(date.getDay())) date.setDate(date.getDate() - 1);
    return toIso(date);
  };
  const setFeedback = (message, danger) => {
    feedback.textContent = message;
    feedback.className = "small " + (danger ? "text-danger" : "text-muted");
  };
  const fill = (node, rows, valueKey, labelKey, placeholder) => {
    node.replaceChildren();
    const blank = document.createElement("option");
    blank.value = "";
    blank.textContent = placeholder;
    node.appendChild(blank);
    rows.forEach((row) => {
      const option = document.createElement("option");
      option.value = String(row[valueKey] ?? "");
      option.textContent = String(row[labelKey] ?? row[valueKey] ?? "");
      node.appendChild(option);
    });
  };
  const selectedQuote = () =>
    quotes.find((row) => String(row.Mon_Id || "").toUpperCase() === currency.value);

  function syncCurrencyRate() {
    const pesos = currency.value === "PES";
    rate.disabled = pesos;
    rate.required = !pesos;
    if (pesos) rate.value = "1.000000";
    else if (rate.value === "1.000000") rate.value = "";
    const quote = selectedQuote();
    if (quote) {
      const amount = quote.Mon_ctz ?? quote.Mon_Ctz ?? "no disponible";
      const date = quote.Mon_fecha || quote.Fecha_ctz || quote.Mon_Fecha || "";
      referenceRate.textContent = "Referencia aduanera ARCA: " + amount +
        (date ? " · fecha " + date : "") +
        ". No reemplaza el vendedor divisa Banco Nación para servicios.";
    } else {
      referenceRate.textContent = pesos
        ? "Para PES se usa cotización 1."
        : "ARCA no informó cotización de referencia para esta moneda y fecha.";
    }
  }

  async function loadParameters() {
    const arcaDate = toArcaDate(quoteDate.value);
    if (!/^\d{8}$/.test(arcaDate)) {
      setFeedback("Elegí una fecha para consultar los catálogos WSFEX.", true);
      quoteDate.focus();
      return false;
    }
    loadButton.disabled = true;
    setFeedback("Consultando catálogos WSFEX en ARCA…", false);
    try {
      const url = form.dataset.paramsUrl + "?quote_date=" + encodeURIComponent(arcaDate);
      const response = await fetch(url, {
        credentials: "same-origin",
        cache: "no-store",
        headers: {"X-CSRFToken": csrf, "X-CSRF-Token": csrf}
      });
      const data = await response.json();
      if (!response.ok || data.success === false) {
        throw new Error(data.error || "ARCA no devolvió los catálogos WSFEX.");
      }

      fill(byId("factura-e-country"), data.countries || [],
        "DST_Codigo", "DST_Ds", "Seleccionar país…");

      quotes = data.currency_quotes || [];
      const quoteCodes = new Set(quotes.map((row) =>
        String(row.Mon_Id || "").toUpperCase()
      ));
      const production = String(form.dataset.environment || "").toLowerCase() === "produccion";
      const eligibleCurrencies = (data.currencies || []).filter((row) => {
        const code = String(row.Mon_Id || "").toUpperCase();
        return production ? code === "PES" : code === "PES" || quoteCodes.has(code);
      });
      fill(currency, eligibleCurrencies, "Mon_Id", "Mon_Ds", "Seleccionar moneda…");

      fill(byId("factura-e-unit"),
        (data.units || []).filter((row) => ![0, 97, 99].includes(Number(row.Umed_Id))),
        "Umed_Id", "Umed_Ds", "Seleccionar unidad…");
      fill(byId("factura-e-language"), data.languages || [],
        "Idi_Id", "Idi_Ds", "Seleccionar idioma…");

      const preferred = (production ? null : eligibleCurrencies.find((row) =>
        String(row.Mon_Id).toUpperCase() === "USD"
      )) || eligibleCurrencies.find((row) =>
        String(row.Mon_Id).toUpperCase() === "PES"
      );
      if (preferred) currency.value = preferred.Mon_Id;
      syncCurrencyRate();
      setFeedback(
        production
          ? "Catálogo actualizado. En producción se permite PES hasta contar con validación automática de la cotización Banco Nación."
          : "Catálogos actualizados desde WSFEXv1. Verificá moneda, fecha y cotización Banco Nación.",
        false
      );
      return true;
    } catch (error) {
      setFeedback(error.message || "No se pudieron consultar los catálogos.", true);
      return false;
    } finally {
      loadButton.disabled = false;
    }
  }

  const today = toIso(new Date());
  const saleDate = form.dataset.saleDate || today;
  // WSFEX rule 2053: when the invoice is future-dated, use the prior
  // business day of the request date; otherwise use the invoice date.
  const quoteBaseDate = saleDate > today ? today : saleDate;
  quoteDate.value = previousBusinessDay(quoteBaseDate);
  paymentDate.value = saleDate;
  paymentDate.min = saleDate;

  currency.addEventListener("change", syncCurrencyRate);
  quoteDate.addEventListener("change", loadParameters);
  loadButton.addEventListener("click", loadParameters);
  loadParameters();

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!form.reportValidity()) return;

    if (!byId("factura-e-service-confirm").checked) {
      setFeedback("Confirmá que se trata de una exportación de servicios.", true);
      return;
    }
    const country = byId("factura-e-country");
    if (!country.value || !currency.value ||
        !byId("factura-e-unit").value || !byId("factura-e-language").value) {
      setFeedback("Consultá los catálogos ARCA y elegí país, moneda, unidad e idioma.", true);
      return;
    }
    if (currency.value !== "PES" && (!rate.value || Number(rate.value) <= 0)) {
      setFeedback("Ingresá el tipo vendedor divisa del Banco Nación del día hábil anterior.", true);
      rate.focus();
      return;
    }
    if (paymentDate.value < saleDate) {
      setFeedback("La fecha de pago no puede ser anterior a la fecha de la factura.", true);
      paymentDate.focus();
      return;
    }

    const exportData = {
      confirm_service_export: true,
      buyer_name: byId("factura-e-buyer-name").value.trim(),
      buyer_address: byId("factura-e-buyer-address").value.trim(),
      foreign_tax_id: byId("factura-e-buyer-tax-id").value.trim(),
      destination_country_code: country.value,
      destination_country_name: country.selectedOptions[0].textContent,
      currency_code: currency.value,
      quote_date: toArcaDate(quoteDate.value),
      exchange_rate: currency.value === "PES" ? "1" : rate.value,
      payment_method: byId("factura-e-payment-method").value.trim(),
      payment_date: toArcaDate(paymentDate.value),
      language_code: byId("factura-e-language").value,
      unit_code: byId("factura-e-unit").value,
      observation: byId("factura-e-observation").value.trim()
    };

    submitButton.disabled = true;
    loadButton.disabled = true;
    setFeedback("Guardando el intento y solicitando autorización por WSFEXv1…", false);
    byId("factura-e-pdf-container").classList.add("d-none");
    try {
      const response = await fetch(form.dataset.fiscalUrl, {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
        headers: {
          "Content-Type": "application/json",
          "X-CSRFToken": csrf,
          "X-CSRF-Token": csrf
        },
        body: JSON.stringify({export_data: exportData})
      });
      const data = await response.json();
      if (data.pdf_url) {
        byId("factura-e-pdf-link").href = data.pdf_url;
        byId("factura-e-pdf-container").classList.remove("d-none");
      }
      if (data.success && data.status === "authorized") {
        setFeedback("Factura E autorizada por ARCA. Descargá el PDF fiscal y actualizá la página.", false);
      } else if (data.status === "unknown" || response.status === 202) {
        setFeedback(data.error || data.message ||
          "ARCA no confirmó el resultado. El intento quedó guardado: no generes otro.", true);
      } else {
        throw new Error(data.error || data.message || "ARCA no autorizó la Factura E.");
      }
    } catch (error) {
      setFeedback(error.message || "No se pudo completar la Factura E.", true);
    } finally {
      submitButton.disabled = false;
      loadButton.disabled = false;
    }
  });
})();

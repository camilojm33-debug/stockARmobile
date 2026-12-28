// CartManager - Gestor del Carrito de Compras
// Guarda y maneja productos en localStorage
let cart = [];
let cartPricingRequestId = 0;
let cartPricingInFlight = false;
const CART_KEY_PREFIX = 'stockarmobile_cart';
let scannerStream = null;
let scannerLoopActive = false;
let html5QrScanner = null;
let scannerDevices = [];
let scannerSelectedDeviceId = '';
let scannerReadLock = false;
let scannerLastCode = '';
let scannerLastCodeAt = 0;
let scannerFeedbackTimer = null;
let scannerStageTimer = null;
let scannerAudioContext = null;

const SCANNER_DUPLICATE_WINDOW_MS = 1400;
const SCANNER_READ_LOCK_MS = 900;

const checkoutProcessButton = document.getElementById('checkout-process-button');
const mpQrPanelTitle = document.getElementById('mp-qr-panel-title');
const mpQrPanelBadge = document.getElementById('mp-qr-panel-badge');
const mpQrPanelAmount = document.getElementById('mp-qr-panel-amount');
const mpQrPanelStatus = document.getElementById('mp-qr-panel-status');
const mpQrPanelImage = document.getElementById('mp-qr-panel-image');
const mpQrPanelOpen = document.getElementById('mp-qr-panel-open');
const mpQrPanelOperation = document.getElementById('mp-qr-panel-operation');
const mpQrPanelDateTime = document.getElementById('mp-qr-panel-datetime');
const mpQrPanel = document.getElementById('checkout-qr-panel');
const mpQrModalImage = document.getElementById('mp-qr-modal-image');
const mpQrModalStatus = document.getElementById('mp-qr-modal-status');
const mpQrPosSelect = document.getElementById('checkout-mp-pos-id');
const mpQrPosHelp = document.getElementById('checkout-mp-pos-help');
const mpQrPosSelectedName = document.getElementById('checkout-mp-pos-selected-name');
const mpQrPosSelectedStatus = document.getElementById('checkout-mp-pos-selected-status');
const mpPointPanel = document.getElementById('checkout-point-panel');
const mpPointPanelTitle = document.getElementById('mp-point-panel-title');
const mpPointPanelBadge = document.getElementById('mp-point-panel-badge');
const mpPointPanelAmount = document.getElementById('mp-point-panel-amount');
const mpPointPanelStatus = document.getElementById('mp-point-panel-status');
const mpPointPanelOperation = document.getElementById('mp-point-panel-operation');
const mpPointCancelButton = document.getElementById('mp-point-cancel-button');

let mpQrDraftState = {
  paymentId: null,
  statusUrl: null,
  finalizeUrl: null,
  checkoutUrl: null,
  qrDataUri: null,
  pollTimer: null,
  approved: false,
};
let mpPosCatalogLoaded = false;
let mpPosCatalogLoading = false;
let mpPointDraftState = {
  paymentId: null,
  statusUrl: null,
  finalizeUrl: null,
  orderId: null,
  pollTimer: null,
  approved: false,
  idempotencyKey: null,
  uncertain: false,
};

function normalizePosStatus(value) {
  return String(value || '').trim().toLowerCase();
}

function getSelectedPosMeta() {
  if (!mpQrPosSelect) return null;
  const selectedOption = mpQrPosSelect.options[mpQrPosSelect.selectedIndex];
  if (!selectedOption || !selectedOption.value) return null;
  return {
    id: String(selectedOption.value || '').trim(),
    name: String(selectedOption.dataset.name || selectedOption.textContent || '').trim(),
    status: normalizePosStatus(selectedOption.dataset.status),
    storeName: String(selectedOption.dataset.storeName || '').trim(),
  };
}

function updateSelectedPosBadge() {
  if (!mpQrPosSelectedName || !mpQrPosSelectedStatus) return;
  const selected = getSelectedPosMeta();
  if (!selected) {
    mpQrPosSelectedName.textContent = 'Sin seleccionar';
    mpQrPosSelectedStatus.textContent = 'Sin estado';
    mpQrPosSelectedStatus.className = 'badge text-bg-secondary';
    return;
  }

  mpQrPosSelectedName.textContent = selected.storeName
    ? `${selected.name} (${selected.storeName})`
    : selected.name;

  if (selected.status === 'active') {
    mpQrPosSelectedStatus.textContent = 'Activo';
    mpQrPosSelectedStatus.className = 'badge text-bg-success';
    return;
  }
  if (selected.status) {
    mpQrPosSelectedStatus.textContent = selected.status.toUpperCase();
    mpQrPosSelectedStatus.className = 'badge text-bg-warning';
    return;
  }
  mpQrPosSelectedStatus.textContent = 'Sin estado';
  mpQrPosSelectedStatus.className = 'badge text-bg-secondary';
}
let checkoutInFlight = false;
let checkoutToken = null;
let quotePricingSnapshot = null;
let quotePrefillApplying = false;

function emitPosUiEvent(name, detail = {}) {
  try {
    window.dispatchEvent(new CustomEvent(name, { detail }));
  } catch (_) {
    // No-op when CustomEvent is unavailable.
  }
}

function generateCheckoutToken() {
  if (window.crypto && typeof window.crypto.randomUUID === 'function') {
    return window.crypto.randomUUID();
  }
  return `chk_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

function quotePayloadMatchesCart(payload) {
  if (!payload || !Array.isArray(payload.items)) return false;
  if (payload.items.length !== cart.length) return false;
  const expected = new Map(payload.items.map(item => [
    Number(item?.productId || item?.product_id || 0),
    {
      quantity: Number(item?.quantity || 0),
      price: Number(item?.price || 0),
    }
  ]));
  return cart.every(item => {
    const row = expected.get(Number(item.productId));
    return row
      && Math.abs(Number(item.quantity || 0) - row.quantity) < 0.000001
      && Math.abs(Number(item.price || 0) - row.price) < 0.000001;
  });
}

function getActiveQuoteId() {
  if (quotePricingSnapshot && quoteSnapshotMatchesCart()) {
    return Number(quotePricingSnapshot.quoteId || 0) || '';
  }
  if (quotePayloadMatchesCart(window.__quoteCartPrefill)) {
    return Number(window.__quoteCartPrefill.quote_id || 0) || '';
  }
  return '';
}

function ensureCheckoutToken() {
  if (quotePricingSnapshot && quotePricingSnapshot.checkoutToken && quoteSnapshotMatchesCart()) {
    checkoutToken = String(quotePricingSnapshot.checkoutToken);
    return checkoutToken;
  }
  const serverQuotePayload = window.__quoteCartPrefill;
  if (serverQuotePayload?.checkout_token && quotePayloadMatchesCart(serverQuotePayload)) {
    checkoutToken = String(serverQuotePayload.checkout_token);
    return checkoutToken;
  }
  if (!checkoutToken) {
    checkoutToken = generateCheckoutToken();
  }
  return checkoutToken;
}

function resetCheckoutToken() {
  checkoutToken = null;
}

function getCsrfToken() {
  return document.querySelector('#checkout-form input[name="csrf_token"]')?.value
    || document.querySelector('meta[name="csrf-token"]')?.content
    || '';
}

async function parseApiResponse(response) {
  const contentType = (response.headers.get('content-type') || '').toLowerCase();
  if (contentType.includes('application/json')) {
    const jsonPayload = await response.json();
    return { isJson: true, data: jsonPayload, text: '' };
  }
  const textPayload = await response.text();
  return { isJson: false, data: null, text: (textPayload || '').trim() };
}

function logFetchAudit(label, url, method, csrfPresent) {
  console.info('MP QR fetch outgoing', {
    label,
    url,
    method,
    csrfTokenSent: !!csrfPresent,
  });
}

function logFetchResponseAudit(label, url, method, csrfPresent, response) {
  console.info('MP QR fetch response', {
    label,
    url,
    method,
    csrfTokenSent: !!csrfPresent,
    httpStatus: response?.status ?? null,
    contentType: response?.headers?.get ? response.headers.get('content-type') : null,
  });
}

function getCartTenantKey() {
  const body = document.body;
  const tenantKey = body?.dataset?.cartTenant || '';
  if (tenantKey) return tenantKey;
  const companyId = body?.dataset?.companyId || 'global';
  const userId = body?.dataset?.userId || 'anonymous';
  return `${companyId}:${userId}`;
}

function getCartStorageScopeKey() {
  const branchId = String(document.body?.dataset?.activeBranchId || '').trim();
  return `${getCartTenantKey()}:${branchId || 'default'}`;
}

function getCartStorageKey() {
  return `${CART_KEY_PREFIX}_${getCartStorageScopeKey()}`;
}

/*
 * A quote conversion can be interrupted by opening the cash register. The cart
 * itself is stored in localStorage, but quotePricingSnapshot used to live only
 * in memory. Returning to /ventas therefore kept the products while losing the
 * quote's discounts, surcharge, tax, total and canonical quote-cart token.
 */
const QUOTE_CONTEXT_STORAGE_PREFIX = 'stockarmobile_quote_checkout_context_v1';

function getQuoteContextStorageKey() {
  return `${QUOTE_CONTEXT_STORAGE_PREFIX}_${getCartStorageScopeKey()}`;
}

function clearPersistedQuotePricingSnapshot() {
  try {
    localStorage.removeItem(getQuoteContextStorageKey());
  } catch (error) {
    console.warn('No se pudo limpiar el contexto de presupuesto del carrito', error);
  }
}

function getQuotePricingFormSnapshot() {
  return {
    clientId: document.getElementById('checkout-client-select')?.value ?? '',
    note: document.getElementById('checkout-note')?.value ?? '',
    documentType: document.getElementById('checkout-document-type')?.value ?? '',
    discountMode: document.getElementById('checkout-discount-mode')?.value ?? '',
    generalDiscount: document.getElementById('checkout-general-discount')?.value ?? '',
    discountReason: document.getElementById('checkout-discount-reason')?.value ?? '',
    surchargeMode: document.getElementById('checkout-surcharge-mode')?.value ?? '',
    surchargeValue: document.getElementById('checkout-surcharge')?.value ?? '',
    surchargeReason: document.getElementById('checkout-surcharge-reason')?.value ?? '',
  };
}

function applyQuotePricingFormSnapshot(formSnapshot) {
  if (!formSnapshot || typeof formSnapshot !== 'object') return;
  const fields = {
    'checkout-client-select': 'clientId',
    'checkout-note': 'note',
    'checkout-document-type': 'documentType',
    'checkout-discount-mode': 'discountMode',
    'checkout-general-discount': 'generalDiscount',
    'checkout-discount-reason': 'discountReason',
    'checkout-surcharge-mode': 'surchargeMode',
    'checkout-surcharge': 'surchargeValue',
    'checkout-surcharge-reason': 'surchargeReason',
  };
  Object.entries(fields).forEach(([elementId, key]) => {
    const element = document.getElementById(elementId);
    if (element && formSnapshot[key] !== undefined && formSnapshot[key] !== null) {
      element.value = String(formSnapshot[key]);
    }
  });
}

function persistQuotePricingSnapshot() {
  if (!quotePricingSnapshot) {
    clearPersistedQuotePricingSnapshot();
    return;
  }
  try {
    if (!quoteSnapshotMatchesCart()) {
      clearPersistedQuotePricingSnapshot();
      return;
    }
    const quoteId = Number(quotePricingSnapshot.quoteId || 0);
    const token = String(quotePricingSnapshot.checkoutToken || checkoutToken || '');
    // Only persist a server-issued canonical quote token, not an ordinary POS sale.
    if (!quoteId || token !== `quote-cart-${quoteId}`) {
      clearPersistedQuotePricingSnapshot();
      return;
    }
    localStorage.setItem(getQuoteContextStorageKey(), JSON.stringify({
      version: 1,
      quoteId,
      checkoutToken: token,
      quotePricingSnapshot,
      lineDiscounts: (window.__quoteLineDiscounts && typeof window.__quoteLineDiscounts === 'object')
        ? window.__quoteLineDiscounts
        : {},
      form: getQuotePricingFormSnapshot(),
    }));
  } catch (error) {
    console.warn('No se pudo guardar el contexto de precios del presupuesto', error);
  }
}

function restoreQuotePricingSnapshotFromStorage() {
  let persisted;
  try {
    const raw = localStorage.getItem(getQuoteContextStorageKey());
    if (!raw) return false;
    persisted = JSON.parse(raw);
  } catch (error) {
    clearPersistedQuotePricingSnapshot();
    return false;
  }

  const snapshot = persisted?.quotePricingSnapshot;
  const quoteId = Number(persisted?.quoteId || snapshot?.quoteId || 0);
  const token = String(persisted?.checkoutToken || snapshot?.checkoutToken || '');
  if (
    persisted?.version !== 1
    || !quoteId
    || token !== `quote-cart-${quoteId}`
    || !snapshot
    || !Array.isArray(snapshot.items)
  ) {
    clearPersistedQuotePricingSnapshot();
    return false;
  }

  quotePricingSnapshot = snapshot;
  checkoutToken = token;

  // A saved quote context is valid only for the exact product/quantity/price
  // combination it came with. If the user edited the cart, don't apply stale
  // discounts or a stale quote token to the new checkout.
  if (!quoteSnapshotMatchesCart()) {
    quotePricingSnapshot = null;
    checkoutToken = null;
    window.__quoteLineDiscounts = {};
    clearPersistedQuotePricingSnapshot();
    return false;
  }

  window.__quoteLineDiscounts = (
    persisted.lineDiscounts && typeof persisted.lineDiscounts === 'object' && !Array.isArray(persisted.lineDiscounts)
  ) ? persisted.lineDiscounts : {};
  applyQuotePricingFormSnapshot(persisted.form);

  const banner = document.getElementById('quote-prefill-banner');
  const bannerText = document.getElementById('quote-prefill-banner-text');
  if (banner) banner.classList.remove('d-none');
  if (bannerText) {
    const quoteLabel = snapshot.quoteNumber || `#${quoteId}`;
    bannerText.textContent = `Origen: presupuesto ${quoteLabel}. Se conservaron los precios y cargos originales; revisa y confirma la venta.`;
  }
  renderQuoteChargeBreakdown();
  return true;
}

/**
 * Cargar carrito desde localStorage al iniciar
 */
function loadCart() {
  const savedCart = localStorage.getItem(getCartStorageKey());
  if (localStorage.getItem(CART_KEY_PREFIX)) {
    localStorage.removeItem(CART_KEY_PREFIX);
  }
  if (savedCart) {
    try {
      const parsed = JSON.parse(savedCart);
      cart = Array.isArray(parsed)
        ? parsed.filter(item => {
            const qty = parseFloat(item?.quantity || 0);
            const stock = parseFloat(item?.stock || 0);
            const price = parseFloat(item?.price || 0);
            return Number.isFinite(qty) && qty > 0 && Number.isFinite(stock) && stock > 0 && Number.isFinite(price) && price >= 0 && item?.productId;
          }).map(item => ({
            ...item,
            quantity: Math.min(parseFloat(item.quantity), parseFloat(item.stock)),
          }))
        : [];
    } catch(e) {
      console.warn('Error cargando carrito:', e);
      cart = [];
    }
  }
  // Restore the quote snapshot before the first total refresh; opening the cash
  // register navigates away and destroys in-memory JS state.
  restoreQuotePricingSnapshotFromStorage();
  updateCartUI();
  // Quote prefill sets its authoritative client and price snapshot immediately
  // after loadCart(). Do not start an async retail-price request before that
  // client is selected: its response can arrive later and overwrite wholesale
  // prices from the quote.
  const hasPendingQuotePrefill = Boolean(
    window.__quoteCartPrefill
    && Array.isArray(window.__quoteCartPrefill.items)
    && window.__quoteCartPrefill.items.length
  );
  if (cart.length && !quoteSnapshotMatchesCart() && !hasPendingQuotePrefill) {
    void refreshCartPricing({ quiet: true });
  }
}

/**
 * Guardar carrito en localStorage
 */
function saveCart() {
  try {
    localStorage.setItem(getCartStorageKey(), JSON.stringify(cart));
    persistQuotePricingSnapshot();
    updateCartUI();
  } catch (error) {
    console.error('Excepcion en saveCart():', error);
    throw error;
  }
}

function applyQuoteCartPrefillFromServer() {
  const payload = window.__quoteCartPrefill;
  if (!payload || !Array.isArray(payload.items) || !payload.items.length) {
    return;
  }

  const preseeded = window.__quoteCartPrefillSeeded === true;

  let addedCount = 0;
  const normalizedItems = payload.items.map(rawItem => {
    const productId = parseInt(rawItem?.productId, 10) || 0;
    const stock = parseFloat(rawItem?.stock || 0);
    const quantity = parseFloat(rawItem?.quantity || 0);
    const price = parseFloat(rawItem?.price || 0);
    if (!productId || !Number.isFinite(stock) || stock <= 0 || !Number.isFinite(quantity) || quantity <= 0 || !Number.isFinite(price) || price < 0) {
      return null;
    }
    return {
      productId,
      name: String(rawItem?.name || 'Producto'),
      price,
      retailPrice: Number.isFinite(parseFloat(rawItem?.retailPrice)) ? parseFloat(rawItem.retailPrice) : price,
      priceSource: String(rawItem?.priceSource || 'minorista'),
      priceListId: rawItem?.priceListId || null,
      priceListName: String(rawItem?.priceListName || ''),
      wholesaleDiscountPercent: rawItem?.wholesaleDiscountPercent == null ? null : (parseFloat(rawItem.wholesaleDiscountPercent) || 0),
      wholesaleReferencePrice: rawItem?.wholesaleReferencePrice == null ? null : (parseFloat(rawItem.wholesaleReferencePrice) || 0),
      wholesaleDiscountAmount: parseFloat(rawItem?.wholesaleDiscountAmount || 0) || 0,
      stock,
      barcode: String(rawItem?.barcode || ''),
      unitMeasure: String(rawItem?.unitMeasure || 'u'),
      quantity: Math.min(quantity, stock),
    };
  }).filter(Boolean);

  if (preseeded) {
    cart = normalizedItems;
    addedCount = normalizedItems.length;
  } else {
    normalizedItems.forEach(sanitizedItem => {
      const existing = cart.find(item => item.productId === sanitizedItem.productId);
      if (existing) {
        existing.quantity = Math.min((parseFloat(existing.quantity) || 0) + sanitizedItem.quantity, sanitizedItem.stock);
        existing.price = sanitizedItem.price;
        existing.retailPrice = sanitizedItem.retailPrice;
        existing.priceSource = sanitizedItem.priceSource;
        existing.priceListId = sanitizedItem.priceListId;
        existing.priceListName = sanitizedItem.priceListName;
        existing.wholesaleDiscountPercent = sanitizedItem.wholesaleDiscountPercent;
        existing.wholesaleReferencePrice = sanitizedItem.wholesaleReferencePrice;
        existing.wholesaleDiscountAmount = sanitizedItem.wholesaleDiscountAmount;
      } else {
        cart.push(sanitizedItem);
      }
      addedCount += 1;
    });
  }

  if (!addedCount) {
    return;
  }

  const clientSelect = document.getElementById('checkout-client-select');
  if (clientSelect && payload.client_id !== undefined && payload.client_id !== null && String(payload.client_id) !== '') {
    clientSelect.value = String(payload.client_id);
  }

  const noteInput = document.getElementById('checkout-note');
  if (noteInput && payload.note && !noteInput.value) {
    noteInput.value = String(payload.note);
  }

  quotePricingSnapshot = {
    quoteId: Number(payload.quote_id || 0),
    quoteNumber: String(payload.quote_number || ''),
    subtotal: Number(payload.quote_subtotal || 0),
    discount: Number(payload.quote_discount || 0),
    surcharge: Number(payload.quote_surcharge || 0),
    tax: Number(payload.tax_amount || 0),
    total: Number(payload.quote_total || 0),
    checkoutToken: String(payload.checkout_token || ''),
    charges: Array.isArray(payload.quote_charges) ? payload.quote_charges : [],
    items: payload.items.map(item => ({
      productId: Number(item.productId || item.product_id || 0),
      quantity: Number(item.quantity || 0),
      price: Number(item.price || 0),
    })),
  };
  quotePrefillApplying = true;
  window.__quoteLineDiscounts = payload.line_discounts || {};

  const discountModeSelect = document.getElementById('checkout-discount-mode');
  if (discountModeSelect) {
    discountModeSelect.value = payload.discount_type === 'percentage' ? 'percent' : 'amount';
  }

  const generalDiscountInput = document.getElementById('checkout-general-discount');
  if (generalDiscountInput && Number.isFinite(parseFloat(payload.general_discount))) {
    generalDiscountInput.value = String(parseFloat(payload.discount_value ?? payload.general_discount));
  }

  const discountReasonInput = document.getElementById('checkout-discount-reason');
  if (discountReasonInput && payload.discount_reason) discountReasonInput.value = String(payload.discount_reason);

  const surchargeModeSelect = document.getElementById('checkout-surcharge-mode');
  if (surchargeModeSelect) surchargeModeSelect.value = payload.surcharge_type || 'fixed';

  const surchargeInput = document.getElementById('checkout-surcharge');
  if (surchargeInput && Number.isFinite(parseFloat(payload.surcharge))) {
    surchargeInput.value = String(parseFloat(payload.surcharge_value ?? payload.surcharge));
  }

  const surchargeReasonInput = document.getElementById('checkout-surcharge-reason');
  if (surchargeReasonInput && payload.surcharge_reason) surchargeReasonInput.value = String(payload.surcharge_reason);

  const documentTypeSelect = document.getElementById('checkout-document-type');
  if (documentTypeSelect && payload.document_type) {
    documentTypeSelect.value = String(payload.document_type);
  }

  if (payload.checkout_token) {
    checkoutToken = String(payload.checkout_token);
  }

  const prefillBanner = document.getElementById('quote-prefill-banner');
  const prefillBannerText = document.getElementById('quote-prefill-banner-text');
  if (prefillBanner) {
    prefillBanner.classList.remove('d-none');
    if (prefillBannerText) {
      const quoteLabel = payload.quote_number || `#${payload.quote_id || ''}`;
      prefillBannerText.textContent = `Origen: presupuesto ${quoteLabel}. Revisa los productos y confirma la venta.`;
    }
  }

  saveCart();
  quotePrefillApplying = false;
  updateCheckoutTotals();
  renderQuoteChargeBreakdown();
  showNotification(`Presupuesto ${payload.quote_number || ''} cargado al carrito`, 'info');

  if (payload.auto_open_cart) {
    setTimeout(() => {
      openCartModal();
    }, 150);
  }
}

/**
 * Agregar producto al carrito
 * @param {number} productId - ID del producto
 * @param {string} name - Nombre del producto
 * @param {number} price - Precio unitario
 * @param {number} stock - Stock disponible
 * @param {string} barcode - Código de barras (EAN13 o UPC)
 */
function invalidateQuoteSnapshot() {
  if (quotePrefillApplying || !quotePricingSnapshot) return;
  quotePricingSnapshot = null;
  clearPersistedQuotePricingSnapshot();
  window.__quoteLineDiscounts = {};
  window.__quoteCartPrefill = null;
  window.__quoteCartPrefillSeeded = false;
  resetCheckoutToken();
  const chargeBreakdown = document.getElementById('quote-cart-charge-breakdown');
  if (chargeBreakdown) {
    chargeBreakdown.classList.add('d-none');
    chargeBreakdown.innerHTML = '';
  }
  const bannerText = document.getElementById('quote-prefill-banner-text');
  if (bannerText) bannerText.textContent = 'El carrito fue modificado. Los cargos del presupuesto ya no se aplican; para conservar la cotización original, volvé a cargar el presupuesto.';
  showNotification('Se desvinculó el presupuesto porque modificaste el carrito.', 'warning');
}

function quoteSnapshotMatchesCart() {
  if (!quotePricingSnapshot || !Array.isArray(quotePricingSnapshot.items)) return false;
  if (quotePricingSnapshot.items.length !== cart.length) return false;
  const expected = new Map(quotePricingSnapshot.items.map(item => [Number(item.productId), item]));
  return cart.every(item => {
    const row = expected.get(Number(item.productId));
    return row && Math.abs(Number(item.quantity || 0) - row.quantity) < 0.000001 && Math.abs(Number(item.price || 0) - row.price) < 0.000001;
  });
}

function addToCart(productId, name, price, stock, barcode = '', quantity = 1, unitMeasure = 'u') {
  try {
    invalidateQuoteSnapshot();
    const qty = Math.max(parseFloat(quantity) || 1, 0.001);
    const availableStock = parseFloat(stock) || 0;
    if (availableStock <= 0 || qty <= 0) {
      showNotification('Stock insuficiente para agregar este producto', 'warning');
      return;
    }
    // Buscar si el producto ya existe en el carrito
    const existingItem = cart.find(item => item.productId === productId);

    if (existingItem) {
      existingItem.quantity = Math.min((parseFloat(existingItem.quantity) || 0) + qty, availableStock);
    } else {
      // Agregar nuevo producto al carrito
      const newItem = {
        productId: productId,
        name: name,
        price: parseFloat(price),
        retailPrice: parseFloat(price),
        priceSource: 'minorista',
        stock: availableStock,
        barcode: barcode,
        unitMeasure: unitMeasure || 'u',
        quantity: Math.min(qty, availableStock)
      };
      cart.push(newItem);
    }

    saveCart();
    void refreshCartPricing({ quiet: true });
    emitPosUiEvent('pos:product-added', { productId });

    showNotification(name + ' agregado al carrito', 'success');
  } catch (error) {
    console.error('Excepcion en addToCart():', error);
    throw error;
  }
}

/**
 * Eliminar producto del carrito
 * @param {number} productId - ID del producto a eliminar
 */
function removeFromCart(productId) {
  invalidateQuoteSnapshot();
  cartPricingRequestId += 1;
  cart = cart.filter(item => item.productId !== productId);
  saveCart();
  void refreshCartPricing({ quiet: true });
}

/**
 * Cambiar cantidad de producto en el carrito
 * @param {number} productId - ID del producto
 * @param {number} newQuantity - Nueva cantidad
 */
function updateQuantity(productId, newQuantity) {
  invalidateQuoteSnapshot();
  const item = cart.find(item => item.productId === productId);
  const parsedQty = parseFloat(newQuantity);
  if (!item) return;
  if (!Number.isFinite(parsedQty) || parsedQty <= 0) {
    removeFromCart(productId);
    return;
  }
  item.quantity = Math.min(parsedQty, item.stock);
  saveCart();
  void refreshCartPricing({ quiet: true });
}

/**
 * Limpiar todo el carrito
 */
function clearCart() {
  cartPricingRequestId += 1;
  cartPricingInFlight = false;
  setCartWholesalePricingStatus('');
  cart = [];
  resetCheckoutToken();
  quotePricingSnapshot = null;
  clearPersistedQuotePricingSnapshot();
  window.__quoteLineDiscounts = {};
  saveCart();
  renderCartModal();
}

/**
 * Actualizar la UI del carrito (contador, resumen, etc.)
 */
function updateCartUI() {
  try {
    const cartBtn = document.querySelector('.pos-cart-fab');
    document.querySelectorAll('.cart-count').forEach(el => {
      el.textContent = getCartItemCount();
    });
    renderCartSidebar();
    updateCheckoutTotals();

    if (cart.length > 0) {
      if (cartBtn) {
        cartBtn.classList.remove('d-none');
        cartBtn.querySelector('.cart-count').textContent = getCartItemCount();
      }
    } else {
      if (cartBtn) {
        cartBtn.classList.add('d-none');
      }
    }
    const totals = getCheckoutTotals();
    renderQuoteChargeBreakdown();
  syncChargeButtons(totals.total);
    emitPosUiEvent('pos:cart-updated', {
      count: getCartItemCount(),
      total: totals.total,
      subtotal: totals.subtotal,
      discount: totals.discount,
      surcharge: totals.surcharge,
      tax: totals.tax,
    });
  } catch (error) {
    console.error('Excepcion en updateCartUI():', error);
    throw error;
  }
}

function renderCartModal() {
  const container = document.getElementById('cart-items-container');
  if (!container) return;

  if (cart.length === 0) {
    container.innerHTML = '<p class="text-muted mb-0">El carrito esta vacio.</p>';
  } else {
    container.innerHTML = cart.map(item => {
      const productId = parseInt(item.productId, 10) || 0;
      const quantity = parseFloat(item.quantity) || 0;
      const stock = parseFloat(item.stock) || 0;
      const wholesaleDetail = item.priceSource === 'mayorista'
        ? (item.wholesaleDiscountPercent != null
          ? `<small class="d-block text-success mt-1">Descuento mayorista ${Number(item.wholesaleDiscountPercent).toFixed(2)}% · ahorro ${formatPrice(item.wholesaleDiscountAmount || 0)} (incluido)</small>`
          : `<small class="d-block text-success mt-1">Tarifa mayorista${item.priceListName ? ' · ' + escapeHtml(item.priceListName) : ''}</small>`)
        : '';
      return `
        <div class="pos-cart-modal-line">
          <div class="pos-cart-modal-info">
            <strong class="d-block text-truncate">${escapeHtml(item.name)}</strong>
          <small class="text-muted">${formatPrice(item.price)} x ${formatQuantity(quantity)} ${escapeHtml(item.unitMeasure || 'u')}</small>
          ${wholesaleDetail}
        </div>
          <div class="pos-cart-modal-controls">
          <button class="btn btn-sm btn-outline-secondary" onclick="updateQuantity(${productId}, ${quantity - 1}); renderCartModal();">-</button>
            <input class="form-control form-control-sm text-center pos-cart-modal-qty-input" type="number" min="0.001" step="0.001" value="${quantity}" onchange="updateQuantity(${productId}, this.value); renderCartModal();">
          <button class="btn btn-sm btn-outline-secondary" onclick="updateQuantity(${productId}, ${quantity + 1}); renderCartModal();" ${quantity >= stock ? 'disabled' : ''}>+</button>
          <button class="btn btn-sm btn-outline-danger" onclick="removeFromCart(${productId}); renderCartModal();">Eliminar</button>
        </div>
      </div>
    `;
    }).join('');
  }

  updateCheckoutTotals();
}

function renderCartSidebar() {
  try {
    const container = document.getElementById('pos-cart-items');
    if (!container) return;

    if (cart.length === 0) {
      container.innerHTML = '<div class="empty-state py-4"><i class="bi bi-cart3 display-6 mb-2"></i><span>El carrito esta vacio.</span></div>';
      return;
    }

    const html = cart.map(item => {
    const productId = parseInt(item.productId, 10) || 0;
    const quantity = parseFloat(item.quantity) || 0;
    const stock = parseFloat(item.stock) || 0;
    const wholesaleDetail = item.priceSource === 'mayorista'
      ? (item.wholesaleDiscountPercent != null
        ? `<small class="d-block text-success">Mayorista ${Number(item.wholesaleDiscountPercent).toFixed(2)}% · ahorro ${formatPrice(item.wholesaleDiscountAmount || 0)}</small>`
        : `<small class="d-block text-success">Tarifa mayorista${item.priceListName ? ' · ' + escapeHtml(item.priceListName) : ''}</small>`)
      : '';
    return `
    <div class="pos-cart-line">
      <div class="min-w-0">
        <strong class="d-block text-truncate">${escapeHtml(item.name)}</strong>
        <small class="text-muted">${formatPrice(item.price)} x ${formatQuantity(quantity)} ${escapeHtml(item.unitMeasure || 'u')}</small>
        ${wholesaleDetail}
      </div>
      <div class="d-flex align-items-center gap-1">
        <button class="btn btn-sm btn-outline-secondary" type="button" onclick="updateQuantity(${productId}, ${quantity - 1})" aria-label="Restar">-</button>
        <span class="small fw-bold px-1">${formatQuantity(quantity)}</span>
        <button class="btn btn-sm btn-outline-secondary" type="button" onclick="updateQuantity(${productId}, ${quantity + 1})" ${quantity >= stock ? 'disabled' : ''} aria-label="Sumar">+</button>
      </div>
    </div>
  `;
    }).join('');
    container.innerHTML = html;
  } catch (error) {
    console.error('Excepcion en renderCartSidebar():', error);
    throw error;
  }
}

function openCartModal() {
  renderCartModal();
  syncPaymentInputsWithMethods(getCheckoutTotals().total, true);
  const modal = new bootstrap.Modal(document.getElementById('cartModal'));
  modal.show();
}

async function processCheckout() {
  if (checkoutInFlight) {
    return;
  }
  if (cart.length === 0) {
    showNotification('El carrito esta vacio', 'danger');
    return;
  }

  checkoutInFlight = true;
  if (checkoutProcessButton) {
    checkoutProcessButton.disabled = true;
  }

  if (!validateCheckoutClientRequirements()) {
    checkoutInFlight = false;
    if (checkoutProcessButton) {
      checkoutProcessButton.disabled = false;
    }
    return;
  }

  const selectedMethod = document.getElementById('checkout-payment-method')?.value || '';
  if (selectedMethod === 'Mercado Pago Point') {
    const secondaryMethod = document.getElementById('checkout-payment-method-2')?.value || '';
    if (secondaryMethod) {
      showNotification('Mercado Pago Point debe ser el único medio de pago de esta venta.', 'warning');
      checkoutInFlight = false;
      if (checkoutProcessButton) checkoutProcessButton.disabled = false;
      return;
    }
    if (mpPointDraftState.approved && mpPointDraftState.finalizeUrl && mpPointDraftState.paymentId) {
      await finalizeMercadoPagoPointSale();
      checkoutInFlight = false;
      return;
    }
    if (mpPointDraftState.paymentId || mpPointDraftState.uncertain) {
      await pollMercadoPagoPointStatus();
      checkoutInFlight = false;
      return;
    }
    const pointPricingUpdated = await refreshCartPricing({ quiet: false, force: true });
    if (!pointPricingUpdated && selectedPosClientIsWholesale()) {
      checkoutInFlight = false;
      if (checkoutProcessButton) {
        checkoutProcessButton.disabled = false;
        checkoutProcessButton.textContent = 'Procesar venta';
      }
      return;
    }
    await processMercadoPagoPointCheckout();
    checkoutInFlight = false;
    return;
  }

  if (selectedMethod === 'QR Mercado Pago') {
    if (mpQrDraftState.approved && mpQrDraftState.finalizeUrl && mpQrDraftState.paymentId) {
      await finalizeMercadoPagoQrSale();
      checkoutInFlight = false;
      return;
    }
    // An approved QR draft has a server-persisted price snapshot; finalize it
    // unchanged. For a new QR draft, refresh prices before asking MP to collect.
    const qrPricingUpdated = await refreshCartPricing({ quiet: false, force: true });
    if (!qrPricingUpdated && selectedPosClientIsWholesale()) {
      checkoutInFlight = false;
      if (checkoutProcessButton) {
        checkoutProcessButton.disabled = false;
        checkoutProcessButton.textContent = 'Procesar venta';
      }
      return;
    }
    await processMercadoPagoQrCheckout();
    checkoutInFlight = false;
    return;
  }

  // Revalidate normal checkout prices before payment amounts are submitted.
  const pricingUpdated = await refreshCartPricing({ quiet: false, force: true });
  if (!pricingUpdated && selectedPosClientIsWholesale()) {
    checkoutInFlight = false;
    if (checkoutProcessButton) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = 'Procesar venta';
    }
    return;
  }

  const csrf = getCsrfToken();
  const totals = getCheckoutTotals();
  const discount = getDiscountBreakdown(getCartSubtotal());
  const surcharge = getSurchargeBreakdown(getCartSubtotal() - discount.amount);
  const payload = {
    items: getCartForCheckout(),
    client_id: document.getElementById('checkout-client-select')?.value || '',
    metodo_pago: document.getElementById('checkout-payment-method')?.value || '',
    metodo_pago_2: document.getElementById('checkout-payment-method-2')?.value || '',
    monto_pago: document.getElementById('checkout-paid-amount')?.value || '',
    monto_pago_2: document.getElementById('checkout-paid-amount-2')?.value || '',
    descuento_general: discount.amount,
    recargo: surcharge.amount,
    tax_amount: totals.tax,
    discount_type: discount.mode === 'percent' ? 'percentage' : 'fixed',
    discount_value: discount.raw,
    discount_reason: document.getElementById('checkout-discount-reason')?.value || '',
    surcharge_type: surcharge.mode,
    surcharge_value: surcharge.raw,
    surcharge_reason: document.getElementById('checkout-surcharge-reason')?.value || '',
    line_discounts: window.__quoteLineDiscounts || {},
    document_type: document.getElementById('checkout-document-type')?.value || 'venta',
    note: document.getElementById('checkout-note')?.value || '',
    quote_id: quoteSnapshotMatchesCart() ? Number(quotePricingSnapshot.quoteId || 0) || '' : '',
    checkout_token: ensureCheckoutToken()
  };
  console.debug('[sales] checkout preparado; items:', Array.isArray(payload.items) ? payload.items.length : 0);

  try {
    const response = await fetch('/ventas/api/checkout', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf, 'X-Cart-Tenant': getCartTenantKey() },
      body: JSON.stringify(payload)
    });
    const data = await response.json();
    if (!response.ok) {
      console.error('[sales] error de backend al procesar venta:', { status: response.status, data });
      showNotification(data.error || 'No se pudo procesar la venta', 'danger');
      return;
    }
    console.info('[sales] venta procesada correctamente:', data);
    clearCart();
    window.location.href = data.redirect_url;
  } catch (error) {
    console.error('[sales] excepcion en processCheckout():', error);
    showNotification('No se pudo conectar con el servidor', 'danger');
  } finally {
    checkoutInFlight = false;
    if (checkoutProcessButton) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = 'Procesar venta';
    }
  }
}

function readMoneyInput(id) {
  return parseFloat(document.getElementById(id)?.value || 0) || 0;
}

function getCheckoutTotals() {
  const subtotal = getCartSubtotal();
  const discount = getDiscountBreakdown(subtotal).amount;
  const surcharge = getSurchargeBreakdown(subtotal - discount).amount;
  let tax = 0;
  let total = Math.max(subtotal - discount, 0) + surcharge;
  if (quoteSnapshotMatchesCart()) {
    tax = Math.max(Number(quotePricingSnapshot.tax || 0), 0);
    total = Math.max(Number(quotePricingSnapshot.total || 0), 0);
  }
  const paid = readMoneyInput('checkout-paid-amount') + readMoneyInput('checkout-paid-amount-2');
  return { subtotal, discount, surcharge, tax, total, paid, change: Math.max(paid - total, 0) };
}

function getSurchargeBreakdown(baseAmount) {
  const mode = document.getElementById('checkout-surcharge-mode')?.value || 'fixed';
  const raw = Math.max(readMoneyInput('checkout-surcharge'), 0);
  const amount = mode === 'percentage' ? baseAmount * (raw / 100) : raw;
  return { mode, raw, amount };
}

function getDiscountBreakdown(subtotal) {
  const mode = document.getElementById('checkout-discount-mode')?.value || 'amount';
  const raw = readMoneyInput('checkout-general-discount');
  if (mode === 'percent') {
    const percent = Math.min(Math.max(raw, 0), 100);
    const amount = subtotal * (percent / 100);
    return {
      mode,
      raw: percent,
      amount,
      label: `${percent.toFixed(2)}% (${formatPrice(amount)})`
    };
  }
  const amount = Math.max(raw, 0);
  return {
    mode,
    raw: amount,
    amount,
    label: formatPrice(amount)
  };
}

function requiresIdentifiedClient() {
  const documentType = document.getElementById('checkout-document-type')?.value || 'venta';
  return ['factura_a', 'factura_b', 'factura_c'].includes(documentType);
}

function validateCheckoutClientRequirements() {
  if (!requiresIdentifiedClient()) {
    return true;
  }
  const clientId = document.getElementById('checkout-client-select')?.value || '';
  if (clientId) {
    return true;
  }
  showNotification('Para este comprobante debés seleccionar un cliente (no Consumidor final).', 'warning');
  document.getElementById('checkout-client-select')?.focus();
  return false;
}

function renderQuoteChargeBreakdown() {
  const container = document.getElementById('quote-cart-charge-breakdown');
  if (!container) return;
  const charges = Array.isArray(quotePricingSnapshot?.charges) ? quotePricingSnapshot.charges : [];
  if (!quotePricingSnapshot || !charges.length) {
    container.classList.add('d-none');
    container.innerHTML = '';
    return;
  }
  const rows = charges
    .map((charge) => {
      const name = escapeHtml(String(charge?.name || 'Cargo'));
      const amount = Number(charge?.amount || 0);
      if (!Number.isFinite(amount) || amount <= 0) return '';
      const amountText = formatPrice(amount);
      return '<div class="d-flex justify-content-between gap-2"><span>' + name + '</span><strong>+' + amountText + '</strong></div>';
    })
    .filter(Boolean)
    .join('');
  if (!rows) {
    container.classList.add('d-none');
    container.innerHTML = '';
    return;
  }
  container.innerHTML = '<div class="small text-muted fw-semibold mb-1">Cargos del presupuesto</div>' + rows;
  container.classList.remove('d-none');
}


function selectedPosClientIsWholesale() {
  const select = document.getElementById('checkout-client-select');
  const option = select?.selectedOptions?.[0];
  return String(option?.dataset?.customerType || 'minorista').trim().toLowerCase() === 'mayorista';
}

function clearCartWholesaleMetadata(item) {
  item.priceSource = 'minorista';
  item.priceListName = '';
  item.priceListId = null;
  item.wholesaleDiscountPercent = null;
  item.wholesaleReferencePrice = null;
  item.wholesaleDiscountAmount = 0;
}

function restoreRetailCartPrices() {
  cart.forEach(item => {
    const retail = Number(item.retailPrice);
    if (Number.isFinite(retail) && retail >= 0) item.price = retail;
    clearCartWholesaleMetadata(item);
  });
  saveCart();
  renderCartModal();
}

/**
 * Ask the server's authoritative pricing resolver for current cart prices.
 * The browser displays these prices but never supplies them as authoritative
 * values when creating a sale.
 */
async function refreshCartPricing({ quiet = true, force = false } = {}) {
  if (!Array.isArray(cart) || !cart.length) {
    setCartWholesalePricingStatus('');
    return true;
  }
  if (quoteSnapshotMatchesCart()) return true;

  if (!navigator.onLine) {
    if (selectedPosClientIsWholesale()) {
      if (!quiet) showNotification('No se pueden verificar los precios mayoristas sin conexión. Conectate antes de cobrar.', 'warning');
      return false;
    }
    restoreRetailCartPrices();
    return true;
  }

  const requestId = ++cartPricingRequestId;
  cartPricingInFlight = true;
  try {
    const response = await fetch('/ventas/api/cart-pricing', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCsrfToken(),
        'X-Cart-Tenant': getCartTenantKey(),
      },
      body: JSON.stringify({
        client_id: document.getElementById('checkout-client-select')?.value || '',
        items: cart.map(item => ({
          productId: Number(item.productId),
          quantity: Number(item.quantity),
        })),
      }),
    });
    const data = await response.json();
    if (!response.ok || data?.success !== true) {
      throw new Error(data?.error || 'No se pudieron actualizar los precios del carrito.');
    }
    if (requestId !== cartPricingRequestId) return false;

    const lines = new Map((Array.isArray(data.lines) ? data.lines : []).map(line => [String(line.product_id), line]));
    const wholesalePricingIncomplete = String(data.customer_type || 'minorista').trim().toLowerCase() === 'mayorista'
      && [...lines.values()].some(line => String(line.price_source || 'minorista').trim().toLowerCase() !== 'mayorista');
    if (lines.size !== cart.length) {
      throw new Error('El servidor no devolvió el precio de todos los productos. Volvé a intentar.');
    }
    for (const item of cart) {
      const line = lines.get(String(item.productId));
      if (!line || Math.abs(Number(line.quantity) - Number(item.quantity)) > 0.0005) {
        throw new Error('El carrito cambió mientras se actualizaban los precios. Volvé a intentar.');
      }
    }

    cart.forEach(item => {
      const line = lines.get(String(item.productId));
      item.retailPrice = Number(line.retail_price);
      item.price = Number(line.unit_price);
      item.priceSource = String(line.price_source || 'minorista');
      item.priceListId = line.price_list_id || null;
      item.priceListName = String(line.price_list_name || '');
      item.wholesaleDiscountPercent = line.discount_percent == null ? null : Number(line.discount_percent);
      item.wholesaleReferencePrice = line.reference_price == null ? null : Number(line.reference_price);
      item.wholesaleDiscountAmount = Number(line.wholesale_discount_amount || 0);
    });
    cartPricingInFlight = false;
    saveCart();
    updateCartWholesalePricingStatus(data);
    renderCartModal();
    updateCheckoutTotals();
    if (wholesalePricingIncomplete) {
      if (!quiet) showNotification('No hay una tarifa mayorista vigente para uno o más productos. Se cobrará el precio unitario estándar (minorista).', 'warning');
      return true;
    }
    return true;
  } catch (error) {
    if (requestId !== cartPricingRequestId) return false;
    console.warn('[sales] No se pudo actualizar el precio del carrito:', error);
    if (selectedPosClientIsWholesale()) {
      if (!quiet) showNotification(error.message || 'No se pudieron verificar los precios mayoristas. No se puede cobrar con importes sin validar.', 'danger');
      return false;
    }
    restoreRetailCartPrices();
    if (!quiet) showNotification('No se pudieron verificar las tarifas del carrito. Se muestran precios minoristas; revisá la conexión antes de cobrar.', 'warning');
    // The sale endpoint recalculates server-side. For a normal retail cart the
    // pre-existing offline/fallback behavior is preserved after restoring bases.
    return !navigator.onLine;
  } finally {
    if (requestId === cartPricingRequestId) cartPricingInFlight = false;
  }
}

function setCartWholesalePricingStatus(message, variant = 'warning') {
  const status = document.getElementById('cart-wholesale-status');
  if (!status) return;
  if (!message) {
    status.textContent = '';
    status.className = 'd-none';
    return;
  }
  const safeVariant = ['warning', 'danger', 'info', 'success'].includes(variant) ? variant : 'warning';
  status.className = `alert alert-${safeVariant} py-2 px-3 small mt-2 mb-0`;
  status.textContent = message;
}

function updateCartWholesalePricingStatus(data) {
  const customerType = String(data?.customer_type || 'minorista').trim().toLowerCase();
  if (customerType !== 'mayorista') {
    setCartWholesalePricingStatus('');
    return;
  }

  if (!data?.price_list_id) {
    setCartWholesalePricingStatus(
      'Este cliente está marcado como mayorista, pero no tiene una lista de precios asignada. Se cobrará el precio unitario estándar (minorista). Podés continuar con la venta; asignale una lista mayorista activa cuando corresponda.'
    );
    return;
  }

  const fallbackLines = (Array.isArray(data.lines) ? data.lines : [])
    .filter(line => String(line?.price_source || 'minorista').trim().toLowerCase() !== 'mayorista');
  if (!fallbackLines.length) {
    setCartWholesalePricingStatus('');
    return;
  }

  const first = fallbackLines[0];
  const reasons = {
    plan_sin_mayoristas: 'El plan de la empresa no habilita precios mayoristas.',
    lista_no_vigente: 'La lista asignada está inactiva o fuera de su período de vigencia.',
    mayorista_sin_lista: 'El cliente no tiene una lista mayorista asignada.',
    producto_sin_tarifa_mayorista: 'No hay una tarifa por producto ni un descuento general que cubra esa cantidad.',
    regla_general_sin_precio_minorista: 'No se pudo calcular la regla de descuento sobre el precio minorista.'
  };
  const reason = reasons[String(first?.price_resolution_reason || '')]
    || 'El sistema no encontró una tarifa mayorista aplicable para todos los productos del carrito.';
  const products = fallbackLines.slice(0, 3).map(line => {
    const quantity = Number(line.quantity) || 0;
    return `${String(line.name || 'Producto')} (cantidad ${formatQuantity(quantity)})`;
  });
  const productSummary = products.join(', ') + (fallbackLines.length > 3 ? ', y otros productos' : '');
  const listName = String(data.client_price_list_name || 'lista asignada');
  setCartWholesalePricingStatus(
    `No se aplicó precio mayorista de "${listName}" a: ${productSummary}. ${reason} Se cobrará el precio unitario estándar (minorista) para esas líneas. Podés continuar con la venta; revisá la tarifa y el mínimo de cantidad.`
  );
}

function updateCheckoutTotals() {
  const wholesaleSavings = cart.reduce((sum, item) => sum + Math.max(Number(item.wholesaleDiscountAmount) || 0, 0), 0);
  const wholesaleSavingsRow = document.getElementById('cart-wholesale-savings-row');
  if (wholesaleSavingsRow) wholesaleSavingsRow.classList.toggle('d-none', wholesaleSavings <= 0);
  const wholesaleSavingsLabel = document.getElementById('cart-wholesale-savings');
  if (wholesaleSavingsLabel) wholesaleSavingsLabel.textContent = formatPrice(wholesaleSavings);
  const totals = getCheckoutTotals();
  const pairs = {
    'cart-subtotal': totals.subtotal,
    'cart-discount': totals.discount,
    'cart-surcharge': totals.surcharge,
    'cart-total': totals.total,
    'pos-subtotal': totals.subtotal,
    'pos-discount': totals.discount,
    'pos-surcharge': totals.surcharge,
    'pos-tax': totals.tax,
    'cart-tax': totals.tax,
    'pos-total': totals.total,
    'checkout-change': totals.change
  };
  Object.entries(pairs).forEach(([id, value]) => {
    const el = document.getElementById(id);
    if (el) el.textContent = formatPrice(value);
  });
  syncChargeButtons(totals.total);
  const paidInput = document.getElementById('checkout-paid-amount');
  if (paidInput && !paidInput.value && totals.total > 0) {
    paidInput.placeholder = totals.total.toFixed(2);
  }

  syncPaymentInputsWithMethods(totals.total);
}

function syncChargeButtons(total) {
  const totalText = `(${formatPrice(total)})`;
  document.querySelectorAll('[data-charge-button]').forEach(button => {
    const totalLabel = button.querySelector('.pos-charge-total');
    if (totalLabel) {
      totalLabel.textContent = totalText;
      return;
    }
    if (button.id === 'pos-charge-button') {
      button.innerHTML = `<i class="bi bi-credit-card me-1"></i><span class="pos-charge-label">Cobrar</span> <span class="pos-charge-total">${totalText}</span>`;
    }
  });
}

function syncPaymentInputsWithMethods(total, forcePrimarySync = false) {
  const method2 = document.getElementById('checkout-payment-method-2');
  const method1 = document.getElementById('checkout-payment-method');
  const paid1 = document.getElementById('checkout-paid-amount');
  const paid2 = document.getElementById('checkout-paid-amount-2');
  if (!method2 || !paid1 || !paid2) return;

  const showQr = (method1?.value === 'QR Mercado Pago') || (method2.value === 'QR Mercado Pago');
  const showPoint = method1?.value === 'Mercado Pago Point';
  if (mpQrPanel) {
    mpQrPanel.classList.toggle('d-none', !showQr);
  }
  if (mpPointPanel) {
    mpPointPanel.classList.toggle('d-none', !showPoint);
  }
  if (showQr) {
    loadMercadoPagoPosCatalog();
  }
  if (!showQr) {
    resetMpQrPanel('Elegí QR Mercado Pago y presioná Procesar venta para generar el cobro.', total);
  }
  if (showPoint) {
    updateMpPointPanel();
  }

  if (showPoint && method2.value) {
    method2.value = '';
  }
  const hasSecondary = Boolean((method2.value || '').trim()) && !showPoint;
  paid2.disabled = !hasSecondary;

  if (!hasSecondary) {
    paid2.value = '';
    if (forcePrimarySync || paid1.dataset.autoSynced === 'true' || !paid1.value) {
      paid1.value = total.toFixed(2);
      paid1.dataset.autoSynced = 'true';
    }
    return;
  }

  paid1.dataset.autoSynced = 'false';

  if (!paid1.value && !paid2.value && total > 0) {
    const half = total / 2;
    paid1.value = half.toFixed(2);
    paid2.value = (total - half).toFixed(2);
  }
}

function setupCheckoutPaymentBehavior() {
  const method1 = document.getElementById('checkout-payment-method');
  const method2 = document.getElementById('checkout-payment-method-2');
  const paid1 = document.getElementById('checkout-paid-amount');
  const paid2 = document.getElementById('checkout-paid-amount-2');
  if (!method1 || !method2 || !paid1 || !paid2) return;

  const refresh = () => updateCheckoutTotals();
  method1.addEventListener('change', refresh);
  method2.addEventListener('change', () => {
    syncPaymentInputsWithMethods(getCheckoutTotals().total, !(method2.value || '').trim());
    updateCheckoutTotals();
  });
  paid1.addEventListener('input', () => {
    paid1.dataset.autoSynced = 'false';
    refresh();
  });
  paid2.addEventListener('input', refresh);
  document.getElementById('checkout-client-select')?.addEventListener('change', () => {
    refresh();
    void refreshCartPricing({ quiet: true });
  });
  const quickClientType = document.getElementById('quick-client-type');
  const quickClientListWrap = document.getElementById('quick-client-price-list-wrap');
  const quickClientList = document.getElementById('quick-client-price-list');
  const syncQuickClientType = () => {
    const isWholesale = quickClientType?.value === 'mayorista';
    quickClientListWrap?.classList.toggle('d-none', !isWholesale);
    if (quickClientList) {
      quickClientList.required = Boolean(isWholesale);
      if (!isWholesale) quickClientList.value = '';
    }
  };
  quickClientType?.addEventListener('change', syncQuickClientType);
  syncQuickClientType();
  document.getElementById('checkout-document-type')?.addEventListener('change', refresh);
  document.getElementById('checkout-discount-mode')?.addEventListener('change', () => {
    const mode = document.getElementById('checkout-discount-mode')?.value || 'amount';
    const label = document.getElementById('checkout-discount-value-label');
    if (label) {
      label.textContent = mode === 'percent' ? 'Valor (%)' : 'Valor descuento';
    }
    updateCheckoutTotals();
  });
  document.getElementById('checkout-surcharge-mode')?.addEventListener('change', () => {
    const mode = document.getElementById('checkout-surcharge-mode')?.value || 'fixed';
    const label = document.getElementById('checkout-surcharge-value-label');
    if (label) label.textContent = mode === 'percentage' ? 'Porcentaje recargo' : 'Valor recargo';
    updateCheckoutTotals();
  });
  refresh();
}

function resetMpQrPanel(message, totalOverride) {
  if (mpQrDraftState.pollTimer) {
    clearInterval(mpQrDraftState.pollTimer);
  }
  mpQrDraftState = {
    paymentId: null,
    statusUrl: null,
    finalizeUrl: null,
    checkoutUrl: null,
    qrDataUri: null,
    pollTimer: null,
    approved: false,
  };
  if (mpQrPanelTitle) mpQrPanelTitle.textContent = 'Esperando generación del QR';
  if (mpQrPanelBadge) {
    mpQrPanelBadge.textContent = 'Pendiente';
    mpQrPanelBadge.className = 'badge text-bg-warning';
  }
  if (mpQrPanelAmount) mpQrPanelAmount.textContent = `Total a cobrar: ${formatPrice(totalOverride ?? getCheckoutTotals().total)}`;
  if (mpQrPanelStatus) mpQrPanelStatus.textContent = message || 'Elegí QR Mercado Pago y presioná Procesar venta para generar el cobro.';
  if (mpQrPanelImage) {
    mpQrPanelImage.src = '';
    mpQrPanelImage.classList.add('d-none');
  }
  if (mpQrModalImage) {
    mpQrModalImage.src = '';
    mpQrModalImage.classList.add('d-none');
  }
  if (mpQrModalStatus) mpQrModalStatus.textContent = message || 'Generá primero el cobro QR desde el carrito.';
  if (mpQrPanelOpen) {
    mpQrPanelOpen.classList.add('d-none');
    mpQrPanelOpen.href = '#';
  }
  if (mpQrPanelOperation) mpQrPanelOperation.textContent = '';
  if (mpQrPanelDateTime) mpQrPanelDateTime.textContent = '';
  if (checkoutProcessButton) {
    checkoutProcessButton.disabled = false;
    checkoutProcessButton.textContent = 'Procesar venta';
  }
}

function cancelMercadoPagoQrCheckout() {
  const total = getCheckoutTotals();
  resetMpQrPanel('Cobro QR cancelado. Podés generar uno nuevo cuando quieras.', total.total);
  showNotification('Cobro QR cancelado.', 'info');
}

function renderMercadoPagoPosOptions(points) {
  if (!mpQrPosSelect) return;
  const currentValue = mpQrPosSelect.value || '';
  mpQrPosSelect.innerHTML = '';

  const defaultOption = document.createElement('option');
  defaultOption.value = '';
  defaultOption.textContent = points.length ? 'Seleccioná un QR/POS...' : 'No hay QR/POS disponibles';
  mpQrPosSelect.appendChild(defaultOption);

  points.forEach((point) => {
    const option = document.createElement('option');
    option.value = String(point.id || '').trim();
    option.dataset.name = String(point.name || point.id || '').trim();
    option.dataset.status = normalizePosStatus(point.status);
    option.dataset.storeName = String(point.store_name || '').trim();
    const storeName = String(point.store_name || '').trim();
    option.textContent = storeName
      ? `${point.name || point.id} (${storeName})`
      : `${point.name || point.id}`;
    mpQrPosSelect.appendChild(option);
  });

  if (currentValue && points.some((point) => String(point.id || '').trim() === currentValue)) {
    mpQrPosSelect.value = currentValue;
  }
  updateSelectedPosBadge();
}

async function loadMercadoPagoPosCatalog(force = false) {
  if (!mpQrPosSelect) {
    console.warn('MP POS catalog load skipped: selector checkout-mp-pos-id no existe en el DOM.');
    return;
  }
  if (!navigator.onLine) {
    renderMercadoPagoPosOptions([]);
    mpPosCatalogLoaded = false;
    if (mpQrPosHelp) {
      mpQrPosHelp.textContent = 'Mercado Pago requiere conexión. Seleccioná otro medio de cobro mientras estás offline.';
    }
    return;
  }
  if (!force && (mpPosCatalogLoaded || mpPosCatalogLoading)) return;

  mpPosCatalogLoading = true;
  mpQrPosSelect.disabled = true;
  mpQrPosSelect.innerHTML = '<option value="">Cargando QR/POS disponibles...</option>';
  if (mpQrPosHelp) {
    mpQrPosHelp.textContent = 'Consultando tu catálogo de QR/POS en Mercado Pago...';
  }

  try {
    const pointsEndpoint = '/ventas/api/mp-qr/points';
    const pointsMethod = 'GET';
    const pointsCsrf = getCsrfToken();
    logFetchAudit('mp-qr-points', pointsEndpoint, pointsMethod, pointsCsrf);
    const response = await fetch(pointsEndpoint, {
      headers: {
        'Accept': 'application/json',
        'X-CSRFToken': pointsCsrf,
      },
    });
    logFetchResponseAudit('mp-qr-points', pointsEndpoint, pointsMethod, pointsCsrf, response);
    const parsed = await parseApiResponse(response);
    if (!parsed.isJson) {
      throw new Error(parsed.text || `Respuesta no JSON (${response.status}) al consultar POS.`);
    }
    const result = parsed.data || {};
    console.info('MP POS catalog response', {
      url: pointsEndpoint,
      httpStatus: response.status,
      json: result,
      count: Number(result.count || 0),
      collector_id: result?.audit?.collector_id || null,
      user_id: result?.audit?.user_id || null,
      company_id: result?.audit?.company_id || null,
      access_token: result?.audit?.access_token || null,
    });
    if (!response.ok) {
      throw new Error(result.error || 'No se pudo consultar los QR/POS de Mercado Pago.');
    }

    const points = Array.isArray(result.points) ? result.points.filter((row) => row && row.id) : [];
    renderMercadoPagoPosOptions(points);
    mpPosCatalogLoaded = true;
    if (mpQrPosHelp) {
      mpQrPosHelp.textContent = points.length
        ? `Se encontraron ${points.length} QR/POS en tu cuenta conectada.`
        : (result.zero_reason || 'No hay QR/POS disponibles en esta cuenta. Verificá la configuración en Mercado Pago.');
    }
    if (!points.length) {
      console.warn('MP POS catalog vacío', {
        zero_reason: result.zero_reason || null,
        mp_http_status: result?.audit?.mp_http_status || null,
        mp_json: result?.audit?.mp_json || null,
      });
    }
  } catch (error) {
    renderMercadoPagoPosOptions([]);
    if (mpQrPosHelp) {
      mpQrPosHelp.textContent = error.message || 'No se pudo consultar los QR/POS de Mercado Pago.';
    }
    console.error('Error cargando catálogo MP POS:', error);
  } finally {
    mpPosCatalogLoading = false;
    mpQrPosSelect.disabled = false;
    updateSelectedPosBadge();
  }
}

function updateMpQrPanel(payload) {
  mpQrDraftState.paymentId = payload.payment_id || mpQrDraftState.paymentId;
  mpQrDraftState.statusUrl = payload.status_url || mpQrDraftState.statusUrl;
  mpQrDraftState.finalizeUrl = payload.finalize_url || mpQrDraftState.finalizeUrl;
  mpQrDraftState.checkoutUrl = payload.checkout_url || mpQrDraftState.checkoutUrl;
  mpQrDraftState.qrDataUri = payload.qr_data_uri || mpQrDraftState.qrDataUri;
  mpQrDraftState.approved = payload.can_process_sale === true || payload.status === 'approved';

  if (mpQrPanelTitle) mpQrPanelTitle.textContent = 'Cobro generado con Mercado Pago';
  if (mpQrPanelBadge) {
    mpQrPanelBadge.textContent = payload.status_label || 'Pendiente';
    mpQrPanelBadge.className = mpQrDraftState.approved ? 'badge text-bg-success' : 'badge text-bg-warning';
  }
  if (mpQrPanelAmount) mpQrPanelAmount.textContent = `Total a cobrar: ${formatPrice(Number(payload.total || getCheckoutTotals().total))}`;
  if (mpQrPanelStatus) mpQrPanelStatus.textContent = payload.status_label || 'Pago pendiente de aprobación.';
  if (mpQrPanelImage && mpQrDraftState.qrDataUri) {
    mpQrPanelImage.src = mpQrDraftState.qrDataUri;
    mpQrPanelImage.classList.remove('d-none');
  }
  if (mpQrModalImage && mpQrDraftState.qrDataUri) {
    mpQrModalImage.src = mpQrDraftState.qrDataUri;
    mpQrModalImage.classList.remove('d-none');
  }
  if (mpQrModalStatus) {
    mpQrModalStatus.textContent = mpQrDraftState.approved ? 'Pago aprobado. Podés finalizar la venta.' : 'Escaneá el QR o abrí Mercado Pago para pagar.';
  }
  if (mpQrPanelOpen && mpQrDraftState.checkoutUrl) {
    mpQrPanelOpen.href = mpQrDraftState.checkoutUrl;
    mpQrPanelOpen.classList.remove('d-none');
  }
  if (mpQrPanelOperation) mpQrPanelOperation.textContent = payload.operation_number ? `Operación: ${payload.operation_number}` : '';
  if (mpQrPanelDateTime) mpQrPanelDateTime.textContent = payload.approved_at ? `Aprobado: ${payload.approved_at}` : '';
  if (checkoutProcessButton) {
    checkoutProcessButton.disabled = !mpQrDraftState.approved;
    checkoutProcessButton.textContent = mpQrDraftState.approved ? 'Finalizar venta' : 'Esperando pago';
  }
}

async function pollMpQrStatus() {
  if (!mpQrDraftState.statusUrl) return;
  try {
    const statusUrl = mpQrDraftState.statusUrl;
    const statusMethod = 'GET';
    const statusCsrf = getCsrfToken();
    logFetchAudit('mp-qr-status', statusUrl, statusMethod, statusCsrf);
    const response = await fetch(statusUrl, { headers: { 'Accept': 'application/json', 'X-CSRFToken': statusCsrf } });
    logFetchResponseAudit('mp-qr-status', statusUrl, statusMethod, statusCsrf, response);
    if (!response.ok) return;
    const payload = await response.json();
    updateMpQrPanel(payload);
    if (payload.can_process_sale && mpQrDraftState.pollTimer) {
      clearInterval(mpQrDraftState.pollTimer);
      mpQrDraftState.pollTimer = null;
    }
  } catch (error) {
    console.error('Error consultando estado de QR MP:', error);
  }
}

async function processMercadoPagoQrCheckout() {
  const total = getCheckoutTotals();
  if (!validateCheckoutClientRequirements()) {
    return;
  }
  if (!navigator.onLine) {
    resetMpQrPanel('Mercado Pago no está disponible sin conexión. Usá efectivo, transferencia u otro medio manual.', total.total);
    showNotification('Mercado Pago no está disponible sin conexión. Usá un cobro manual.', 'warning');
    if (checkoutProcessButton) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = 'Procesar venta';
    }
    return;
  }
  const csrf = getCsrfToken();
  const discount = getDiscountBreakdown(getCartSubtotal());
  const surcharge = getSurchargeBreakdown(getCartSubtotal() - discount.amount);
  const payload = {
    items: getCartForCheckout(),
    general_discount: discount.amount,
    surcharge: surcharge.amount,
    discount_type: discount.mode === 'percent' ? 'percentage' : 'fixed',
    discount_value: discount.raw,
    discount_reason: document.getElementById('checkout-discount-reason')?.value || '',
    surcharge_type: surcharge.mode,
    surcharge_value: surcharge.raw,
    surcharge_reason: document.getElementById('checkout-surcharge-reason')?.value || '',
    client_id: document.getElementById('checkout-client-select')?.value || '',
    mp_pos_id: mpQrPosSelect?.value || '',
    note: document.getElementById('checkout-note')?.value || '',
    document_type: document.getElementById('checkout-document-type')?.value || '',
    checkout_token: ensureCheckoutToken(),
  };

  if (mpQrPosSelect && mpQrPosSelect.options.length > 1 && !payload.mp_pos_id) {
    showNotification('Seleccioná un QR/POS de Mercado Pago antes de generar el cobro.', 'warning');
    mpQrPosSelect.focus();
    if (checkoutProcessButton && !mpQrDraftState.approved) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = 'Procesar venta';
    }
    return;
  }

  const selectedPosMeta = getSelectedPosMeta();
  if (selectedPosMeta && selectedPosMeta.status && selectedPosMeta.status !== 'active') {
    showNotification('El QR/POS seleccionado no está activo en Mercado Pago. Elegí uno activo.', 'warning');
    if (checkoutProcessButton && !mpQrDraftState.approved) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = 'Procesar venta';
    }
    return;
  }
  if (checkoutProcessButton) {
    checkoutProcessButton.disabled = true;
    checkoutProcessButton.textContent = 'Generando QR...';
  }

  try {
    const createUrl = '/ventas/api/mp-qr/create';
    const createMethod = 'POST';
    const createCsrf = csrf;
    logFetchAudit('mp-qr-create', createUrl, createMethod, createCsrf);
    const response = await fetch('/ventas/api/mp-qr/create', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': createCsrf,
        'X-Cart-Tenant': getCartTenantKey(),
      },
      body: JSON.stringify(payload),
    });
    logFetchResponseAudit('mp-qr-create', createUrl, createMethod, createCsrf, response);
    const parsed = await parseApiResponse(response);
    if (!parsed.isJson) {
      const fallbackText = parsed.text || `Error HTTP ${response.status} al generar el cobro.`;
      throw new Error(fallbackText);
    }
    const result = parsed.data || {};
    if (result && result.mp_pos_audit) {
      console.info('MP POS audit', result.mp_pos_audit);
    }
    if (!response.ok) {
      throw new Error(result.error || `Error HTTP ${response.status} al generar el cobro.`);
    }
    updateMpQrPanel(result);
    if (mpQrDraftState.pollTimer) clearInterval(mpQrDraftState.pollTimer);
    mpQrDraftState.pollTimer = window.setInterval(pollMpQrStatus, 3000);
    await pollMpQrStatus();
    showNotification('QR generado. Esperando aprobación del pago.', 'info');
  } catch (error) {
    resetMpQrPanel(error.message || 'No se pudo generar el cobro.', total.total);
    showNotification(error.message || 'No se pudo generar el cobro.', 'danger');
  } finally {
    if (checkoutProcessButton && !mpQrDraftState.approved) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = 'Procesar venta';
    }
  }
}

function resetMpPointPanel(message, totalOverride, options = {}) {
  if (mpPointDraftState.pollTimer) clearInterval(mpPointDraftState.pollTimer);
  mpPointDraftState = {
    paymentId: null,
    statusUrl: null,
    finalizeUrl: null,
    orderId: null,
    pollTimer: null,
    approved: false,
    idempotencyKey: options.keepKey ? mpPointDraftState.idempotencyKey : null,
    uncertain: false,
  };
  updateMpPointPanel(message, totalOverride);
}

function updateMpPointPanel(message, totalOverride) {
  const status = String(mpPointDraftState.status || (mpPointDraftState.approved ? 'approved' : 'idle')).toLowerCase();
  const labels = {
    idle: ['Sin iniciar', 'secondary', 'La terminal asignada a la sucursal y caja activa recibirá el importe automáticamente.'],
    approved: ['Pago aprobado', 'success', 'Pago confirmado por Mercado Pago. Podés finalizar la venta.'],
    pending: ['Esperando pago', 'warning', 'La terminal recibió el cobro. Esperando que el cliente pague.'],
    processing: ['Enviando a terminal', 'info', 'Mercado Pago está procesando la orden.'],
    action_required: ['Requiere confirmación', 'warning', 'Revisá la terminal Point y completá la acción solicitada.'],
    rejected: ['Pago rechazado', 'danger', 'El pago fue rechazado. Podés iniciar un nuevo intento.'],
    cancelled: ['Cobro cancelado', 'secondary', 'El cobro fue cancelado.'],
    expired: ['Cobro vencido', 'secondary', 'La orden venció. Podés iniciar un nuevo cobro.'],
    uncertain: ['Conciliación requerida', 'warning', 'No se pudo confirmar la respuesta de Mercado Pago. No vuelvas a enviar el cobro.'],
    refunded: ['Reembolsado', 'secondary', 'El cobro fue reembolsado.'],
  };
  const entry = labels[status] || [status, 'secondary', 'Estado del cobro Point.'];
  if (mpPointPanelTitle) mpPointPanelTitle.textContent = entry[0];
  if (mpPointPanelBadge) {
    mpPointPanelBadge.textContent = entry[0];
    mpPointPanelBadge.className = `badge text-bg-${entry[1]}`;
  }
  if (mpPointPanelAmount) mpPointPanelAmount.textContent = `Total a cobrar: ${formatPrice(totalOverride ?? getCheckoutTotals().total)}`;
  if (mpPointPanelStatus) mpPointPanelStatus.textContent = message || entry[2];
  if (mpPointPanelOperation) mpPointPanelOperation.textContent = mpPointDraftState.orderId ? `Orden: ${mpPointDraftState.orderId}` : '';
  if (mpPointCancelButton) {
    mpPointCancelButton.classList.toggle('d-none', !mpPointDraftState.paymentId || !['pending', 'action_required'].includes(status));
  }
  if (checkoutProcessButton) {
    checkoutProcessButton.disabled = status === 'uncertain' || status === 'pending' || status === 'processing' || status === 'action_required';
    checkoutProcessButton.textContent = mpPointDraftState.approved ? 'Finalizar venta' : 'Procesar venta';
    if (['rejected', 'cancelled', 'expired', 'refunded'].includes(status)) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = 'Nuevo cobro Point';
    }
  }
}

async function recoverMercadoPagoPointOrder(idempotencyKey) {
  const url = `/ventas/api/mp-point/recover?idempotency_key=${encodeURIComponent(idempotencyKey)}`;
  const response = await fetch(url, { headers: { 'Accept': 'application/json', 'X-CSRFToken': getCsrfToken() } });
  const parsed = await parseApiResponse(response);
  if (!response.ok || !parsed.isJson) throw new Error(parsed.data?.error || 'No se pudo recuperar el intento Point.');
  if (!parsed.data?.found) return false;
  mpPointDraftState.paymentId = parsed.data.payment_id;
  mpPointDraftState.statusUrl = parsed.data.status_url;
  mpPointDraftState.finalizeUrl = parsed.data.finalize_url;
  mpPointDraftState.orderId = parsed.data.order_id || null;
  mpPointDraftState.status = parsed.data.status || 'uncertain';
  mpPointDraftState.approved = mpPointDraftState.status === 'approved';
  mpPointDraftState.uncertain = mpPointDraftState.status === 'uncertain'
    || (!mpPointDraftState.orderId && !['rejected', 'cancelled', 'expired', 'refunded'].includes(mpPointDraftState.status));
  updateMpPointPanel(mpPointDraftState.uncertain ? 'Hay un intento previo que debe conciliarse. No se enviará otra orden.' : null, parsed.data.amount);
  if (!mpPointDraftState.uncertain && !mpPointDraftState.approved) {
    if (mpPointDraftState.pollTimer) clearInterval(mpPointDraftState.pollTimer);
    mpPointDraftState.pollTimer = window.setInterval(pollMercadoPagoPointStatus, 3000);
    await pollMercadoPagoPointStatus();
  }
  return true;
}

async function processMercadoPagoPointCheckout() {
  const total = getCheckoutTotals();
  if (!validateCheckoutClientRequirements()) return;
  if (!navigator.onLine) {
    updateMpPointPanel('Mercado Pago Point requiere conexión. No se puede enviar un cobro sin conexión.', total.total);
    showNotification('Mercado Pago Point no está disponible sin conexión.', 'warning');
    return;
  }
  const idempotencyKey = mpPointDraftState.idempotencyKey || `point-${ensureCheckoutToken()}`;
  mpPointDraftState.idempotencyKey = idempotencyKey;
  if (checkoutProcessButton) {
    checkoutProcessButton.disabled = true;
    checkoutProcessButton.textContent = 'Enviando al Point...';
  }
  try {
    const recovered = await recoverMercadoPagoPointOrder(idempotencyKey);
    if (recovered) {
      showNotification('Se recuperó el intento Point anterior. No se creó otro cobro.', 'info');
      return;
    }
    const discount = getDiscountBreakdown(getCartSubtotal());
    const surcharge = getSurchargeBreakdown(getCartSubtotal() - discount.amount);
    const payload = {
      items: getCartForCheckout(),
      general_discount: discount.amount,
      surcharge: surcharge.amount,
      discount_type: discount.mode === 'percent' ? 'percentage' : 'fixed',
      discount_value: discount.raw,
      discount_reason: document.getElementById('checkout-discount-reason')?.value || '',
      surcharge_type: surcharge.mode,
      surcharge_value: surcharge.raw,
      surcharge_reason: document.getElementById('checkout-surcharge-reason')?.value || '',
      client_id: document.getElementById('checkout-client-select')?.value || '',
      note: document.getElementById('checkout-note')?.value || '',
      document_type: document.getElementById('checkout-document-type')?.value || '',
      checkout_token: ensureCheckoutToken(),
      idempotency_key: idempotencyKey,
    };
    const endpoint = '/ventas/api/mp-point/create';
    const csrf = getCsrfToken();
    logFetchAudit('mp-point-create', endpoint, 'POST', csrf);
    const response = await fetch(endpoint, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': csrf,
        'X-Cart-Tenant': getCartTenantKey(),
      },
      body: JSON.stringify(payload),
    });
    logFetchResponseAudit('mp-point-create', endpoint, 'POST', csrf, response);
    const parsed = await parseApiResponse(response);
    if (!parsed.isJson) throw new Error(parsed.text || `Error HTTP ${response.status} al enviar el cobro Point.`);
    const result = parsed.data || {};
    if (!response.ok) {
      if (result.status === 'rejected') {
        mpPointDraftState.paymentId = null;
        mpPointDraftState.statusUrl = null;
        mpPointDraftState.finalizeUrl = null;
        mpPointDraftState.orderId = null;
        mpPointDraftState.uncertain = false;
        mpPointDraftState.status = 'rejected';
        mpPointDraftState.idempotencyKey = null;
        resetCheckoutToken();
        updateMpPointPanel(result.message || 'Mercado Pago rechazó la orden.', total.total);
      } else if (result.payment_id) {
        mpPointDraftState.paymentId = result.payment_id;
        mpPointDraftState.statusUrl = result.status_url || null;
        mpPointDraftState.finalizeUrl = result.finalize_url || null;
        mpPointDraftState.uncertain = true;
        mpPointDraftState.status = 'uncertain';
      }
      throw new Error(result.message || result.error || `Error HTTP ${response.status} al enviar el cobro Point.`);
    }
    mpPointDraftState.paymentId = result.payment_id;
    mpPointDraftState.statusUrl = result.status_url;
    mpPointDraftState.finalizeUrl = result.finalize_url;
    mpPointDraftState.orderId = result.order_id || null;
    mpPointDraftState.status = result.status || 'pending';
    mpPointDraftState.approved = result.status === 'approved';
    updateMpPointPanel(null, result.amount);
    if (mpPointDraftState.pollTimer) clearInterval(mpPointDraftState.pollTimer);
    mpPointDraftState.pollTimer = window.setInterval(pollMercadoPagoPointStatus, 3000);
    await pollMercadoPagoPointStatus();
    showNotification('Cobro enviado al Point. Esperando confirmación.', 'info');
  } catch (error) {
    updateMpPointPanel(error.message || 'No se pudo iniciar el cobro Point.', total.total);
    showNotification(error.message || 'No se pudo iniciar el cobro Point.', 'danger');
  } finally {
    if (
      checkoutProcessButton
      && !mpPointDraftState.approved
      && !mpPointDraftState.uncertain
      && !['pending', 'processing', 'action_required'].includes(String(mpPointDraftState.status || '').toLowerCase())
    ) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = mpPointDraftState.status === 'rejected' ? 'Nuevo cobro Point' : 'Procesar venta';
    }
  }
}

async function pollMercadoPagoPointStatus() {
  if (!mpPointDraftState.statusUrl) return;
  try {
    const response = await fetch(mpPointDraftState.statusUrl, {
      headers: { 'Accept': 'application/json', 'X-CSRFToken': getCsrfToken() },
    });
    if (!response.ok) return;
    const payload = await response.json();
    mpPointDraftState.status = String(payload.status || 'pending').toLowerCase();
    mpPointDraftState.orderId = payload.order_id || mpPointDraftState.orderId;
    mpPointDraftState.approved = payload.can_process_sale === true || mpPointDraftState.status === 'approved';
    updateMpPointPanel(null, payload.amount);
    if (mpPointDraftState.approved || ['rejected', 'cancelled', 'expired', 'refunded'].includes(mpPointDraftState.status)) {
      if (mpPointDraftState.pollTimer) clearInterval(mpPointDraftState.pollTimer);
      mpPointDraftState.pollTimer = null;
      if (!mpPointDraftState.approved) {
        mpPointDraftState.idempotencyKey = null;
        resetCheckoutToken();
        mpPointDraftState.paymentId = null;
        mpPointDraftState.statusUrl = null;
        mpPointDraftState.finalizeUrl = null;
        mpPointDraftState.orderId = null;
        mpPointDraftState.uncertain = false;
      }
    }
  } catch (error) {
    console.warn('No se pudo consultar el estado Point:', error);
  }
}

async function finalizeMercadoPagoPointSale() {
  if (!mpPointDraftState.finalizeUrl || !mpPointDraftState.paymentId || !mpPointDraftState.approved) return;
  if (!navigator.onLine) {
    showNotification('No se puede finalizar una venta Point sin conexión.', 'warning');
    return;
  }
  if (checkoutProcessButton) {
    checkoutProcessButton.disabled = true;
    checkoutProcessButton.textContent = 'Finalizando venta...';
  }
  try {
    const response = await fetch(mpPointDraftState.finalizeUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCsrfToken(),
        'X-Cart-Tenant': getCartTenantKey(),
      },
      body: JSON.stringify({ draft_id: mpPointDraftState.paymentId }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'No se pudo finalizar la venta Point.');
    if (mpPointDraftState.pollTimer) clearInterval(mpPointDraftState.pollTimer);
    clearCart();
    resetCheckoutToken();
    resetMpPointPanel('Venta Point finalizada correctamente.');
    if (result.redirect_url) window.location.href = result.redirect_url;
  } catch (error) {
    showNotification(error.message || 'No se pudo finalizar la venta Point.', 'danger');
    if (checkoutProcessButton) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = 'Finalizar venta';
    }
  }
}

async function cancelMercadoPagoPointCheckout() {
  if (!mpPointDraftState.paymentId || !navigator.onLine) return;
  try {
    const response = await fetch('/ventas/api/mp-point/cancel', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCsrfToken(),
        'X-Cart-Tenant': getCartTenantKey(),
      },
      body: JSON.stringify({ payment_id: mpPointDraftState.paymentId }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'No se pudo cancelar el cobro Point.');
    resetMpPointPanel('Cobro Point cancelado. Podés volver a intentarlo.');
    resetCheckoutToken();
    showNotification('Cobro Point cancelado.', 'info');
  } catch (error) {
    showNotification(error.message || 'No se pudo cancelar el cobro Point.', 'danger');
  }
}

async function finalizeMercadoPagoQrSale() {
  if (!mpQrDraftState.finalizeUrl || !mpQrDraftState.paymentId) return;
  if (!navigator.onLine) {
    showNotification('No se puede finalizar una venta de Mercado Pago sin conexión.', 'warning');
    return;
  }
  const csrf = getCsrfToken();
  if (checkoutProcessButton) {
    checkoutProcessButton.disabled = true;
    checkoutProcessButton.textContent = 'Finalizando venta...';
  }
  try {
    const finalizeUrl = mpQrDraftState.finalizeUrl;
    const finalizeMethod = 'POST';
    const finalizeCsrf = csrf;
    logFetchAudit('mp-qr-finalize', finalizeUrl, finalizeMethod, finalizeCsrf);
    const response = await fetch(mpQrDraftState.finalizeUrl, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': csrf,
        'X-Cart-Tenant': getCartTenantKey(),
      },
      body: JSON.stringify({ draft_id: mpQrDraftState.paymentId }),
    });
    logFetchResponseAudit('mp-qr-finalize', finalizeUrl, finalizeMethod, finalizeCsrf, response);
    const result = await response.json();
    if (!response.ok) {
      throw new Error(result.error || 'No se pudo finalizar la venta.');
    }
    clearCart();
    resetCheckoutToken();
    resetMpQrPanel('Venta finalizada correctamente.');
    if (result.redirect_url) {
      window.location.href = result.redirect_url;
    }
  } catch (error) {
    showNotification(error.message || 'No se pudo finalizar la venta.', 'danger');
    if (checkoutProcessButton) {
      checkoutProcessButton.disabled = false;
      checkoutProcessButton.textContent = 'Finalizar venta';
    }
  }
}

/**
 * Obtener cantidad total de items en el carrito
 */
function getCartItemCount() {
  return formatQuantity(cart.reduce((sum, item) => sum + (parseFloat(item.quantity) || 0), 0));
}

/**
 * Preparar datos del carrito para el checkout
 * @returns {Array} Array de objetos con productId, name, price, quantity, barcode
 */
function getCartForCheckout() {
  return cart.map(item => ({
    productId: item.productId,
    name: item.name,
    price: item.price,
    quantity: item.quantity,
    barcode: item.barcode || ''
  }));
}

/**
 * Obtener subtotal del carrito
 */
function getCartSubtotal() {
  return cart.reduce((sum, item) => sum + ((parseFloat(item.price) || 0) * (parseFloat(item.quantity) || 0)), 0);
}

/**
 * Formatear precio a formato moneda
 * @param {number} amount - Monto a formatear
 */
function formatPrice(amount) {
  return '$' + (parseFloat(amount) || 0).toFixed(2);
}

function formatQuantity(quantity) {
  const value = parseFloat(quantity) || 0;
  return Number.isInteger(value) ? String(value) : value.toFixed(3).replace(/0+$/, '').replace(/\.$/, '');
}

function escapeHtml(value) {
  const div = document.createElement('div');
  div.textContent = value ?? '';
  return div.innerHTML;
}

/**
 * Mostrar notificación toast
 * @param {string} message - Mensaje a mostrar
 * @param {string} type - 'success', 'error', o 'info'
 */
function showNotification(message, type = 'success') {
  // Crear contenedor del toast si no existe
  let toastContainer = document.querySelector('.toast-container');
  if (!toastContainer) {
    toastContainer = document.createElement('div');
    toastContainer.className = 'toast-container position-fixed top-0 end-0 p-3';
    document.body.appendChild(toastContainer);
  }
  
  // Crear el toast
  const toastId = 'notification-' + Date.now();
  const toastEl = document.createElement('div');
  toastEl.id = toastId;
  const bootstrapType = type === 'error' ? 'danger' : type;
  const safeType = ['success', 'danger', 'warning', 'info', 'primary', 'secondary'].includes(bootstrapType) ? bootstrapType : 'info';
  toastEl.className = `toast align-items-center text-bg-${safeType} border-0`;
  toastEl.setAttribute('role', 'alert');
  
  toastEl.innerHTML = `
    <div class="d-flex">
      <div class="toast-body">
        ${escapeHtml(message)}
      </div>
      <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button>
    </div>
  `;
  
  toastContainer.appendChild(toastEl);
  const toast = new bootstrap.Toast(toastEl, { delay: 3000 });
  toast.show();
}

/**
 * Inicializar cart-manager cuando la página carga
 */
document.addEventListener('DOMContentLoaded', () => {
  loadCart();
  applyQuoteCartPrefillFromServer();
  setupFastScanner();
  setupCheckoutPaymentBehavior();
  ['checkout-general-discount', 'checkout-surcharge', 'checkout-paid-amount', 'checkout-paid-amount-2'].forEach(id => {
    document.getElementById(id)?.addEventListener('input', updateCheckoutTotals);
  });
  window.addEventListener('beforeunload', () => {
    if (mpQrDraftState.pollTimer) {
      clearInterval(mpQrDraftState.pollTimer);
    }
  });
  mpQrPosSelect?.addEventListener('change', updateSelectedPosBadge);
  updateSelectedPosBadge();
});

async function createQuickClient() {
  const nameInput = document.getElementById('quick-client-name');
  const emailInput = document.getElementById('quick-client-email');
  const whatsappInput = document.getElementById('quick-client-whatsapp');
  const actionButton = document.getElementById('quick-client-create-btn');
  const customerType = document.getElementById('quick-client-type')?.value || 'minorista';
  const priceListId = document.getElementById('quick-client-price-list')?.value || '';
  const name = (nameInput?.value || '').trim();

  if (customerType === 'mayorista' && !priceListId) {
    showNotification('Seleccioná una lista mayorista activa.', 'warning');
    document.getElementById('quick-client-price-list')?.focus();
    return;
  }

  if (!name) {
    showNotification('Ingresá el nombre del cliente.', 'warning');
    nameInput?.focus();
    return;
  }

  if (actionButton) {
    actionButton.disabled = true;
    actionButton.textContent = 'Creando...';
  }

  try {
    const response = await fetch('/clientes/api/quick-create', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRFToken': getCsrfToken(),
      },
      body: JSON.stringify({
        name,
        email: (emailInput?.value || '').trim(),
        whatsapp: (whatsappInput?.value || '').trim(),
        whatsapp_marketing_consent: document.getElementById('quick-client-marketing-consent')?.value || 'unknown',
        whatsapp_marketing_consent_evidence: (document.getElementById('quick-client-marketing-evidence')?.value || '').trim(),
        customer_type: customerType,
        price_list_id: customerType === 'mayorista' ? priceListId : '',
      }),
    });
    const data = await response.json();
    if (!response.ok) {
      throw new Error(data.error || 'No se pudo crear el cliente.');
    }

    const client = data.client || {};
    const select = document.getElementById('checkout-client-select');
    if (select && client.id) {
      const newOption = document.createElement('option');
      newOption.value = String(client.id);
      newOption.dataset.customerType = client.customer_type || 'minorista';
      newOption.dataset.priceListId = client.price_list_id || '';
      newOption.textContent = `${client.name || `Cliente #${client.id}`}${client.customer_type === 'mayorista' ? ' · Mayorista' : ''}`;
      select.appendChild(newOption);
      select.value = String(client.id);
      select.dispatchEvent(new Event('change'));
    }

    if (nameInput) nameInput.value = '';
    if (emailInput) emailInput.value = '';
    if (whatsappInput) whatsappInput.value = '';
    const quickConsentInput = document.getElementById('quick-client-marketing-consent');
    const quickConsentEvidenceInput = document.getElementById('quick-client-marketing-evidence');
    if (quickConsentInput) quickConsentInput.value = 'unknown';
    if (quickConsentEvidenceInput) quickConsentEvidenceInput.value = '';
    const quickClientTypeInput = document.getElementById('quick-client-type');
    const quickClientPriceListInput = document.getElementById('quick-client-price-list');
    if (quickClientTypeInput) quickClientTypeInput.value = 'minorista';
    if (quickClientPriceListInput) {
      quickClientPriceListInput.value = '';
      quickClientPriceListInput.required = false;
    }
    document.getElementById('quick-client-price-list-wrap')?.classList.add('d-none');

    bootstrap.Modal.getInstance(document.getElementById('quickClientModal'))?.hide();
    showNotification('Cliente creado y seleccionado.', 'success');
  } catch (error) {
    showNotification(error.message || 'No se pudo crear el cliente.', 'danger');
  } finally {
    if (actionButton) {
      actionButton.disabled = false;
      actionButton.textContent = 'Crear cliente';
    }
  }
}

function setupFastScanner() {
  const input = document.getElementById('fast-scanner-input');
  if (!input) return;
  let scanTimer = null;
  input.focus();
  const scannerModal = document.getElementById('cameraScannerModal');
  const cameraSelect = document.getElementById('camera-scanner-device');
  const cameraRefreshButton = document.getElementById('camera-scanner-refresh');
  const scannerModeInputs = document.querySelectorAll('input[name="camera-scanner-mode"]');
  cameraSelect?.addEventListener('change', event => {
    scannerSelectedDeviceId = String(event.target?.value || '').trim();
  });
  cameraRefreshButton?.addEventListener('click', () => {
    refreshScannerDevices(true);
  });
  scannerModeInputs.forEach(inputEl => {
    inputEl.addEventListener('change', () => {
      updateScannerModeHint();
    });
  });
  scannerModal?.addEventListener('hidden.bs.modal', () => {
    stopCameraScanner();
    resetScannerFeedbackUi();
  });
  updateScannerModeHint();
  document.addEventListener('click', () => {
    const activeTag = document.activeElement?.tagName;
    const cartModalOpen = document.getElementById('cartModal')?.classList.contains('show');
    const isEditableElement = ['INPUT', 'TEXTAREA', 'SELECT', 'OPTION', 'BUTTON'].includes(activeTag);
    if (!cartModalOpen && !isEditableElement) {
      input.focus();
    }
  });
  input.addEventListener('input', () => {
    clearTimeout(scanTimer);
    scanTimer = setTimeout(() => processScan(input.value.trim()), 120);
  });
  input.addEventListener('keydown', event => {
    if (event.key === 'Enter') {
      event.preventDefault();
      clearTimeout(scanTimer);
      processScan(input.value.trim());
    }
  });
}

async function startCameraScanner() {
  const video = document.getElementById('camera-scanner-video');
  const container = document.getElementById('camera-scanner-container');
  const status = document.getElementById('camera-scanner-status');
  const cameraSelect = document.getElementById('camera-scanner-device');
  if (!video && !container) return;
  const useNativeDetector = 'BarcodeDetector' in window && navigator.mediaDevices?.getUserMedia;
  try {
    stopCameraScanner();
    if (!window.isSecureContext) {
      if (status) status.textContent = 'La camara solo funciona en un contexto seguro (HTTPS o localhost).';
      return;
    }

    if (!navigator.mediaDevices?.getUserMedia) {
      if (status) status.textContent = 'Este navegador no permite acceder a la camara desde esta pagina.';
      return;
    }

    if (status) status.textContent = 'Buscando camaras disponibles...';
    await loadScannerDevices(cameraSelect, { requestAccess: false });
    resetScannerFeedbackUi();
    scannerReadLock = false;
    scannerLastCode = '';
    scannerLastCodeAt = 0;

    if (useNativeDetector && video) {
      video.classList.remove('d-none');
      if (container) container.classList.add('d-none');
      scannerStream = await openScannerStream();
      video.srcObject = scannerStream;
      await video.play();
      scannerLoopActive = true;
      const detector = new BarcodeDetector({ formats: ['qr_code', 'ean_13', 'code_128'] });
      if (status) status.textContent = 'Apunta al QR o código del producto.';
      scanCameraFrame(detector, video, status);
      return;
    }

    if (typeof Html5Qrcode === 'undefined') {
      if (status) status.textContent = 'Este navegador no soporta cámara nativa. Usa lector Bluetooth/USB o el campo de código.';
      return;
    }

    if (container) {
      if (video) video.classList.add('d-none');
      container.classList.remove('d-none');
      container.innerHTML = '<div id="html5qr-reader" style="width:100%"></div>';
      html5QrScanner = new Html5Qrcode('html5qr-reader');
      if (status) status.textContent = 'Abriendo cámara para leer QR del producto...';
      await html5QrScanner.start(
        { facingMode: 'environment' },
        { fps: 12, qrbox: { width: 240, height: 240 }, aspectRatio: 1 },
        async decodedText => {
          await handleDetectedCameraCode(decodedText);
        },
        () => {
          if (!scannerReadLock && status) status.textContent = getScannerIdleMessage();
        }
      );
      scannerLoopActive = true;
      if (status) status.textContent = getScannerIdleMessage();
    }
  } catch (error) {
    if (status) status.textContent = getCameraScannerErrorMessage(error);
    emitScannerFeedback(getCameraScannerErrorMessage(error), 'danger');
  }
}

async function handleDetectedCameraCode(code) {
  const status = document.getElementById('camera-scanner-status');
  const normalizedCode = String(code || '').trim();
  if (!scannerLoopActive || !normalizedCode || scannerReadLock || shouldIgnoreScannerCode(normalizedCode)) {
    return;
  }

  scannerReadLock = true;
  scannerLastCode = normalizedCode;
  scannerLastCodeAt = Date.now();

  if (status) status.textContent = 'Procesando codigo...';

  try {
    const result = await processScan(normalizedCode, { source: 'camera' });
    if (!result.ok) {
      emitScannerFeedback(result.message || 'No se pudo procesar el codigo.', 'danger', normalizedCode);
      if (status) status.textContent = 'Codigo rechazado. Ajusta el encuadre y reintenta.';
      return;
    }

    emitScannerFeedback(`Agregado: ${result.product?.name || normalizedCode}`, 'success', normalizedCode);
    if (status) status.textContent = shouldKeepScannerOpen()
      ? 'Producto agregado. Escanea el siguiente.'
      : 'Producto agregado. Cerrando scanner...';

    if (!shouldKeepScannerOpen()) {
      stopCameraScanner();
      const modal = bootstrap.Modal.getInstance(document.getElementById('cameraScannerModal'));
      modal?.hide();
    }
  } finally {
    window.setTimeout(() => {
      scannerReadLock = false;
      if (scannerLoopActive) {
        const liveStatus = document.getElementById('camera-scanner-status');
        if (liveStatus && !shouldKeepScannerOpen()) {
          liveStatus.textContent = 'Producto agregado. Cerrando scanner...';
        } else if (liveStatus && !document.getElementById('camera-scanner-feedback')?.classList.contains('alert-danger')) {
          liveStatus.textContent = getScannerIdleMessage();
        }
      }
    }, SCANNER_READ_LOCK_MS);
  }
}

function shouldIgnoreScannerCode(code) {
  const normalizedCode = String(code || '').trim();
  if (!normalizedCode) return true;
  return normalizedCode === scannerLastCode && (Date.now() - scannerLastCodeAt) < SCANNER_DUPLICATE_WINDOW_MS;
}

function getScannerMode() {
  return document.querySelector('input[name="camera-scanner-mode"]:checked')?.value === 'continuous'
    ? 'continuous'
    : 'single';
}

function shouldKeepScannerOpen() {
  return getScannerMode() === 'continuous';
}

function getScannerIdleMessage() {
  return shouldKeepScannerOpen()
    ? 'Modo continuo activo. Escanea varios productos sin cerrar la camara.'
    : 'Apunta al QR, EAN13, Code128 o codigo interno.';
}

function updateScannerModeHint() {
  const hint = document.getElementById('camera-scanner-mode-hint');
  const status = document.getElementById('camera-scanner-status');
  if (hint) {
    hint.textContent = shouldKeepScannerOpen()
      ? 'La camara queda abierta despues de cada lectura.'
      : 'Cada lectura agrega el producto y cierra la camara.';
  }
  if (status && scannerLoopActive && !scannerReadLock) {
    status.textContent = getScannerIdleMessage();
  }
}

async function openScannerStream() {
  const selectedDeviceId = getSelectedScannerDeviceId();
  if (selectedDeviceId) {
    return navigator.mediaDevices.getUserMedia({
      video: { deviceId: { exact: selectedDeviceId } },
      audio: false,
    });
  }

  try {
    return await navigator.mediaDevices.getUserMedia({ video: { facingMode: 'environment' }, audio: false });
  } catch (error) {
    if (!shouldRetryScannerWithoutFacingMode(error)) {
      throw error;
    }
  }

  return navigator.mediaDevices.getUserMedia({ video: true, audio: false });
}

function getSelectedScannerDeviceId() {
  return String(scannerSelectedDeviceId || '').trim();
}

async function refreshScannerDevices(requestAccess = false) {
  const cameraSelect = document.getElementById('camera-scanner-device');
  const status = document.getElementById('camera-scanner-status');
  const cameraRefreshButton = document.getElementById('camera-scanner-refresh');
  if (!cameraSelect) return;

  if (cameraRefreshButton) {
    cameraRefreshButton.disabled = true;
    cameraRefreshButton.textContent = 'Recargando...';
  }

  try {
    if (status) status.textContent = 'Actualizando lista de camaras...';
    await loadScannerDevices(cameraSelect, { requestAccess });
    if (status) status.textContent = scannerDevices.length
      ? 'Lista de camaras actualizada. Ya podes reintentar.'
      : 'No se detectaron camaras. Revisa permisos o conecta un dispositivo.';
  } catch (error) {
    if (status) status.textContent = getCameraScannerErrorMessage(error);
  } finally {
    if (cameraRefreshButton) {
      cameraRefreshButton.disabled = false;
      cameraRefreshButton.textContent = 'Recargar camaras';
    }
  }
}

async function loadScannerDevices(cameraSelect, options = {}) {
  if (!cameraSelect || typeof navigator.mediaDevices?.enumerateDevices !== 'function') {
    return;
  }

  if (options.requestAccess) {
    await requestScannerDeviceAccess();
  }

  try {
    const devices = await navigator.mediaDevices.enumerateDevices();
    scannerDevices = devices.filter(device => device.kind === 'videoinput');
    renderScannerDeviceOptions(cameraSelect);
  } catch (_) {
    scannerDevices = [];
    renderScannerDeviceOptions(cameraSelect);
  }
}

async function requestScannerDeviceAccess() {
  if (!navigator.mediaDevices?.getUserMedia) return;
  const stream = await navigator.mediaDevices.getUserMedia({ video: true, audio: false });
  stream.getTracks().forEach(track => track.stop());
}

function renderScannerDeviceOptions(cameraSelect) {
  if (!cameraSelect) return;

  const previousValue = getSelectedScannerDeviceId();
  cameraSelect.innerHTML = '';

  const autoOption = document.createElement('option');
  autoOption.value = '';
  autoOption.textContent = 'Automatica (recomendada)';
  cameraSelect.appendChild(autoOption);

  scannerDevices.forEach((device, index) => {
    const option = document.createElement('option');
    option.value = device.deviceId || '';
    option.textContent = getScannerDeviceLabel(device, index);
    cameraSelect.appendChild(option);
  });

  if (scannerDevices.some(device => device.deviceId === previousValue)) {
    cameraSelect.value = previousValue;
  } else {
    cameraSelect.value = '';
  }

  scannerSelectedDeviceId = String(cameraSelect.value || '').trim();
  cameraSelect.disabled = scannerDevices.length === 0;
}

function getScannerDeviceLabel(device, index) {
  const label = String(device?.label || '').trim();
  if (label) return label;
  return `Camara ${index + 1}`;
}

function emitScannerFeedback(message, tone = 'info', code = '') {
  const feedback = document.getElementById('camera-scanner-feedback');
  const lastHit = document.getElementById('camera-scanner-last-hit');
  if (feedback) {
    feedback.className = `alert py-2 small mt-2 mb-0 ${tone === 'success' ? 'alert-success' : tone === 'danger' ? 'alert-danger' : 'alert-secondary'}`;
    feedback.textContent = message;
    feedback.classList.remove('d-none');
  }
  if (lastHit) {
    lastHit.textContent = code ? `Ultimo codigo: ${code}` : message;
    lastHit.classList.remove('d-none');
  }

  flashScannerStage(tone);
  if (tone === 'success') {
    vibrateScanner();
    playScannerTone();
  }

  window.clearTimeout(scannerFeedbackTimer);
  scannerFeedbackTimer = window.setTimeout(() => {
    if (feedback && tone !== 'danger') {
      feedback.classList.add('d-none');
    }
    if (lastHit && tone !== 'danger') {
      lastHit.classList.add('d-none');
    }
  }, tone === 'danger' ? 2600 : 1800);
}

function resetScannerFeedbackUi() {
  const feedback = document.getElementById('camera-scanner-feedback');
  const lastHit = document.getElementById('camera-scanner-last-hit');
  const stage = document.getElementById('camera-scanner-stage');
  window.clearTimeout(scannerFeedbackTimer);
  window.clearTimeout(scannerStageTimer);
  if (feedback) {
    feedback.className = 'alert alert-secondary py-2 small mt-2 mb-0 d-none';
    feedback.textContent = '';
  }
  if (lastHit) {
    lastHit.classList.add('d-none');
    lastHit.textContent = '';
  }
  stage?.classList.remove('camera-scanner-stage-success', 'camera-scanner-stage-danger');
}

function flashScannerStage(tone) {
  const stage = document.getElementById('camera-scanner-stage');
  if (!stage) return;
  const successClass = 'camera-scanner-stage-success';
  const dangerClass = 'camera-scanner-stage-danger';
  stage.classList.remove(successClass, dangerClass);
  void stage.offsetWidth;
  stage.classList.add(tone === 'success' ? successClass : dangerClass);
  window.clearTimeout(scannerStageTimer);
  scannerStageTimer = window.setTimeout(() => {
    stage.classList.remove(successClass, dangerClass);
  }, 520);
}

function vibrateScanner() {
  if (typeof navigator.vibrate === 'function') {
    navigator.vibrate([80, 40, 80]);
  }
}

function playScannerTone() {
  const AudioContextClass = window.AudioContext || window.webkitAudioContext;
  if (!AudioContextClass) return;

  try {
    if (!scannerAudioContext) {
      scannerAudioContext = new AudioContextClass();
    }
    if (scannerAudioContext.state === 'suspended') {
      scannerAudioContext.resume().catch(() => {});
    }

    const oscillator = scannerAudioContext.createOscillator();
    const gainNode = scannerAudioContext.createGain();
    const now = scannerAudioContext.currentTime;

    oscillator.type = 'sine';
    oscillator.frequency.setValueAtTime(880, now);
    gainNode.gain.setValueAtTime(0.0001, now);
    gainNode.gain.exponentialRampToValueAtTime(0.06, now + 0.02);
    gainNode.gain.exponentialRampToValueAtTime(0.0001, now + 0.14);

    oscillator.connect(gainNode);
    gainNode.connect(scannerAudioContext.destination);
    oscillator.start(now);
    oscillator.stop(now + 0.15);
  } catch (_) {
    // El sonido es opcional; si falla no bloquea el scanner.
  }
}

function shouldRetryScannerWithoutFacingMode(error) {
  if (!error || typeof error.name !== 'string') return false;
  return ['OverconstrainedError', 'NotFoundError', 'ConstraintNotSatisfiedError'].includes(error.name);
}

function getCameraScannerErrorMessage(error) {
  const errorName = error?.name || '';
  if (errorName === 'NotAllowedError' || errorName === 'PermissionDeniedError') {
    return 'Permiso de camara bloqueado. Habilitalo en el navegador y volve a intentar.';
  }
  if (errorName === 'NotReadableError' || errorName === 'TrackStartError') {
    return 'La camara esta siendo usada por otra aplicacion o pestaña.';
  }
  if (errorName === 'NotFoundError' || errorName === 'DevicesNotFoundError') {
    return 'No se encontro una camara disponible en este dispositivo.';
  }
  if (errorName === 'OverconstrainedError' || errorName === 'ConstraintNotSatisfiedError') {
    return 'La camara disponible no acepta el modo solicitado. Proba con otra camara o navegador.';
  }
  if (errorName === 'AbortError') {
    return 'Se interrumpio el acceso a la camara. Intenta nuevamente.';
  }
  if (errorName === 'SecurityError') {
    return 'El navegador bloqueo la camara por seguridad. Usa HTTPS o localhost.';
  }
  return 'No se pudo acceder a la camara.';
}

async function scanCameraFrame(detector, video, status) {
  if (!scannerLoopActive) return;
  try {
    const codes = await detector.detect(video);
    if (codes.length) {
      const code = codes[0].rawValue;
      await handleDetectedCameraCode(code);
      if (!scannerLoopActive) return;
    }
  } catch (error) {
    if (!scannerReadLock && status) status.textContent = getScannerIdleMessage();
  }
  requestAnimationFrame(() => scanCameraFrame(detector, video, status));
}

function stopCameraScanner() {
  scannerLoopActive = false;
  scannerReadLock = false;
  if (scannerStream) {
    scannerStream.getTracks().forEach(track => track.stop());
    scannerStream = null;
  }
  if (html5QrScanner) {
    html5QrScanner.stop().catch(() => {}).finally(() => {
      html5QrScanner.clear().catch(() => {});
      html5QrScanner = null;
    });
  }
  const container = document.getElementById('camera-scanner-container');
  if (container) container.innerHTML = '';
  const video = document.getElementById('camera-scanner-video');
  if (video) video.classList.remove('d-none');
}

async function processScan(code, options = {}) {
  const input = document.getElementById('fast-scanner-input');
  if (!code) return;
  try {
    const response = await fetch('/productos/api/' + encodeURIComponent(code));
    const product = await response.json();
    if (!response.ok) {
      const message = product.error || 'Producto no encontrado';
      showNotification(message, 'danger');
      return { ok: false, message };
    }
    addToCart(product.id, product.name, product.price, product.stock, product.barcode, 1, product.unit_measure || 'u');
    renderCartModal();
    return { ok: true, product };
  } catch (error) {
    const message = 'No se pudo leer el codigo escaneado';
    showNotification(message, 'danger');
    return { ok: false, message };
  } finally {
    if (input && options.source !== 'camera') {
      input.value = '';
      input.focus();
    }
  }
}

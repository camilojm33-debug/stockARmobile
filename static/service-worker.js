const CACHE_NAME = 'stockarmobile-pwa-v28-20261224-offline-review-message';
const OFFLINE_FALLBACK = '/offline.html?v=20261220-sec001-1';
const STATIC_ASSETS = [
  OFFLINE_FALLBACK,
  '/manifest.json',
  '/static/assets/css/styles.css',
  '/static/assets/css/landing.css?v=20260923',
  '/static/assets/css/landing-v3.css?v=20260923',
  '/static/assets/js/cart-manager.js?v=20261103-branch-aware-cart-scope',
  '/static/assets/js/branch-transfer-manager.js?v=20261109-branch-transfer-workspace',
  '/static/assets/js/landing.js',
  '/static/assets/js/edit-sale.js',
  '/static/assets/js/ventas-new.js',
  '/static/assets/js/offline-manager.js?v=20261224-offline-review-message',
  '/static/assets/js/offline-manager-core.js?v=20261224-offline-review-message',
  '/static/assets/js/offline-drafts.js?v=20261222-draft-privacy-1',
  '/static/images/branding/favicon.ico',
  '/static/images/branding/apple-touch-icon.png',
  '/static/images/branding/icon-192.png',
  '/static/images/branding/icon-256.png',
  '/static/images/branding/icon-384.png',
  '/static/images/branding/icon-512.png',
  '/static/images/branding/icon-maskable-512.png',
  '/static/images/branding/splash.png'
];
const API_CACHE_PREFIXES = ['/productos/api/products', '/clientes/api/clients', '/ventas/api/recent'];
const CHECKOUT_ONLINE_ONLY_PREFIXES = [
  '/ventas/checkout',
  '/ventas/api/checkout',
  '/ventas/api/mp-qr/create',
  '/ventas/api/mp-qr/finalize',
  '/ventas/api/mp-point/create',
  '/ventas/api/mp-point/finalize',
  '/ventas/api/mp-point/cancel',
];
const SYNCABLE_POST_PREFIXES = [
  '/ventas/edit/',
  '/ventas/delete/',
  '/ventas/view/',
  '/productos/add',
  '/productos/edit/',
  '/productos/delete/',
  '/productos/import',
  '/clientes/add',
  '/clientes/post',
  '/clientes/edit/',
  '/clientes/delete/',
  '/clientes/api/quick-create',
  '/compras/',
  '/compras/proveedores',
  // Expenses and cash operations require the original online branch and session context.

];
const ONLINE_NAVIGATION_POST_PREFIXES = [
  '/admin/subscription/mercadopago/create',
  '/admin/subscription/ai-agent/checkout',
];
const DB_NAME = 'stockarmobile-offline';
const DB_VERSION = 4;
const REQUEST_STORE = 'requests';
const SNAPSHOT_STORE = 'snapshots';
const META_STORE = 'meta';
const LAST_SYNC_KEY = 'lastSyncAt';
const LAST_ERROR_KEY = 'lastError';
const LAST_SYNC_SUMMARY_KEY = 'lastSyncSummary';
const ACTIVE_IDENTITY_KEY = 'activeIdentity';
const CLIENT_CREATE_PROTOCOL = 'client-create-v1';
const SYNC_LEASE_MS = 120000;
const PERMANENT_HTTP_STATUSES = new Set([400, 401, 403, 404, 405, 409, 410, 412, 413, 415, 422]);
let syncState = null;
let syncPromise = null;
const statusSubscribers = new Map();

function nowIso() {
  return new Date().toISOString();
}

function generateUuid() {
  if (self.crypto && typeof self.crypto.randomUUID === 'function') {
    return self.crypto.randomUUID();
  }
  return `offline_${Date.now()}_${Math.random().toString(36).slice(2)}`;
}

function inferOperationType(pathname, method) {
  if (pathname.startsWith('/ventas/api/checkout')) return 'sale_create';
  if (pathname.startsWith('/productos/add') || pathname.startsWith('/productos/edit/')) return 'product_write';
  if (pathname.startsWith('/clientes/add') || pathname.startsWith('/clientes/edit/')) return 'client_write';
  if (pathname.startsWith('/compras/')) return 'purchase_write';
  if (pathname.startsWith('/gastos/')) return 'expense_write';
  if (pathname.startsWith('/caja/')) return 'cash_write';
  return `${method.toLowerCase()}_${pathname.split('/').filter(Boolean)[0] || 'request'}`;
}

function openOfflineDB() {
  return new Promise((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, DB_VERSION);
    request.onupgradeneeded = event => {
      const db = request.result;
      if (!db.objectStoreNames.contains(REQUEST_STORE)) {
        db.createObjectStore(REQUEST_STORE, { keyPath: 'id', autoIncrement: true });
      }
      if (!db.objectStoreNames.contains(SNAPSHOT_STORE)) {
        db.createObjectStore(SNAPSHOT_STORE, { keyPath: 'key' });
      }
      if (!db.objectStoreNames.contains(META_STORE)) {
        db.createObjectStore(META_STORE, { keyPath: 'key' });
      }
      // Legacy snapshots without a matching identity remain unreadable.
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

async function dbGet(storeName, key) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, 'readonly');
    const request = tx.objectStore(storeName).get(key);
    request.onsuccess = () => resolve(request.result || null);
    request.onerror = () => reject(request.error);
  });
}

async function dbPut(storeName, value, confirmTransaction = false) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, 'readwrite');
    tx.objectStore(storeName).put(value);
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => reject(tx.error || new Error('No se pudo guardar la operación offline.'));
    tx.onabort = () => reject(tx.error || new Error('Se canceló el guardado de la operación offline.'));
  });
}

async function dbAdd(storeName, value, confirmTransaction = false) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, 'readwrite');
    const request = tx.objectStore(storeName).add(value);
    tx.oncomplete = () => resolve(request.result);
    tx.onerror = () => reject(tx.error || request.error || new Error('No se pudo guardar la operación offline.'));
    tx.onabort = () => reject(tx.error || request.error || new Error('Se canceló el guardado de la operación offline.'));
    request.onerror = () => reject(request.error);
  });
}

async function dbReadAll(storeName) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, 'readonly');
    const request = tx.objectStore(storeName).getAll();
    request.onsuccess = () => resolve(request.result || []);
    request.onerror = () => reject(request.error);
  });
}

async function dbDelete(storeName, key) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(storeName, 'readwrite');
    tx.objectStore(storeName).delete(key);
    tx.oncomplete = () => resolve(true);
    tx.onerror = () => reject(tx.error || new Error('No se pudo eliminar el registro offline.'));
    tx.onabort = () => reject(tx.error || new Error('Se canceló la eliminación del registro offline.'));
  });
}

async function updateMeta(key, value) {
  await dbPut(META_STORE, { key, value });
}

async function readMetaValue(key, fallback = null) {
  const meta = await dbGet(META_STORE, key);
  return meta ? meta.value : fallback;
}

function identityMetaKey(key, identity) {
  const normalized = normalizeSnapshotIdentity(identity);
  return normalized ? JSON.stringify([key, normalized.companyId, normalized.userId, normalized.branchId]) : null;
}

async function updateIdentityMeta(key, value, identity) {
  const scopedKey = identityMetaKey(key, identity);
  if (!scopedKey) throw new Error('No se pudo verificar la identidad del estado offline.');
  await updateMeta(scopedKey, value);
}

function normalizeOfflineIdentity(value) {
  if (!value || typeof value !== 'object') return null;
  const userId = String(value.userId || '').trim();
  const companyId = String(value.companyId || '').trim();
  if (!userId || !companyId) return null;
  return { userId, companyId };
}

function sameOfflineIdentity(left, right) {
  const a = normalizeOfflineIdentity(left);
  const b = normalizeOfflineIdentity(right);
  return Boolean(a && b && a.userId === b.userId && a.companyId === b.companyId);
}

function normalizeSnapshotIdentity(value) {
  const identity = normalizeOfflineIdentity(value);
  if (!identity || !Object.prototype.hasOwnProperty.call(value, 'branchId')) return null;
  return { ...identity, branchId: String(value.branchId ?? '').trim() };
}

function sameSnapshotIdentity(left, right) {
  const a = normalizeSnapshotIdentity(left);
  const b = normalizeSnapshotIdentity(right);
  return Boolean(a && b && sameOfflineIdentity(a, b) && a.branchId === b.branchId);
}

async function setActiveOfflineIdentity(value) {
  const identity = normalizeSnapshotIdentity(value) || normalizeOfflineIdentity(value);
  await updateMeta(ACTIVE_IDENTITY_KEY, identity);
  return identity;
}

async function verifyOfflineIdentity(value) {
  try {
    const response = await fetch('/api/offline/identity', { credentials: 'same-origin', cache: 'no-store' });
    if (!response.ok || response.redirected) return null;
    const identity = normalizeSnapshotIdentity(await response.json());
    if (!identity || (value && (!sameOfflineIdentity(identity, value) ||
        (Object.prototype.hasOwnProperty.call(value, 'branchId') && !sameSnapshotIdentity(identity, value))))) return null;
    return identity;
  } catch (error) {
    console.warn('No se pudo verificar la identidad offline con el servidor.', error);
    return null;
  }
}

function requestOfflineIdentity(request) {
  const identity = {
    userId: request.headers.get('X-Offline-User-Id'),
    companyId: request.headers.get('X-Offline-Company-Id'),
  };
  if (request.headers.has('X-Offline-Branch-Id')) {
    identity.branchId = request.headers.get('X-Offline-Branch-Id');
  }
  return normalizeSnapshotIdentity(identity) || normalizeOfflineIdentity(identity);
}

function offlineJsonError(message, status = 409) {
  return new Response(JSON.stringify({ queued: false, error: message }), {
    status,
    headers: { 'Content-Type': 'application/json; charset=utf-8' },
  });
}

function isAuthenticationRedirect(response) {
  if (!response || !response.redirected || !response.url) return false;
  try {
    const redirected = new URL(response.url);
    if (redirected.origin !== self.location.origin) return false;
    return redirected.pathname === '/auth/login' || redirected.pathname === '/login';
  } catch (error) {
    return false;
  }
}

async function setSyncSummary(summary, identity) {
  await updateIdentityMeta(LAST_SYNC_SUMMARY_KEY, summary, identity);
}

async function getQueueStatus(identity) {
  const requests = (await dbReadAll(REQUEST_STORE)).filter(item =>
    canReviewEntry(item, identity) && !['confirmed', 'reconciled'].includes(item.status));
  const lastSync = identity ? await dbGet(META_STORE, identityMetaKey(LAST_SYNC_KEY, identity)) : null;
  const lastError = identity ? await dbGet(META_STORE, identityMetaKey(LAST_ERROR_KEY, identity)) : null;
  const lastSyncSummary = identity ? await dbGet(META_STORE, identityMetaKey(LAST_SYNC_SUMMARY_KEY, identity)) : null;
  const visibleSync = syncState && sameSnapshotIdentity(syncState.identity, identity) ? syncState : null;
  const pendingCount = requests.length;
  return {
    pendingCount,
    syncedCount: visibleSync ? visibleSync.syncedCount : 0,
    errorCount: visibleSync ? visibleSync.errorCount : 0,
    totalCount: visibleSync ? visibleSync.totalCount : pendingCount,
    progress: visibleSync ? visibleSync.progress : (pendingCount === 0 ? 100 : 0),
    syncing: Boolean(visibleSync),
    currentOperation: visibleSync ? visibleSync.currentOperation : '',
    lastSyncAt: lastSync ? lastSync.value : null,
    lastError: lastError ? lastError.value : '',
    lastSyncSummary: lastSyncSummary ? lastSyncSummary.value : null,
    online: self.navigator ? self.navigator.onLine : true,
  };
}

async function broadcastQueueStatus(requestId = null) {
  const identity = normalizeSnapshotIdentity(await readMetaValue(ACTIVE_IDENTITY_KEY, null));
  const status = await getQueueStatus(identity);
  const clients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
  for (const client of clients) {
    if (sameSnapshotIdentity(statusSubscribers.get(client.id), identity)) {
      client.postMessage({ type: 'OFFLINE_QUEUE_STATUS', requestId, status });
    }
  }
  return status;
}

async function broadcastSyncProgress() {
  await broadcastQueueStatus(syncState ? syncState.requestId : null);
}

async function findQueuedRequestByUuid(uuid) {
  if (!uuid) return null;
  const requests = await dbReadAll(REQUEST_STORE);
  return requests.find((item) => item.uuid === uuid) || null;
}

function extractRequestUuid(request) {
  return request.headers.get('X-Offline-Request-Id') || request.headers.get('X-Request-Id') || null;
}

function identitySnapshotKey(requestUrl, identity) {
  const normalized = normalizeSnapshotIdentity(identity);
  return normalized ? JSON.stringify([normalized.companyId, normalized.userId, normalized.branchId, requestUrl]) : null;
}

async function cacheJsonSnapshot(request, response, requestIdentity) {
  if (!response || !response.ok) return;
  const contentType = (response.headers.get('content-type') || '').toLowerCase();
  if (!contentType.includes('application/json')) return;
  const identity = normalizeSnapshotIdentity(requestIdentity);
  const responseIdentity = normalizeSnapshotIdentity({
    userId: response.headers.get('X-Offline-User-Id'),
    companyId: response.headers.get('X-Offline-Company-Id'),
    branchId: response.headers.get('X-Offline-Branch-Id'),
  });
  if (!response.headers.has('X-Offline-Branch-Id') || !sameSnapshotIdentity(identity, responseIdentity)) return;
  const activeIdentity = normalizeSnapshotIdentity(await readMetaValue(ACTIVE_IDENTITY_KEY, null));
  const key = identitySnapshotKey(request.url, identity);
  if (!key || !sameSnapshotIdentity(identity, activeIdentity)) return;
  try {
    await dbPut(SNAPSHOT_STORE, {
      key,
      identity,
      body: await response.clone().text(),
      headers: Array.from(response.headers.entries()),
      status: response.status,
      updatedAt: nowIso(),
    });
  } catch (error) {
    console.warn('No se pudo guardar el snapshot offline.', error);
  }
}

async function readJsonSnapshot(requestUrl, requestIdentity) {
  const identity = normalizeSnapshotIdentity(requestIdentity);
  const activeIdentity = normalizeSnapshotIdentity(await readMetaValue(ACTIVE_IDENTITY_KEY, null));
  const key = identitySnapshotKey(requestUrl, identity);
  if (!key || !sameSnapshotIdentity(identity, activeIdentity)) return null;
  const snapshot = await dbGet(SNAPSHOT_STORE, key);
  if (!snapshot || !sameSnapshotIdentity(snapshot.identity, identity)) return null;
  if (!sameSnapshotIdentity(identity, await readMetaValue(ACTIVE_IDENTITY_KEY, null))) return null;
  return new Response(snapshot.body, {
    status: snapshot.status || 200,
    headers: snapshot.headers || [['Content-Type', 'application/json; charset=utf-8']],
  });
}

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const cache = await caches.open(CACHE_NAME);
    await cache.addAll(STATIC_ASSETS.map(url => new Request(new URL(url, self.location.origin), { cache: 'reload' })));
    await updateMeta(LAST_SYNC_KEY, nowIso());
    await updateMeta(LAST_ERROR_KEY, '');
    await self.skipWaiting();
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    await self.clients.claim();
    const clients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    for (const client of clients) {
      client.postMessage({
        type: 'OFFLINE_QUEUE_STATUS',
        status: {
          pendingCount: 0,
          online: true,
          lastError: 'Se actualizó StockArMobile. Guardá tu trabajo; al terminar, actualizá esta página para seguir buscando.',
          updateRequired: true,
        },
      });
    }
    await broadcastQueueStatus();
  })());
});

self.addEventListener('fetch', event => {
  const request = event.request;
  const url = new URL(request.url);
  if (request.method !== 'GET') {
    // El checkout no se confirma en segundo plano: una venta de caja debe
    // recibir respuesta del servidor. Hasta contar con un flujo offline que
    // gestione pagos, stock y conciliación, no se debe encolar silenciosamente.
    if (CHECKOUT_ONLINE_ONLY_PREFIXES.some(prefix => url.pathname.startsWith(prefix))) {
      event.respondWith((async () => {
        try {
          return await fetch(request.clone());
        } catch (error) {
          return offlineJsonError(
            'La caja necesita conexión para registrar la venta. No pudimos confirmar si el servidor la registró; conservá el carrito y verificá el historial antes de reintentar.',
            503,
          );
        }
      })());
      return;
    }
    if (ONLINE_NAVIGATION_POST_PREFIXES.some(prefix => url.pathname.startsWith(prefix))) {
      return;
    }
    if (SYNCABLE_POST_PREFIXES.some(prefix => url.pathname.startsWith(prefix))) {
      event.respondWith(queueWhenOffline(request));
      return;
    }
    event.respondWith(fetch(request));
    return;
  }
  if (['/api/search', '/api/offline/identity', '/sucursales/api/productos-transferencia'].includes(url.pathname)) {
    event.respondWith((async () => {
      try {
        return await fetch(request, { cache: 'no-store' });
      } catch (error) {
        return offlineJsonError('La búsqueda necesita conexión.', 503);
      }
    })());
    return;
  }
  if (API_CACHE_PREFIXES.includes(url.pathname)) {
    event.respondWith(networkFirstApi(request, event.clientId));
    return;
  }
  if (request.mode === 'navigate') {
    event.respondWith(networkFirst(request, true));
    return;
  }
  event.respondWith(cacheFirst(request));
});

self.addEventListener('sync', event => {
  if (event.tag === 'stockarmobile-sync') {
    event.waitUntil((async () => {
      const active = normalizeOfflineIdentity(await readMetaValue(ACTIVE_IDENTITY_KEY, null));
      const identity = await verifyOfflineIdentity(active);
      if (!active || !sameOfflineIdentity(active, identity)) return;
      await flushQueue(identity);
    })());
  }
});

self.addEventListener('message', event => {
  const data = event.data || {};
  if (data.type === 'SET_ACTIVE_IDENTITY') {
    event.waitUntil((async () => {
      const identity = await verifyOfflineIdentity(data.identity);
      if (!identity) return;
      if (event.source?.id) {
        statusSubscribers.set(event.source.id, identity);
        if (normalizeSnapshotIdentity(data.identity)) await updateMeta(`snapshotClient:${event.source.id}`, identity);
      }
      await setActiveOfflineIdentity(identity);
      await broadcastQueueStatus(data.requestId || null);
    })());
  }
  if (data.type === 'FLUSH_QUEUE') {
    event.waitUntil((async () => {
      const identity = await verifyOfflineIdentity(data.identity);
      if (!identity) return;
      if (event.source?.id) {
        statusSubscribers.set(event.source.id, identity);
        if (normalizeSnapshotIdentity(data.identity)) await updateMeta(`snapshotClient:${event.source.id}`, identity);
      }
      await setActiveOfflineIdentity(identity);
      await flushQueue(identity);
      await broadcastQueueStatus(data.requestId || null);
    })());
  }
  if (data.type === 'CLEAR_OFFLINE_QUEUE') {
    event.waitUntil(clearQueue().then(() => broadcastQueueStatus(data.requestId || null)));
  }
  if (data.type === 'CLEAR_PRIVATE_CACHE') {
    event.waitUntil((async () => {
      // During a session switch, queue replay stays disabled until the newly
      // authenticated page explicitly establishes its identity.
      statusSubscribers.clear();
      await setActiveOfflineIdentity(null);
      let success = true;
      try {
        await clearPrivateCache();
      } catch (error) {
        success = false;
        console.warn('No se pudo limpiar toda la cache privada al cambiar de usuario.', error);
      }
      try {
        await broadcastQueueStatus(data.requestId || null);
      } catch (error) {
        // La limpieza de cache no depende de que pueda leerse el estado de la cola.
      }
      if (event.source) {
        event.source.postMessage({
          type: 'PRIVATE_CACHE_CLEARED',
          requestId: data.requestId || null,
          success,
        });
      }
    })());
  }
  if (data.type === 'GET_OFFLINE_STATUS') {
    event.waitUntil((async () => {
      const identity = await verifyOfflineIdentity(data.identity);
      if (!identity) {
        event.source?.postMessage({
          type: 'OFFLINE_QUEUE_STATUS', requestId: data.requestId || null,
          status: { pendingCount: null, online: false, lastError: 'No se pudo verificar la identidad. Las operaciones permanecen guardadas.' },
        });
        return;
      }
      if (event.source?.id) {
        statusSubscribers.set(event.source.id, identity);
        if (normalizeSnapshotIdentity(data.identity)) await updateMeta(`snapshotClient:${event.source.id}`, identity);
      }
      await setActiveOfflineIdentity(identity);
      await broadcastQueueStatus(data.requestId || null);
    })());
  }
  if (['GET_QUARANTINE', 'GET_QUEUE_CONTENT', 'VERIFY_QUEUE_ENTRY', 'RECONCILE_QUEUE_ENTRY'].includes(data.type)) {
    event.waitUntil((async () => {
      try {
        const identity = normalizeSnapshotIdentity(data.identity);
        const verified = identity && await verifyOfflineIdentity(identity);
        const active = await readMetaValue(ACTIVE_IDENTITY_KEY, null);
        const clientIdentity = event.source?.id && await readMetaValue(`snapshotClient:${event.source.id}`, null);
        if (!sameSnapshotIdentity(identity, verified) || !sameSnapshotIdentity(identity, active) ||
            !sameSnapshotIdentity(identity, clientIdentity)) {
          throw new Error('No se pudo verificar la identidad y sucursal actuales.');
        }
        if (data.type === 'GET_QUARANTINE') {
          const all = await dbReadAll(REQUEST_STORE);
          const records = all.filter(item => canReviewEntry(item, identity)).map(item => {
            let destination = '(destino no válido)';
            try {
              const url = new URL(item.url, self.location.origin);
              if (url.origin === self.location.origin) destination = url.pathname;
            } catch (error) {
              console.warn('Destino offline inválido.', error);
            }
            return {
              id: item.id, identity: queueEntryIdentity(item), destination, method: item.method,
              createdAt: item.createdAt, status: item.status,
              lastError: item.lastError || item.attentionReason || (item.lastHttpStatus ? `HTTP ${item.lastHttpStatus}` : ''),
              result: describeQueueEntry(item),
              reviewed: Boolean(item.manualReview),
              historical: false,
              canRecover: true,
              canRetry: item.status === 'needs_attention' && canReplayClientCreation(item) &&
                item.serverCheck?.result === 'not_found' &&
                Date.now() - Date.parse(item.serverCheck.checkedAt || '') <= 5 * 60 * 1000,
              needsServerCheck: item.status === 'needs_attention' && canReplayClientCreation(item) &&
                item.serverCheck?.result !== 'present',
            };
          });
          if (!sameSnapshotIdentity(identity, await verifyOfflineIdentity(identity))) {
            throw new Error('La sesión cambió durante la consulta.');
          }
          const unidentifiedCount = all.filter(item => {
            const original = queueEntryIdentity(item);
            return !normalizeSnapshotIdentity(original);
          }).length;
          event.source.postMessage({ type: 'QUARANTINE_LIST', records, unidentifiedCount });
        } else if (data.type === 'GET_QUEUE_CONTENT') {
          if (!Number.isSafeInteger(data.id)) throw new Error('Identificador de operación inválido.');
          const item = await dbGet(REQUEST_STORE, data.id);
          if (!item || !canReviewEntry(item, identity) ||
              !sameSnapshotIdentity(identity, await verifyOfflineIdentity(identity))) {
            throw new Error('No se pudo verificar el origen de la operación.');
          }
          event.source.postMessage({
            type: 'QUARANTINE_CONTENT', id: item.id, body: item.body,
            contentType: new Headers(item.headers || []).get('Content-Type') || 'application/octet-stream',
          });
        } else if (data.type === 'VERIFY_QUEUE_ENTRY') {
          if (!Number.isSafeInteger(data.id)) throw new Error('Identificador de operación inválido.');
          const item = await dbGet(REQUEST_STORE, data.id);
          if (!item || !canReviewEntry(item, identity) || !canReplayClientCreation(item)) {
            throw new Error('Esta operación no admite verificación automática del servidor.');
          }
          const headers = new Headers(item.headers || []);
          const endpoint = new URL('/clientes/offline-creation-status', self.location.origin);
          endpoint.searchParams.set('request_key', headers.get('X-Offline-Request-Id'));
          endpoint.searchParams.set('payload_hash', await clientCreationPayloadHash(item));
          const response = await fetch(endpoint, { credentials: 'same-origin', cache: 'no-store' });
          if (!response.ok || response.redirected) throw new Error('No se pudo verificar el ledger del servidor.');
          const result = await response.json();
          if (result.userId !== identity.userId || result.companyId !== identity.companyId ||
              result.branchId !== identity.branchId) {
            throw new Error('La identidad cambió durante la verificación.');
          }
          const updated = await recordQueueServerCheck(data.id, identity, result);
          if (!updated) throw new Error('La operación cambió durante la verificación.');
          if (!sameSnapshotIdentity(identity, await verifyOfflineIdentity(identity))) {
            throw new Error('La sesión cambió después de la verificación.');
          }
          event.source.postMessage({
            type: 'QUEUE_SERVER_VERIFICATION',
            id: data.id,
            confirmed: Boolean(result.confirmed),
            responseLocation: result.responseLocation || null,
          });
          await broadcastQueueStatus();
        } else {
          const evidence = String(data.evidence || '').trim();
          if (!Number.isSafeInteger(data.id) || !['retry', 'reviewed'].includes(data.action) ||
              evidence.length < 5 || evidence.length > 500) {
            throw new Error('Indicá una referencia de revisión válida.');
          }
          const outcome = await reconcileQueueEntry(data.id, identity, data.action, evidence);
          if (!outcome.updated) throw new Error(outcome.reason);
          event.source.postMessage({ type: 'QUARANTINE_UPDATED', action: data.action });
          await broadcastQueueStatus();
          if (data.action === 'retry') {
            await flushQueue(identity);
            await flushQueue(identity);
          }
        }
      } catch (error) {
        console.warn('No se pudo consultar o conciliar la cola offline.', error);
        event.source?.postMessage({ type: 'QUARANTINE_ERROR', error: error.message || 'Error al consultar la cola.' });
      }
    })());
  }
});

async function cacheFirst(request) {
  const cache = await caches.open(CACHE_NAME);
  const cached = await cache.match(request);
  if (cached) return cached;
  try {
    const response = await fetch(request);
    const contentType = (response.headers.get('content-type') || '').toLowerCase();
    if (response.ok && !contentType.includes('text/html')) {
      await cache.put(request, response.clone());
    }
    return response;
  } catch (error) {
    return new Response(JSON.stringify({ offline: true, error: 'Sin conexion' }), {
      status: 503,
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
    });
  }
}

async function networkFirst(request, offlineFallback = false) {
  // Never persist navigated HTML: authenticated pages are private even when
  // addressed by the same URL on another user/tenant session.
  const cache = await caches.open(CACHE_NAME);
  try {
    return await fetch(request);
  } catch (error) {
    if (offlineFallback) {
      return (await cache.match(OFFLINE_FALLBACK)) || new Response('Offline', { status: 503, headers: { 'Content-Type': 'text/plain; charset=utf-8' } });
    }
    return new Response(JSON.stringify({ offline: true, error: 'Sin conexion' }), {
      status: 503,
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
    });
  }
}

async function networkFirstApi(request, clientId) {
  const requestIdentity = clientId
    ? normalizeSnapshotIdentity(await readMetaValue(`snapshotClient:${clientId}`, null)) : null;
  try {
    const response = await fetch(request, { cache: 'no-store' });
    if (response.ok) {
      const responseIdentity = {
        userId: response.headers.get('X-Offline-User-Id'),
        companyId: response.headers.get('X-Offline-Company-Id'),
        branchId: response.headers.get('X-Offline-Branch-Id'),
      };
      if (!response.headers.has('X-Offline-Branch-Id') ||
          !sameSnapshotIdentity(requestIdentity, responseIdentity) ||
          !sameSnapshotIdentity(requestIdentity, await readMetaValue(ACTIVE_IDENTITY_KEY, null))) {
        return offlineJsonError('El contexto cambió o no pudo verificarse. Guardá tu trabajo y actualizá la página.', 409);
      }
      await cacheJsonSnapshot(request, response, requestIdentity);
    }
    return response;
  } catch (error) {
    const snapshot = await readJsonSnapshot(request.url, requestIdentity);
    if (snapshot) return snapshot;
    return new Response(JSON.stringify({ offline: true, error: 'Sin conexion' }), {
      status: 503,
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
    });
  }
}

function canReplayClientCreation(item) {
  let url;
  try {
    url = new URL(item.url, self.location.origin);
  } catch (error) {
    return false;
  }
  const headers = new Headers(item.headers || []);
  return item.replayProtocol === CLIENT_CREATE_PROTOCOL &&
    url.origin === self.location.origin && item.method === 'POST' &&
    ['/clientes/add', '/clientes/post'].includes(url.pathname) &&
    headers.get('X-Offline-Request-Id') === item.uuid &&
    headers.has('X-Offline-Branch-Id') && sameSnapshotIdentity(item.identity, {
      userId: headers.get('X-Offline-User-Id'),
      companyId: headers.get('X-Offline-Company-Id'),
      branchId: headers.get('X-Offline-Branch-Id'),
    });
}

function canReviewEntry(item, identity) {
  return sameSnapshotIdentity(queueEntryIdentity(item), identity);
}

function queueEntryIdentity(item) {
  const headers = new Headers(item.headers || []);
  const identity = item.identity && typeof item.identity === 'object' ? { ...item.identity } : {};
  if (!identity.userId) identity.userId = headers.get('X-Offline-User-Id');
  if (!identity.companyId) identity.companyId = headers.get('X-Offline-Company-Id');
  if (!Object.prototype.hasOwnProperty.call(identity, 'branchId') && headers.has('X-Offline-Branch-Id')) {
    identity.branchId = headers.get('X-Offline-Branch-Id');
  }
  return identity;
}

function describeQueueEntry(item) {
  if (item.status === 'confirmed') return 'Confirmada por servidor';
  if (item.serverCheck?.result === 'present') return 'Confirmada por registro del servidor';
  if (item.manualReview) return 'Revisada manualmente; resultado aún no verificado';
  if (item.status === 'pending') return 'Pendiente';
  if (item.status === 'sending') return 'Resultado incierto: envío interrumpido o en curso';
  if (item.status === 'reconciled') return 'Marcada localmente por una versión anterior; sin prueba del servidor';
  return 'Resultado incierto';
}

async function reconcileQueueEntry(id, identity, action, evidence) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction([REQUEST_STORE, META_STORE], 'readwrite');
    const store = tx.objectStore(REQUEST_STORE);
    const active = tx.objectStore(META_STORE).get(ACTIVE_IDENTITY_KEY);
    let updated = false;
    let reason = 'La operación no se pudo actualizar.';
    active.onsuccess = () => {
      if (!sameSnapshotIdentity(active.result?.value, identity)) {
        reason = 'La identidad activa cambió antes de registrar la revisión.';
        return;
      }
      const request = store.get(id);
      request.onsuccess = () => {
        const item = request.result;
        if (!item) {
          reason = 'La operación no existe en la cola local.';
          return;
        }
        if (item.status !== 'needs_attention') {
          reason = 'La operación ya no está en estado de revisión.';
          return;
        }
        if (!canReviewEntry(item, identity)) {
          reason = 'La identidad de origen no coincide con la sesión actual.';
          return;
        }
        if (action === 'retry' && (!canReplayClientCreation(item) ||
            item.serverCheck?.result !== 'not_found' ||
            Date.now() - Date.parse(item.serverCheck.checkedAt || '') > 5 * 60 * 1000)) {
          reason = 'No hay una verificación reciente del ledger que permita reintentar con seguridad.';
          return;
        }
        store.put({
          ...item,
          status: action === 'retry' ? 'pending' : item.status,
          retryVerified: action === 'retry',
          manualReview: action === 'reviewed'
            ? { evidence, recordedAt: nowIso(), identity }
            : item.manualReview || null,
        });
        updated = true;
      };
    };
    tx.oncomplete = () => { db.close(); resolve({ updated, reason }); };
    tx.onerror = () => { const error = tx.error || new Error('No se pudo guardar la conciliación.'); db.close(); reject(error); };
    tx.onabort = () => { const error = tx.error || new Error('Se canceló la conciliación.'); db.close(); reject(error); };
  });
}

async function recordQueueServerCheck(id, identity, serverResult) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction([REQUEST_STORE, META_STORE], 'readwrite');
    const itemStore = tx.objectStore(REQUEST_STORE);
    const active = tx.objectStore(META_STORE).get(ACTIVE_IDENTITY_KEY);
    let updated = false;
    active.onsuccess = () => {
      if (!sameSnapshotIdentity(active.result?.value, identity)) return;
      const request = itemStore.get(id);
      request.onsuccess = () => {
        const item = request.result;
        if (!item || !canReviewEntry(item, identity) || !canReplayClientCreation(item)) return;
        const checkedAt = nowIso();
        const verification = {
          result: serverResult.confirmed ? 'present' : 'not_found',
          type: 'client_creation_ledger',
          checkedAt,
          identity,
          responseLocation: serverResult.responseLocation || null,
        };
        itemStore.put({
          ...item,
          status: serverResult.confirmed ? 'confirmed' : item.status,
          confirmedAt: serverResult.confirmed ? checkedAt : item.confirmedAt,
          retryVerified: false,
          serverCheck: verification,
          serverVerification: serverResult.confirmed ? verification : item.serverVerification || null,
        });
        updated = true;
      };
    };
    tx.oncomplete = () => { db.close(); resolve(updated); };
    tx.onerror = () => { const error = tx.error || new Error('No se pudo registrar la verificación del servidor.'); db.close(); reject(error); };
    tx.onabort = () => { const error = tx.error || new Error('Se canceló la verificación del servidor.'); db.close(); reject(error); };
  });
}

async function clientCreationPayloadHash(item) {
  const headers = new Headers(item.headers || []);
  const request = new Request(item.url, {
    method: 'POST',
    headers,
    body: item.body,
  });
  const form = await request.formData();
  const fields = [...new Set(form.keys())]
    .filter(name => !['csrf_token', 'offline_uuid'].includes(name))
    .sort()
    .map(name => {
      const values = form.getAll(name);
      if (values.some(value => typeof value !== 'string')) {
        throw new Error('El ledger no admite adjuntos de cliente.');
      }
      return [name, values];
    });
  const identity = normalizeSnapshotIdentity(item.identity);
  if (!identity || item.method !== 'POST' ||
      !['/clientes/add', '/clientes/post'].includes(new URL(item.url, self.location.origin).pathname)) {
    throw new Error('No se pudo verificar el contexto de la operación de cliente.');
  }
  const scope = [
    identity.companyId,
    identity.userId,
    identity.branchId,
    item.method,
    '/clientes/create',
  ];
  const bytes = new TextEncoder().encode(JSON.stringify([scope, fields]));
  const digest = await self.crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
}

async function claimQueuedRequest(id, identity, token) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction([REQUEST_STORE, META_STORE], 'readwrite');
    const requests = tx.objectStore(REQUEST_STORE);
    const activeRequest = tx.objectStore(META_STORE).get(ACTIVE_IDENTITY_KEY);
    let claimed = null;
    activeRequest.onsuccess = () => {
      if (!sameSnapshotIdentity(activeRequest.result?.value, identity)) return;
      const request = requests.get(id);
      request.onsuccess = () => {
        const item = request.result;
        if (!item || !canReviewEntry(item, identity) || !canReplayClientCreation(item) ||
            item.status !== 'pending' || !item.retryVerified) return;
        claimed = { ...item, status: 'sending', retryVerified: false, syncToken: token, syncStartedAt: Date.now() };
        requests.put(claimed);
      };
    };
    tx.oncomplete = () => { db.close(); resolve(claimed); };
    tx.onerror = () => { const error = tx.error || new Error('No se pudo reservar la operación offline.'); db.close(); reject(error); };
    tx.onabort = () => { const error = tx.error || new Error('Se canceló la reserva de la operación offline.'); db.close(); reject(error); };
  });
}

async function quarantineUnverifiedEntry(id, identity) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(REQUEST_STORE, 'readwrite');
    const store = tx.objectStore(REQUEST_STORE);
    const request = store.get(id);
    request.onsuccess = () => {
      const item = request.result;
      if (!item || !canReviewEntry(item, identity) || ['confirmed', 'reconciled', 'needs_attention'].includes(item.status)) return;
      if (item.status === 'sending' && Date.now() - Number(item.syncStartedAt || 0) < SYNC_LEASE_MS) return;
      if (item.status === 'pending' && item.retryVerified && canReplayClientCreation(item)) return;
      store.put({ ...item, status: 'needs_attention', retryVerified: false,
        attentionReason: canReplayClientCreation(item) ? 'delivery_uncertain' : 'idempotency_unverified',
        lastAttemptAt: nowIso(), syncToken: null });
    };
    tx.oncomplete = () => { db.close(); resolve(); };
    tx.onerror = () => { const error = tx.error || new Error('No se pudo poner la operación en cuarentena.'); db.close(); reject(error); };
    tx.onabort = () => { const error = tx.error || new Error('Se canceló la cuarentena de la operación.'); db.close(); reject(error); };
  });
}

async function finishQueuedRequest(id, token, changes) {
  const db = await openOfflineDB();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(REQUEST_STORE, 'readwrite');
    const store = tx.objectStore(REQUEST_STORE);
    const request = store.get(id);
    request.onsuccess = () => {
      if (request.result?.syncToken === token) {
        store.put({ ...request.result, ...changes, syncToken: null });
      }
    };
    tx.oncomplete = () => { db.close(); resolve(); };
    tx.onerror = () => { const error = tx.error || new Error('No se pudo actualizar la operación offline.'); db.close(); reject(error); };
    tx.onabort = () => { const error = tx.error || new Error('Se canceló la actualización de la operación offline.'); db.close(); reject(error); };
  });
}

async function queueWhenOffline(request) {
  const pathname = new URL(request.url).pathname;
  try {
    const response = await fetch(request.clone());
    if (response.status >= 500 && request.method === 'POST' &&
        ['/clientes/add', '/clientes/post'].includes(pathname) &&
        request.headers.get('X-Offline-Request-Id')) {
      throw new Error(`Resultado incierto del alta de cliente: HTTP ${response.status}`);
    }
    if (response.ok) {
      try {
        await updateMeta(LAST_SYNC_KEY, nowIso());
        await updateMeta(LAST_ERROR_KEY, '');
      } catch (statusError) {
        console.warn('La solicitud se completó, pero no se pudo actualizar el estado offline.', statusError);
      }
    }
    return response;
  } catch (error) {
    const identity = requestOfflineIdentity(request);
    if (!identity) {
      return offlineJsonError(
        'No se pudo confirmar el resultado y no se guardó la operación porque falta la identidad. Antes de reintentar, verificá su resultado en el historial.',
      );
    }
    const body = await request.clone().arrayBuffer();
    const requestUuid = extractRequestUuid(request) || generateUuid();
    const existing = await findQueuedRequestByUuid(requestUuid);
    if (existing && !sameOfflineIdentity(existing.identity, identity)) {
      return offlineJsonError(
        'La operación coincide con una cola creada bajo otra identidad. No se reemplazó ni se envió; revisá la operación pendiente.',
      );
    }
    if (existing) {
      return offlineJsonError(
        'Ya existe una operación pendiente con este identificador. Se conservó sin cambios; revisá la cola antes de volver a enviarla.',
      );
    }
    const queued = {
      uuid: requestUuid,
      identity,
      operationType: inferOperationType(pathname, request.method),
      url: request.url,
      method: request.method,
      headers: Array.from(request.headers.entries()),
      body,
      createdAt: nowIso(),
      attempts: 0,
      status: 'needs_attention',
      attentionReason: 'delivery_uncertain',
      lastError: error.message || 'No se pudo confirmar la respuesta.',
      replayProtocol: request.method === 'POST' && ['/clientes/add', '/clientes/post'].includes(pathname) &&
        request.headers.get('X-Offline-Request-Id') === requestUuid ? CLIENT_CREATE_PROTOCOL : null,
    };
    if (existing) {
      queued.id = existing.id;
      await dbPut(REQUEST_STORE, queued, true);
    } else {
      await dbAdd(REQUEST_STORE, queued, true);
    }
    let warning = 'La operación quedó guardada para revisión. No se enviará automáticamente porque su resultado podría ser incierto.';
    try {
      await updateIdentityMeta(LAST_ERROR_KEY, warning || 'Operación en cola por falta de conexión.', identity);
      await broadcastQueueStatus();
    } catch (syncError) {
      warning = 'La operación quedó guardada para revisión, pero no se pudo actualizar el estado de la cola. No se enviará automáticamente; revisala al recuperar conexión.';
      console.warn(warning, syncError);
      try {
        await updateIdentityMeta(LAST_ERROR_KEY, warning, identity);
      } catch (statusError) {
        console.warn('No se pudo actualizar el estado de la cola offline.', statusError);
      }
    }
    return new Response(JSON.stringify(warning ? { queued: true, warning } : { queued: true }), {
      status: 202,
      headers: { 'Content-Type': 'application/json; charset=utf-8' },
    });
  }
}

async function flushQueue(identityInput) {
  if (syncPromise) return syncPromise;
  syncPromise = runQueueSync(identityInput);
  try {
    return await syncPromise;
  } finally {
    syncPromise = null;
    syncState = null;
  }
}

async function runQueueSync(identityInput) {
  const currentIdentity = identityInput === undefined
    ? normalizeSnapshotIdentity(await readMetaValue(ACTIVE_IDENTITY_KEY, null))
    : normalizeSnapshotIdentity(identityInput);
  if (!currentIdentity) {
    console.warn('No se sincronizó la cola: falta una sesión autenticada con empresa activa.');
    await broadcastQueueStatus();
    return;
  }
  const queued = (await dbReadAll(REQUEST_STORE)).filter(item =>
    canReviewEntry(item, currentIdentity) && !['confirmed', 'reconciled'].includes(item.status));
  syncState = {
    identity: currentIdentity,
    requestId: generateUuid(),
    startedAt: nowIso(),
    totalCount: queued.length,
    syncedCount: 0,
    errorCount: 0,
    currentOperation: '',
    progress: queued.length === 0 ? 100 : 0,
  };
  await broadcastSyncProgress();
  for (const item of queued) {
    syncState.currentOperation = item.operationType || item.url;
    if (item.status === 'needs_attention') {
      syncState.errorCount += 1;
      syncState.progress = syncState.totalCount > 0 ? Math.round(((syncState.syncedCount + syncState.errorCount) / syncState.totalCount) * 100) : 100;
      await broadcastSyncProgress();
      continue;
    }
    if (!canReplayClientCreation(item) || !item.retryVerified) {
      await quarantineUnverifiedEntry(item.id, currentIdentity);
      await updateIdentityMeta(
        LAST_ERROR_KEY,
        'Hay una operación que requiere conciliación. No se enviará automáticamente porque no se pudo verificar su idempotencia.',
        currentIdentity,
      );
      syncState.errorCount += 1;
      syncState.progress = syncState.totalCount > 0 ? Math.round(((syncState.syncedCount + syncState.errorCount) / syncState.totalCount) * 100) : 100;
      await broadcastSyncProgress();
      continue;
    }
    const latestIdentity = normalizeSnapshotIdentity(await readMetaValue(ACTIVE_IDENTITY_KEY, null));
    if (!sameSnapshotIdentity(latestIdentity, currentIdentity)) {
      // Stop a running batch as soon as a logout or user-switch is observed.
      break;
    }
    const token = generateUuid();
    const claimed = await claimQueuedRequest(item.id, currentIdentity, token);
    if (!claimed) continue;
    try {
      const response = await fetch(claimed.url, {
        method: claimed.method,
        headers: claimed.headers,
        body: claimed.body || undefined,
        credentials: 'same-origin',
      });
      if (isAuthenticationRedirect(response)) {
        await finishQueuedRequest(item.id, token, {
          attempts: (claimed.attempts || 0) + 1,
          status: 'needs_attention',
          attentionReason: 'session_required',
          lastAttemptAt: nowIso(),
        });
        await updateIdentityMeta(LAST_ERROR_KEY, 'La sesión venció antes de sincronizar una operación offline. Iniciá sesión y revisá la operación; no se volverá a enviar automáticamente.', currentIdentity);
        syncState.errorCount += 1;
      } else if (response.ok) {
        await finishQueuedRequest(item.id, token, { status: 'confirmed', confirmedAt: nowIso() });
        await updateIdentityMeta(LAST_SYNC_KEY, nowIso(), currentIdentity);
        await updateIdentityMeta(LAST_ERROR_KEY, '', currentIdentity);
        syncState.syncedCount += 1;
      } else if (PERMANENT_HTTP_STATUSES.has(response.status)) {
        await finishQueuedRequest(item.id, token, {
          attempts: (claimed.attempts || 0) + 1,
          status: 'needs_attention',
          attentionReason: 'permanent_http_error',
          lastHttpStatus: response.status,
          lastAttemptAt: nowIso(),
        });
        await updateIdentityMeta(LAST_ERROR_KEY, `Una operación requiere atención: HTTP ${response.status}. No se volverá a intentar automáticamente.`, currentIdentity);
        syncState.errorCount += 1;
      } else {
        await finishQueuedRequest(item.id, token, {
          attempts: (claimed.attempts || 0) + 1,
          status: 'needs_attention',
          retryVerified: false,
          attentionReason: 'delivery_uncertain',
          lastHttpStatus: response.status,
          lastAttemptAt: nowIso(),
        });
        await updateIdentityMeta(LAST_ERROR_KEY, `Error temporal de sincronización: HTTP ${response.status}.`, currentIdentity);
        syncState.errorCount += 1;
      }
    } catch (error) {
      await finishQueuedRequest(item.id, token, {
        attempts: (claimed.attempts || 0) + 1, status: 'needs_attention',
        retryVerified: false, attentionReason: 'delivery_uncertain', lastError: error.message || 'sin detalle',
      });
      await updateIdentityMeta(LAST_ERROR_KEY, `Error sincronizando una operación: ${error.message || 'sin detalle'}`, currentIdentity);
      syncState.errorCount += 1;
    }
    syncState.progress = syncState.totalCount > 0 ? Math.round(((syncState.syncedCount + syncState.errorCount) / syncState.totalCount) * 100) : 100;
    await broadcastSyncProgress();
  }
  await setSyncSummary({
    completedAt: nowIso(),
    totalCount: syncState.totalCount,
    syncedCount: syncState.syncedCount,
    errorCount: syncState.errorCount,
  }, currentIdentity);
  syncState = null;
  await broadcastQueueStatus();
}

async function clearPrivateCache() {
  const cache = await caches.open(CACHE_NAME);
  const requests = await cache.keys();
  await Promise.all(requests.map(async request => {
    const pathname = new URL(request.url).pathname;
    if (pathname === '/offline.html') return;
    const response = await cache.match(request);
    const contentType = (response && response.headers.get('content-type') || '').toLowerCase();
    if (request.mode === 'navigate' || contentType.includes('text/html')) {
      await cache.delete(request);
    }
  }));

}

async function clearQueue() {
  statusSubscribers.clear();
  await setActiveOfflineIdentity(null);
  await broadcastQueueStatus();
}

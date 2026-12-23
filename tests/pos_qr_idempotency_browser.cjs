const http = require('node:http');
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

const backend = new URL(process.env.STOCK_TEST_URL);
let dropped = false;
let deliveries = 0;
const proxy = http.createServer((request, response) => {
  if (request.url === '/service-worker.js' && process.env.STOCK_TEST_LEGACY_WORKER) {
    response.writeHead(200, { 'content-type': 'application/javascript', 'cache-control': 'no-store' });
    response.end(Buffer.from(process.env.STOCK_TEST_LEGACY_WORKER, 'base64'));
    return;
  }
  const upstream = http.request({
    hostname: backend.hostname, port: backend.port, path: request.url,
    method: request.method, headers: { ...request.headers, host: backend.host },
  }, result => {
    if (request.method === 'POST' && request.url === '/ventas/api/mp-qr/create') {
      deliveries++;
      if (!dropped) {
        dropped = true;
        result.resume();
        result.on('end', () => response.destroy());
        return;
      }
    }
    response.writeHead(result.statusCode, result.headers);
    result.pipe(response);
  });
  upstream.on('error', () => response.destroy());
  request.pipe(upstream);
});

(async () => {
  await new Promise(resolve => proxy.listen(0, '127.0.0.1', resolve));
  const origin = `http://127.0.0.1:${proxy.address().port}`;
  const browser = await chromium.launch({ headless: true });
  try {
    const context = await browser.newContext();
    await context.addCookies([{ name: 'session', value: process.env.STOCK_TEST_COOKIE, url: origin }]);
    await context.route('**/*', route =>
      new URL(route.request().url()).origin === origin ? route.continue() : route.abort());
    const first = await context.newPage();
    const second = await context.newPage();
    await Promise.all([first.goto(`${origin}/ventas/`), second.goto(`${origin}/ventas/`)]);
    await first.waitForFunction(() => typeof getPersistentMpQrOperation === 'function');
    await second.waitForFunction(() => typeof getPersistentMpQrOperation === 'function');
    await first.waitForFunction(() => navigator.serviceWorker.controller);
    await first.locator('#checkout-note').evaluate(input => { input.value = 'formulario conservado'; });
    const [operation, other] = await Promise.all([
      first.evaluate(() => getPersistentMpQrOperation()),
      second.evaluate(() => getPersistentMpQrOperation()),
    ]);
    assert.deepEqual(operation, other);
    const send = page => page.evaluate(async ({ key, token, product }) => {
      try {
        const response = await fetch('/ventas/api/mp-qr/create', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-Cart-Tenant': document.body.dataset.cartTenant,
            'X-Pos-Request-Id': key,
          },
          body: JSON.stringify({ items: [{ productId: Number(product), quantity: 1 }], checkout_token: token }),
        });
        return { status: response.status, data: await response.json() };
      } catch {
        return { status: 0 };
      }
    }, { key: operation.key, token: operation.checkoutToken, product: process.env.STOCK_PRODUCT_ID });
    const lost = await send(first);
    assert.notEqual(lost.status, 200);
    assert.equal(dropped, true);
    const repeats = await Promise.all([send(first), send(first), send(second), send(second)]);
    assert(repeats.every(result => result.status === 409 && result.data.code === 'pos_qr_verification_required'));
    await first.evaluate(async () => {
      const registration = await navigator.serviceWorker.getRegistration();
      await registration.unregister();
      await navigator.serviceWorker.register('/service-worker.js');
      await navigator.serviceWorker.ready;
    });
    const afterRestart = await Promise.all([send(first), send(second)]);
    assert(afterRestart.every(result => result.status === 409 && result.data.code === 'pos_qr_verification_required'));
    assert.equal(await first.locator('#checkout-note').inputValue(), 'formulario conservado');
    assert.equal(deliveries, 7);
    console.log(`PASS: 7 POST recibidos por el servidor; 1 llamada externa simulada; 0 operaciones externas creadas; respuesta perdida, reinicio del worker y dos pestañas`);
    await context.close();
  } finally {
    await browser.close();
    await new Promise(resolve => proxy.close(resolve));
  }
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});

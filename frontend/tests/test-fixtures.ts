import { test as base, expect } from '@playwright/test';

export { expect };
export type { Page, Route, WebSocketRoute } from '@playwright/test';

export const test = base.extend({
  context: async ({ context }, use) => {
    const unmocked: string[] = [];
    const backendPath = /^\/(?:api|model_dir)(?:\/|$)|^\/output\.wav$|^\/vcclient\.log$/;
    await context.route(url => backendPath.test(url.pathname), async route => {
      if (new URL(route.request().url()).pathname === '/api/domain/startup') {
        await route.fulfill({ json: { ready: true, active: false, stage: null, label: 'Ready', error: null, elapsed_ms: 0, progress: 1, stages: [] } });
        return;
      }
      unmocked.push(`${route.request().method()} ${new URL(route.request().url()).pathname}`);
      await route.abort('blockedbyclient');
    });
    await context.routeWebSocket(/\/api\/ws\//, socket => socket.close());
    await use(context);
    expect(unmocked, 'Backend requests must be mocked').toEqual([]);
  },
});

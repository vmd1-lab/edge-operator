// Entry module injected in front of every Worker. The user's bundled Worker is user.js.
import worker from "./user.js";

const SCHEDULED_PATH = "/__edge/scheduled";

function tokenOk(request, env) {
  const expected = env.__EDGE_CRON_TOKEN;
  const given = request.headers.get("X-Edge-Cron-Token");
  if (!expected || !given || expected.length !== given.length) return false;
  let diff = 0;
  for (let i = 0; i < expected.length; i++) diff |= expected.charCodeAt(i) ^ given.charCodeAt(i);
  return diff === 0;
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === SCHEDULED_PATH) {
      if (request.method !== "POST" || !tokenOk(request, env)) {
        return new Response("forbidden", { status: 403 });
      }
      if (typeof worker.scheduled !== "function") {
        return new Response("no scheduled handler", { status: 404 });
      }
      const cron = url.searchParams.get("cron") || "";
      await worker.scheduled({ cron, type: "scheduled", scheduledTime: Date.now(), noRetry() {} }, env, ctx);
      return new Response("ok");
    }
    if (typeof worker.fetch !== "function") {
      return new Response("worker has no fetch handler", { status: 500 });
    }
    return worker.fetch(request, env, ctx);
  },
};

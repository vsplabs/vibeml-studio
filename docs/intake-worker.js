// VibeML intake Worker (Cloudflare, free tier).
// POST multipart {file, goal, text_col, label_col} -> R2 + Telegram ping.
// Bindings/secrets: env.INTAKE_BUCKET (R2), env.TELEGRAM_BOT_TOKEN, env.TELEGRAM_CHAT_ID.

// 10 MB keeps multipart parsing comfortably inside the Workers Free
// 10 ms CPU allowance; raise only on the paid plan.
const MAX_BYTES = 10 * 1024 * 1024;

export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return json({ error: "POST multipart form data" }, 405);
    }
    let form;
    try {
      form = await request.formData();
    } catch {
      return json({ error: "expected multipart form data" }, 400);
    }
    const file = form.get("file");
    if (!file || typeof file.arrayBuffer !== "function") {
      return json({ error: "missing file field" }, 400);
    }
    if (!/\.(jsonl|ndjson|json|csv|tsv)$/i.test(file.name || "")) {
      return json({ error: "only .jsonl, .json, .csv or .tsv datasets are accepted" }, 400);
    }
    if (env.INTAKE_RL) {
      const ip = request.headers.get("CF-Connecting-IP") || "unknown";
      const { success } = await env.INTAKE_RL.limit({ key: ip });
      if (!success) return json({ error: "rate limit exceeded; try again in a minute" }, 429);
    }
    if (file.size > MAX_BYTES) {
      return json({ error: "file exceeds 10 MB intake cap" }, 413);
    }
    const stamp = new Date().toISOString().replace(/[:.]/g, "-");
    const key = `intake/${stamp}-${file.name.replace(/[^A-Za-z0-9._-]/g, "_")}`;
    await env.INTAKE_BUCKET.put(key, file.stream(), {
      httpMetadata: { contentType: file.type || "application/octet-stream" },
      customMetadata: {
        goal: String(form.get("goal") || ""),
        text_col: String(form.get("text_col") || ""),
        label_col: String(form.get("label_col") || ""),
      },
    });
    await notify(env, `VibeML intake: ${file.name} (${file.size} bytes)\nR2 key: ${key}`);
    return json({ ok: true, id: key, message: "Dataset received. We will email your model when training completes." });
  },
};

async function notify(env, text) {
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return;
  await fetch(`https://api.telegram.org/bot${env.TELEGRAM_BOT_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ chat_id: env.TELEGRAM_CHAT_ID, text }),
  }).catch(() => {});
}

function json(body, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", "Access-Control-Allow-Origin": "*" },
  });
}

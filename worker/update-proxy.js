const ALLOWED_ORIGIN = "https://syf147.github.io";
const GITHUB_API = "https://api.github.com/repos/syf147/lianghua";

function json(data, status = 200, origin = ALLOWED_ORIGIN) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Access-Control-Allow-Origin": origin,
      "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type",
      "Cache-Control": "no-store",
      "Vary": "Origin",
      "X-Content-Type-Options": "nosniff"
    }
  });
}

async function github(path, env, options = {}) {
  const response = await fetch(GITHUB_API + path, {
    ...options,
    headers: {
      "Accept": "application/vnd.github+json",
      "Authorization": "Bearer " + env.GITHUB_TOKEN,
      "X-GitHub-Api-Version": "2022-11-28",
      "User-Agent": "lianghua-hog-futures-dashboard",
      ...(options.headers || {})
    }
  });
  if (!response.ok) {
    const body = await response.text();
    throw new Error("GitHub API " + response.status + ": " + body.slice(0, 240));
  }
  if (response.status === 204) return null;
  return response.json();
}

async function latestManualRun(env) {
  const data = await github(
    "/actions/workflows/update-data.yml/runs?per_page=5&event=workflow_dispatch",
    env
  );
  return (data.workflow_runs || [])[0] || null;
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const origin = request.headers.get("Origin") || "";

    if (origin !== ALLOWED_ORIGIN) {
      return new Response("Forbidden origin", { status: 403 });
    }

    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: {
          "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
          "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
          "Access-Control-Allow-Headers": "Content-Type",
          "Access-Control-Max-Age": "86400",
          "Vary": "Origin"
        }
      });
    }

    try {
      if (request.method === "GET" && url.pathname === "/status") {
        const afterText = url.searchParams.get("after") || "";
        const after = Date.parse(afterText);
        if (!Number.isFinite(after)) {
          return json({ error: "Missing or invalid after timestamp" }, 400);
        }
        const run = await latestManualRun(env);
        if (!run || Date.parse(run.created_at) < after - 5000) {
          return json({ status: "pending" });
        }
        return json({
          status: run.status,
          conclusion: run.conclusion,
          run_id: run.id,
          created_at: run.created_at
        });
      }

      if (request.method === "POST" && url.pathname === "/trigger") {
        const body = await request.json().catch(() => ({}));
        const token = String(body.turnstileToken || "");
        if (!token) return json({ error: "Complete the security check first" }, 400);
        if (!env.GITHUB_TOKEN || !env.TURNSTILE_SECRET) {
          return json({ error: "Worker secrets are not configured" }, 503);
        }

        const verifyBody = new URLSearchParams();
        verifyBody.set("secret", env.TURNSTILE_SECRET);
        verifyBody.set("response", token);
        const remoteIp = request.headers.get("CF-Connecting-IP");
        if (remoteIp) verifyBody.set("remoteip", remoteIp);
        const verifyResponse = await fetch(
          "https://challenges.cloudflare.com/turnstile/v0/siteverify",
          { method: "POST", body: verifyBody }
        );
        const verification = await verifyResponse.json();
        if (!verification.success) {
          return json({ error: "Security verification failed; please try again" }, 403);
        }

        const latest = await latestManualRun(env);
        if (latest && (latest.status === "queued" || latest.status === "in_progress")) {
          return json({ error: "A data update is already running" }, 409);
        }
        if (latest && Date.now() - Date.parse(latest.created_at) < 60000) {
          return json({ error: "Please wait at least one minute between manual updates" }, 429);
        }

        const triggeredAt = new Date().toISOString();
        await github("/actions/workflows/update-data.yml/dispatches", env, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ref: "main" })
        });
        return json({ accepted: true, triggered_at: triggeredAt }, 202);
      }

      return json({ error: "Not found" }, 404);
    } catch (error) {
      return json({ error: String(error && error.message ? error.message : error).slice(0, 300) }, 502);
    }
  }
};

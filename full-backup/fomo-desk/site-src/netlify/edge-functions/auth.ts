import type { Config, Context } from "@netlify/edge-functions";

function timingSafeEqual(a: string, b: string): boolean {
  const encoder = new TextEncoder();
  const aBytes = encoder.encode(a);
  const bBytes = encoder.encode(b);
  const len = Math.max(aBytes.length, bBytes.length);
  let mismatch = aBytes.length ^ bBytes.length;
  for (let i = 0; i < len; i++) {
    const av = i < aBytes.length ? aBytes[i] : 0;
    const bv = i < bBytes.length ? bBytes[i] : 0;
    mismatch |= av ^ bv;
  }
  return mismatch === 0;
}

function basicAuthPassword(request: Request): string | null {
  const header = request.headers.get("authorization");
  if (header === null) return null;
  const prefix = "basic ";
  if (header.length < prefix.length) return null;
  if (header.slice(0, prefix.length).toLowerCase() !== prefix) {
    return null;
  }
  try {
    const decoded = atob(header.slice(prefix.length).trim());
    const colon = decoded.indexOf(":");
    if (colon === -1) return null;
    return decoded.slice(colon + 1);
  } catch {
    return null;
  }
}

function unauthorized(): Response {
  return new Response("Unauthorized", {
    status: 401,
    headers: {
      "WWW-Authenticate": 'Basic realm="FOMO desk"',
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

function unconfigured(): Response {
  return new Response("desk locked: password not configured", {
    status: 503,
    headers: {
      "Content-Type": "text/plain; charset=utf-8",
      "Cache-Control": "no-store",
    },
  });
}

function presentedSecrets(request: Request): string[] {
  const out: string[] = [];
  const basic = basicAuthPassword(request);
  if (basic !== null) out.push(basic);
  const header = request.headers.get("X-Desk-Token");
  if (header !== null && header !== "") out.push(header);
  return out;
}

function matchesAny(presented: string[], expected: string[]): boolean {
  let ok = false;
  for (const got of presented) {
    for (const want of expected) {
      if (timingSafeEqual(got, want)) ok = true;
    }
  }
  return ok;
}

export default async (request: Request, _context: Context) => {
  const expected: string[] = [];
  const deskPassword = Netlify.env.get("DESK_PASSWORD");
  const botToken = Netlify.env.get("DESK_BOT_TOKEN");
  if (deskPassword) expected.push(deskPassword);
  if (botToken) expected.push(botToken);

  if (expected.length === 0) {
    return unconfigured();
  }

  const presented = presentedSecrets(request);
  if (presented.length === 0 || !matchesAny(presented, expected)) {
    return unauthorized();
  }

  // Credential matches. Continue to static files and any redirects.
  return;
};

export const config: Config = { path: "/*" };

// Password lock for the whole dashboard (browser sign-in box). The password is the
// DASHBOARD_PASSWORD environment variable set in Vercel; the username can be anything.
import { NextResponse } from "next/server";

function same(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export function proxy(request) {
  const password = process.env.DASHBOARD_PASSWORD || "";
  if (password.length < 12) {
    return new NextResponse(
      "This dashboard is locked until a password of at least 12 characters is set as DASHBOARD_PASSWORD in Vercel.",
      { status: 503, headers: { "Content-Type": "text/plain; charset=utf-8" } },
    );
  }
  const header = request.headers.get("authorization") || "";
  if (header.startsWith("Basic ")) {
    try {
      const decoded = atob(header.slice(6));
      const given = decoded.slice(decoded.indexOf(":") + 1);
      if (same(given, password)) return NextResponse.next();
    } catch {}
  }
  return new NextResponse("Sign in to continue.", {
    status: 401,
    headers: { "WWW-Authenticate": 'Basic realm="GTM Engine", charset="UTF-8"' },
  });
}

export const config = { matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"] };

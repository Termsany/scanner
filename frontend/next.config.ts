import type { NextConfig } from "next";

// Content-Security-Policy (docs/security/SECURITY_ARCHITECTURE.md). Next.js inlines its bootstrap scripts, so
// script-src keeps 'unsafe-inline' (no nonce plumbing yet); everything else is locked to this site, the API, and
// https images. frame-ancestors 'none' also blocks clickjacking of the withdrawal and key pages.
const api = (process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000").replace(/\/$/, "");
const apiOrigins = (() => {
  if (!api) return [];
  try {
    const u = new URL(api);
    return [u.origin, `${u.protocol === "https:" ? "wss" : "ws"}://${u.host}`];
  } catch {
    return [];
  }
})();
const wsExtra = process.env.NEXT_PUBLIC_WS_URL ? [new URL(process.env.NEXT_PUBLIC_WS_URL).origin.replace(/^http/, "ws")] : [];
const dev = process.env.NODE_ENV !== "production";

const csp = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: https:",
  "font-src 'self' data:",
  ["connect-src 'self'", ...apiOrigins, ...wsExtra].join(" "),
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join("; ");

const nextConfig: NextConfig = {
  reactStrictMode: true,
  poweredByHeader: false,
  // next/image is not used: no remote pattern, so /_next/image can't be used as an open proxy to any host
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          { key: "Content-Security-Policy", value: csp },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
        ],
      },
    ];
  },
};

export default nextConfig;

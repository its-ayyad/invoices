import { clerkMiddleware, createRouteMatcher } from "@clerk/nextjs/server";

/**
 * Gate the authenticated shell at the edge.
 *
 * This is a redirect convenience, not the security boundary. Every API route
 * verifies the Clerk JWT itself and resolves authorization from our own
 * database (API §1.2, §1.3); a bypass here reaches pages that can fetch nothing.
 *
 * The file is `proxy.ts`, not `middleware.ts`: Next 16 renamed the convention
 * and warns on every build that still uses the old name. Clerk's
 * `clerkMiddleware` keeps its name and works unchanged under it.
 */
const isProtected = createRouteMatcher(["/dashboard(.*)", "/onboarding(.*)", "/settings(.*)"]);

export default clerkMiddleware(async (auth, request) => {
  if (isProtected(request)) await auth.protect();
});

export const config = {
  matcher: [
    // Everything except Next internals and static asset files, plus all
    // API routes. Next parses this array statically at build time, so it
    // must stay a plain string literal -- no computed expressions.
    //
    // The doubled backslash is load-bearing: this is a STRING, so `\.`
    // would decay to `.`, which matches any character. Every path
    // containing a dot would then skip the middleware entirely.
    "/((?!_next|[^?]*\\.(?:html?|css|js|jpe?g|webp|png|gif|svg|ttf|woff2?|ico)).*)",
    "/(api|trpc)(.*)",
  ],
};

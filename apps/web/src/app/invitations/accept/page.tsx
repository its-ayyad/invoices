"use client";

/**
 * The invitation landing page.
 *
 * Requires an authenticated session whose verified email matches the invitation
 * — an invite link alone is not authorization to join an organization holding
 * another company's ledger (DATA_MODEL §4.1). Clerk handles the sign-in; this
 * page just carries the token across it and reports the server's answer.
 */

import { useAuth } from "@clerk/nextjs";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import * as React from "react";

import { Button } from "@/components/ui/button";
import { Card, CardDescription, CardTitle } from "@/components/ui/card";
import { ApiError, errorMessage, useAcceptInvitation } from "@/lib/api";

export default function AcceptInvitationPage() {
  return (
    <React.Suspense fallback={null}>
      <AcceptInvitation />
    </React.Suspense>
  );
}

function AcceptInvitation() {
  const router = useRouter();
  const params = useSearchParams();
  const { isLoaded, isSignedIn } = useAuth();
  const accept = useAcceptInvitation();

  const token = params.get("token") ?? "";

  async function onAccept() {
    await accept.mutateAsync(token);
    router.replace("/dashboard");
  }

  if (!isLoaded) return null;

  if (token === "") {
    return (
      <Frame title="That link is incomplete">
        <CardDescription>
          The invitation link is missing its token. Ask whoever invited you to send it again.
        </CardDescription>
      </Frame>
    );
  }

  if (!isSignedIn) {
    // Round-trip through Clerk and come back here with the token intact.
    //
    // A UrlObject rather than a template string: `typedRoutes` cannot see
    // through Clerk's optional catch-all segments ([[...rest]]), so a literal
    // "/login" is not a known route to it even though it resolves at runtime.
    // The object form keeps the type check on everything else.
    const back = `/invitations/accept?token=${token}`;
    return (
      <Frame title="Sign in to accept">
        <CardDescription>
          This invitation can only be accepted by the person it was sent to, on an account
          whose email address is verified.
        </CardDescription>
        <div className="mt-4 flex gap-3">
          <Link href={{ pathname: "/login", query: { redirect_url: back } }}>
            <Button>Sign in</Button>
          </Link>
          <Link href={{ pathname: "/signup", query: { redirect_url: back } }}>
            <Button variant="secondary">Create an account</Button>
          </Link>
        </div>
      </Frame>
    );
  }

  const mismatch =
    accept.error instanceof ApiError &&
    accept.error.code === "INVITATION_EMAIL_MISMATCH";

  return (
    <Frame title="Join this organization">
      <CardDescription>
        Accepting will add you to the organization that invited you.
      </CardDescription>

      {accept.isError && (
        <p className="mt-4 text-sm text-destructive">
          {mismatch
            ? "This invitation was sent to a different email address. Sign in with that address, or ask for a new invitation."
            : errorMessage(accept.error)}
        </p>
      )}

      <div className="mt-4">
        <Button onClick={onAccept} disabled={accept.isPending}>
          {accept.isPending ? "Joining…" : "Accept invitation"}
        </Button>
      </div>
    </Frame>
  );
}

function Frame({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <main className="mx-auto flex min-h-dvh max-w-lg items-center px-6">
      <Card className="w-full">
        <CardTitle>{title}</CardTitle>
        <div className="mt-2">{children}</div>
      </Card>
    </main>
  );
}

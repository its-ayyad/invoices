import Link from "next/link";

import { Button } from "@/components/ui/button";
import { Card, CardDescription, CardTitle } from "@/components/ui/card";

const INVARIANTS = [
  {
    title: "The provider is truth for money",
    body: "Invoice amounts, balances, and paid status are only ever written by a sync that read them from your accounting system.",
  },
  {
    title: "The policy engine decides, the model advises",
    body: "A deterministic rules layer computes the allowed actions before the model is called, and re-validates after it.",
  },
  {
    title: "Nothing reaches a customer without you",
    body: "Every outbound message requires a recorded, attributable approval. Auto-send is blocked by a database constraint, not a setting.",
  },
];

export default function MarketingPage() {
  return (
    <main className="mx-auto max-w-3xl px-6 py-24">
      <p className="text-sm font-medium text-muted-foreground">Chase</p>
      <h1 className="mt-3 text-4xl font-semibold tracking-tight">
        Get paid without chasing your customers.
      </h1>
      <p className="mt-4 text-lg text-muted-foreground">
        Chase watches your receivables, learns how each customer actually pays, recommends the
        right next step, drafts the message — and waits for your approval before anything is
        sent.
      </p>

      <div className="mt-8 flex gap-3">
        <Link href={{ pathname: "/signup" }}>
          <Button>Get started</Button>
        </Link>
        <Link href={{ pathname: "/login" }}>
          <Button variant="secondary">Sign in</Button>
        </Link>
      </div>

      <div className="mt-16 grid gap-4">
        {INVARIANTS.map((invariant) => (
          <Card key={invariant.title}>
            <CardTitle>{invariant.title}</CardTitle>
            <CardDescription className="mt-2">{invariant.body}</CardDescription>
          </Card>
        ))}
      </div>
    </main>
  );
}

import { SignIn } from "@clerk/nextjs";

/**
 * Clerk owns signup, login, verification, reset, MFA, and lockout entirely
 * (API §1.1). The catch-all segment is what lets Clerk route its own multi-step
 * flows underneath this path.
 */
export default function LoginPage() {
  return (
    <main className="flex min-h-dvh items-center justify-center p-6">
      <SignIn signUpUrl="/signup" fallbackRedirectUrl="/dashboard" />
    </main>
  );
}

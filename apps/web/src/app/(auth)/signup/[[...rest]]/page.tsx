import { SignUp } from "@clerk/nextjs";

export default function SignupPage() {
  return (
    <main className="flex min-h-dvh items-center justify-center p-6">
      <SignUp signInUrl="/login" fallbackRedirectUrl="/onboarding" />
    </main>
  );
}
